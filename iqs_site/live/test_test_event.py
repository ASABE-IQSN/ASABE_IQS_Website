from io import StringIO
from unittest import mock

from django.core.management import CommandError, call_command
from django.db import connection
from django.test import TransactionTestCase

from events.models import (
    DurabilityRun, Event, EventTeam, ManeuverabilityRun, PerformanceEventMedia, Pull, PullData, Team, Tractor)
from live import run_state
from live.models import LiveState, StateChange
from recording.models import PullDataPoint, SavedRun


class TestEventTests(TransactionTestCase):
    def setUp(self):
        for target in ("live.run_state.redis_lib.Redis.from_url", "live.run_state.requests.post",
                       "live.management.commands.test_event.redis_lib.Redis.from_url"):
            p = mock.patch(target)
            p.start()
            self.addCleanup(p.stop)
        with connection.cursor() as c:
            c.execute("CREATE TABLE engines (engine_id INTEGER PRIMARY KEY AUTOINCREMENT, ecu_serial_number TEXT)")
            c.execute("CREATE TABLE tractor_engines (engine_id INTEGER, tractor_id INTEGER, event_id INTEGER, "
                      "time TEXT DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now')))")
        self.addCleanup(self.drop)
        self.real = Event.objects.create(event_id=26, event_name="IQS 2026", event_active=True, enabled=True)
        self.team = Team.objects.create(team_name="Real", team_number="1", team_abbreviation="R")
        self.pull = Pull.objects.create(event=self.real, team=self.team, run_order=1, final_distance=200)

    def drop(self):
        with connection.cursor() as c:
            c.execute("DROP TABLE engines")
            c.execute("DROP TABLE tractor_engines")

    def run_it(self, *args):
        out = StringIO()
        call_command("test_event", *args, stdout=out)
        return out.getvalue()

    def active(self):
        return list(Event.objects.filter(event_active=True).values_list("pk", flat=True))

    def test_start_twice_then_stop(self):
        self.run_it("start")
        self.run_it("start")  # must not forget which event was active before
        self.assertEqual(self.active(), [27])
        self.assertEqual(Pull.objects.filter(event_id=27).count(), 3)
        self.assertEqual([e["event_id"] for e in self.client.get("/api/v1/events/").json()], [26])
        self.run_it("stop")
        self.assertEqual(self.active(), [26])

    def test_remove_leaves_only_what_was_there(self):
        self.run_it("start", "--teams", "2")
        pull = Pull.objects.filter(event_id=27).first()
        for each, model in ((pull, PullData), (self.pull, PullData)):
            model.objects.create(pull=each, distance=1)
            PullDataPoint.objects.create(pull_id=each.pk, stream_id=str(each.pk))
            SavedRun.objects.create(kind="pull", run_id=each.pk)
            PerformanceEventMedia.objects.create(performance_event_type=1, performance_event_id=each.pk)
        run_state.act("pull", "select_run", {"run_id": pull.pk}, made_by="me")
        self.run_it("remove")
        self.assertEqual(self.active(), [26])
        for model, left in ((Event, 1), (Team, 1), (Tractor, 0), (EventTeam, 0), (Pull, 1), (DurabilityRun, 0),
                            (ManeuverabilityRun, 0), (PullData, 1), (PullDataPoint, 1), (SavedRun, 1),
                            (PerformanceEventMedia, 1), (StateChange, 0)):
            self.assertEqual(model.objects.count(), left, model)
        with connection.cursor() as c:
            for table in ("engines", "tractor_engines"):
                c.execute(f"SELECT COUNT(*) FROM {table}")
                self.assertEqual(c.fetchone()[0], 0)

    def test_refused_while_a_run_is_live(self):
        LiveState.objects.create(pk=1, event_id=26, runs={"pull": {"run_id": self.pull.pk, "open": True}})
        with self.assertRaisesMessage(CommandError, "still live"):
            self.run_it("start")
        self.assertEqual(self.active(), [26])

    def test_a_real_team_in_the_test_event_is_not_deleted(self):
        self.run_it("start")
        EventTeam.objects.create(event_id=27, team=self.team)
        with self.assertRaisesMessage(CommandError, "real team"):
            self.run_it("remove")
        self.assertEqual(Team.objects.count(), 4)
