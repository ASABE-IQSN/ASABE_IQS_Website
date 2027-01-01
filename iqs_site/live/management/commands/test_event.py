"""A made-up event, for trying the whole system without touching real results.

    python manage.py test_event start    # make it, and make it the active event
    python manage.py test_event stop     # make the event that was active before active again
    python manage.py test_event remove   # delete it and everything saved for it

It has its own teams, tractors and engines, and each team has one pull, one
maneuverability run and one durability run. The engine serials are the ones the Event
Simulator reports. It isn't on the list of events, but while it is active the public live
pages show it. Its teams show in the list of teams until it is removed.
"""
import time

import redis as redis_lib
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.models import F
from django.utils import timezone

from events.models import (
    DurabilityData, DurabilityRun, EditLog, EngineData, Event, EventTeam, Hook,
    ManeuverabilityRun, PerformanceEventMedia, Pull, PullData, PullMedia, Team, TeamClass,
    Tractor, TractorEvent)
from live import engines, run_state
from live.models import LiveState, StateChange
from recording import models as rec

NAME = "Test event (simulated)"
MARK = "SIMTEST"  # the abbreviation of its teams
SERIAL = "SIMULATOR%08d"  # as `python sim.py pull --teams 3` in the Event Simulator
# Notes in the edit log which events to make active again.
NOTE = "test_event"

# What the live pages last showed. Must match SSE_app.py in the live API.
SHOWN = (
    *(f"{kind}:{what}:latest" for kind in ("pull", "man", "dur") for what in ("status", "info")),
    "pull:data:latest", "dur:clock:latest", "dur:data:t0", "load:toad:latest", "engine:data:latest",
    *(f"engine:serial:{place}:latest" for place in run_state.MODELS))


def _teams():
    return Team.objects.filter(team_abbreviation=MARK)


class Command(BaseCommand):
    help = "Make, stop or remove a made-up event for testing."

    def add_arguments(self, parser):
        parser.add_argument("do", choices=["start", "stop", "remove"])
        parser.add_argument("--teams", type=int, default=3, help="how many teams (default: 3)")

    def handle(self, *args, do, teams, **opts):
        state = LiveState.objects.filter(pk=1).first()
        for kind, run in (state.runs if state else {}).items():
            if run.get("open"):
                raise CommandError(f"A {kind} run is still live. Finish it on run control first.")
        if not 1 <= teams <= 20:
            raise CommandError("--teams must be 1 to 20.")
        found = Event.objects.filter(event_name=NAME).first()
        if do == "start":
            self.start(found, teams)
        elif found is None:
            raise CommandError("There is no test event.")
        else:
            self.stop(found)
            if do == "remove":
                self.remove(found)

    # ── Start ─────────────────────────────────────────────────────────────────

    def start(self, event, count):
        with transaction.atomic():
            if event is None:
                event = self.make(count)
                self.stdout.write(f"Made event {event.pk}, {NAME}.")
            else:
                self.stdout.write(f"Event {event.pk} is already there, so nothing new was made. "
                                  "Remove it first to begin again.")
            self.activate(event)
        teams = list(_teams().order_by("team_id"))
        for n, team in enumerate(teams, 1):
            tractor = TractorEvent.objects.get(event=event, team=team).tractor
            engines.assign(SERIAL % n, tractor.pk, None)
            pull = Pull.objects.filter(event=event, team=team).order_by("pk").first()
            self.stdout.write(f"  {team.team_name}: engine {SERIAL % n}, pull {pull.pk}")
        self.stdout.write("It is the active event now, so the public live pages show it.")

    def make(self, count):
        last = Event.objects.order_by("-event_id").first()
        # `events` may not number its own rows, see EventAdmin.
        event = Event.objects.create(
            event_id=(last.event_id if last else 0) + 1, event_name=NAME, event_datetime=timezone.now(),
            event_active=False, enabled=False, techin_released=False)
        hook = Hook.objects.create(event=event, hook_name="Test hook")
        team_class = TeamClass.objects.order_by("pk").first()  # the real table needs one
        for n in range(1, count + 1):
            team = Team.objects.create(team_name=f"Test Team {n}", team_number=f"T{n}",
                                       team_abbreviation=MARK, team_class=team_class)
            tractor = Tractor.objects.create(
                tractor_name=f"Test Tractor {n}", original_team=team, year=timezone.now().year)
            TractorEvent.objects.create(event=event, team=team, tractor=tractor)
            EventTeam.objects.create(event=event, team=team)
            same = {"event": event, "team": team, "run_order": n, "state": "SCHEDULED",
                    "updated_at": timezone.now(), "updated_by_source": "website"}
            Pull.objects.create(hook=hook, tractor=tractor, **same)
            ManeuverabilityRun.objects.create(**same)
            DurabilityRun.objects.create(tractor=tractor, **same)
        return event

    def activate(self, event):
        others = Event.objects.filter(event_active=True).exclude(pk=event.pk)
        before = list(others.values_list("pk", flat=True))
        if before or not event.event_active:
            EditLog.objects.create(entity_type="event", field_name=NOTE,
                                   old_value=",".join(map(str, before)), new_value=str(event.pk))
        others.update(event_active=False)
        Event.objects.filter(pk=event.pk).update(event_active=True)
        self.publish()

    # ── Stop ──────────────────────────────────────────────────────────────────

    def stop(self, event):
        was_active = Event.objects.filter(pk=event.pk, event_active=True).exists()
        if not was_active:
            self.stdout.write("It wasn't the active event.")
            return
        note = EditLog.objects.filter(entity_type="event", field_name=NOTE).order_by("-pk").first()
        before = [int(pk) for pk in (note.old_value or "").split(",") if pk] if note else []
        with transaction.atomic():
            Event.objects.filter(pk=event.pk).update(event_active=False)
            Event.objects.filter(pk__in=before).update(event_active=True)
            self.publish()
        names = ", ".join(str(e) for e in Event.objects.filter(event_active=True))
        self.stdout.write(f"Stopped the test event. Active now: {names or 'no event'}.")

    def publish(self):
        """Tell the live pages, and clear what they last showed."""
        LiveState.objects.get_or_create(pk=1)
        # Open pages ignore a state that isn't newer than theirs.
        LiveState.objects.filter(pk=1).update(seq=F("seq") + 1, changed_at=time.time())

        def tell():
            try:
                r = redis_lib.Redis.from_url(settings.REDIS_URL, socket_timeout=2, socket_connect_timeout=2)
                r.delete(*SHOWN)
            except redis_lib.RedisError as error:
                self.stderr.write(f"Could not clear the live pages: {error}")
            run_state.publish()
        transaction.on_commit(tell)

    # ── Remove ────────────────────────────────────────────────────────────────

    def remove(self, event):
        teams = list(_teams().values_list("pk", flat=True))
        if EventTeam.objects.filter(team__in=teams).exclude(event=event).exists():
            raise CommandError(f"A team with the abbreviation {MARK} is at another event.")
        if EventTeam.objects.filter(event=event).exclude(team__in=teams).exists():
            raise CommandError("A real team was added to the test event. Take it out first.")
        tractors = list(Tractor.objects.filter(original_team__in=teams).values_list("pk", flat=True))
        ids = {kind: list(model.objects.filter(event=event).values_list("pk", flat=True))
               for kind, model in run_state.MODELS.items()}
        pulls, durability, maneuverability = ids["pull"], ids["durability"], ids["maneuverability"]
        with transaction.atomic():
            for query in (
                rec.PullStatusEvent.objects.filter(pull_id__in=pulls),
                rec.PullDataPoint.objects.filter(pull_id__in=pulls),
                rec.ManeuverabilityStatusEvent.objects.filter(run_id__in=maneuverability),
                *(model.objects.filter(run_id__in=durability) for model in (
                    rec.DurabilityStatusEvent, rec.DurabilityDataPoint, rec.DurabilityClockReport,
                    rec.LoadToadDataPoint)),
                rec.EngineDataPoint.objects.filter(run_type="pull", run_id__in=pulls),
                rec.EngineDataPoint.objects.filter(run_type="durability", run_id__in=durability),
                rec.EngineSerialReport.objects.filter(serial__startswith="SIMULATOR"),
                *(rec.SavedRun.objects.filter(kind=kind, run_id__in=ids[kind]) for kind in ids),
                StateChange.objects.filter(event_id=event.pk),
                EngineData.objects.filter(pull_id__in=pulls),
                EngineData.objects.filter(durability_run_id__in=durability),
                PullData.objects.filter(pull_id__in=pulls),
                DurabilityData.objects.filter(durability_run_id__in=durability),
                PullMedia.objects.filter(pull_id__in=pulls),
                *(PerformanceEventMedia.objects.filter(
                    performance_event_type=getattr(PerformanceEventMedia.EventTypes, kind.upper()),
                    performance_event_id__in=ids[kind]) for kind in ids),
                Pull.objects.filter(pk__in=pulls),
                DurabilityRun.objects.filter(pk__in=durability),
                ManeuverabilityRun.objects.filter(pk__in=maneuverability),
                Hook.objects.filter(event=event),
                TractorEvent.objects.filter(event=event),
                EventTeam.objects.filter(event=event),
            ):
                # Straight to the table: these have nothing below them that isn't in this list.
                query.order_by()._raw_delete(query.db)
            with connection.cursor() as c:
                c.executemany("DELETE FROM tractor_engines WHERE tractor_id = %s", [[pk] for pk in tractors])
                c.execute("DELETE FROM engines WHERE ecu_serial_number LIKE 'SIMULATOR%%' AND engine_id "
                          "NOT IN (SELECT engine_id FROM tractor_engines)", [])
            for model, pks in ((Tractor, tractors), (Team, teams), (Event, [event.pk])):
                model.objects.filter(pk__in=pks)._raw_delete("default")
        self.stdout.write("Removed the test event. Raw CAN logs and videos on the site's computers stay.")
