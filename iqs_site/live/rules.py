"""Turn what the site reports into run control changes, for items switched to auto.

This decides when the sled starts or stops, whose engine is connected, and whether it
is running. What that changes is up to live/run_state.py, which checks the auto
switches. The rules are in the mega repo's docs/spec/run-state.md.

`python manage.py follow_reports` runs it. It reads the same Redis streams as the
recorder, but only acts on fresh readings, so a backlog can't start or end anything.
"""
import json
import logging
import time

import redis as redis_lib
from django.conf import settings
from django.db import (
    InterfaceError, OperationalError, ProgrammingError, close_old_connections, connection)

from . import laps, run_state

logger = logging.getLogger(__name__)

# Must match SSE_app.py in the live API.
SLED = "ingest:pull:data"
ENGINE = "ingest:engine:data"
SERIAL = "ingest:engine:serial"

ALIVE_KEY = "live:rules:alive"  # run control says so when this is missing
ALIVE_S = 15

MAX_AGE_S = 5  # an older reading says nothing about now
SETTLE_S = 2  # how long the sled or engine must stay stopped, so one bad reading can't end a run
GAP_S = 1  # a longer gap between sled readings starts that time again
STILL_MPH = 0.1
ENGINE_ON_RPM = 300  # cranking is slower than this, and idling is faster
SERIAL_FRESH_S = 30  # serials are sent every 10 seconds while the engine is connected


def is_alive():
    try:
        return bool(redis_lib.Redis.from_url(
            settings.REDIS_URL, decode_responses=True, socket_timeout=1,
            socket_connect_timeout=1).get(ALIVE_KEY))
    except redis_lib.RedisError:
        return False


def teams_of(serial):
    """The teams whose tractor has this engine at the active event. Empty if none does."""
    with connection.cursor() as c:
        # The engine's newest tractor, as the live API finds it.
        c.execute(
            "SELECT DISTINCT tev.team_id FROM engines e "
            "JOIN tractor_engines te ON te.engine_id = e.engine_id AND te.time = "
            "(SELECT MAX(x.time) FROM tractor_engines x WHERE x.engine_id = e.engine_id) "
            "JOIN tractor_events tev ON tev.tractor_id = te.tractor_id "
            "JOIN events ev ON ev.event_id = tev.event_id AND ev.event_active = %s "
            "WHERE e.ecu_serial_number = %s ORDER BY tev.team_id", [True, serial])
        return [team_id for team_id, in c.fetchall()]


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


class Rules:
    def __init__(self):
        # Sled. A state counts once two readings in a row have it.
        self.sled_at = 0
        self.sled_last = None
        self.sled_state = None
        self.pulling_at = 0
        self.still_since = None
        self.still_told = False
        # Engine at durability
        self.engine_at = 0
        self.engine_last = None  # on or off in the last reading
        self.engine_since = 0
        self.engine_on = None
        self.serial = None  # the last one seen at durability
        self.serial_at = 0

    def take(self, stream, payload):
        ts = _number(payload.get("ts"))
        if ts is None or abs(time.time() - ts) > MAX_AGE_S:
            return  # old, or from a computer whose clock is wrong
        take = {SLED: self._sled, ENGINE: self._engine, SERIAL: self._serial}.get(stream)
        if take:
            take(payload, ts)

    def tick(self):
        pass

    # ── Sled ──────────────────────────────────────────────────────────────────

    def _sled(self, p, ts):
        if ts <= self.sled_at:
            return  # a repeat, or out of order
        gap, self.sled_at = ts - self.sled_at, ts
        state = p.get("sled_state")
        settled = state == self.sled_last
        self.sled_last = state
        if state not in ("resetting", "pulling", "stopped"):
            # A sled that doesn't report its state never starts or ends a pull.
            self.still_since = None
            return
        if settled and state != self.sled_state:
            before, self.sled_state = self.sled_state, state
            # After a restart we can't tell if it has only just begun, so do nothing.
            if state == "pulling" and before is not None:
                self._act("pull", "sled_pulling", {}, "sled")
        if settled and state == "pulling":
            self.pulling_at = ts

        speed = _number(p.get("speed_mph"))
        if state != "stopped" or speed is None or abs(speed) >= STILL_MPH:
            self.still_since = None
        elif self.still_since is None or gap > GAP_S:
            self.still_since, self.still_told = ts, False
        elif not self.still_told and ts - self.still_since >= SETTLE_S:
            self.still_told = True
            self._act("pull", "sled_stopped",
                      {"at": self.still_since, "pulling_at": self.pulling_at}, "sled")

    # ── Engine ────────────────────────────────────────────────────────────────

    def _engine(self, p, ts):
        rpm = _number(p.get("eng_speed"))
        # No reading isn't the same as an engine that is off.
        if ts <= self.engine_at or rpm is None or p.get("run_type") == "pull":
            return
        gap, self.engine_at = ts - self.engine_at, ts
        on = rpm >= ENGINE_ON_RPM
        if gap > MAX_AGE_S:
            self.engine_on = None  # it may be another tractor's engine now
        if on != self.engine_last or gap > MAX_AGE_S:
            self.engine_last, self.engine_since = on, ts
        elif on != self.engine_on and ts - self.engine_since >= SETTLE_S:
            self.engine_on = on
            self._tell_engine()

    def _tell_engine(self):
        # Engine readings don't say where the engine is. The serial does.
        if self.serial and time.time() - self.serial_at <= SERIAL_FRESH_S:
            if self.engine_on:
                self._act("durability", "engine_on", {"team_ids": self._teams(self.serial)}, "engine")
            else:
                self._act("durability", "engine_off", {}, "engine")

    def _serial(self, p, ts):
        kind, serial = p.get("location"), p.get("serial")
        if kind not in run_state.MODELS or not isinstance(serial, str):
            return
        device = str(p.get("device") or "engine")
        self._act(kind, "engine_seen", {"team_ids": self._teams(serial)}, device)
        if kind == "durability":
            self.serial, self.serial_at = serial, ts
            # The run may have been chosen after the engine was started.
            if self.engine_on and time.time() - self.engine_at <= MAX_AGE_S:
                self._tell_engine()

    # ── Acting ────────────────────────────────────────────────────────────────

    def _teams(self, serial):
        try:
            return self._retry(teams_of, serial)
        except ProgrammingError:
            logger.exception("Could not look up engine %s", serial)
            return []

    def _act(self, kind, action, data, made_by):
        try:
            self._retry(run_state.act, kind, action, data, made_by=made_by, by_device=True)
        except run_state.Refused as e:
            logger.warning("%s %s did nothing: %s", kind, action, e)

    @staticmethod
    def _retry(do, *args, **kwargs):
        """The sled says it started only once, so a short database fault mustn't lose that."""
        for attempt in range(5):
            close_old_connections()
            try:
                return do(*args, **kwargs)
            except (OperationalError, InterfaceError):
                if attempt == 4:
                    raise
                connection.close()
                time.sleep(0.5)


def follow(r, followers, stopping=lambda: False):
    """Give each new reading to every follower's take(stream, payload) until told to stop.

    Also calls their tick() at least once a second, for what doesn't come with a reading.

    Redis and database errors are raised.
    """
    position = {}
    for stream in (SLED, ENGINE, SERIAL, laps.PASS, laps.TOAD, laps.CLOCK):
        newest = r.xrevrange(stream, count=1)
        position[stream] = newest[0][0] if newest else "0-0"
    alive_at = 0
    while not stopping():
        if time.monotonic() - alive_at > ALIVE_S / 3:
            r.set(ALIVE_KEY, 1, ex=ALIVE_S)
            alive_at = time.monotonic()
        for follower in followers:
            follower.tick()
        for stream, entries in r.xread(position, count=1000, block=1000) or []:
            for entry_id, fields in entries:
                position[stream] = entry_id
                try:
                    payload = json.loads(fields["data"])
                except (KeyError, ValueError):
                    continue
                if isinstance(payload, dict):
                    for follower in followers:
                        follower.take(stream, payload)
