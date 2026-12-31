import datetime
import json
import random
from unittest import mock

import redis
from django.test import SimpleTestCase

from live import laps, rules, run_state
from live.models import StateChange
from live.test_run_state import DUR, PULL, RunStateTestCase
from recording.models import PylonPass

LAP = [1, 2, 3, 4]


def count(passes, speeds=()):
    """`passes` are pylons, five seconds apart. `speeds` are (time, mph)."""
    c = laps.Count()
    for ts, pylon, mph in sorted([(5 * i, p, 0) for i, p in enumerate(passes)] + [(t, 0, v) for t, v in speeds]):
        c.add_pass(ts, pylon) if pylon else c.add_speed(ts, mph)
    return c


class CountTests(SimpleTestCase):
    """The on-site lap_counter gives the same numbers, except where it says so."""

    def test_laps(self):
        for passes, expected in (
                ([], 0),
                (LAP, 0),
                (LAP + [1], 1),
                (LAP * 5 + [1], 5),
                ([1, 2, 4, 1], 1),                    # a pass missed
                ([1, 2, 3, 3, 4, 1], 1),              # seen twice
                ([1, 2, 4, 3, 4, 1], 1),              # a false one
                ([1, 1, 2, 3, 4, 1], 1),
                ([1, 3, 4, 1], 1),                    # one pylon missed, whichever it was
                ([1, 2, 4, 1, 2], 1),
                ([1, 2, 3, 1, 2], 1),
                # Pylon 1 missed. On site these laps are lost: 1, 0 and 1.
                (LAP + [2, 3, 4, 1], 2),
                (LAP + [2, 3], 1),
                (LAP[1:] + LAP + [1], 2),             # at the very start
                (LAP + [2], 0),                       # not sure yet, it may be a false one
                (LAP + [2, 1], 1),                    # it was
                (LAP + [2, 1, 2, 3], 1),
        ):
            with self.subTest(passes):
                self.assertEqual(count(passes).laps, expected)

    def test_next_pylon(self):
        self.assertEqual([count(LAP[:n]).expected for n in range(5)], [1, 2, 3, 4, 1])
        self.assertEqual(count([1, 3]).expected, 2)      # one alone may be false
        self.assertEqual(count([1, 3, 4]).expected, 1)

    def test_smooth(self):
        mph = 5 / laps.MPS_PER_MPH  # 25 m between passes
        c = count(LAP + [1], [(t / 2, mph) for t in range(41)])
        for later in (0, 0.5, 1):
            self.assertAlmostEqual(c.smooth(20 + later), 1 + 5 * later / 100, places=2)
        self.assertAlmostEqual(c.smooth(60), 1.05, places=2)  # no speed any more: it stands still
        self.assertEqual(count([]).smooth(5), 0)
        self.assertAlmostEqual(count([1, 2]).smooth(9), 0.25, places=1)  # without the load toad


class Redis:
    """Enough of Redis for the lap counter, with streams."""

    def __init__(self, fake):
        self.fake, self.streams, self.down = fake, {}, False

    def __getattr__(self, name):
        if self.down:
            raise redis.ConnectionError
        return getattr(self.fake, name)

    def xadd(self, key, fields, **k):
        self.streams.setdefault(key, []).append(("0-0", fields))

    def xrange(self, key, min):
        if self.down:
            raise redis.ConnectionError
        return [e for e in self.streams.get(key, []) if json.loads(e[1]["data"])["ts"] * 1000 >= min]


class LapCounterTests(RunStateTestCase):
    """Time only moves when a test moves it."""

    def setUp(self):
        super().setUp()
        self.now = 1_800_000_000.0
        self.mono = 100.0
        for target, value in (("live.run_state.time.time", lambda: self.now),
                              ("live.laps.time.monotonic", lambda: self.mono),
                              ("django.utils.timezone.now", lambda: datetime.datetime.fromtimestamp(
                                  self.now, datetime.timezone.utc))):
            p = mock.patch(target, side_effect=value)
            p.start()
            self.addCleanup(p.stop)
        self.client.force_login(self.staff)  # the first login has run out by then
        self.r = Redis(self.redis)
        self.run_id = self.durs[0].pk
        self.seq = 0
        self.press(DUR, "set_auto", item="laps", value=True)
        self.press(DUR, "select_run", run_id=self.run_id)
        self.counter = self.new_counter()
        self.wait(1)

    def new_counter(self):
        counter = laps.LapCounter()
        counter.redis = self.r
        return counter

    def wait(self, seconds=0.5):
        self.now += seconds
        self.mono += seconds
        self.counter.tick()

    def report(self, pylon, ts=None, save=True, tell=True):
        self.seq += 1
        payload = {"pylon_id": pylon, "boot_id": "a", "seq": self.seq, "ts": ts or self.now, "distance_cm": 200}
        if save:
            self.r.xadd(laps.PASS, {"data": json.dumps(payload)})
        if tell:
            self.counter.take(laps.PASS, payload)
        return payload

    def drive(self, pylons, **kw):
        for pylon in pylons:
            self.wait(5)
            self.report(pylon, **kw)

    def go(self):
        self.press(DUR, "start")
        self.wait()

    def dur(self):
        return self.state()[DUR]

    def green(self):
        return [p for p in laps.COURSE if json.loads(self.redis.kv[f"pylon:{p}:light"])["color"] == [0, 255, 0]]

    def test_counts_and_tells_everyone(self):
        self.assertEqual(self.green(), LAP)
        self.go()
        self.assertEqual(self.dur()["lap_count"], 0)
        seq = self.state()["seq"]
        self.drive([1])
        self.assertEqual(self.green(), [2])
        first = self.now
        self.assertEqual(self.dur()["clock"], {"running": True, "remaining_s": 1200, "as_of": first})
        change = StateChange.objects.first()
        self.assertEqual((change.action, change.made_by, change.by_device), ("first_pass", "pylons", True))
        self.drive(LAP[1:] + [1])
        self.assertEqual(self.dur()["lap_count"], 1)
        self.assertEqual(self.state()["seq"], seq + 1)  # only the clock: a lap doesn't get in an operator's way
        self.assertEqual(json.loads(self.redis.kv["run:state:latest"])[DUR]["lap_count"], 1)
        live = [body for channel, body in self.redis.published if channel == "dur:clock"][-1]
        self.assertEqual({k: live[k] for k in ("run_id", "lap_count", "smooth_laps", "time_remaining",
                                               "clock_running", "source")},
                         {"run_id": self.run_id, "lap_count": 1, "smooth_laps": 0.99, "time_remaining": 1180,
                          "clock_running": True, "source": "website"})
        self.assertEqual(json.loads(self.r.streams[laps.CLOCK][-1][1]["data"]), live)

    def test_late_and_shuffled_passes_give_the_same_count(self):
        self.go()
        start = self.now
        times = [(start + 5 * i, p) for i, p in enumerate(LAP * 3 + [1], 1)]
        self.wait(70)
        random.Random(1).shuffle(times)
        for ts, pylon in times:
            self.report(pylon, ts=ts)
        self.assertEqual(self.dur()["lap_count"], 3)
        self.report(1, ts=start - 1)  # before the run
        self.assertEqual(self.dur()["lap_count"], 3)
        # The same report again changes nothing.
        again = json.loads(self.r.streams[laps.PASS][0][1]["data"])
        self.counter.take(laps.PASS, again)
        self.assertEqual(len(self.counter.passes), 14)

    def test_restart_loses_nothing(self):
        self.go()
        self.drive(LAP + [1])
        clock = self.dur()["clock"]
        # Passes while it is stopped. Two are only in the database, as after a new Redis.
        self.drive([2, 3, 4], tell=False)
        for _, fields in self.r.streams[laps.PASS][:2]:
            p = json.loads(fields["data"])
            PylonPass.objects.create(
                stream_id=p["seq"], pylon_id=p["pylon_id"], boot_id=p["boot_id"], seq=p["seq"],
                event_ts=datetime.datetime.fromtimestamp(p["ts"], datetime.timezone.utc))
        del self.r.streams[laps.PASS][:1]
        self.counter = self.new_counter()
        self.wait()
        self.assertEqual((self.dur()["lap_count"], self.green()), (1, [1]))
        self.drive([1])
        self.assertEqual(self.dur()["lap_count"], 2)
        self.assertEqual(self.dur()["clock"], clock)

    def test_catches_up_after_redis_was_down(self):
        self.go()
        self.drive(LAP)
        self.r.down = True
        with self.assertLogs("live.laps", "ERROR"):
            self.drive([1], save=False)
        self.r.down = False
        self.r.xadd(laps.PASS, {"data": json.dumps({"pylon_id": 1, "boot_id": "a", "seq": self.seq, "ts": self.now})})
        self.wait(5)
        self.assertEqual(self.dur()["lap_count"], 1)

    def test_hold_keeps_counting_and_stop_does_not(self):
        self.go()
        self.drive(LAP)
        self.press(DUR, "hold")
        self.drive([1])
        self.assertEqual(self.dur()["lap_count"], 1)
        self.press(DUR, "stop")
        self.wait()
        self.assertEqual(self.green(), LAP)
        self.drive(LAP + [1])
        self.assertEqual(self.dur()["lap_count"], 1)
        self.press(DUR, "start")
        self.drive([2, 3, 4, 1])
        self.assertEqual(self.dur()["lap_count"], 2)

    def test_late_pass_still_counts_after_the_end(self):
        self.go()
        self.drive(LAP)
        last = self.now + 1
        self.wait(2)
        self.press(DUR, "finish")
        self.wait()
        saved = len(self.r.streams[laps.CLOCK])
        self.wait(5)
        self.assertEqual(len(self.r.streams[laps.CLOCK]), saved)
        self.report(1, ts=last)
        self.assertEqual(self.dur()["lap_count"], 1)
        self.assertEqual(json.loads(self.r.streams[laps.CLOCK][-1][1]["data"])["lap_count"], 1)
        self.report(1, ts=self.now)  # after the end
        self.assertEqual(self.dur()["lap_count"], 1)

        # The next run starts from nothing, and this one still has its laps if it is reopened.
        self.press(DUR, "start", run_id=self.durs[1].pk)
        self.wait()
        self.assertEqual(self.dur()["lap_count"], 0)
        self.press(DUR, "finish")
        self.press(DUR, "reopen", run_id=self.run_id)
        self.wait()
        self.assertEqual(self.dur()["lap_count"], 1)

    def test_operator_has_the_last_word_on_the_clock(self):
        self.go()
        self.press(DUR, "clock_start")
        self.drive([1])
        self.assertNotEqual(self.dur()["clock"]["as_of"], self.now)
        self.press(DUR, "clock_reset")
        self.drive([2, 3])
        self.assertFalse(self.dur()["clock"]["running"])

    def test_clock_starts_from_the_first_pass_even_if_it_was_reported_late(self):
        self.go()
        first = self.now + 1
        self.wait(4)
        self.report(1, ts=first)
        self.assertEqual(self.dur()["clock"]["as_of"], first)

    def site_clock(self, left=1200.0, running=True, laps_=0, **kw):
        self.counter.take(laps.CLOCK, {"lap_count": laps_, "time_remaining": left, "clock_running": running,
                                       "ts": self.now, **kw})

    def test_switched_off_the_on_site_counter_starts_the_clock(self):
        self.press(DUR, "set_auto", item="laps", value=False)
        self.go()
        self.redis.published.clear()
        self.drive([1, 2])
        self.assertIsNone(self.dur()["lap_count"])
        self.assertFalse(self.dur()["clock"]["running"])
        self.assertNotIn("dur:clock", [channel for channel, _ in self.redis.published])

        self.site_clock(running=False)
        self.site_clock(left=600)  # still from the last run
        self.site_clock(source="website")
        self.assertFalse(self.dur()["clock"]["running"])
        self.site_clock(left=1199.5)
        self.assertEqual(self.dur()["clock"], {"running": True, "remaining_s": 1200, "as_of": self.now - 0.5})
        self.assertEqual(StateChange.objects.first().made_by, "lap_counter")
        self.press(DUR, "clock_stop")
        self.wait()
        self.site_clock(left=1190)
        self.assertFalse(self.dur()["clock"]["running"])

        # Switched on halfway, the whole run is counted.
        self.press(DUR, "set_auto", item="laps", value=True)
        self.drive([3, 4, 1])
        self.assertEqual(self.dur()["lap_count"], 1)

    def test_switched_on_the_on_site_counter_does_nothing(self):
        self.go()
        self.site_clock()
        self.assertFalse(self.dur()["clock"]["running"])

    def test_other_events_go_on_without_it(self):
        self.press(PULL, "start", expect=200, run_id=self.pulls[0].pk)
        self.counter.take(laps.PASS, {"pylon_id": 9, "ts": self.now})
        self.counter.take(laps.PASS, {"pylon_id": 1, "ts": "x"})
        self.event.event_active = False
        self.event.save()
        self.wait()
        self.report(1)
        rules.Rules().take(laps.PASS, {"ts": self.now})
