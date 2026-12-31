import json
from unittest import mock

import redis
import requests
from django.contrib.auth import get_user_model

from events.models import (
    DurabilityRun, Event, EventTeam, Hook, ManeuverabilityRun, Pull, Tractor, TractorEvent)
from live import run_state
from live.models import StateChange
from live.tests import LiveTestCase

PULL, MAN, DUR = "pull", "maneuverability", "durability"


class RunStateTestCase(LiveTestCase):
    def setUp(self):
        super().setUp()
        p = mock.patch("live.run_state.requests.post")
        self.post = p.start()
        self.addCleanup(p.stop)
        self.staff = get_user_model().objects.create_user("operator", is_staff=True)
        self.client.force_login(self.staff)
        self.hook = Hook.objects.create(event=self.event, hook_name="Hook 1")
        self.pulls = [Pull.objects.create(event=self.event, hook=self.hook, team=t, run_order=i)
                      for i, t in enumerate(self.teams[:4], 1)]
        self.mans = self.runs(ManeuverabilityRun, ["SCHEDULED"] * 3)
        self.durs = self.runs(DurabilityRun, ["SCHEDULED"] * 3)

    def state(self):
        return self.client.get("/live/api/state").json()

    def press(self, event, action, expect=200, seen_seq=None, **extra):
        if seen_seq is None:
            seen_seq = self.state()["seq"]
        r = self.client.post("/live/api/state/action", {
            "event": event, "action": action, "seen_seq": seen_seq, **extra,
        }, content_type="application/json")
        self.assertEqual(r.status_code, expect, r.content)
        return r.json()

    def row_state(self, row):
        return type(row).objects.get(pk=row.pk).state

    def relayed(self):
        return [(c.args[0].split("/ingest/")[1], c.kwargs["json"]) for c in self.post.call_args_list]


class ActionTests(RunStateTestCase):
    def test_whole_pull(self):
        a, b = self.pulls[:2]
        s = self.press(PULL, "select_run", run_id=a.pk)["state"]
        self.assertEqual(s["seq"], 1)
        self.assertEqual({k: s[PULL][k] for k in ("run_id", "team_name", "hook_id", "state", "track", "next_run_id")},
                         {"run_id": a.pk, "team_name": "Team 1", "hook_id": self.hook.pk,
                          "state": "SCHEDULED", "track": "stopped", "next_run_id": b.pk})
        self.assertIsNone(s[MAN])

        s = self.press(PULL, "start")["state"][PULL]
        self.assertEqual((s["state"], s["track"]), ("RUNNING", "running"))
        started = s["started_at"]
        for action, track in (("hold", "held"), ("start", "running"), ("stop", "stopped"), ("start", "running")):
            s = self.press(PULL, action)["state"][PULL]
            self.assertEqual((s["state"], s["track"], s["started_at"]), ("RUNNING", track, started))
        s = self.press(PULL, "finish")["state"][PULL]
        self.assertEqual((s["state"], s["track"]), ("COMPLETED", "stopped"))
        self.assertGreaterEqual(s["ended_at"], started)
        row = Pull.objects.get(pk=a.pk)
        self.assertEqual((row.state, row.start_time, row.end_time, row.updated_by_source),
                         ("COMPLETED", int(started), int(s["ended_at"]), "website"))

        # Go on to the next run, then reopen the first: it keeps its start.
        self.press(PULL, "start", expect=400)
        self.press(PULL, "select_run", run_id=b.pk)
        s = self.press(PULL, "reopen", run_id=a.pk)["state"][PULL]
        self.assertEqual((s["run_id"], s["state"], s["track"], s["started_at"], s["ended_at"]),
                         (a.pk, "RUNNING", "running", started, None))

    def test_start_can_pick_the_run(self):
        for kind, run in ((MAN, self.mans[1]), (DUR, self.durs[2])):
            s = self.press(kind, "start", run_id=run.pk)["state"][kind]
            self.assertEqual((s["run_id"], s["state"]), (run.pk, "RUNNING"))

    def test_pull_is_never_live_with_another_run(self):
        self.press(MAN, "start", run_id=self.mans[0].pk)
        self.press(DUR, "start", run_id=self.durs[0].pk)  # these two can overlap
        r = self.press(PULL, "start", expect=400, run_id=self.pulls[0].pk)
        self.assertIn("still live", r["error"])
        self.assertIsNone(r["state"][PULL])
        self.press(MAN, "finish")
        self.press(DUR, "stop")  # stopped, but not finished
        self.press(PULL, "start", expect=400, run_id=self.pulls[0].pk)
        self.press(DUR, "finish")
        self.press(PULL, "start", run_id=self.pulls[0].pk)
        self.press(MAN, "start", expect=400, run_id=self.mans[1].pk)
        self.press(DUR, "reopen", expect=400)

    def test_live_run_must_end_before_another_is_picked(self):
        self.press(PULL, "start", run_id=self.pulls[0].pk)
        hook = Hook.objects.create(event=self.event, hook_name="Hook 2")
        for action, extra in (("select_run", {"run_id": self.pulls[1].pk}),
                              ("start", {"run_id": self.pulls[1].pk}),
                              ("set_hook", {"hook_id": hook.pk})):
            self.press(PULL, action, expect=400, **extra)
        self.assertEqual(self.state()["seq"], 1)
        self.press(PULL, "dnc")
        s = self.press(PULL, "set_hook", hook_id=hook.pk)["state"][PULL]
        self.assertEqual((s["hook_id"], s["run_id"], s["next_run_id"]), (hook.pk, None, None))

    def test_dnc_and_scratched(self):
        self.press(PULL, "select_run", run_id=self.pulls[0].pk)
        self.press(PULL, "dnc")  # never started
        self.assertEqual(self.row_state(self.pulls[0]), "DNC")
        self.press(PULL, "dnc", expect=400)
        self.press(PULL, "reopen")
        self.assertEqual(self.row_state(self.pulls[0]), "RUNNING")
        self.press(PULL, "finish")
        Pull.objects.filter(pk=self.pulls[1].pk).update(state="SCRATCHED")
        self.press(PULL, "start", expect=400, run_id=self.pulls[1].pk)

    def test_set_next(self):
        a, b, c, d = self.pulls
        self.press(PULL, "select_run", run_id=a.pk)
        self.assertEqual(self.press(PULL, "set_next", run_id=c.pk)["state"][PULL]["next_run_id"], c.pk)
        self.assertEqual(self.press(PULL, "set_next", run_id=d.pk)["state"][PULL]["next_run_id"], d.pk)
        self.assertEqual([self.row_state(p) for p in self.pulls],
                         ["SCHEDULED", "SCHEDULED", "SCHEDULED", "ON_DECK"])
        self.press(PULL, "set_next", expect=400, run_id=a.pk)
        # Nobody is skipped for good: the earliest run left comes up again.
        self.assertEqual(self.press(PULL, "start", run_id=d.pk)["state"][PULL]["next_run_id"], a.pk)

    def test_auto_and_flags(self):
        self.press(DUR, "set_auto", item="finish", value=True)  # already so
        self.assertEqual(self.state()["seq"], 0)
        s = self.press(DUR, "set_auto", item="team", value=True)["state"][DUR]
        self.assertEqual(s["auto"], {"team": True, "start_stop": False, "laps": False, "finish": True})
        self.press(MAN, "set_auto", expect=400, item="start_stop", value=True)
        self.press(DUR, "set_auto", expect=400, item="finish", value=1)

        state = run_state.LiveState.objects.get()
        state.runs[DUR]["flags"] = [{"kind": "wrong_team"}]
        state.save()
        self.assertEqual(self.state()[DUR]["flags"], [{"kind": "wrong_team"}])
        run_state.publish()
        self.assertNotIn("flags", self.redis.published[-1][1][DUR])
        self.client.logout()
        self.assertNotIn("flags", self.state()[DUR])
        self.client.force_login(self.staff)
        self.assertEqual(self.press(DUR, "clear_flag", kind="wrong_team")["state"][DUR]["flags"], [])

    def test_bad_requests_change_nothing(self):
        old = Event.objects.create(event_name="2026", event_active=False)
        other = Pull.objects.create(event=old, team=self.teams[0], run_order=1)
        for event, action, extra in (
            ("tug", "start", {}), ([], "start", {}), (PULL, "explode", {}), (PULL, {}, {}),
            (PULL, "start", {}), (PULL, "hold", {}), (PULL, "finish", {}),
            (PULL, "select_run", {"run_id": other.pk}), (PULL, "select_run", {"run_id": "1"}),
            (PULL, "select_run", {"run_id": 99999}), (MAN, "set_hook", {"hook_id": self.hook.pk}),
            (PULL, "set_hook", {"hook_id": 99999}),
        ):
            with self.subTest(event=event, action=action, **extra):
                self.press(event, action, expect=400, **extra)
        url = "/live/api/state/action"
        for body in ("nope", "[]", '{"event": "pull", "action": "start"}'):
            self.assertEqual(self.client.post(url, body, content_type="application/json").status_code, 400)
        self.assertEqual((self.state()["seq"], StateChange.objects.count()), (0, 0))

    def test_run_that_performance_manager_left_started(self):
        Pull.objects.filter(pk=self.pulls[0].pk).update(state="STARTED", start_time=5)
        s = self.press(PULL, "select_run", run_id=self.pulls[0].pk)["state"][PULL]
        self.assertEqual((s["track"], s["started_at"]), ("stopped", None))
        self.assertGreater(self.press(PULL, "start")["state"][PULL]["started_at"], 5)

    def test_new_event_starts_empty(self):
        self.press(PULL, "start", run_id=self.pulls[0].pk)
        Event.objects.update(event_active=False)
        self.assertIsNone(self.state()["event_id"])
        self.press(PULL, "finish", expect=400)
        new = Event.objects.create(event_name="2028", event_active=True)
        run = Pull.objects.create(event=new, team=self.teams[0], run_order=1)
        self.assertIsNone(self.state()[PULL])
        self.assertEqual(self.press(PULL, "start", run_id=run.pk)["state"]["event_id"], new.pk)


class AccessTests(RunStateTestCase):
    def test_anyone_reads_only_staff_change(self):
        self.client.logout()
        self.press(PULL, "start", expect=403, seen_seq=0, run_id=self.pulls[0].pk)
        self.client.force_login(get_user_model().objects.create_user("fan"))
        self.press(PULL, "start", expect=403, seen_seq=0, run_id=self.pulls[0].pk)
        r = self.client.get("/live/api/state")
        self.assertEqual((r.json()["seq"], r["Cache-Control"]), (0, "no-store"))

    def test_second_of_two_presses_is_told(self):
        self.press(PULL, "start", seen_seq=0, run_id=self.pulls[0].pk)
        r = self.press(PULL, "start", expect=409, seen_seq=0, run_id=self.pulls[1].pk)
        self.assertEqual((r["state"]["seq"], r["state"][PULL]["run_id"]), (1, self.pulls[0].pk))
        self.assertEqual(StateChange.objects.count(), 1)


class HistoryTests(RunStateTestCase):
    def test_every_change_is_listed(self):
        self.press(PULL, "start", run_id=self.pulls[0].pk)
        self.press(PULL, "hold")
        run_state.act(PULL, "finish", {}, made_by="can_parse", by_device=True)
        finish, hold, _ = StateChange.objects.all()
        self.assertEqual((hold.old, hold.new, hold.made_by, hold.team_name, hold.seq),
                         ({"track": "running"}, {"track": "held"}, "operator", "Team 1", 2))
        self.assertEqual((finish.made_by, finish.by_device, finish.new["state"]),
                         ("can_parse", True, "COMPLETED"))

        self.client.force_login(get_user_model().objects.create_superuser("admin"))
        page = self.client.get("/admin/live/statechange/")
        self.assertContains(page, "track: running → held")
        self.assertContains(page, "can_parse (device)")
        self.assertEqual(self.client.get("/admin/live/statechange/add/").status_code, 403)

    def test_pressing_what_is_already_so_adds_nothing(self):
        self.press(PULL, "select_run", run_id=self.pulls[0].pk)
        self.press(PULL, "select_run", run_id=self.pulls[0].pk)
        self.press(PULL, "set_next", run_id=self.pulls[1].pk)  # already next in the order
        self.assertEqual((self.state()["seq"], StateChange.objects.count()), (1, 1))


class LiveFeedTests(RunStateTestCase):
    def test_published_message_is_the_state(self):
        self.press(PULL, "start", run_id=self.pulls[0].pk)
        channel, sent = self.redis.published[-1]
        self.assertEqual(channel, "run:state")
        self.assertEqual(sent, json.loads(self.redis.kv["run:state:latest"]))
        self.client.logout()
        self.assertEqual(sent, self.state())

    def test_older_messages_follow(self):
        a, m, d = self.pulls[0].pk, self.mans[0].pk, self.durs[0].pk
        self.press(PULL, "select_run", run_id=a)
        for action in ("start", "hold", "start", "finish"):
            self.press(PULL, action)
        self.press(PULL, "set_next", run_id=self.pulls[2].pk)  # nothing changed for them
        self.assertEqual(self.relayed(), [
            ("pull/status", {"pull_id": a, "status": s}) for s in (0, 1, 0, 1, 0)])
        self.post.reset_mock()
        self.press(MAN, "start", run_id=m)
        self.press(MAN, "finish")
        self.redis.kv["dur:status:latest"] = json.dumps(
            {"run_id": d, "status": 0, "current_lap": 4, "total_laps": 9, "elapsed_time": 61, "ts": 1})
        self.press(DUR, "start", run_id=d)
        self.press(DUR, "hold")  # still live to the older pages
        self.press(DUR, "finish")
        laps = {"current_lap": 4, "total_laps": 9, "elapsed_time": 61}
        self.assertEqual(self.relayed(), [
            ("maneuverability/status", {"run_id": m, "status": 1}),
            ("maneuverability/status", {"run_id": m, "status": 0}),
            ("durability/status", {"run_id": d, "status": 1, **laps}),
            ("durability/status", {"run_id": d, "status": 0, **laps})])

    def test_a_new_next_team_is_passed_on(self):
        """The live API looks up who is next when it gets the older message."""
        for kind, runs in ((MAN, self.mans), (DUR, self.durs)):
            with self.subTest(kind):
                self.press(kind, "start", run_id=runs[0].pk)
                self.post.reset_mock()
                self.press(kind, "set_next", run_id=runs[2].pk)
                self.press(kind, "check_in", run_id=runs[1].pk)  # changes nothing for them
                self.assertEqual(self.relayed(), [(f"{kind}/status", {"run_id": runs[0].pk, "status": 1})])

    def test_older_message_has_the_laps(self):
        self.redis.kv["dur:clock:latest"] = json.dumps({"run_id": self.durs[0].pk, "lap_count": 7})
        self.press(DUR, "start", run_id=self.durs[0].pk)
        self.assertEqual(self.relayed()[-1][1]["current_lap"], 7)
        self.press(DUR, "finish")
        self.press(DUR, "start", run_id=self.durs[1].pk)
        self.assertNotIn("current_lap", self.relayed()[-1][1])

    def test_change_is_saved_when_the_feed_is_down(self):
        self.post.side_effect = requests.ConnectionError
        self.assertFalse(self.press(PULL, "start", run_id=self.pulls[0].pk)["published"])
        with mock.patch.object(self.redis, "publish", side_effect=redis.ConnectionError):
            r = self.press(PULL, "hold")
        self.assertFalse(r["published"])
        self.assertEqual(r["state"][PULL]["track"], "held")


class ClockTests(RunStateTestCase):
    """The durability clock. Time only moves when a test moves it."""

    def setUp(self):
        super().setUp()
        self.now = 1_800_000_000.0
        p = mock.patch("live.run_state.time.time", side_effect=lambda: self.now)
        p.start()
        self.addCleanup(p.stop)
        self.press(DUR, "start", run_id=self.durs[0].pk)

    def dur(self):
        return self.state()[DUR]

    def clock(self, action, **kw):
        return self.press(DUR, f"clock_{action}", **kw)

    def test_start_stop_reset(self):
        full = {"running": False, "remaining_s": 1200, "as_of": None}
        self.assertEqual(self.dur()["clock"], {**full, "ready": True})
        c = self.clock("start")["state"][DUR]["clock"]
        self.assertEqual(c, {"running": True, "remaining_s": 1200, "as_of": self.now})
        self.assertEqual(self.redis.published[-1][1][DUR]["clock"], c)
        self.now += 100
        self.assertEqual(self.clock("start")["state"][DUR]["clock"], c)  # already running
        self.assertEqual(self.clock("stop")["state"][DUR]["clock"],
                         {"running": False, "remaining_s": 1100, "as_of": None})
        self.now += 50
        self.assertEqual(self.clock("start")["state"][DUR]["clock"]["remaining_s"], 1100)
        self.assertEqual(self.clock("reset")["state"][DUR]["clock"], full)

    def test_hold_leaves_it_running_and_stop_stops_it(self):
        self.clock("start")
        self.now += 60
        self.assertTrue(self.press(DUR, "hold")["state"][DUR]["clock"]["running"])
        self.now += 60
        self.assertEqual(self.press(DUR, "stop")["state"][DUR]["clock"]["remaining_s"], 1080)
        self.clock("start", expect=400)

    def test_running_out_finishes_the_run_when_it_ran_out(self):
        self.clock("start")
        end = self.now + 1200
        self.now = end - 1
        run_state.check_clock()
        self.assertEqual(self.dur()["state"], "RUNNING")
        self.clock("out", expect=400)
        self.now = end + 5  # a late task
        run_state.check_clock()
        run_state.check_clock()
        d = self.dur()
        self.assertEqual((d["state"], d["ended_at"], d["clock"]["running"], d["clock"]["remaining_s"]),
                         ("COMPLETED", end, False, 0))
        change = StateChange.objects.first()
        self.assertEqual((change.action, change.made_by, change.by_device), ("clock_out", "clock", True))
        self.assertEqual(StateChange.objects.filter(action="clock_out").count(), 1)
        # Reopened, it stays live until the clock is reset and runs out again.
        self.press(DUR, "reopen")
        self.clock("start", expect=400)
        run_state.check_clock()
        self.assertEqual(self.dur()["track"], "running")

    def test_running_out_only_stops_the_clock_when_switched_off(self):
        self.press(DUR, "set_auto", item="finish", value=False)
        self.clock("start")
        self.now += 1300
        self.client.get("/live/api/state/runs")  # an open run control page is enough
        self.assertEqual((self.dur()["state"], self.dur()["clock"]["remaining_s"]), ("RUNNING", 0))

    def test_task_is_set_for_when_it_runs_out(self):
        with mock.patch("live.run_state.check_durability_clock.apply_async") as task:
            with self.captureOnCommitCallbacks(execute=True):
                self.clock("start")
            self.assertAlmostEqual(task.call_args.kwargs["countdown"], 1200, delta=2)
            self.assertGreater(task.call_args.kwargs["countdown"], 1200)  # never early
            with self.captureOnCommitCallbacks(execute=True):
                self.clock("stop")
            self.assertEqual(task.call_count, 1)

    def test_each_run_keeps_its_time(self):
        self.clock("start")
        self.now += 200
        self.assertEqual(self.press(DUR, "finish")["state"][DUR]["clock"]["remaining_s"], 1000)
        self.assertEqual(self.press(DUR, "start", run_id=self.durs[1].pk)["state"][DUR]["clock"]["remaining_s"], 1200)
        self.press(DUR, "finish")
        self.assertEqual(self.press(DUR, "reopen", run_id=self.durs[0].pk)["state"][DUR]["clock"],
                         {"running": False, "remaining_s": 1000, "as_of": None})

    def test_only_a_live_durability_run_has_one(self):
        self.press(DUR, "finish")
        self.clock("start", expect=400)
        self.press(MAN, "start", run_id=self.mans[0].pk)
        self.press(MAN, "clock_start", expect=400)
        self.assertNotIn("clock", self.state()[MAN])


class CheckInTests(RunStateTestCase):
    def arrived(self, kind=PULL):
        runs = self.client.get("/live/api/state/runs").json()["runs"][kind]
        return [r["run_id"] for r in runs if r["checked_in"]]

    def test_check_in_and_undo(self):
        a, b = self.pulls[:2]
        self.press(PULL, "check_in", run_id=b.pk)
        self.assertEqual((self.row_state(b), self.arrived()), ("CHECKED_IN", [b.pk]))
        change = StateChange.objects.get()
        self.assertEqual((change.run_id, change.team_name, change.old["checked_in"], change.new["checked_in"]),
                         (b.pk, "Team 2", False, True))
        self.assertEqual(self.redis.published[-1][1]["seq"], 1)  # other screens look again
        self.press(PULL, "check_in", run_id=b.pk)
        self.assertEqual(self.state()["seq"], 1)
        self.press(PULL, "undo_check_in", run_id=b.pk)
        self.assertEqual((self.row_state(b), self.arrived()), ("SCHEDULED", []))
        self.press(PULL, "start", run_id=a.pk)
        self.press(PULL, "check_in", expect=400, run_id=a.pk)

    def test_being_next_keeps_the_check_in(self):
        a, b, c = self.durs
        self.press(DUR, "check_in", run_id=b.pk)
        self.press(DUR, "set_next", run_id=b.pk)
        self.assertEqual((self.row_state(b), self.arrived(DUR)), ("ON_DECK", [b.pk]))
        self.press(DUR, "set_next", run_id=c.pk)
        self.assertEqual((self.row_state(b), self.arrived(DUR)), ("CHECKED_IN", [b.pk]))
        self.press(DUR, "check_in", run_id=c.pk)  # already on deck
        self.assertEqual((self.row_state(c), self.arrived(DUR)), ("ON_DECK", [b.pk, c.pk]))
        self.press(DUR, "undo_check_in", run_id=c.pk)
        self.press(DUR, "set_next", run_id=a.pk)
        self.assertEqual((self.row_state(c), self.arrived(DUR)), ("SCHEDULED", [b.pk]))


class AddRunTests(RunStateTestCase):
    def setUp(self):
        super().setUp()
        self.team = self.teams[1]
        EventTeam.objects.create(event=self.event, team=self.team)
        self.tractor = Tractor.objects.create(tractor_name="Big Red", year=2027)
        TractorEvent.objects.create(event=self.event, team=self.team, tractor=self.tractor)

    def test_adds_a_run_last_in_the_order(self):
        self.press(PULL, "add_run", expect=400, team_id=self.team.pk)  # no hook yet
        self.press(PULL, "set_hook", hook_id=self.hook.pk)
        for kind, model, order in ((PULL, Pull, 5), (DUR, DurabilityRun, 4)):
            self.press(kind, "add_run", team_id=self.team.pk)
            row = model.objects.order_by("-pk").first()
            self.assertEqual((row.team, row.event, row.run_order, row.state, row.tractor, row.updated_by_source),
                             (self.team, self.event, order, "SCHEDULED", self.tractor, "website"))
            change = StateChange.objects.first()
            self.assertEqual((change.action, change.run_id, change.team_name), ("add_run", row.pk, "Team 2"))
            self.press(kind, "start", run_id=row.pk)
            self.press(kind, "finish")
        self.assertEqual(Pull.objects.order_by("-pk").first().hook, self.hook)

    def test_refused(self):
        for kind, team_id in ((MAN, self.team.pk), (DUR, self.teams[5].pk), (DUR, None)):
            self.press(kind, "add_run", expect=400, team_id=team_id)
        self.assertEqual(DurabilityRun.objects.count(), 3)

    def test_teams_are_listed(self):
        self.assertEqual(self.client.get("/live/api/state/runs").json()["teams"],
                         [{"team_id": self.team.pk, "name": "Team 2", "number": "2"}])


class RunControlPageTests(RunStateTestCase):
    def test_page_and_lists_are_for_staff(self):
        Pull.objects.filter(pk=self.pulls[0].pk).update(state="FINISHED")
        self.press(PULL, "start", run_id=self.pulls[1].pk)
        page = self.client.get("/live/control")
        self.assertContains(page, "live/js/run_control.js")
        self.assertIn("csrftoken", page.cookies)
        d = self.client.get("/live/api/state/runs").json()
        self.assertEqual((d["state"]["seq"], d["state"][PULL]["open"], d["event_name"]), (1, True, "2027 IQS"))
        self.assertEqual(d["hooks"], [{"hook_id": self.hook.pk, "name": "Hook 1"}])
        self.assertEqual(d["runs"][PULL][0], {
            "run_id": self.pulls[0].pk, "state": "COMPLETED", "run_order": 1,
            "team_id": self.teams[0].pk, "team_name": "Team 1", "team_number": "1", "hook_id": self.hook.pk,
            "checked_in": False})
        self.assertEqual([len(d["runs"][k]) for k in (PULL, MAN, DUR)], [4, 3, 3])
        self.assertNotIn("open", self.redis.published[-1][1][PULL])

        self.client.logout()
        self.assertEqual(self.client.get("/live/control").status_code, 302)
        self.assertEqual(self.client.get("/live/api/state/runs").status_code, 403)
        self.assertNotIn("open", self.state()[PULL])

    def test_no_active_event(self):
        Event.objects.update(event_active=False)
        self.assertEqual(self.client.get("/live/control").status_code, 200)
        d = self.client.get("/live/api/state/runs").json()
        self.assertEqual((d["event_name"], d["hooks"], d["runs"][PULL]), (None, [], []))


class UpNextTests(RunStateTestCase):
    """What the overlay's Up Next card is told."""

    def after(self, action, **extra):
        self.redis.published.clear()
        with self.captureOnCommitCallbacks(execute=True):
            self.press(PULL, action, **extra)
        sent = [body for channel, body in self.redis.published if channel == "pull:schedule"]
        return sent[-1] if sent else None

    def test_choosing_who_is_next_is_published(self):
        self.assertEqual(self.after("select_run", run_id=self.pulls[0].pk)["hook_id"], self.hook.pk)
        self.after("start")
        self.after("finish")
        sent = {p["pull_id"]: p for p in self.after("set_next", run_id=self.pulls[3].pk)["pulls"]}
        chosen = sent.pop(self.pulls[3].pk)
        self.assertEqual(chosen["state"], "ON_DECK")
        for later in self.pulls[1:3]:
            self.assertLess(chosen["expected_start_time"], sent[later.pk]["expected_start_time"])

    def test_choosing_a_hook_shows_its_pulls(self):
        hook = Hook.objects.create(event=self.event, hook_name="Hook 2")
        pull = Pull.objects.create(event=self.event, hook=hook, team=self.teams[5], run_order=1)
        self.assertEqual([p["pull_id"] for p in self.after("set_hook", hook_id=hook.pk)["pulls"]], [pull.pk])
