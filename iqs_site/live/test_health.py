import json
import time
from unittest import mock

import redis
from django.contrib.auth import get_user_model

from live.models import LiveState
from live.tests import LiveTestCase

URL = "/live/api/health"


class HealthTestCase(LiveTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(get_user_model().objects.create_user("staff", is_staff=True))

    def reading(self, key, stream, age, arrived=None):
        now = time.time()
        self.redis.kv[key] = json.dumps({"ts": now - age})
        self.redis.kv[stream] = [(f"{int((now - (age if arrived is None else arrived)) * 1000)}-0", {})]

    def sled(self, age, arrived=None):
        self.reading("pull:data:latest", "ingest:pull:data", age, arrived)

    def device(self, name, age=2, ok=True, message="", **details):
        self.redis.kv.setdefault("device:status:latest", {})[name] = json.dumps(
            {"device": name, "ok": ok, "message": message, "details": details, "ts": time.time() - age})

    def pylon(self, n, age=1, status="OK"):
        self.redis.kv.setdefault("pylon:status:latest", {})[str(n)] = json.dumps(
            {"pylon_id": n, "sensor_status": status, "ts": time.time() - age})

    def alerts(self):
        return {a["id"]: a for a in self.client.get(URL).json()["alerts"]}

    def checks(self):
        return {c["id"]: c for c in self.client.get(URL).json()["checks"]}


class AlertTests(HealthTestCase):
    def test_sled_unplugged_during_a_pull(self):
        self.device("can_parse")
        self.sled(age=1)
        self.feed("pull", 5)
        self.assertEqual(self.alerts(), {})
        self.sled(age=6)
        a = self.alerts()["sled"]
        self.assertEqual((a["level"], a["title"], a["phones"]), ("bad", "Sled stopped sending during a pull", True))
        self.assertIn("still running, so check the sled's CAN cable", a["text"])
        self.assertAlmostEqual(a["age_s"], 6, delta=1)

    def test_only_what_the_live_run_needs(self):
        self.sled(age=60)
        self.assertEqual(self.alerts(), {})
        self.feed("dur", 5)
        self.assertEqual(self.alerts(), {})
        self.reading("load:toad:latest", "ingest:load_toad", 60)
        self.pylon(2, age=20)
        self.assertEqual(set(self.alerts()), {"load_toad", "pylon_2"})
        self.feed("dur", 5, status=0)
        self.assertEqual([a["level"] for a in self.alerts().values()], ["warn"])

    def test_engine_off_while_the_run_is_held(self):
        self.reading("engine:data:latest", "ingest:engine:data", 60)
        self.feed("dur", 5)
        state = LiveState.objects.create(pk=1, event_id=self.event.pk,
                                         runs={"durability": {"run_id": 5, "track": "running"}})
        self.assertIn("engine", self.alerts())
        state.runs = {"durability": {"run_id": 5, "track": "held"}}
        state.save()
        self.assertEqual(self.alerts(), {})

    def test_clocks_and_late_readings(self):
        self.feed("pull", 5)
        # A computer whose clock is an hour ahead can't hide that the sled has stopped.
        self.sled(age=-3600, arrived=20)
        self.assertAlmostEqual(self.alerts()["sled"]["age_s"], 20, delta=1)
        self.sled(age=-3600, arrived=0)
        self.assertEqual(self.alerts(), {})
        self.sled(age=20, arrived=0)
        self.assertIn("Only old readings", self.alerts()["sled"]["text"])

    def test_wrong_engine_is_not_repeated_on_phones(self):
        self.feed("pull", 5)
        self.redis.kv["pull:info:latest"] = json.dumps({"team_name": "Purdue"})
        self.redis.kv["engine:serial:pull:latest"] = json.dumps(
            {"serial": "A1", "team_name": "Iowa State", "expected": False, "ts": time.time()})
        a = self.alerts()["wrong_engine_pull"]
        self.assertEqual((a["text"], a["phones"]), ("Serial A1 belongs to Iowa State, not Purdue.", False))

    def test_cameras(self):
        cameras = [{"name": "ptz", "connected": True, "recording": False}]
        self.device("camera_recorder", cameras=cameras)
        self.assertEqual(self.alerts(), {})
        self.feed("man", 5)
        a = self.alerts()["camera_recorder"]
        self.assertEqual((a["level"], a["text"]), ("bad", "Not recording: ptz."))
        self.device("camera_recorder", age=40, cameras=cameras)
        self.assertEqual(self.alerts()["camera_recorder"]["title"],
                         "Camera recorder stopped checking in during a maneuverability run")

    def test_problem_not_needed_now_is_only_a_warning(self):
        self.device("obs", ok=False, message="OBS is closed")
        self.device("extra_box", age=60)
        got = self.alerts()
        self.assertEqual(got["obs"]["text"], "OBS is closed.")
        self.assertEqual({a["level"] for a in got.values()}, {"warn"})
        self.device("extra_box", age=13 * 3600)
        self.assertNotIn("extra_box", self.alerts())


class CheckTests(HealthTestCase):
    def test_nothing_connected(self):
        checks = self.checks()
        self.assertTrue({"sled", "engine", "load_toad", "pylon_1", "pylon_4", "man_dongle", "camera_recorder",
                         "gopro", "replay_1", "replay_2", "obs", "video_box", "rules"} <= set(checks))
        self.assertFalse(any(c["ok"] for c in checks.values()))
        self.assertTrue(all(c["reason"] for c in checks.values()))

    def test_everything_connected(self):
        self.sled(0)
        self.reading("engine:data:latest", "ingest:engine:data", 0)
        self.reading("load:toad:latest", "ingest:load_toad", 0)
        for name in ("can_parse", "engine_decode", "man_dongle", "gopro", "replay_1", "replay_2", "obs", "video_box"):
            self.device(name)
        # Cameras only record during a run.
        self.device("camera_recorder", cameras=[{"name": "ptz", "connected": True, "recording": False}])
        for n in range(1, 5):
            self.pylon(n)
        self.redis.kv["live:rules:alive"] = "1"
        self.assertEqual([c for c in self.checks().values() if not c["ok"]], [])

    def test_reasons(self):
        self.sled(0)
        self.device("can_parse", ok=False, message="can0 is down")
        self.pylon(1, status="NO_ECHO")
        self.pylon(2, age=120)
        self.device("camera_recorder", cameras=[{"name": "ptz", "connected": False}])
        checks = self.checks()
        self.assertEqual(checks["sled"]["reason"], "can_parse says: can0 is down.")
        self.assertEqual(checks["pylon_1"]["reason"], "Its sensor says: NO_ECHO.")
        self.assertIn("2 min ago", checks["pylon_2"]["reason"])
        self.assertEqual(checks["camera_recorder"]["reason"], "Not connected: ptz.")
        self.assertFalse(any(checks[i]["ok"] for i in ("sled", "pylon_1", "pylon_2", "camera_recorder")))


class PageTests(HealthTestCase):
    def test_staff_only(self):
        self.client.logout()
        self.assertEqual(self.client.get(URL).status_code, 403)
        self.assertEqual(self.client.get("/live/check").status_code, 302)

    def test_redis_down(self):
        with mock.patch("live.health.devices.check_ins", side_effect=redis.ConnectionError):
            self.assertEqual(self.client.get(URL).status_code, 503)

    def test_every_operator_page_has_alerts(self):
        for page, show in {"control": "phone", "sensors": "all", "overlay/producer": "desk", "monitor": "desk",
                           "producer/pull": "desk", "announcer/pull": "desk", "announcer/maneuverability": "desk",
                           "announcer/durability": "desk", "overlay/scenes/": "desk", "engines": "desk",
                           "scenes": "desk", "cameras": "desk", "overview": "desk"}.items():
            with self.subTest(page):
                self.assertContains(self.client.get(f"/live/{page}"), f'data-show="{show}"', count=1)
        self.assertContains(self.client.get("/live/check"), "check.js")
