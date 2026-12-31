import datetime
import json
from unittest import mock

import redis
from django.contrib.auth import get_user_model
from django.db import OperationalError
from django.test import TestCase
from django.utils import timezone

from devices.models import SiteDevice
from events.models import DurabilityRun, Event, Hook, ManeuverabilityRun, Pull, Team, Tractor
from events.tasks import recompute_pull_etas
from live import scene_rules, views
from live.models import SceneRule


class FakeRedis:
    def __init__(self):
        self.kv, self.published = {}, []

    def get(self, k):
        return self.kv.get(k)

    def set(self, k, v, **kw):
        self.kv[k] = v

    def publish(self, ch, v):
        self.published.append((ch, json.loads(v)))

    def incr(self, k):
        self.kv[k] = self.kv.get(k, 0) + 1
        return self.kv[k]

    def hget(self, k, field):
        return self.kv.get(k, {}).get(field)

    def hgetall(self, k):
        return self.kv.get(k, {})

    def xrevrange(self, k, count=None):
        return self.kv.get(k, [])[::-1][:count]


class LiveTestCase(TestCase):
    def setUp(self):
        self.redis = FakeRedis()
        p = mock.patch("redis.Redis.from_url", return_value=self.redis)
        p.start()
        self.addCleanup(p.stop)
        self.event = Event.objects.create(event_name="2027 IQS", event_active=True)
        self.teams = [Team.objects.create(team_name=f"Team {i}", team_number=str(i))
                      for i in range(1, 24)]

    def feed(self, kind, run_id, status=1, ts=None):
        key, id_field = views._LIVE_STATUS[kind]
        self.redis.kv[key] = json.dumps(
            {id_field: run_id, "status": status, "ts": ts or timezone.now().timestamp()})

    def runs(self, model, states):
        return [model.objects.create(event=self.event, team=t, run_order=i, state=s,
                                     updated_at=timezone.now())
                for i, (t, s) in enumerate(zip(self.teams, states), 1)]


class RunSummaryTests(LiveTestCase):
    def test_live_run_shown_first_among_stale_started_runs(self):
        runs = self.runs(ManeuverabilityRun, ["STARTED"] * 15 + ["ON_DECK", "CHECKED_IN"] + ["SCHEDULED"] * 6)
        self.feed("man", runs[14].pk)
        rows = self.client.get("/live/api/runs.json").json()["maneuverability"]
        self.assertEqual(len(rows), views.RUNS_LIMIT)
        self.assertEqual((rows[0]["run_order"], rows[0]["state"]), (15, "RUNNING"))
        self.assertEqual([r["state"] for r in rows].count("RUNNING"), 1)
        self.assertEqual([r["run_order"] for r in rows[1:4]], [16, 17, 18])
        self.assertEqual(rows[1]["state_label"], "On deck")
        self.assertEqual([r["run_order"] for r in rows[4:]], [14, 13, 12, 11])

    def test_fills_table_at_start_and_end_of_event(self):
        self.runs(DurabilityRun, ["SCHEDULED"] * 23)
        self.assertEqual([r["run_order"] for r in views._durability_summary(self.event)], list(range(1, 9)))
        DurabilityRun.objects.update(state="FINISHED")
        self.assertEqual([r["run_order"] for r in views._durability_summary(self.event)],
                         list(range(23, 15, -1)))

    def test_nothing_live_when_feed_idle_stale_or_missing(self):
        runs = self.runs(DurabilityRun, ["STARTED"])
        self.assertIsNone(views._live_run_id("dur"))
        self.feed("dur", runs[0].pk, status=0)
        self.assertIsNone(views._live_run_id("dur"))
        self.feed("dur", runs[0].pk, ts=timezone.now().timestamp() - 3 * 3600)
        self.assertIsNone(views._live_run_id("dur"))


class LandingTests(LiveTestCase):
    def test_current_pull_and_page_render(self):
        hook = Hook.objects.create(event=self.event, hook_name="Hook 1")
        pull = Pull.objects.create(event=self.event, hook=hook, team=self.teams[0],
                                   run_order=1, state="STARTED")
        self.assertIsNone(self.client.get("/live/api/leaderboard.json").json()["current_pull"])
        self.feed("pull", pull.pk)
        self.assertEqual(self.client.get("/live/api/leaderboard.json").json()["current_pull"],
                         {"team_name": "Team 1", "hook_name": "Hook 1"})
        self.assertContains(self.client.get("/live/"), "Now: Team 1 on Hook 1")

    def test_today_follows_event_time_zone(self):
        # 8:30 PM Friday in Chicago is already Saturday in UTC.
        now = datetime.datetime(2026, 5, 30, 1, 30, tzinfo=datetime.timezone.utc)
        with mock.patch("django.utils.timezone.now", return_value=now):
            self.assertEqual(views._event_now().date(), datetime.date(2026, 5, 29))


class HookLeadersTests(LiveTestCase):
    URL = "/live/api/hook_leaders"

    def test_top_five_of_one_hook(self):
        hook, other = [Hook.objects.create(event=self.event, hook_name=f"Hook {i}") for i in (1, 2)]

        def pull(i, distance, hook=hook, state="COMPLETED"):
            return Pull.objects.create(event=self.event, hook=hook, team=self.teams[i], run_order=i,
                                       state=state, final_distance=distance)
        for i, distance in enumerate([100, 150.126, 90, 120, 110, 80]):
            pull(i, distance)
        pull(0, 130)                      # a second pull counts once, at its best
        pull(7, 300, hook=other)
        pull(8, 200, state="SCRATCHED")
        waiting = pull(9, None, state="SCHEDULED")
        answer = self.client.get(self.URL, {"pull_id": waiting.pk}).json()
        self.assertEqual((answer["hook_id"], answer["hook_name"]), (hook.pk, "Hook 1"))
        self.assertEqual([(x["team_name"], x["distance"]) for x in answer["leaders"]],
                         [("Team 2", 150.13), ("Team 1", 130), ("Team 4", 120), ("Team 5", 110), ("Team 3", 90)])
        self.assertEqual(self.client.get(self.URL, {"hook_id": hook.pk}).json(), answer)

    def test_no_hook(self):
        nothing = {"hook_id": None, "hook_name": None, "leaders": []}
        for params in ({}, {"hook_id": 999}, {"pull_id": 999}):
            self.assertEqual(self.client.get(self.URL, params).json(), nothing)
        self.assertEqual(self.client.get(self.URL, {"hook_id": "x"}).status_code, 400)


class DurabilityLeadersTests(LiveTestCase):
    def test_top_five_by_laps(self):
        runs = self.runs(DurabilityRun, ["COMPLETED"] * 7 + ["DNC", "SCHEDULED"])
        for run, laps in zip(runs, [30, 41, 0, 28, 35, 41, 12, 50, None]):
            DurabilityRun.objects.filter(pk=run.pk).update(total_laps=laps)
        self.runs(DurabilityRun, ["COMPLETED"])  # Team 1 again, with no laps
        old = Event.objects.create(event_name="2026 IQS", event_active=False)
        DurabilityRun.objects.create(event=old, team=self.teams[10], run_order=1, state="COMPLETED",
                                     updated_at=timezone.now(), total_laps=99)
        rows = self.client.get("/live/api/durability_leaders").json()["leaders"]
        self.assertEqual([(x["team_name"], x["laps"]) for x in rows],
                         [("Team 2", 41), ("Team 6", 41), ("Team 5", 35), ("Team 1", 30), ("Team 4", 28)])


class PullEtaTests(LiveTestCase):
    def test_event_side_states(self):
        hook = Hook.objects.create(event=self.event, hook_name="Hook 1")
        def pull(i, state, **kw):
            return Pull.objects.create(event=self.event, hook=hook, team=self.teams[i],
                                       run_order=i, state=state, **kw)
        pull(1, "STARTED")  # left behind, never closed out
        pull(2, "COMPLETED", start_time=1000, end_time=1040, final_distance=100)
        pull(3, "STARTED", start_time=1100)
        deck, checked, sched = pull(4, "ON_DECK"), pull(5, "CHECKED_IN"), pull(6, "SCHEDULED")
        etas = recompute_pull_etas.apply(args=[hook.pk]).get()
        self.assertEqual(etas, {deck.pk: 1170, checked.pk: 1240, sched.pk: 1310})


class OverlayCardTests(LiveTestCase):
    URL = "/api/v1/overlay/card/"

    def setUp(self):
        super().setUp()
        self.client.force_login(get_user_model().objects.create_user("staff", is_staff=True))

    def post(self, **data):
        return self.client.post(self.URL, data, content_type="application/json")

    def test_single_image(self):
        r = self.post(layout="image", question="Photo?", answer="", image_url="https://x/y.jpg")
        self.assertEqual(r.status_code, 200)
        card = self.redis.published[-1][1]
        self.assertEqual((card["layout"], card["image_url"], card["fields"]),
                         ("image", "https://x/y.jpg", {}))

    def test_empty_layouts_still_rejected(self):
        self.assertEqual(self.post(layout="image").status_code, 400)
        self.assertEqual(self.post(layout="profile", image_url="https://x/y.jpg").status_code, 400)


    def test_preview_is_not_sent(self):
        r = self.post(layout="stat", question="Q?", answer="A", preview=True)
        self.assertEqual(r.json()["card"]["answer"], "A")
        self.assertEqual((self.redis.published, self.redis.kv), ([], {}))


class OverlayFrameTests(LiveTestCase):
    def test_only_our_own_pages_can_frame_the_overlay(self):
        r = self.client.get("/live/overlay", {"embed": "preview"})
        self.assertEqual(r["X-Frame-Options"], "SAMEORIGIN")
        self.assertContains(r, 'embed: "preview"')

    def test_producer_is_for_staff(self):
        self.assertEqual(self.client.get("/live/overlay/producer").status_code, 302)
        self.client.force_login(get_user_model().objects.create_user("staff", is_staff=True))
        self.assertContains(self.client.get("/live/overlay/producer"), "overlay_producer.js")


class ReplayOverlayTests(LiveTestCase):
    TOGGLE = "/api/v1/overlay/toggle/"

    def login(self):
        self.client.force_login(get_user_model().objects.create_user("staff", is_staff=True))

    def toggle(self, **data):
        return self.client.post(self.TOGGLE, data, content_type="application/json")

    def test_each_overlay_has_its_own_cards(self):
        self.login()
        self.toggle(key="pull_hud", value=True)
        self.toggle(state={"pull_chart": True}, target="replay1")
        self.toggle(key="man_hud", value=True, target="replay2")
        self.assertEqual(self.redis.published, [
            ("overlay:toggle", {"pull_hud": True}),
            ("replay:1:toggle", {"pull_chart": True}),
            ("replay:2:toggle", {"man_hud": True})])
        self.assertEqual(self.client.get(self.TOGGLE).json(), {"pull_hud": True})
        self.assertEqual(self.client.get(self.TOGGLE, {"target": "replay2"}).json(), {"man_hud": True})

    def test_what_a_replay_cannot_show_is_refused(self):
        self.login()
        for bad in ({"key": "poll", "target": "replay1"}, {"key": "pull_hud", "target": "replay3"},
                    {"key": "pull_hud", "target": ["live"]}):
            self.assertEqual(self.toggle(value=True, **bad).status_code, 400, bad)
        self.assertEqual(self.redis.published, [])

    def test_what_a_replay_shows(self):
        url = "/live/api/replay/1"
        self.assertEqual(self.client.get(url).status_code, 403)
        self.login()
        self.assertEqual(self.client.get(url).json(), {"clock": None, "cards": {}})
        now = timezone.now().timestamp()
        self.redis.kv = {"replay:1:clock:latest": json.dumps({"run_id": 7, "t": 6.4, "ts": now - 2}),
                         "replay:1:toggle:latest": json.dumps({"pull_hud": True})}
        got = self.client.get(url).json()
        self.assertEqual((got["clock"]["t"], got["cards"]), (6.4, {"pull_hud": True}))
        self.assertAlmostEqual(got["clock"]["age_s"], 2, delta=1)
        self.assertEqual(self.client.get("/live/api/replay/2").json()["clock"], None)
        self.assertEqual(self.client.get("/live/api/replay/3").status_code, 404)

    def test_pages(self):
        self.assertContains(self.client.get("/live/overlay", {"replay": "2"}), "replay: 2 }")
        for other in ({}, {"replay": "3"}, {"replay": "x"}):
            self.assertNotContains(self.client.get("/live/overlay", other), "replay_overlay.js")
        self.login()
        page = self.client.get("/live/overlay/producer", {"replay": "1"})
        self.assertContains(page, "Put on replay 1")
        self.assertContains(page, "http://testserver/live/overlay?replay=1#key=")
        self.assertContains(self.client.get("/live/overlay/producer"), "Put on stream")


class DevicesTests(LiveTestCase):
    URL = "/live/api/devices"

    def login(self):
        self.client.force_login(get_user_model().objects.create_user("staff", is_staff=True))

    def test_staff_only(self):
        self.assertEqual(self.client.get(self.URL).status_code, 403)
        self.assertEqual(self.client.get("/live/sensors").status_code, 302)
        self.login()
        self.assertContains(self.client.get("/live/sensors"), "sensors.js")

    def test_nothing_reported_yet(self):
        self.login()
        self.assertEqual(self.client.get(self.URL).json(), {
            "devices": [], "pylons": [],
            "engines": {"pull": None, "maneuverability": None, "durability": None},
            "addresses": []})

    def test_addresses(self):
        now = timezone.now().timestamp()
        mac, other = "d4:e0:8e:00:00:01", "d4:e0:8e:00:00:02"
        found = {"ip": "10.3.4.77", "port": None, "by": "camera_control", "mac": mac, "ts": now - 60}
        self.redis.kv["site:addresses"] = {
            "replay_1": json.dumps({"ip": "10.3.4.8", "port": 5011, "by": "replay_1", "ts": now - 4}),
            "ptz_1": json.dumps(found), "ptz_2": json.dumps(found), "removed": json.dumps(found)}
        SiteDevice.objects.create(name="ptz_1", mac=mac)
        SiteDevice.objects.create(name="ptz_2", mac=other)
        SiteDevice.objects.create(name="ptz_3", mac="d4:e0:8e:00:00:03", ip="10.9.9.9")
        self.login()
        got = self.client.get(self.URL).json()["addresses"]
        self.assertEqual([(a["name"], a["ip"], a["port"], a["by"], a["fixed"]) for a in got], [
            ("ptz_1", "10.3.4.77", None, "camera_control", False), ("ptz_2", None, None, None, False),
            ("ptz_3", "10.9.9.9", None, None, True), ("replay_1", "10.3.4.8", 5011, None, False)])
        self.assertAlmostEqual(got[0]["age_s"], 60, delta=2)

    def test_ages_lights_and_last_passes(self):
        now = timezone.now().timestamp()
        passes = [{"pylon_id": 1, "ts": now - 60, "distance_cm": 200},
                  {"pylon_id": 1, "ts": now - 20, "distance_cm": 214}]
        self.redis.kv = {
            "device:status:latest": {"can_parse": json.dumps({"device": "can_parse", "ok": True, "ts": now - 5}),
                                     "broken": "not json"},
            "pylon:status:latest": {"2": json.dumps({"pylon_id": 2, "ts": now}),
                                    "1": json.dumps({"pylon_id": 1, "ts": now - 40})},
            "pylon:1:light": json.dumps({"color": [0, 255, 0]}),
            "ingest:pylon:pass": [(str(i), {"data": json.dumps(p)}) for i, p in enumerate(passes)],
            "engine:serial:pull:latest": json.dumps({"serial": "A", "expected": False, "ts": now - 3}),
        }
        self.login()
        got = self.client.get(self.URL).json()
        self.assertEqual([d["device"] for d in got["devices"]], ["can_parse"])
        self.assertAlmostEqual(got["devices"][0]["age_s"], 5, delta=2)
        one, two = got["pylons"]
        self.assertEqual((one["pylon_id"], one["light"], one["last_pass"]["distance_cm"]), (1, [0, 255, 0], 214))
        self.assertAlmostEqual(one["last_pass"]["age_s"], 20, delta=2)
        self.assertEqual((two["light"], two["last_pass"]), (None, None))
        self.assertIs(got["engines"]["pull"]["expected"], False)


class ScenesTests(LiveTestCase):
    URL, CHANGE = "/live/api/scenes", "/live/api/scenes/change"

    def login(self):
        self.client.force_login(get_user_model().objects.create_user("dana", is_staff=True))

    def obs_says(self, **details):
        self.redis.kv["device:status:latest"] = {"obs": json.dumps({
            "device": "obs", "ok": True, "message": "", "ts": timezone.now().timestamp() - 4,
            "details": {"scene": "Low_Track", "scenes": ["Low_Track", "High_Track"], **details}})}

    def change(self, scene):
        return self.client.post(self.CHANGE, {"scene": scene}, content_type="application/json")

    def test_staff_only(self):
        self.obs_says()
        self.assertEqual(self.client.get(self.URL).status_code, 403)
        self.assertEqual(self.change("High_Track").status_code, 403)
        self.assertEqual(self.client.get("/live/scenes").status_code, 302)
        self.assertEqual(self.redis.published, [])
        self.login()
        self.assertContains(self.client.get("/live/scenes"), "scenes.js")

    def test_nothing_reported_yet(self):
        self.login()
        got = self.client.get(self.URL).json()
        self.assertEqual((got["obs"], got["asked"], got["rule"]["on"]), (None, None, False))
        r = self.change("High_Track")
        self.assertEqual((r.status_code, r.json()["error"]), (400, "OBS isn't connected to the website."))

    def test_change(self):
        self.login()
        self.obs_says()
        self.assertEqual(self.change("High_Track").json(), {"ok": True, "id": 1})
        self.assertEqual(self.change("Low_Track").json()["id"], 2)
        (channel, first), _ = self.redis.published
        self.assertEqual((channel, first["id"], first["target"], first["scene"]),
                         ("control:scene", 1, "stream", "High_Track"))
        got = self.client.get(self.URL).json()
        self.assertEqual((got["asked"]["scene"], got["asked"]["by"]), ("Low_Track", "dana"))
        self.assertEqual(got["obs"]["details"]["scene"], "Low_Track")
        self.assertAlmostEqual(got["obs"]["age_s"], 4, delta=2)

    def test_only_scenes_that_obs_has(self):
        self.login()
        self.obs_says()
        for scene in ("Gone", None, ["Low_Track"]):
            self.assertEqual(self.change(scene).status_code, 400)
        self.assertEqual(self.client.post(self.CHANGE, "x", content_type="application/json").status_code, 400)
        self.assertEqual(self.redis.published, [])

    def test_redis_down(self):
        self.login()
        self.obs_says()
        with mock.patch.object(self.redis, "publish", side_effect=redis.ConnectionError):
            self.assertEqual(self.change("High_Track").status_code, 503)


class SceneRuleTests(LiveTestCase):
    URL = "/live/api/scenes/rule"

    def setUp(self):
        super().setUp()
        p = mock.patch("live.scenes.change")
        self.change = p.start()
        self.addCleanup(p.stop)
        self.rules = scene_rules.SceneRules()
        SceneRule.objects.create(pk=1, on=True)

    def state(self, state, run_id=1, track="running"):
        self.redis.kv["run:state:latest"] = json.dumps(
            {"pull": {"run_id": run_id, "state": state, "track": track}})
        self.look()

    def look(self):
        self.rules.look_at = 0
        self.rules.tick()

    def sled(self, *distances, pull_id=1):
        for d in distances:
            self.rules.take("ingest:pull:data", {
                "pull_id": pull_id, "distance": d, "ts": timezone.now().timestamp()})

    def scenes(self):
        """The changes since the last call."""
        got = [c.args[0] for c in self.change.call_args_list]
        self.change.reset_mock()
        return got

    def test_two_pulls(self):
        self.state("ON_DECK")
        self.assertEqual(self.scenes(), [])     # just started
        self.state("RUNNING")
        self.assertEqual(self.scenes(), ["Low_Track"])
        self.sled(0, 60, 99.9, 100)
        self.assertEqual(self.scenes(), [])
        self.sled(100.1, 98, 101, 180)          # a distance that jumps around changes it once
        self.assertEqual(self.scenes(), ["High_Track"])
        self.state("COMPLETED", track="stopped")
        self.assertEqual(self.scenes(), [])
        self.state("CHECKED_IN", run_id=2, track="stopped")
        self.assertEqual(self.scenes(), ["Down_Track"])
        self.state("RUNNING", run_id=2)
        self.sled(180, pull_id=1)               # a late reading from the pull before
        self.assertEqual(self.scenes(), ["Low_Track"])
        self.change.assert_not_called()

    def test_operator_keeps_the_scene_until_the_next_step(self):
        self.state("ON_DECK")
        self.state("RUNNING")
        self.sled(150)
        self.scenes()
        self.sled(151, 160)
        for track in ("held", "running"):       # and a hold isn't a step
            self.state("RUNNING", track=track)
        self.state("COMPLETED", track="stopped")
        self.state("RUNNING")                   # reopened
        self.assertEqual(self.scenes(), [])

    def test_sled_that_starts_over(self):
        self.state("ON_DECK")
        self.state("RUNNING")
        self.sled(120, 5, 130)
        self.assertEqual(self.scenes(), ["Low_Track", "High_Track", "Low_Track", "High_Track"])

    def test_started_in_the_middle_of_a_pull(self):
        self.state("RUNNING")
        self.sled(150)
        self.assertEqual(self.scenes(), [])
        self.state("RUNNING", run_id=2)
        self.assertEqual(self.scenes(), ["Low_Track"])

    def test_off_and_settings(self):
        self.state("ON_DECK")
        SceneRule.objects.update(on=False)
        self.state("RUNNING")
        self.assertEqual(self.scenes(), [])
        SceneRule.objects.update(on=True, distance_ft=50)   # doesn't act until the next step
        self.look()
        self.sled(40)
        self.assertEqual(self.scenes(), [])
        self.sled(51)
        self.assertEqual(self.scenes(), ["High_Track"])
        SceneRule.objects.update(waiting_scene="")
        self.state("ON_DECK", run_id=2)
        self.assertEqual(self.scenes(), [])

    def test_obs_away(self):
        self.state("ON_DECK")
        self.change.side_effect = scene_rules.scenes.Refused("OBS isn't connected")
        self.state("RUNNING")
        self.change.side_effect = redis.ConnectionError
        self.sled(150)
        self.assertEqual(self.scenes(), ["Low_Track", "High_Track"])

    def test_late_and_other_readings_are_ignored(self):
        self.state("ON_DECK")
        self.state("RUNNING")
        self.scenes()
        now = timezone.now().timestamp()
        for stream, ts in (("ingest:pull:data", now - 60), ("ingest:pull:data", None), ("ingest:engine:data", now)):
            self.rules.take(stream, {"pull_id": 1, "distance": 150, "ts": ts})
        self.assertEqual(self.scenes(), [])

    def test_faults_do_not_get_out(self):
        self.state("ON_DECK")
        for fault in (redis.ConnectionError, OperationalError):
            target = (self.redis, "get") if fault is redis.ConnectionError else (scene_rules, "load")
            with mock.patch.object(*target, side_effect=fault), mock.patch("live.scene_rules.connection"):
                self.look()
        self.state("RUNNING")
        self.assertEqual(self.scenes(), ["Low_Track"])

    def test_nothing_selected(self):
        self.look()
        self.redis.kv["run:state:latest"] = '{"pull": null}'
        self.look()
        self.state(None, run_id=None)
        self.sled(150, None, pull_id=None)
        self.assertEqual(self.scenes(), [])

    def test_saving(self):
        def save(**data):
            return self.client.post(self.URL, data, content_type="application/json").status_code
        self.assertEqual(save(on=False), 403)
        self.client.force_login(get_user_model().objects.create_user("dana", is_staff=True))
        self.assertEqual(save(on=False), 200)
        self.assertEqual(save(distance_ft=80.5, far_scene="Wide"), 200)
        for bad in ({"distance_ft": 0}, {"distance_ft": "80"}, {"distance_ft": True}, {"on": 1},
                    {"far_scene": None}, {"changed_by": "x"}, {"id": 2}):
            self.assertEqual(save(**bad), 400, bad)
        self.assertEqual(scene_rules.report(), {
            "on": False, "distance_ft": 80.5, "waiting_scene": "Down_Track",
            "start_scene": "Low_Track", "far_scene": "Wide", "changed_by": "dana"})


class CamerasTests(LiveTestCase):
    URL, CHANGE = "/live/api/cameras", "/live/api/cameras/change"

    def login(self):
        self.client.force_login(get_user_model().objects.create_user("dana", is_staff=True))

    def control_says(self, age=4):
        self.redis.kv["device:status:latest"] = {"camera_control": json.dumps({
            "device": "camera_control", "ok": True, "message": "", "ts": timezone.now().timestamp() - age,
            "details": {"targets": [
                {"target": "camera_1", "name": "Start", "can_track": True, "tracking": False},
                {"target": "camera_3", "name": "Zoomer", "can_track": False, "why_not": "it only zooms", "tracking": False},
                {"target": "replay_1", "name": "Replay 1"}],
                "joysticks": [{"name": "joy_1", "target": None, "connected": True}]}})}

    def change(self, wanted):
        return self.client.post(self.CHANGE, json.dumps(wanted), content_type="application/json")

    def test_staff_only(self):
        self.control_says()
        self.assertEqual(self.client.get(self.URL).status_code, 403)
        self.assertEqual(self.change({"tracking": {"camera_1": True}}).status_code, 403)
        self.assertEqual(self.client.get("/live/cameras").status_code, 302)
        self.assertEqual(self.redis.published, [])
        self.login()
        self.assertContains(self.client.get("/live/cameras"), "cameras.js")

    def test_change(self):
        self.login()
        self.control_says()
        self.assertEqual(self.change({"tracking": {"camera_1": True}}).json(), {"ok": True, "id": 1})
        self.assertEqual(self.change({"joysticks": {"joy_1": "replay_1"}}).json()["id"], 2)
        self.assertEqual(self.change({"joysticks": {"joy_1": None}}).json()["id"], 3)
        self.assertEqual([(ch, m["id"], m["tracking"], m["joysticks"]) for ch, m in self.redis.published],
                         [("control:camera", 1, {"camera_1": True}, {}),
                          ("control:camera", 2, {}, {"joy_1": "replay_1"}),
                          ("control:camera", 3, {}, {"joy_1": None})])
        got = self.client.get(self.URL).json()
        self.assertEqual((got["asked"]["id"], got["asked"]["by"]), (3, "dana"))
        self.assertEqual(got["control"]["details"]["targets"][0]["name"], "Start")

    def test_refused(self):
        self.login()
        self.control_says()
        for wanted in ({}, [], "x", None, {"tracking": []}, {"tracking": True}, {"tracking": {"camera_9": True}},
                       {"tracking": {"replay_1": True}}, {"tracking": {"camera_1": "yes"}},
                       {"tracking": {"camera_3": True}}, {"joysticks": {"joy_9": "camera_1"}},
                       {"joysticks": {"joy_1": "camera_9"}}, {"joysticks": {"joy_1": ["camera_1"]}}):
            self.assertEqual(self.change(wanted).status_code, 400, wanted)
        self.assertEqual(self.client.post(self.CHANGE, "x", content_type="application/json").status_code, 400)
        self.assertEqual(self.redis.published, [])

    def test_not_connected(self):
        self.login()
        self.assertEqual(self.client.get(self.URL).json(), {"control": None, "asked": None})
        for age in (None, 60):
            if age:
                self.control_says(age)
            r = self.change({"tracking": {"camera_1": True}})
            self.assertEqual((r.status_code, r.json()["error"]), (400, "Camera control isn't connected to the website."))

    def test_redis_down(self):
        self.login()
        self.control_says()
        with mock.patch.object(self.redis, "publish", side_effect=redis.ConnectionError):
            self.assertEqual(self.change({"tracking": {"camera_1": True}}).status_code, 503)


class ProducerPullSendTests(LiveTestCase):
    URL = "/live/producer/pull/send"

    def login(self):
        self.client.force_login(get_user_model().objects.create_user("staff", is_staff=True))

    def test_relays_with_key(self):
        self.login()
        with self.settings(INGEST_KEY="k", INGEST_URL="http://ingest"), \
                mock.patch("live.views.requests.post") as post:
            post.return_value.ok = True
            r = self.client.post(self.URL, {"pull_id": 5, "status": 1})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(post.call_args.kwargs["headers"], {"X-Ingest-Key": "k"})
        self.assertEqual(post.call_args.kwargs["json"], {"pull_id": 5, "status": 1})

    def test_staff_only_and_validated(self):
        with mock.patch("live.views.requests.post") as post:
            self.assertEqual(self.client.post(self.URL, {"pull_id": 5, "status": 1}).status_code, 302)
            self.login()
            self.assertEqual(self.client.post(self.URL, {"pull_id": 5, "status": 9}).status_code, 400)
        post.assert_not_called()

    def test_page_renders_without_exposing_key(self):
        self.login()
        with self.settings(INGEST_KEY="super-secret-key"):
            r = self.client.get("/live/producer/pull")
        self.assertContains(r, self.URL)
        self.assertNotContains(r, "super-secret-key")


class RunStateNameTests(LiveTestCase):
    """Rows can hold the current names or the older event-side ones."""

    # stored name: (shown name, how people read it)
    NAMES = {
        "SCHEDULED": ("SCHEDULED", "Scheduled"),
        "CHECKED_IN": ("CHECKED_IN", "Checked in"),
        "ON_DECK": ("ON_DECK", "On deck"),
        "RUNNING": ("RUNNING", "Running"),
        "STARTED": ("RUNNING", "Running"),
        "COMPLETED": ("COMPLETED", "Completed"),
        "FINISHED": ("COMPLETED", "Completed"),
        "SCRATCHED": ("SCRATCHED", "Scratched"),
        "DNC": ("DNC", "DNC"),
        "DID_NOT_COMPETE": ("DNC", "DNC"),
    }
    UPCOMING = ["SCHEDULED", "CHECKED_IN", "ON_DECK"]

    def make_all(self, model):
        return dict(zip(self.NAMES, self.runs(model, self.NAMES)))

    def test_api_and_pages_show_current_names(self):
        man, dur = self.make_all(ManeuverabilityRun), self.make_all(DurabilityRun)
        for old, (shown, text) in self.NAMES.items():
            for kind, run in (("maneuverability", man[old]), ("durability", dur[old])):
                with self.subTest(old, kind=kind):
                    url = f"/api/v1/{kind}-runs/{run.pk}/"
                    self.assertEqual(self.client.get(url).json()["state"], shown)
                    self.assertEqual(run.state_label, text)
        for kind in ("maneuverability", "durability"):
            rows = self.client.get(f"/api/v1/events/{self.event.pk}/{kind}/").json()
            self.assertCountEqual([r["state"] for r in rows],
                                  [shown for shown, _ in self.NAMES.values()])

    def test_run_left_at_started_in_past_event_is_completed(self):
        run = self.runs(DurabilityRun, ["STARTED"])[0]
        Event.objects.update(event_active=False)
        run = DurabilityRun.objects.get(pk=run.pk)
        self.assertEqual((run.shown_state, run.state_label), ("COMPLETED", "Completed"))

    def test_landing_puts_each_name_in_the_right_group(self):
        for name in self.NAMES:
            with self.subTest(name):
                ManeuverabilityRun.objects.all().delete()
                self.runs(ManeuverabilityRun, [name])
                got = [r["state"] for r in views._maneuverability_summary(self.event)]
                # Nothing is on the live feed, so a started run is over.
                want = {"RUNNING": "COMPLETED"}.get(self.NAMES[name][0], self.NAMES[name][0])
                self.assertEqual(got, [] if name == "SCRATCHED" else [want])

    def test_landing_page_shows_dnc_as_over(self):
        self.runs(DurabilityRun, ["DID_NOT_COMPETE"])
        self.assertContains(self.client.get("/live/"),
                            '<span class="badge badge-gray">DNC</span>', html=True)

    def test_up_next_only_has_upcoming_pulls(self):
        hook = Hook.objects.create(event=self.event, hook_name="Hook 1")
        pulls = {
            name: Pull.objects.create(event=self.event, hook=hook, team=self.teams[i],
                                      run_order=i, state=name, start_time=1000, end_time=1040)
            for i, name in enumerate(self.NAMES)
        }
        etas = recompute_pull_etas.apply(args=[hook.pk]).get()
        self.assertEqual(set(etas), {pulls[n].pk for n in self.UPCOMING})
        published = {p["pull_id"]: p["state"] for p in self.redis.published[-1][1]["pulls"]}
        self.assertEqual(published, {
            pulls[n].pk: shown for n, (shown, _) in self.NAMES.items()
            if shown not in ("SCRATCHED", "DNC")})

    def test_dnc_updates_the_schedule(self):
        hook = Hook.objects.create(event=self.event, hook_name="Hook 1")
        for i, name in enumerate(("DNC", "DID_NOT_COMPETE")):
            pull = Pull.objects.create(event=self.event, hook=hook, team=self.teams[i],
                                       run_order=i, state="SCHEDULED")
            pull.state = name
            with mock.patch("events.tasks.recompute_pull_etas.delay") as delay, \
                    self.captureOnCommitCallbacks(execute=True):
                pull.save()
            delay.assert_called_once_with(hook.pk)

    def test_admin_keeps_every_name(self):
        for name in self.NAMES:
            self.assertIn(name, Pull.States.values)

    def test_event_pages_render(self):
        man = self.runs(ManeuverabilityRun, ["DID_NOT_COMPETE"])[0]
        dur = self.runs(DurabilityRun, ["DID_NOT_COMPETE"])[0]
        tractor = Tractor.objects.create(tractor_name="T1", year=2027)
        DurabilityRun.objects.update(tractor=tractor)
        team_event = f"{self.event.pk}/{self.teams[0].pk}/"
        for url in (f"/maneuverability/runs/{man.pk}/", f"/durability/runs/{dur.pk}/",
                    f"/durability/event/{self.event.pk}/", f"/team-event/{team_event}"):
            with self.subTest(url):
                page = self.client.get(url)
                self.assertContains(page, "DNC")
                self.assertNotContains(page, "DID_NOT_COMPETE")
        data = self.client.get(f"/api/v1/team-events/{team_event}").json()
        self.assertEqual([data["durability_runs"][0]["state"],
                          data["maneuverability_runs"][0]["state"]], ["DNC", "DNC"])

    def test_durability_pages_render_without_a_tractor(self):
        without, with_tractor = self.runs(DurabilityRun, ["COMPLETED"] * 2)
        with_tractor.tractor = Tractor.objects.create(tractor_name="Big Red", year=2027)
        with_tractor.save()
        page = self.client.get(f"/durability/event/{self.event.pk}/")
        self.assertContains(page, "Team 1")
        self.assertContains(page, "Big Red")
        self.assertEqual(self.client.get(f"/durability/runs/{without.pk}/").status_code, 200)

    def test_staff_pages_show_current_names(self):
        self.client.force_login(get_user_model().objects.create_user("staff", is_staff=True))
        man = self.runs(ManeuverabilityRun, ["DID_NOT_COMPETE"])[0]
        dur = self.runs(DurabilityRun, ["FINISHED"])[0]
        for url, shown in ((f"/api/v1/announcer/maneuverability/{man.pk}/", "DNC"),
                           (f"/api/v1/announcer/durability/{dur.pk}/", "COMPLETED")):
            self.assertEqual(self.client.get(url).json()["run_state"], shown)
        hook = Hook.objects.create(event=self.event, hook_name="Hook 1")
        Pull.objects.create(event=self.event, hook=hook, team=self.teams[0],
                            run_order=1, state="FINISHED")
        page = self.client.get("/live/producer/pull")
        self.assertContains(page, "COMPLETED")
        self.assertNotContains(page, "FINISHED")
