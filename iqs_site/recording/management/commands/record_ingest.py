"""Save every reading that ingest receives, by draining its Redis Streams.

When a run is over, also fill the tables the website reads (see recording/results.py).

Run as its own long-lived service:

    python manage.py record_ingest

- A reading is acknowledged only once it is in the database. After a crash or a
  lost connection, whatever was in hand is read again, and `stream_id` keeps it
  from being saved twice.
- If Redis or MySQL goes away it keeps retrying. Readings wait in Redis.
- A reading that can't be stored must not hold up the ones behind it: it is saved
  as raw JSON only, or failing that, written to the log.

This has to read the SAME Redis database that ingest writes to. With no REDIS_URL
set, Flask uses database 0 and Django uses 1, so set it for both.
"""

import json
import math
import signal
import time

import redis
from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import (
    DatabaseError, DataError, Error, InterfaceError, OperationalError, close_old_connections,
    connection)

from recording import results
from recording.models import SavedRun
from recording.streams import REGISTRY

GROUP = "recorder"

# A run is over once run control has ended it and no reading has come for this long.
# Runs that run control doesn't have open only need the second part.
QUIET_S = 5

# Errors that mean "this row is bad". Anything else means the database is, and the
# readings have to wait until it works again.
BAD_ROW = (DataError, ValueError, TypeError, OverflowError)
BAD_JSON_CODES = {3140, 4025}  # MySQL and MariaDB refusing a JSON value


def _is_bad_row(e):
    return isinstance(e, BAD_ROW) or (
        isinstance(e, DatabaseError) and bool(e.args) and e.args[0] in BAD_JSON_CODES)


def _finite(text):
    value = float(text)
    return value if math.isfinite(value) else None


def _decode(text):
    """Python's json lets NaN and Infinity through. MySQL doesn't, so they become null."""
    payload = json.loads(text, parse_constant=lambda _: None, parse_float=_finite)
    if not isinstance(payload, dict):
        raise ValueError("not a JSON object")
    return payload


class Command(BaseCommand):
    help = "Consume ingest Redis Streams and persist telemetry via the ORM."

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.last_reading = {}  # (kind, run_id) -> when we last got one, for unsaved runs
        self.next_check = 0  # when to look for finished runs again

    def add_arguments(self, parser):
        parser.add_argument("--redis-url", default=getattr(settings, "REDIS_URL", None),
                            help="Override Redis URL (must match ingest's database number).")
        parser.add_argument("--consumer", default="recorder-1",
                            help="Consumer name within the group. Keep it the same between "
                                 "restarts, or unfinished readings are not picked up again.")
        parser.add_argument("--block-ms", type=int, default=2000,
                            help="How long to wait for new readings per poll.")
        parser.add_argument("--count", type=int, default=500,
                            help="Max entries read per stream per poll.")
        parser.add_argument("--retry-seconds", type=float, default=5,
                            help="Wait after losing Redis or the database.")

    def handle(self, *args, **opts):
        self.stopping = False
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, self._stop)

        # The timeout has to be longer than block_ms. It notices a dead connection.
        r = redis.from_url(opts["redis_url"], decode_responses=True,
                           socket_timeout=opts["block_ms"] / 1000 + 10,
                           socket_connect_timeout=10)
        where = r.connection_pool.connection_kwargs
        self._log(f"reading {len(REGISTRY)} streams from Redis at {where.get('host')}, "
                  f"database {where.get('db', 0)}. Ingest must use the same one")

        while not self.stopping:
            try:
                self._consume(r, opts)
            except (redis.RedisError, Error) as e:
                self._log(f"will retry in {opts['retry_seconds']:g} s: {e!r}")
                connection.close()
                time.sleep(opts["retry_seconds"])
        self._log("stopped")

    def _stop(self, *_):
        self.stopping = True

    def _log(self, message):
        self.stdout.write(f"record_ingest: {message}")
        self.stdout.flush()

    def _consume(self, r, opts):
        # Done on every (re)connect, because a replaced Redis has lost the groups.
        for key in REGISTRY:
            try:
                r.xgroup_create(key, GROUP, id="0", mkstream=True)
            except redis.ResponseError as e:
                if "BUSYGROUP" not in str(e):
                    raise

        # "0" is what we were given before and never acknowledged; ">" is new readings.
        position, saved = "0", 0
        while not self.stopping:
            resp = r.xreadgroup(GROUP, opts["consumer"], {key: position for key in REGISTRY},
                                count=opts["count"], block=opts["block_ms"])
            close_old_connections()
            batches = [(key, entries) for key, entries in resp or [] if entries]
            for key, entries in batches:
                saved += self._persist(r, key, entries)
            self._save_finished_runs()
            if batches:
                continue
            if position == "0":
                position = ">"
            if saved:  # caught up; say so once per burst, not once per batch
                self._log(f"saved {saved} readings, up to date")
                saved = 0

    def _persist(self, r, stream_key, entries):
        """Save one batch, then acknowledge it. Returns how many were saved."""
        model, parse = REGISTRY[stream_key]
        have = set(model.objects.filter(stream_id__in=[i for i, _ in entries])
                   .values_list("stream_id", flat=True))
        rows = []
        for entry_id, fields in entries:
            if entry_id in have:
                continue
            if not fields:
                self._log(f"[{stream_key}] lost {entry_id}: Redis dropped it before it was saved")
                continue
            try:
                payload = _decode(fields["data"])
            except (KeyError, ValueError) as e:
                self._log(f"[{stream_key}] can't read {entry_id}: {e!r} {fields!r}")
                continue
            try:
                columns = parse(payload)
            except BAD_ROW as e:
                self._log(f"[{stream_key}] saving {entry_id} as raw JSON only: {e!r}")
                columns = {}
            rows.append(model(stream_id=entry_id, raw=payload, **columns))

        # Before the readings are saved, so a crash in between can't lose the mark.
        self._mark_runs(rows)
        try:
            model.objects.bulk_create(rows)
            saved = len(rows)
        except Exception as e:  # noqa: BLE001 - re-raised unless a row is to blame
            if not _is_bad_row(e):
                raise
            saved = sum(self._save_one(stream_key, model, row) for row in rows)
        r.xack(stream_key, GROUP, *[entry_id for entry_id, _ in entries])
        return saved

    def _mark_runs(self, rows):
        """Note which runs these readings are for, so they get saved when they end."""
        for run in {results.run_of(row) for row in rows} - {None}:
            if run not in self.last_reading:
                kind, run_id = run
                try:
                    SavedRun.objects.update_or_create(kind=kind, run_id=run_id,
                                                      defaults={"stale": True})
                except BAD_ROW as e:
                    self._log(f"{kind} {run_id} can't be a run: {e!r}")
                    continue
            self.last_reading[run] = time.monotonic()

    def _save_finished_runs(self):
        now = time.monotonic()
        if now < self.next_check:
            return
        self.next_check = now + 1
        for saved in SavedRun.objects.filter(stale=True):
            run = (saved.kind, saved.run_id)
            if now - self.last_reading.get(run, -math.inf) < QUIET_S or results.is_open(*run):
                continue
            started = time.monotonic()
            try:
                results.save_run(saved)
            except (OperationalError, InterfaceError):
                raise  # the database is away or busy, so try again
            except Exception as e:  # noqa: BLE001 - one bad run must not stop the recorder
                SavedRun.objects.filter(pk=saved.pk).update(stale=False, note=f"Failed: {e!r}")
                self._log(f"can't save {saved} for the website: {e!r}")
            else:
                self._log(f"{saved} is on the website after {time.monotonic() - started:.1f} s. "
                          f"{saved.results} {saved.note}".rstrip())
            self.last_reading.pop(run, None)

    def _save_one(self, stream_key, model, row):
        raw_only = model(stream_id=row.stream_id, raw=row.raw)
        for attempt in (row, raw_only):
            try:
                attempt.save(force_insert=True)
                return True
            except Exception as e:  # noqa: BLE001 - re-raised unless the row is to blame
                if not _is_bad_row(e):
                    raise
                error = e
            if attempt is row:
                self._log(f"[{stream_key}] saving {row.stream_id} as raw JSON only: {error!r}")
        self._log(f"[{stream_key}] can't save {row.stream_id}: {error!r} {row.raw!r}")
        return False
