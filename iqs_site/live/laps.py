"""Count durability laps from the pylons, for events that have this switched on.

`python manage.py follow_reports` runs it, beside live/rules.py. The counting is the
same as the on-site lap_counter's, with two differences. It goes by when each pass
happened, so passes may arrive late or out of order. And a lap still counts if pylon 1
missed the tractor, which on site loses the lap. Every pass is saved, so nothing is lost in a restart: the
whole run is counted again.

While the switch is off, the on-site lap_counter counts. Its first pass still starts
the website's clock.
"""
import json
import logging
import time
from datetime import datetime, timezone

import redis as redis_lib
from django.conf import settings
from django.db import Error, close_old_connections, connection

from recording.models import PylonPass

from . import run_state

logger = logging.getLogger(__name__)

# Must match SSE_app.py in the live API.
PASS = "ingest:pylon:pass"
TOAD = "ingest:load_toad"
CLOCK = "ingest:dur:clock"
CLOCK_CHANNEL = "dur:clock"
CLOCK_KEY = "dur:clock:latest"
LIGHT_KEY = "pylon:{}:light"
STREAM_MAXLEN = 100_000

COURSE = (1, 2, 3, 4)  # the order that a tractor passes them, from the finish line
LAP_M = 100
GREEN, OFF = [0, 255, 0], [0, 0, 0]
# Lights go back to the pylons' own red if this program stops.
LIGHT_S = 15

LOOK_S = 0.5
LOOK_AGAIN_S = 2  # after that failed
MAX_AGE_S = 5  # an older report from the on-site clock says nothing about now

# For the smooth count, as on site.
MPS_PER_MPH = 0.44704
SPEED_HOLD_S = 1  # how long the last speed counts, before we take it that the tractor stopped
SPEED_NOISE = 0.25  # (m/s)^2
PASS_NOISE = 0.05  # m^2


def _after(pylon):
    return COURSE[(COURSE.index(pylon) + 1) % len(COURSE)]


class Count:
    """The laps of one run. Give it passes and speeds in the order they happened."""

    def __init__(self):
        self.laps = 0
        self.last = None  # the last pylon that counted
        self.expected = COURSE[0]
        self.pending = None  # (ts, pylon) of a pass out of order, which may have been a false one
        self.first_at = None
        self.started = False  # has the first lap begun?
        # The smooth count: metres driven, from the speed, corrected at each pylon.
        self.metres = 0.0
        self.variance = 0.0
        self.at = 0.0
        self.speed = 0.0
        self.speed_at = 0.0

    def add_pass(self, ts, pylon):
        if pylon == self.expected:
            self._accept(ts, pylon)
        elif self.pending and pylon == _after(self.pending[1]):
            # Two in a row that fit each other, so the tractor really is there.
            if self.expected == COURSE[0] and self.pending[1] == _after(COURSE[0]):
                self._cross_line()  # only pylon 1 missed it
            self._accept(*self.pending)
            self._accept(ts, pylon)
        else:
            self.pending = (ts, pylon)
            return
        self.pending = None

    def _accept(self, ts, pylon):
        if self.first_at is None:
            self.first_at = ts
        if pylon == COURSE[0]:
            self._cross_line()
        self._correct(ts, pylon)
        self.last, self.expected = pylon, _after(pylon)

    def _cross_line(self):
        self.laps += self.started
        self.started = True

    def add_speed(self, ts, mph):
        self._move_to(ts)
        self.speed, self.speed_at = mph * MPS_PER_MPH, ts

    def _driven(self, ts):
        return self.speed * max(0.0, min(ts, self.speed_at + SPEED_HOLD_S) - self.at)

    def _move_to(self, ts):
        if self.last is not None and ts > self.at:
            self.metres += self._driven(ts)
            self.variance += SPEED_NOISE * (ts - self.at)
        self.at = max(self.at, ts)

    def _correct(self, ts, pylon):
        here = COURSE.index(pylon) / len(COURSE) * LAP_M
        if self.last is None:
            self.metres, self.variance, self.at = here, PASS_NOISE, max(self.at, ts)
            return
        self._move_to(ts)
        here += round((self.metres - here) / LAP_M) * LAP_M
        gain = self.variance / (self.variance + PASS_NOISE)
        self.metres += gain * (here - self.metres)
        self.variance *= 1 - gain

    def smooth(self, now):
        """Laps so far with a fraction, such as 12.37."""
        if self.last is None:
            return 0.0
        return round((self.metres + self._driven(now)) / LAP_M, 3)


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


class LapCounter:
    """A follower for rules.follow. Errors stay in here, or they would stop the run rules too."""

    def __init__(self):
        self.redis = None
        self.look_at = 0
        self.stale = True  # the passes have to be read again
        self.run = None
        self.seq = None
        self.on = False
        self.periods = []  # (from, to) when the run was live. `to` is None if it still is
        self.passes = {}  # (pylon, boot, number) -> (ts, pylon)
        self.speeds = {}  # ts -> mph
        self.count = Count()
        self.told = None  # what was reported last
        self.told_at = 0
        self.lights = {}
        self.lights_at = 0

    def reload(self):
        """Some reports may have been missed."""
        self.stale = True

    # ── What comes in ─────────────────────────────────────────────────────────

    def take(self, stream, payload):
        ts = _number(payload.get("ts"))
        if ts is None or not self.run:
            return
        if stream == CLOCK:
            if not self.on and payload.get("source") is None:
                self._safely(self._site_clock, payload, ts)
        elif self.on and not self.stale:
            if stream == PASS and self._add_pass(payload, ts):
                self._recount()
                self._safely(self._report)
            elif stream == TOAD and self._was_live(ts) and self._add_speed(payload, ts) and ts > self.count.at:
                self.count.add_speed(ts, self.speeds[ts])

    def _add_pass(self, p, ts):
        key = (p.get("pylon_id"), p.get("boot_id"), p.get("seq"))
        if key in self.passes or key[0] not in COURSE:
            return False
        self.passes[key] = (ts, key[0])
        return True

    def _add_speed(self, p, ts):
        mph = _number(p.get("speed"))
        if mph is None or ts in self.speeds:
            return False
        self.speeds[ts] = mph
        return True

    def _site_clock(self, p, ts):
        """The on-site clock is running, so the first pass was this long ago."""
        left = _number(p.get("time_remaining"))
        if not p.get("clock_running") or left is None or abs(time.time() - ts) > MAX_AGE_S:
            return
        if self.run["open"] and self.run["clock"].get("ready"):
            at = ts - (run_state.CLOCK_S - left)
            # Not one that is still running from the last run.
            if self._was_live(at):
                self._start_clock(at, "lap_counter")

    # ── Keeping up with run control ───────────────────────────────────────────

    def tick(self):
        if time.monotonic() >= self.look_at:
            self.look_at = time.monotonic() + LOOK_S
            self._safely(self._look)

    def _safely(self, do, *args):
        try:
            do(*args)
        except (redis_lib.RedisError, Error):
            logger.exception("Could not count laps")
            connection.close()
            self.stale = True
            self.look_at = time.monotonic() + LOOK_AGAIN_S

    def _look(self):
        close_old_connections()
        self.redis = self.redis or redis_lib.Redis.from_url(
            settings.REDIS_URL, decode_responses=True, socket_timeout=2, socket_connect_timeout=2)
        seq, run = run_state.current("durability")
        before, self.run = self.run, run
        was_on, self.on = self.on, bool(run) and run_state.is_auto("durability", run, "laps")
        if not run:
            return
        other = before is None or before["run_id"] != run["run_id"]
        if other or seq != self.seq:
            periods = run_state.live_periods("durability", run["run_id"]) if run["run_id"] else []
            changed, self.periods = periods != self.periods, periods
        else:
            changed = False
        if self.on:
            if other or self.stale or not was_on:
                self._load()
                self.told = None
            if changed or other or self.stale or not was_on:
                self._recount()
            self.stale = False
            self._report()
        self.seq = seq

    def _load(self):
        """Read the run's passes and speeds again, from the database and what isn't there yet."""
        self.passes, self.speeds = {}, {}
        if not self.periods:
            return
        start = self.periods[0][0]
        for ts, pylon, boot, number in PylonPass.objects.filter(
                pylon_id__in=COURSE, event_ts__gte=datetime.fromtimestamp(start, timezone.utc),
                ).values_list("event_ts", "pylon_id", "boot_id", "seq"):
            self._add_pass({"pylon_id": pylon, "boot_id": boot, "seq": number}, ts.timestamp())
        for stream, add in ((PASS, self._add_pass), (TOAD, self._add_speed)):
            for _, fields in self.redis.xrange(stream, min=int(start * 1000)):
                try:
                    payload = json.loads(fields["data"])
                except (KeyError, ValueError):
                    continue
                ts = _number(payload.get("ts")) if isinstance(payload, dict) else None
                if ts is not None:
                    add(payload, ts)

    def _was_live(self, ts):
        return any(a <= ts and (b is None or ts <= b) for a, b in self.periods)

    def _recount(self):
        self.count = Count()
        events = [(ts, 0, mph) for ts, mph in self.speeds.items() if self._was_live(ts)]
        events += [(ts, 1, pylon) for ts, pylon in self.passes.values() if self._was_live(ts)]
        for ts, is_pass, value in sorted(events):
            (self.count.add_pass if is_pass else self.count.add_speed)(ts, value)

    # ── Telling everyone ──────────────────────────────────────────────────────

    def _report(self):
        run, count = self.run, self.count
        self._light_pylons()
        if run["run_id"] is None:
            return
        if run["open"] and run["clock"].get("ready") and count.first_at is not None:
            self._start_clock(count.first_at, "pylons")
        if run["lap_count"] != count.laps:
            run_state.count_laps(run["run_id"], count.laps)
            run["lap_count"] = count.laps

        now, told = time.time(), (run["run_id"], run["open"], count.laps)
        if told == self.told and not (run["open"] and now - self.told_at >= LOOK_S * 0.9):
            return
        report = json.dumps({
            "ts": now, "run_id": run["run_id"], "lap_count": count.laps, "smooth_laps": count.smooth(now),
            "time_remaining": run_state.time_left(run["clock"]),
            "clock_running": run["clock"]["running"], "source": "website"})
        self.redis.set(CLOCK_KEY, report)
        self.redis.publish(CLOCK_CHANNEL, report)
        # Going back to look at a run that is over adds nothing to it. A late pass does.
        if run["open"] or (self.told and self.told[0] == run["run_id"] and self.told != told):
            self.redis.xadd(CLOCK, {"data": report}, maxlen=STREAM_MAXLEN, approximate=True)
        self.told, self.told_at = told, now

    def _start_clock(self, at, made_by):
        try:
            run_state.act("durability", "first_pass", {"run_id": self.run["run_id"], "at": at},
                          made_by=made_by, by_device=True)
        except run_state.Refused as e:
            logger.warning("The first pass did nothing: %s", e)
        _, run = run_state.current("durability")
        if run and run["run_id"] == self.run["run_id"]:
            self.run = run

    def _light_pylons(self):
        """The pylon that is next is green. All are, until the first pass."""
        waiting = self.run["track"] == "stopped" or self.count.last is None
        lights = {p: GREEN if waiting or p == self.count.expected else OFF for p in COURSE}
        now = time.monotonic()
        if lights == self.lights and now - self.lights_at < LIGHT_S / 3:
            return
        for pylon, color in lights.items():
            self.redis.set(LIGHT_KEY.format(pylon), json.dumps(
                {"color": color, "brightness": 1.0, "animation": "solid"}), ex=LIGHT_S)
        self.lights, self.lights_at = lights, now
