import json
from unittest import mock

import redis
from django.db import OperationalError, connection

from events.models import EventTeam, Hook, Pull, Tractor, TractorEvent
from live import rules, run_state
from live.models import StateChange
from live.test_run_state import DUR, MAN, PULL, RunStateTestCase


class RulesTestCase(RunStateTestCase):
    """Time only moves when a test moves it."""

    def setUp(self):
        super().setUp()
        self.now = 1_800_000_000.0
        for target in ("live.run_state.time.time", "live.rules.time.time"):
            p = mock.patch(target, side_effect=lambda: self.now)
            p.start()
            self.addCleanup(p.stop)
        # Only the columns the lookup uses. The real tables have no models.
        with connection.cursor() as c:
            c.execute("CREATE TABLE engines (engine_id INTEGER PRIMARY KEY, ecu_serial_number TEXT)")
            c.execute("CREATE TABLE tractor_engines (engine_id INTEGER, tractor_id INTEGER, time TEXT)")
            for i, team in enumerate(self.teams[:4], 1):
                EventTeam.objects.create(event=self.event, team=team)
                tractor = Tractor.objects.create(tractor_name=f"Tractor {i}", year=2027)
                TractorEvent.objects.create(event=self.event, team=team, tractor=tractor)
                c.execute("INSERT INTO engines VALUES (%s, %s)", [i, f"E{i}"])
                c.execute("INSERT INTO tractor_engines VALUES (%s, %s, '2027-01-01')", [i, tractor.pk])
        Pull.objects.update(tractor_id=None)
        self.rules = rules.Rules()

    def auto(self, kind, *items):
        for item in items:
            self.press(kind, "set_auto", item=item, value=True)

    def sled(self, state, seconds=0.5, mph=0.0, step=0.1):
        for _ in range(round(seconds / step)):
            self.now += step
            self.rules.take(rules.SLED, {"ts": self.now, "sled_state": state, "speed_mph": mph})

    def engine(self, rpm, seconds=3, **extra):
        for _ in range(round(seconds * 2)):
            self.now += 0.5
            self.rules.take(rules.ENGINE, {"ts": self.now, "eng_speed": rpm, **extra})

    def serial(self, serial, kind=PULL):
        self.rules.take(rules.SERIAL, {"ts": self.now, "location": kind, "serial": serial, "device": "dongle"})

    def of(self, kind):
        s = self.state()[kind]
        return s["run_id"], s["state"], s["track"]


class SledTests(RulesTestCase):
    def setUp(self):
        super().setUp()
        self.a, self.b = self.pulls[:2]
        self.auto(PULL, "start_stop")
        self.press(PULL, "select_run", run_id=self.a.pk)

    def pulling(self):
        self.sled("resetting")
        self.sled("pulling", mph=5)

    def test_whole_pull_with_a_pause(self):
        self.sled("resetting")
        self.assertEqual(self.of(PULL)[2], "stopped")
        self.sled("pulling", mph=5)
        self.assertEqual(self.of(PULL), (self.a.pk, "RUNNING", "running"))
        self.sled("pulling", 5, mph=0)
        self.assertEqual(self.of(PULL)[2], "running")
        self.sled("stopped", 3, mph=4)  # still sliding
        self.assertEqual(self.of(PULL)[2], "running")
        still = self.now + 0.1
        self.sled("stopped", 1.5)
        self.assertEqual(self.of(PULL)[2], "running")
        self.sled("stopped", 1)
        self.assertEqual(self.of(PULL), (self.a.pk, "COMPLETED", "stopped"))
        self.assertAlmostEqual(self.state()[PULL]["ended_at"], still, places=3)
        change = StateChange.objects.first()
        self.assertEqual((change.action, change.made_by, change.by_device), ("sled_stopped", "sled", True))

    def test_one_bad_reading_changes_nothing(self):
        self.sled("resetting")
        self.sled("pulling", 0.1)
        self.sled("resetting")
        self.assertEqual(self.of(PULL)[2], "stopped")
        self.pulling()
        self.sled("stopped", 0.1)
        self.sled("pulling", 3, mph=5)
        self.sled("stopped", 1.5)
        self.sled("stopped", 0.1, mph=3)
        self.sled("stopped", 1.5)
        self.assertEqual(self.of(PULL)[2], "running")

    def test_manual_changes_nothing(self):
        self.press(PULL, "set_auto", item="start_stop", value=False)
        self.pulling()
        self.assertEqual(self.of(PULL)[2], "stopped")
        self.press(PULL, "start")
        self.sled("pulling", mph=5)
        self.sled("stopped", 5)
        self.assertEqual(self.of(PULL)[2], "running")

    def test_sled_without_a_state_does_nothing(self):
        for state in ("unknown", None):
            self.sled("resetting")
            self.sled(state, 3, mph=5)
            self.assertEqual(self.of(PULL)[2], "stopped")
        self.press(PULL, "start")
        self.sled("unknown", 5)
        self.assertEqual(self.of(PULL)[2], "running")

    def test_old_readings_do_nothing(self):
        self.sled("resetting")
        for i in range(10):
            self.rules.take(rules.SLED, {"ts": self.now - 20 + i / 10, "sled_state": "pulling", "speed_mph": 5})
        self.rules.take(rules.SLED, {"ts": self.now + 999, "sled_state": "pulling", "speed_mph": 5})
        self.assertEqual(self.of(PULL)[2], "stopped")
        self.sled("pulling")  # the clock that was wrong didn't get in the way
        self.assertEqual(self.of(PULL)[2], "running")

    def test_operator_has_the_last_word(self):
        self.pulling()
        self.press(PULL, "hold")
        self.sled("pulling", 3, mph=5)
        self.assertEqual(self.of(PULL)[2], "held")
        self.sled("stopped", 3)  # a held pull isn't finished either
        self.assertEqual(self.of(PULL)[1:], ("RUNNING", "held"))
        self.press(PULL, "finish")
        self.press(PULL, "reopen")
        self.sled("stopped", 5)
        self.assertEqual(self.of(PULL)[2], "running")
        self.sled("resetting")
        self.sled("pulling", mph=5)
        self.sled("stopped", 3)
        self.assertEqual(self.of(PULL)[1], "COMPLETED")

    def test_started_early_by_hand(self):
        self.sled("stopped", 3)  # still there from the last pull
        self.now += 10
        self.sled("stopped", 1)
        self.press(PULL, "start")
        self.sled("stopped", 5)
        self.assertEqual(self.of(PULL)[2], "running")

    def test_restart_during_a_pull(self):
        self.press(PULL, "start")
        self.rules = rules.Rules()
        self.sled("pulling", mph=5)
        self.sled("stopped", 3)
        self.assertEqual(self.of(PULL)[1], "COMPLETED")
        # It can't tell whether a pull that is under way is the selected one.
        self.press(PULL, "select_run", run_id=self.b.pk)
        self.rules = rules.Rules()
        self.sled("pulling", mph=5)
        self.assertEqual(self.of(PULL)[2], "stopped")

    def test_never_starts_beside_another_run(self):
        self.press(MAN, "start", run_id=self.mans[0].pk)
        with self.assertLogs("live.rules", "WARNING"):
            self.pulling()
        self.assertEqual(self.of(PULL)[2], "stopped")

    def test_finished_run_is_not_started_again(self):
        self.pulling()
        self.sled("stopped", 3)
        with self.assertLogs("live.rules", "WARNING"):
            self.pulling()
        self.assertEqual(self.of(PULL)[1], "COMPLETED")

    def test_short_database_fault_does_not_lose_the_start(self):
        real, faults = run_state.act, [OperationalError(2006, "gone away")] * 2
        with mock.patch("live.rules.run_state.act", side_effect=lambda *a, **k: (
                self._raise(faults.pop()) if faults else real(*a, **k))), \
                mock.patch("live.rules.time.sleep"), mock.patch("live.rules.connection.close"), \
                mock.patch("live.rules.close_old_connections"):
            self.pulling()
        self.assertEqual(self.of(PULL)[2], "running")

    @staticmethod
    def _raise(error):
        raise error


class EngineTeamTests(RulesTestCase):
    def setUp(self):
        super().setUp()
        self.a, self.b, self.c, self.d = self.pulls
        self.press(PULL, "set_hook", hook_id=self.hook.pk)
        self.auto(PULL, "team")

    def flags(self, kind=PULL):
        return [(f["run_id"], f["expected_team_id"], f["detected_team_id"]) for f in self.state()[kind]["flags"]]

    def flag(self, run, team):
        return run.pk, run.team_id, self.teams[team - 1].pk

    def test_expected_engine_gets_its_run_ready(self):
        self.serial("E1")
        self.assertEqual((self.of(PULL), self.flags()), ((self.a.pk, "SCHEDULED", "stopped"), []))
        self.press(PULL, "start")
        self.press(PULL, "finish")
        self.serial("E1")  # hasn't left yet
        self.assertEqual((self.of(PULL)[0], self.flags()), (self.a.pk, []))
        self.serial("E2")
        self.assertEqual((self.of(PULL)[0], self.flags()), (self.b.pk, []))

    def test_wrong_engine_only_raises_a_flag(self):
        self.serial("E3")
        self.assertEqual((self.of(PULL)[0], self.flags()), (None, [self.flag(self.a, 3)]))
        seq = self.state()["seq"]
        self.serial("E3")
        self.assertEqual(self.state()["seq"], seq)  # said once
        self.assertNotIn("flags", self.redis.published[-1][1][PULL])
        self.serial("E1")  # the right one turned up
        self.assertEqual((self.of(PULL)[0], self.flags()), (self.a.pk, []))

    def test_unknown_engine_and_manual_do_nothing(self):
        self.serial("NEW")
        self.press(PULL, "set_auto", item="team", value=False)
        self.serial("E3")
        self.serial("E1")
        self.assertEqual((self.of(PULL)[0], self.flags()), (None, []))

    def test_keeping_the_team_is_remembered_for_that_run(self):
        self.serial("E3")
        self.press(PULL, "clear_flag", kind="wrong_team", run_id=self.a.pk)
        self.serial("E3")
        self.assertEqual((self.of(PULL)[0], self.flags()), (self.a.pk, []))
        self.serial("E4")
        self.assertEqual(self.flags(), [self.flag(self.a, 4)])

    def test_getting_the_other_run_ready_settles_it(self):
        self.serial("E3")
        self.press(PULL, "select_run", run_id=self.c.pk)
        self.serial("E3")
        self.assertEqual((self.of(PULL)[0], self.flags()), (self.c.pk, []))

    def test_changing_who_is_next_settles_it(self):
        self.serial("E3")
        self.press(PULL, "set_next", run_id=self.c.pk)
        self.assertEqual(self.flags(), [])

    def test_dnc_before_the_start_settles_it(self):
        self.press(PULL, "select_run", run_id=self.a.pk)
        self.serial("E2")
        self.press(PULL, "dnc")
        self.assertEqual(self.flags(), [])

    def wrong_team_pulls(self):
        self.press(PULL, "select_run", run_id=self.a.pk)
        self.serial("E3")
        self.press(PULL, "start")
        self.press(PULL, "finish")

    def test_flag_outlives_the_run_and_the_team_can_be_changed(self):
        self.wrong_team_pulls()
        self.serial("E3")  # it just ran, so it isn't the wrong engine for the next one
        self.assertEqual(self.flags(), [self.flag(self.a, 3)])
        self.serial("E2")
        self.assertEqual((self.of(PULL)[0], self.flags()), (self.b.pk, [self.flag(self.a, 3)]))
        self.press(PULL, "start")

        self.press(PULL, "set_team", run_id=self.a.pk, team_id=self.teams[2].pk)
        self.a.refresh_from_db()
        self.c.refresh_from_db()
        self.assertEqual((self.a.team, self.a.state, self.a.tractor), (self.teams[2], "COMPLETED", self.c.tractor))
        self.assertEqual((self.c.team, self.c.state), (self.teams[0], "SCHEDULED"))  # still gets a pull
        self.assertEqual((self.flags(), self.of(PULL)[0]), ([], self.b.pk))
        change = StateChange.objects.first()
        self.assertEqual((change.run_id, change.old["team"], change.new["team"], change.new["swapped_with_run"]),
                         (self.a.pk, "Team 1", "Team 3", self.c.pk))

    def test_wrong_team_pulling_before_its_flag_is_cleared_is_recorded(self):
        self.auto(PULL, "start_stop")
        self.serial("E3")  # nothing was ever selected
        self.pull()
        self.assertEqual((self.of(PULL), self.flags()),
                         ((self.a.pk, "COMPLETED", "stopped"), [self.flag(self.a, 3)]))
        self.serial("E4")  # the last pull is over, and still selected
        self.pull()
        self.assertEqual((self.of(PULL), self.flags()),
                         ((self.b.pk, "COMPLETED", "stopped"), [self.flag(self.a, 3), self.flag(self.b, 4)]))

    def pull(self):
        self.sled("resetting")
        self.sled("pulling", mph=5)
        self.sled("stopped", 3)

    def test_flag_survives_a_new_hook(self):
        self.wrong_team_pulls()
        hook = Hook.objects.create(event=self.event, hook_name="Hook 2")
        self.press(PULL, "set_hook", hook_id=hook.pk)
        self.assertEqual(self.flags(), [self.flag(self.a, 3)])

    def test_changing_the_team_of_a_live_run(self):
        self.press(PULL, "start", run_id=self.a.pk)
        Pull.objects.filter(pk=self.c.pk).delete()
        self.post.reset_mock()
        s = self.press(PULL, "set_team", team_id=self.teams[2].pk)["state"][PULL]
        self.assertEqual((s["team_name"], s["track"]), ("Team 3", "running"))
        self.a.refresh_from_db()
        self.assertEqual(self.a.tractor.tractor_name, "Tractor 3")
        self.assertEqual(self.relayed(), [("pull/status", {"pull_id": self.a.pk, "status": 1})])
        self.press(PULL, "set_team", expect=400, team_id=self.teams[9].pk)  # not at the event
        self.press(PULL, "set_team", expect=400, run_id=self.b.pk, team_id=self.teams[3].pk)  # not started

    def test_maneuverability(self):
        self.auto(MAN, "team")
        self.serial("E2", MAN)
        self.assertEqual(self.flags(MAN), [(self.mans[0].pk, self.teams[0].pk, self.teams[1].pk)])
        self.press(MAN, "start", run_id=self.mans[0].pk)
        self.press(MAN, "set_team", team_id=self.teams[1].pk)
        self.assertEqual((self.state()[MAN]["team_name"], self.flags(MAN)), ("Team 2", []))

    def test_run_control_shows_the_engine_and_whether_auto_works(self):
        self.redis.kv["engine:serial:pull:latest"] = json.dumps(
            {"serial": "E3", "team_name": "Team 3", "ts": 1})
        d = self.client.get("/live/api/state/runs").json()
        self.assertEqual((d["engines"][PULL]["team_name"], d["engines"][DUR], d["auto_works"]), ("Team 3", None, False))
        self.redis.kv[rules.ALIVE_KEY] = "1"
        self.assertTrue(self.client.get("/live/api/state/runs").json()["auto_works"])


class DurabilityEngineTests(RulesTestCase):
    def setUp(self):
        super().setUp()
        self.auto(DUR, "start_stop")
        self.press(DUR, "select_run", run_id=self.durs[0].pk)

    def test_engine_starts_holds_and_resumes(self):
        self.serial("E1", DUR)
        self.engine(200)  # cranking
        self.assertEqual(self.of(DUR)[2], "stopped")
        self.engine(900)
        self.assertEqual(self.of(DUR)[1:], ("RUNNING", "running"))
        self.press(DUR, "clock_start")
        self.serial("E1", DUR)
        self.engine(0, 1)
        self.assertEqual(self.of(DUR)[2], "running")
        self.engine(0)
        d = self.state()[DUR]
        self.assertEqual((d["track"], d["state"], d["engine_hold"], d["clock"]["running"]),
                         ("held", "RUNNING", True, True))
        self.engine(900)
        d = self.state()[DUR]
        self.assertEqual((d["track"], d["engine_hold"]), ("running", False))

    def test_lost_connection_changes_nothing(self):
        self.serial("E1", DUR)
        self.engine(900)
        self.now += 60
        self.engine(None)
        self.engine(900)
        self.assertEqual(self.of(DUR)[2], "running")

    def test_run_chosen_after_the_engine_was_started(self):
        self.press(DUR, "select_run", run_id=self.durs[1].pk)
        self.serial("E1", DUR)
        self.engine(900)
        self.assertEqual(self.of(DUR)[2], "stopped")  # another team's engine
        self.serial("E2", DUR)
        self.assertEqual(self.of(DUR), (self.durs[1].pk, "RUNNING", "running"))

    def test_next_tractor_starts_its_run_without_waiting_for_a_serial(self):
        self.serial("E1", DUR)
        self.engine(900)
        self.press(DUR, "finish")
        self.press(DUR, "select_run", run_id=self.durs[1].pk)
        self.now += 60
        self.serial("E2", DUR)
        self.engine(900)
        self.assertEqual(self.of(DUR), (self.durs[1].pk, "RUNNING", "running"))

    def test_operator_hold_stays(self):
        self.serial("E1", DUR)
        self.engine(900)
        self.press(DUR, "hold")
        self.serial("E1", DUR)
        self.engine(0)
        self.engine(900)
        self.serial("E1", DUR)
        self.assertEqual((self.of(DUR)[2], self.state()[DUR]["engine_hold"]), ("held", False))

    def test_engine_at_the_pull_or_in_manual(self):
        self.serial("E1", PULL)
        self.engine(900)  # nothing says that this engine is at durability
        self.assertEqual(self.of(DUR)[2], "stopped")
        self.press(DUR, "set_auto", item="start_stop", value=False)
        self.serial("E1", DUR)
        self.assertEqual(self.of(DUR)[2], "stopped")
        self.press(DUR, "start")
        self.engine(0)
        self.assertEqual(self.of(DUR)[2], "running")


class FollowTests(RulesTestCase):
    def test_reads_only_what_is_new(self):
        r = mock.Mock()
        r.xrevrange.side_effect = lambda stream, count: [("5-0", {})] if stream == rules.SLED else []
        seen = []
        r.xread.side_effect = lambda position, **kw: seen.append(dict(position)) or [
            [rules.SLED, [("6-0", {"data": "broken"}), ("7-0", {"data": '{"ts": 1}'})]]]
        taker = mock.Mock()
        rules.follow(r, [taker], lambda: len(seen) == 2)
        self.assertEqual([p[rules.SLED] for p in seen], ["5-0", "7-0"])
        self.assertEqual(seen[0][rules.SERIAL], "0-0")
        self.assertEqual(taker.take.call_args_list[0].args, (rules.SLED, {"ts": 1}))
        r.set.assert_called_once_with(rules.ALIVE_KEY, 1, ex=rules.ALIVE_S)

    def test_no_redis(self):
        with mock.patch.object(self.redis, "get", side_effect=redis.ConnectionError):
            self.assertFalse(rules.is_alive())

    def test_buttons_cannot_pretend_to_be_the_sled(self):
        self.press(PULL, "sled_pulling", expect=400)
