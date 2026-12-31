"""Start, hold and finish runs from what the site reports, for items switched to auto.

Run as its own long-lived service, and only one of it:

    python manage.py follow_reports

The rules are in live/rules.py. It also changes the scene in OBS during a pull, see
live/scene_rules.py, and counts durability laps, see live/laps.py. It must read the
same Redis database that ingest writes to, like record_ingest.
"""
import signal
import time

import redis
from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import Error, connection

from live import laps, rules, scene_rules


class Command(BaseCommand):
    help = "Follow the sled, engines and pylons, count laps, and change runs that are switched to auto."

    def handle(self, *args, **opts):
        self.stopping = False
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, self._stop)
        # The timeout is longer than a read waits, so it only notices a dead connection.
        r = redis.from_url(settings.REDIS_URL, decode_responses=True,
                           socket_timeout=10, socket_connect_timeout=10)
        lap_counter = laps.LapCounter()
        followers = [rules.Rules(), lap_counter, scene_rules.SceneRules()]
        self.stdout.write("follow_reports: started")
        while not self.stopping:
            try:
                rules.follow(r, followers, lambda: self.stopping)
            except (redis.RedisError, Error) as e:
                self.stdout.write(f"follow_reports: will retry in 2 s: {e!r}")
                connection.close()
                lap_counter.reload()
                time.sleep(2)
        self.stdout.write("follow_reports: stopped")

    def _stop(self, *_):
        self.stopping = True
