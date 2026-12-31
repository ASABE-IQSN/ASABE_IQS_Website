import json

from django.contrib.auth import get_user_model
from django.db import connection
from django.utils import timezone

from events.models import EditLog, Event, Tractor, TractorEvent
from live import engines
from live.tests import LiveTestCase


class EnginesTests(LiveTestCase):
    URL = "/live/api/engines"

    def setUp(self):
        super().setUp()
        # Only the columns live/engines.py knows about. The real tables have no models.
        with connection.cursor() as c:
            c.execute("CREATE TABLE engines (engine_id INTEGER PRIMARY KEY AUTOINCREMENT, ecu_serial_number TEXT)")
            c.execute("CREATE TABLE tractor_engines (engine_id INTEGER, tractor_id INTEGER, event_id INTEGER, "
                      "time TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now')))")
        self.user = get_user_model().objects.create_user("staff", is_staff=True)
        self.client.force_login(self.user)
        self.tractor = self.enter(self.teams[0])

    def enter(self, team, event=None, name=None):
        tractor = Tractor.objects.create(tractor_name=name or f"{team} tractor", year=2027)
        TractorEvent.objects.create(tractor=tractor, team=team, event=event or self.event)
        return tractor

    def see(self, serial, age=0, location="pull"):
        stream = self.redis.kv.setdefault(engines.STREAM, [])
        stream.append((str(len(stream)), {"data": json.dumps(
            {"serial": serial, "location": location, "ts": timezone.now().timestamp() - age})}))

    def put_on(self, serial, tractor, time="2020-01-01"):
        with connection.cursor() as c:
            c.execute("INSERT INTO engines (ecu_serial_number) VALUES (%s)", [serial])
            c.execute("INSERT INTO tractor_engines VALUES (%s, %s, 1, %s)", [c.lastrowid, tractor.pk, time])

    def listed(self):
        return {e["serial"]: e for e in self.client.get(self.URL).json()["engines"]}

    def assign(self, serial, tractor_id):
        return self.client.post(f"{self.URL}/assign", {"serial": serial, "tractor_id": tractor_id},
                                content_type="application/json")

    def rows(self, table):
        with connection.cursor() as c:
            c.execute(f"SELECT COUNT(*) FROM {table}")
            return c.fetchone()[0]

    def test_staff_only(self):
        self.assertContains(self.client.get("/live/engines"), "engines.js")
        self.client.logout()
        self.assertEqual(self.client.get("/live/engines").status_code, 302)
        self.assertEqual(self.client.get(self.URL).status_code, 403)
        self.assertEqual(self.assign("A", self.tractor.pk).status_code, 403)

    def test_unknown_engine_appears_and_can_be_assigned(self):
        self.see("OLD", age=500, location="durability")
        self.see("NEW", age=60)
        self.see(" NEW\0", age=5, location="maneuverability")
        self.redis.kv[engines.STREAM].append(("9", {"data": "broken"}))
        got = self.listed()
        self.assertEqual(set(got), {"OLD", "NEW"})
        self.assertEqual((got["NEW"]["tractor_id"], got["NEW"]["location"]), (None, "maneuverability"))
        self.assertAlmostEqual(got["NEW"]["age_s"], 5, delta=2)

        self.assertEqual(self.assign("NEW", self.tractor.pk).status_code, 200)
        self.assertEqual(self.listed()["NEW"]["tractor_id"], self.tractor.pk)
        log = EditLog.objects.get()
        self.assertEqual((log.user, log.tractor, log.field_name, log.old_value),
                         (self.user, self.tractor, "engine NEW", None))

    def test_moving_an_engine_keeps_its_history(self):
        other = self.enter(self.teams[1])
        for tractor in (self.tractor, self.tractor, other):
            self.assertEqual(self.assign("A", tractor.pk).status_code, 200)
        self.assertEqual(self.listed()["A"]["tractor_id"], other.pk)
        # Assigning it to the tractor it was already on added nothing.
        self.assertEqual((self.rows("engines"), self.rows("tractor_engines")), (1, 2))
        self.assertEqual(EditLog.objects.latest("edit_log_id").old_value, str(self.tractor))

    def test_engine_from_another_event(self):
        past = Event.objects.create(event_name="2026 IQS")
        self.put_on("A", self.enter(self.teams[0], past, "Old tractor"))
        self.put_on("B", self.enter(self.teams[1], past))
        self.put_on("C", self.tractor)
        self.see("A")
        got = self.listed()
        self.assertEqual(set(got), {"A", "C"})  # B hasn't been seen here
        self.assertEqual((got["A"]["tractor_id"], got["A"]["last_tractor"]), (None, "Old tractor"))
        self.assertEqual((got["C"]["tractor_id"], got["C"]["age_s"]), (self.tractor.pk, None))

    def test_tractor_shared_by_two_teams_is_listed_once(self):
        TractorEvent.objects.create(tractor=self.tractor, team=self.teams[1], event=self.event)
        [tractor] = self.client.get(self.URL).json()["tractors"]
        self.assertEqual(tractor["teams"], ["Team 1 (1)", "Team 2 (2)"])

    def test_refused(self):
        elsewhere = self.enter(self.teams[1], Event.objects.create(event_name="2026 IQS"))
        for serial, tractor_id in ((" \0", self.tractor.pk), ("A", elsewhere.pk), ("A", None), (5, 1), ("A", True)):
            self.assertEqual(self.assign(serial, tractor_id).status_code, 400, (serial, tractor_id))
        Event.objects.update(event_active=False)
        self.assertEqual(self.assign("A", self.tractor.pk).json()["error"], "There is no active event.")
        self.assertEqual(self.rows("engines"), 0)
        self.assertEqual(self.client.get(self.URL).json(), {"event_id": None, "engines": [], "tractors": []})
