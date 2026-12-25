"""Staff-only event enrollment management.

One page per event where staff pick teams to enroll (creating the
``event_teams`` row) and attach tractors to each enrolled team (creating the
``tractor_events`` row).  Everything downstream — tech-in rule statuses, score
rows, form responses — is created lazily by the views that own it, so these two
records are all that an enrollment needs.
"""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count
from django.shortcuts import get_object_or_404, redirect, render

from awards.models import Award
from compforms.models import FormResponse
from techin.models import EventTractorRuleStatus, RuleTractorMedia

from .models import (
    DurabilityRun,
    Event,
    EventTeam,
    EventTeamPhoto,
    ManeuverabilityRun,
    Pull,
    ScoreCategoryScore,
    ScoreSubCategoryScore,
    Team,
    TeamClass,
    Tractor,
    TractorEvent,
)


def _staff_only(request):
    if not request.user.is_staff:
        raise PermissionDenied


# ── Dependency checks ────────────────────────────────────────────────────────
# Enrollment rows are referenced by competition results.  Rather than cascade
# through them, removal is refused while any dependent record exists and the
# staffer is told what is in the way.

def _tractor_event_blockers(te):
    """Result records tied to this exact tractor/team/event combination."""
    checks = [
        ("pulls", Pull.objects.filter(
            event_id=te.event_id, team_id=te.team_id, tractor_id=te.tractor_id).count()),
        ("durability runs", DurabilityRun.objects.filter(
            event_id=te.event_id, team_id=te.team_id, tractor_id=te.tractor_id).count()),
    ]
    return [f"{count} {label}" for label, count in checks if count]


def _event_team_blockers(event_team):
    """Result records tied to this team at this event (any tractor)."""
    event_id = event_team.event_id
    team_id = event_team.team_id
    checks = [
        ("pulls", Pull.objects.filter(event_id=event_id, team_id=team_id).count()),
        ("durability runs", DurabilityRun.objects.filter(
            event_id=event_id, team_id=team_id).count()),
        ("maneuverability runs", ManeuverabilityRun.objects.filter(
            event_id=event_id, team_id=team_id).count()),
        ("team photos", EventTeamPhoto.objects.filter(event_team=event_team).count()),
        ("awards", Award.objects.filter(event_team=event_team).count()),
        ("form responses", FormResponse.objects.filter(event_team=event_team).count()),
        ("category scores", ScoreCategoryScore.objects.filter(
            team_id=team_id, category_instance__event_id=event_id).count()),
        ("subcategory scores", ScoreSubCategoryScore.objects.filter(
            team_id=team_id, subcategory__event_id=event_id).count()),
    ]
    return [f"{count} {label}" for label, count in checks if count]


def _delete_tractor_event(te):
    """Drop a tractor's enrollment plus the tech-in scratch records under it."""
    statuses = EventTractorRuleStatus.objects.filter(event_tractor=te)
    RuleTractorMedia.objects.filter(event_tractor_rule_status__in=statuses).delete()
    statuses.delete()
    te.delete()


# ── Event picker ─────────────────────────────────────────────────────────────

@login_required
def manage_enrollment_list(request):
    """Staff-only: pick an event to manage enrollment for."""
    _staff_only(request)

    events = (
        Event.objects
        .annotate(
            team_count=Count("event_teams", distinct=True),
            tractor_count=Count("tractor_events", distinct=True),
        )
        .order_by("-event_datetime")
    )
    return render(request, "events/manage_enrollment_list.html", {
        "events": events,
        "active_page": "events",
    })


# ── POST handlers ────────────────────────────────────────────────────────────

def _add_team(request, event):
    """Enroll an existing team, or create the team first when asked."""
    if request.POST.get("create_new"):
        team_name = (request.POST.get("team_name") or "").strip()
        team_number = (request.POST.get("team_number") or "").strip()
        # teams.team_class_id is NOT NULL in the legacy schema, so a class is
        # required rather than optional here.
        team_class = request.POST.get("team_class") or ""
        if not team_name or not team_number or not team_class:
            messages.error(
                request, "A new team needs a name, a number, and a team class."
            )
            return
        team = Team.objects.create(
            team_name=team_name,
            team_number=team_number,
            team_abbreviation=(request.POST.get("team_abbreviation") or "").strip(),
            team_class_id=int(team_class),
        )
        messages.success(request, f"Created team {team}.")
    else:
        team_id = request.POST.get("team_id")
        if not team_id:
            messages.error(request, "Pick a team to add.")
            return
        team = get_object_or_404(Team, pk=team_id)

    _, created = EventTeam.objects.get_or_create(event=event, team=team)
    if created:
        messages.success(request, f"Added {team} to {event.event_name}.")
    else:
        messages.info(request, f"{team} is already enrolled in {event.event_name}.")


def _add_tractor(request, event):
    """Attach a tractor to an already-enrolled team."""
    event_team = get_object_or_404(
        EventTeam, pk=request.POST.get("event_team_id"), event=event
    )
    team = event_team.team

    if request.POST.get("create_new"):
        tractor_name = (request.POST.get("tractor_name") or "").strip()
        if not tractor_name:
            messages.error(request, "A new tractor needs a name.")
            return
        year = request.POST.get("year") or ""
        if not year.isdigit():
            messages.error(request, "A new tractor needs a numeric year.")
            return
        tractor = Tractor.objects.create(
            tractor_name=tractor_name,
            year=int(year),
            original_team=team,
        )
        messages.success(request, f"Created tractor {tractor}.")
    else:
        tractor_id = request.POST.get("tractor_id")
        if not tractor_id:
            messages.error(request, "Pick a tractor to add.")
            return
        tractor = get_object_or_404(Tractor, pk=tractor_id)

    _, created = TractorEvent.objects.get_or_create(
        event=event, team=team, tractor=tractor
    )
    if created:
        messages.success(request, f"Added {tractor} for {team}.")
    else:
        messages.info(request, f"{tractor} is already entered for {team}.")


def _remove_team(request, event):
    event_team = get_object_or_404(
        EventTeam, pk=request.POST.get("event_team_id"), event=event
    )
    blockers = _event_team_blockers(event_team)
    if blockers:
        messages.error(
            request,
            f"Can't remove {event_team.team} — {', '.join(blockers)} "
            f"reference this entry. Delete those first.",
        )
        return

    team = event_team.team
    with transaction.atomic():
        for te in TractorEvent.objects.filter(event=event, team=team):
            _delete_tractor_event(te)
        event_team.delete()
    messages.success(request, f"Removed {team} from {event.event_name}.")


def _remove_tractor(request, event):
    te = get_object_or_404(
        TractorEvent, pk=request.POST.get("tractor_event_id"), event=event
    )
    blockers = _tractor_event_blockers(te)
    if blockers:
        messages.error(
            request,
            f"Can't remove {te.tractor} — {', '.join(blockers)} reference this "
            f"entry. Delete those first.",
        )
        return

    label = f"{te.tractor} for {te.team}"
    with transaction.atomic():
        _delete_tractor_event(te)
    messages.success(request, f"Removed {label}.")


POST_ACTIONS = {
    "add_team": _add_team,
    "add_tractor": _add_tractor,
    "remove_team": _remove_team,
    "remove_tractor": _remove_tractor,
}


# ── Enrollment page ──────────────────────────────────────────────────────────

@login_required
def manage_enrollment(request, event_id):
    """Staff-only: add and remove the teams and tractors entered in an event."""
    _staff_only(request)

    event = get_object_or_404(Event, pk=event_id)

    if request.method == "POST":
        handler = POST_ACTIONS.get(request.POST.get("action"))
        if handler is None:
            messages.error(request, "Unknown action.")
        else:
            handler(request, event)
        return redirect("events:manage_enrollment", event_id=event_id)

    event_teams = list(
        EventTeam.objects
        .select_related("team__team_class")
        .filter(event=event)
        .order_by("team__team_class__name", "team__team_name")
    )

    tractor_events_by_team = {}
    for te in (
        TractorEvent.objects
        .select_related("tractor")
        .filter(event=event)
        .order_by("tractor__year", "tractor__tractor_name")
    ):
        tractor_events_by_team.setdefault(te.team_id, []).append(te)

    rows = [
        {
            "event_team": et,
            "team": et.team,
            "tractor_events": tractor_events_by_team.get(et.team_id, []),
        }
        for et in event_teams
    ]

    enrolled_team_ids = {et.team_id for et in event_teams}
    available_teams = (
        Team.objects
        .select_related("team_class")
        .exclude(team_id__in=enrolled_team_ids)
        .order_by("team_name")
    )

    # Every tractor, as JSON for the per-team "existing tractor" picker. The
    # picker puts the team's own tractors first, so it carries original_team_id.
    tractor_choices = []
    for t in Tractor.objects.order_by("-year", "tractor_name"):
        name = t.tractor_name or f"Tractor {t.tractor_id}"
        tractor_choices.append({
            "id": t.tractor_id,
            "team": t.original_team_id,
            "label": f"{name} ({t.year})" if t.year else name,
        })

    default_year = event.event_datetime.year if event.event_datetime else None

    return render(request, "events/manage_enrollment.html", {
        "event": event,
        "rows": rows,
        "available_teams": available_teams,
        "team_classes": TeamClass.objects.order_by("team_class_id"),
        "tractor_choices": tractor_choices,
        "tractor_event_count": sum(len(r["tractor_events"]) for r in rows),
        "default_year": default_year,
        "active_page": "events",
    })
