"""API made for the mobile app: the Live tab, and the newest photos."""
from django.core.cache import cache
from django.db.models import F
from django.utils import timezone
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from events.models import (
    DurabilityRun, Event, EventTeamPhoto, Hook, ManeuverabilityRun,
    PerformanceEventMedia, Pull, TractorEvent, TractorMedia,
)
from events.photos import photo_sizes
from events.run_states import DNC, UPCOMING, current_name
from live import run_state
from live.models import LiveState, LiveStream
from live.views import _event_now
from schedule.models import ScheduleItem

from .serializers import EventListSerializer, ScheduleItemSerializer

LEADERS = 5
NEXT_UP = 5


def _run_row(kind, run, tractors):
    """A run with the team and tractor to show for it.

    Only pulls and durability runs may have their own tractor. Otherwise it is
    the one the team entered in the event.
    """
    tractor = getattr(run, "tractor", None) or tractors.get(run.team_id)
    row = {
        "run_id": run.pk,
        "state": current_name(run.state),
        "team_id": run.team_id,
        "team_name": run.team.team_name,
        "team_number": run.team.team_number,
        "team_abbreviation": run.team.team_abbreviation,
        "tractor_id": tractor.pk if tractor else None,
        "tractor_name": tractor.tractor_name if tractor else None,
        "photo": photo_sizes(tractor.primary_photo.link)
        if tractor and tractor.primary_photo else None,
    }
    if kind == "pull":
        row["distance"] = run.final_distance
    if kind == "durability":
        row["laps"] = run.total_laps
    return row


LIVE_SHARED_SECONDS = 3


def _live_event(event):
    """What is on track, who is next and who leads, for each kind of run."""
    state = run_state.message()
    tractors = {}
    for entry in (TractorEvent.objects.filter(event=event)
                  .select_related("tractor__primary_photo").order_by("pk")):
        tractors.setdefault(entry.team_id, entry.tractor)

    out = {"state": state, "current": {}, "next": {}, "leaders": {}, "hook": None}
    hook_id = (state["pull"] or {}).get("hook_id")
    if hook_id:
        out["hook"] = (Hook.objects.filter(pk=hook_id)
                       .values("hook_id", "hook_name").first())

    for kind, model in run_state.MODELS.items():
        section = state[kind] or {}
        runs = model.objects.filter(event=event).select_related("team")
        if kind != "maneuverability":
            runs = runs.select_related("team", "tractor__primary_photo")
        if kind == "pull":
            runs = runs.filter(hook_id=hook_id) if hook_id else runs.none()

        current = runs.filter(pk=section.get("run_id")).first()
        upcoming = list(runs.filter(state__in=UPCOMING).exclude(pk=section.get("run_id"))
                        .order_by("run_order", "pk"))
        # The run an operator marked as next goes first, whatever its number.
        upcoming.sort(key=lambda run: run.pk != section.get("next_run_id"))

        leaders = []
        if kind == "pull":
            leaders = runs.filter(final_distance__isnull=False).order_by("-final_distance")
        elif kind == "durability":
            leaders = runs.filter(total_laps__gt=0).order_by("-total_laps", "run_order")
        if kind != "maneuverability":
            leaders = leaders.exclude(state__in=DNC)[:LEADERS]

        out["current"][kind] = _run_row(kind, current, tractors) if current else None
        out["next"][kind] = [_run_row(kind, run, tractors) for run in upcoming[:NEXT_UP]]
        out["leaders"][kind] = [_run_row(kind, run, tractors) for run in leaders]

    schedule = (ScheduleItem.objects.filter(event=event, datetime__date=_event_now().date())
                .select_related("type", "team").order_by("datetime"))
    out["schedule"] = ScheduleItemSerializer(schedule, many=True).data
    out["streams"] = {s.shows: s.youtube_id for s in LiveStream.objects.filter(visible=True)}
    return out


@api_view(["GET"])
@permission_classes([AllowAny])
def live(request):
    """Everything the app's Live tab shows when it opens.

    After this, the live feed keeps it up to date. The app asks again whenever
    a run_state event arrives, because results and who is next may have changed.
    Every phone asks at about the same moment, so the answer is shared for a few
    seconds. It is never shared across a change of run state.
    """
    seq = LiveState.objects.filter(pk=1).values_list("seq", flat=True).first() or 0
    body = cache.get_or_set(f"app-live:{seq}", _live_body, LIVE_SHARED_SECONDS)
    response = Response(body)
    response["Cache-Control"] = "no-store"
    return response


def _live_body():
    shown = Event.objects.filter(enabled=True).order_by("event_datetime")
    event = Event.objects.filter(event_active=True).first()
    now = timezone.now()
    last = shown.filter(event_datetime__lt=now).last()
    upcoming = shown.filter(event_datetime__gte=now).first()
    body = {
        "event": EventListSerializer(event).data if event else None,
        "last_event": EventListSerializer(last).data if last else None,
        "next_event": EventListSerializer(upcoming).data if upcoming else None,
    }
    if event:
        body.update(_live_event(event))
    return body


# ── Newest photos ────────────────────────────────────────────────────────────

PHOTOS_PER_PAGE = 30
_RUNS = {
    PerformanceEventMedia.EventTypes.PULL: ("pull", Pull),
    PerformanceEventMedia.EventTypes.MANEUVERABILITY: ("maneuverability", ManeuverabilityRun),
    PerformanceEventMedia.EventTypes.DURABILITY: ("durability", DurabilityRun),
}


def _photo(kind, media, link, **about):
    return {"id": f"{kind}-{media.pk}", "photo": photo_sizes(link),
            "caption": media.caption or "", "created_at": media.created_at,
            "team_id": None, "team_name": None, "event_id": None, "event_name": None,
            "tractor_id": None, "run_type": None, "run_id": None, **about}


def _team_and_event(team, event):
    return {"team_id": team.pk if team else None, "team_name": team.team_name if team else None,
            "event_id": event.pk if event else None,
            "event_name": event.event_name if event else None}


@api_view(["GET"])
@permission_classes([AllowAny])
def newest_photos(request):
    """Every approved photo of a team, tractor or run, newest first."""
    try:
        page = min(max(int(request.query_params.get("page", 1)), 1), 1000)
    except ValueError:
        page = 1
    sources = {
        "team": EventTeamPhoto.objects.filter(approved=True).exclude(photo_path=""),
        "tractor": TractorMedia.objects.filter(
            approved=True, media_type=TractorMedia.MediaTypes.IMAGE, link__gt=""),
        "run": PerformanceEventMedia.objects.filter(
            approved=True, media_type=PerformanceEventMedia.MediaTypes.IMAGE, link__gt=""),
    }
    # Merge the IDs first, then load only the photos on this page. One more than
    # a page shows whether there is another.
    end = page * PHOTOS_PER_PAGE
    newest = sorted(
        ((row["created_at"].timestamp() if row["created_at"] else 0, kind, row["pk"])
         for kind, photos in sources.items()
         for row in photos.order_by(F("created_at").desc(nulls_last=True), "-pk")
         .values("pk", "created_at")[:end + 1]),
        reverse=True)
    wanted = newest[end - PHOTOS_PER_PAGE:end]
    ids = {kind: [pk for _, k, pk in wanted if k == kind] for kind in sources}

    found = {}
    for media in sources["team"].filter(pk__in=ids["team"]).select_related(
            "event_team__team", "event_team__event"):
        entry = media.event_team
        found["team", media.pk] = _photo(
            "team", media, media.photo_path, **_team_and_event(entry.team, entry.event))
    for media in sources["tractor"].filter(pk__in=ids["tractor"]).select_related(
            "tractor__original_team"):
        team = media.tractor.original_team if media.tractor else None
        found["tractor", media.pk] = _photo(
            "tractor", media, media.link, tractor_id=media.tractor_id,
            **_team_and_event(team, None))
    run_media = list(sources["run"].filter(pk__in=ids["run"]))
    runs = {
        kind: model.objects.select_related("team", "event").in_bulk(
            [m.performance_event_id for m in run_media if m.performance_event_type == kind])
        for kind, (_, model) in _RUNS.items()
    }
    for media in run_media:
        run = runs.get(media.performance_event_type, {}).get(media.performance_event_id)
        about = _team_and_event(run.team, run.event) if run else {}
        if run:
            about.update(run_type=_RUNS[media.performance_event_type][0], run_id=run.pk)
        found["run", media.pk] = _photo("run", media, media.link, **about)

    return Response({
        "page": page,
        "next_page": page + 1 if len(newest) > end else None,
        "photos": [found[kind, pk] for _, kind, pk in wanted if (kind, pk) in found],
    })
