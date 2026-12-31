from django.shortcuts import render, get_object_or_404, redirect
from django.utils import timezone
from django.utils.text import slugify
from django.utils.cache import add_never_cache_headers
from django.views.decorators.cache import cache_page
from django.db.models import Prefetch, OuterRef, Subquery
from django.db.models.functions import Coalesce
from collections import OrderedDict
from collections import defaultdict
import json
import os
from pathlib import Path
from urllib.parse import urlencode
from .models import Event
from django.conf import settings
from iqs_site.storage import get_report_storage, MediaStorage
from .models import TeamClass, Team, Report, PullMedia, TeamInfo, TractorInfo, EventTeamPhoto, EventTeam, Pull, Event, Hook, PullData, PullExportJob, PullExportJobItem, Tractor, TractorEvent, TractorMedia, EditLog
from schedule.models import ScheduleItem
from django.views.decorators.http import require_POST, require_GET
from django.contrib import messages
from functools import wraps
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.core.cache import cache
from django.views.decorators.cache import cache_page
from django.db.models import Q
from django.views.decorators.csrf import csrf_exempt
from django.shortcuts import get_object_or_404, render
from .models import Team, TeamInfo
from .permissions import can_edit_team
from django.core.exceptions import PermissionDenied
from .teaminfo_utils import INFO_MAP
from django.contrib.auth.decorators import login_required
from django.http import Http404
from .forms import TeamProfileEditForm
from django.db.models import OuterRef, Subquery, Case, When, Value, IntegerField
from django.urls import reverse


from .run_videos import run_videos, team_run_videos
from .models import DurabilityRun, DurabilityData, ManeuverabilityRun, PerformanceEventMedia, ScoreSheetSubmission
from .models import ScoreCategoryInstance, ScoreCategoryScore, ScoreSubCategoryScore, ScoreSubCategoryInstance, ScoreCategory
from .models import Tractor, TractorInfo
from .forms import TractorProfileEditForm
from .permissions import can_edit_tractor, editable_team_ids
from .tractorinfo_utils import TRACTOR_INFO_MAP
from .photos import LARGE_WIDTH, photo_url
from .tasks import generate_pull_export_zip

ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp"}
ALLOWED_SCORE_SHEET_EXTENSIONS = {"pdf", "png", "jpg", "jpeg"}
ALLOWED_STEP_EXTENSIONS = {"step", "stp"}


def _extract_pull_export_filters(data):
    return {
        "event_name": (data.get("event_name") or "").strip(),
        "team": (data.get("team") or "").strip(),
        "hook": (data.get("hook") or "").strip(),
        "tractor": (data.get("tractor") or "").strip(),
    }


def _build_pull_export_queryset(filters):
    pulls = (
        Pull.objects
        .select_related("event", "team", "hook", "tractor")
        .all()
    )

    if filters["event_name"]:
        pulls = pulls.filter(event__event_name__icontains=filters["event_name"])

    if filters["team"]:
        team_q = filters["team"]
        pulls = pulls.filter(
            Q(team__team_name__icontains=team_q) |
            Q(team__team_number__iexact=team_q)
        )

    if filters["hook"]:
        pulls = pulls.filter(hook__hook_name__icontains=filters["hook"])

    if filters["tractor"]:
        pulls = pulls.filter(tractor__tractor_name__icontains=filters["tractor"])

    return pulls.order_by("-event__event_datetime", "team__team_name", "pull_id")


def _pull_export_jobs_for_user(user):
    return (
        PullExportJob.objects
        .filter(user=user)
        .order_by("-created_at")
    )


def _build_pull_export_redirect(filters, job_id=None):
    params = {k: v for k, v in filters.items() if v}
    if job_id is not None:
        params["job"] = str(job_id)

    if not params:
        return reverse("events:pull_export")

    return f"{reverse('events:pull_export')}?{urlencode(params)}"

#@cache_page(300)  # 300 seconds = 5 minutes
@cache_page(300)  # 300 seconds = 5 minutes
def landing(request):
    now = timezone.now()  # timezone-aware; Django prefers this
    

    next_event = (
        Event.objects
        .filter(event_datetime__isnull=False)
        .filter(event_datetime__gte=now)
        .order_by("event_datetime")
        .prefetch_related("event_teams", "event_teams__team")  # rough equivalent of selectinload
        .first()
    )

    active_event=(
        Event.objects
        .filter(event_active=True)
        .first()
    )

    slideshow_photos = list(
        EventTeamPhoto.objects
        .filter(approved=True)
        .select_related("event_team__team", "event_team__event")
        .order_by("?")[:10]
    )
    slideshow_data = [
        {
            "src": photo_url(p.photo_path, LARGE_WIDTH),
            "caption": p.caption or "",
            "team": p.event_team.team.team_name if p.event_team and p.event_team.team else "",
            "event": p.event_team.event.event_name if p.event_team and p.event_team.event else "",
        }
        for p in slideshow_photos
    ]

    # Approved photos used to build the tiled background collage on the home
    # page (rendered behind a dark overlay). Just the paths — thumbnails are
    # generated lazily in the template via sorl-thumbnail.
    background_photos = list(
        EventTeamPhoto.objects
        .filter(approved=True)
        .order_by("?")
        .values_list("photo_path", flat=True)[:30]
    )

    return render(request, "landing.html", {
        "next_event": next_event,
        "active_event": active_event,
        "active_page": "landing",
        "slideshow_photos": slideshow_data,
        "background_photos": background_photos,
    })


@cache_page(300)
def event_list(request):
    events = (
        Event.objects
        .all()
        .prefetch_related("event_teams__team")  # adjust related_name as needed
        .order_by("-event_datetime")
        .filter(enabled=True)
    )

    # first 2 classes – matches your original “first 2 team classes” behavior
    top_classes = list(TeamClass.objects.all()[:2])

    for event in events:
        # assuming `event_teams` is the related_name on EventTeam
        event_teams = list(event.event_teams.all())
        
        class_leaderboards = []
        for tc in top_classes:
            # filter all teams for this event in this class
            entries = [et for et in event_teams if et.team.team_class_id == tc.team_class_id]

            # sort by total_score descending (treat None as 0)
            entries.sort(key=lambda et: et.total_score or 0, reverse=True)

            if entries:
                class_leaderboards.append({
                    "team_class": tc,
                    "entries": entries[:3],  # top 3
                })

        event.class_leaderboards = class_leaderboards

    context = {
        "events": events,
        "top_classes": top_classes,
        "active_page": "events",
    }
    return render(request, "events/event_list.html", context)

@cache_page(300)
def team_list(request):
    logo_subq = TeamInfo.objects.filter(
        team_id=OuterRef("team_id"),
        info_type=TeamInfo.InfoTypes.LOGO,
    ).values("info")[:1]

    team_qs = Team.objects.annotate(
        logo_url=Subquery(logo_subq)
    ).order_by("team_number", "team_name")

    team_classes = (
        TeamClass.objects
        .prefetch_related(
            Prefetch("teams", queryset=team_qs)
        )
        .order_by("name")
    )

    unclassified_teams = (
        Team.objects
        .filter(team_class__isnull=True)
        .annotate(logo_url=Subquery(logo_subq))
        .order_by("team_name")
    )

    total_teams = Team.objects.count()

    context = {
        "team_classes": team_classes,
        "unclassified_teams": unclassified_teams,
        "total_teams": total_teams,
        "active_page": "teams",
    }
    return render(request, "events/teams.html", context)


def health(request):
    return HttpResponse("ok")

@cache_page(300)
def tractor_list(request):
    
    nickname_sq = TractorInfo.objects.filter(
    tractor_id=OuterRef("tractor_id"),
    info_type=TractorInfo.InfoTypes.NICKNAME,).values("info")[:1]
    tractors = list(Tractor.objects.select_related("original_team", "primary_photo").annotate(
        nickname_info=Subquery(nickname_sq),
        has_photo=Case(
            When(primary_photo__isnull=False, then=Value(0)),
            default=Value(1),
            output_field=IntegerField(),
        ),
    ).order_by("has_photo", "original_team", "-year"))
    context = {
        "tractors": tractors,
        "featured_tractors": [t for t in tractors if t.has_photo == 0],
        "archive_tractors": [t for t in tractors if t.has_photo == 1],
        "active_page": "tractors",
    }
    return render(request, "events/tractor_list.html", context)

def contribute(request):
    uploaded = request.GET.get("uploaded") == "1"
    error = request.GET.get("error")
    return render(request, "events/contribute.html", {
        "active_page": None,
        "score_sheet_uploaded": uploaded,
        "score_sheet_error": error,
    })


@csrf_exempt
@require_POST
def upload_score_sheet(request):
    file = request.FILES.get("score_sheet")
    if not file or not file.name:
        return redirect(reverse("events:contribute") + "?error=no_file")

    ext = os.path.splitext(file.name)[1].lower().lstrip(".")
    if ext not in ALLOWED_SCORE_SHEET_EXTENSIONS:
        return redirect(reverse("events:contribute") + "?error=bad_type")

    xff = request.META.get("HTTP_X_FORWARDED_FOR")
    ip = xff.split(",")[0].strip() if xff else request.META.get("REMOTE_ADDR")

    note = (request.POST.get("note") or "").strip()[:500]

    safe_name = "".join(c for c in os.path.splitext(file.name)[0] if c.isalnum() or c in ("-", "_"))
    if not safe_name:
        safe_name = "sheet"
    import uuid
    unique = uuid.uuid4().hex[:8]
    filename = f"{unique}_{safe_name}.{ext}"

    rel_path = f"score_sheets/{filename}"
    from iqs_site.storage import ReportStorage
    storage = ReportStorage()
    storage.save(rel_path, file)

    ScoreSheetSubmission.objects.create(
        file_path=rel_path,
        original_filename=file.name,
        submitted_from_ip=ip,
        note=note or None,
    )

    return redirect(reverse("events:contribute") + "?uploaded=1")


def score_sheet_list(request):
    if not (request.user.is_authenticated and request.user.is_staff):
        raise Http404()

    submissions = ScoreSheetSubmission.objects.order_by("-submitted_at")

    return render(request, "events/score_sheet_list.html", {
        "active_page": None,
        "submissions": submissions,
    })


def score_sheet_download(request, submission_id):
    if not (request.user.is_authenticated and request.user.is_staff):
        raise Http404()

    submission = get_object_or_404(ScoreSheetSubmission, pk=submission_id)

    if settings.DEBUG:
        from iqs_site.storage import ReportStorage
        storage = ReportStorage()
        with storage.open(submission.file_path, "rb") as f:
            data = f.read()
        response = HttpResponse(data, content_type="application/octet-stream")
        response["Content-Disposition"] = f'inline; filename="{submission.original_filename}"'
        return response

    response = HttpResponse(content_type="application/octet-stream")
    response["X-Accel-Redirect"] = f"/_reports/{submission.file_path}"
    response["Content-Disposition"] = f'inline; filename="{submission.original_filename}"'
    return response


@cache_page(300)
def privacy(request):
    return render(request, "events/privacy.html", {
        "active_page": None,  # or "privacy" if you want a nav link for it
        "contact_email":"asabeiqswebsite@gmail.com"
    })

@cache_page(300)
def team_detail_page(request, team_id):
    team = get_object_or_404(Team, pk=team_id)

    # All event-team rows for this team (with events preloaded)
    event_teams = (
        EventTeam.objects
        .select_related("event", "team")
        .filter(team=team)
        .order_by("-event__event_datetime")
    )

    # Photos for this team (approved only), newest first
    team_photos = (
        EventTeamPhoto.objects
        .select_related("event_team__event")
        .filter(event_team__team=team, approved=True)
        .order_by("-event_team_photo_id")
    )

    # Hero photo: first official photo from the most recent event
    hero_photo = (
        EventTeamPhoto.objects
        .select_related("event_team__event")
        .filter(event_team__team=team, approved=True, official=True)
        .order_by("-event_team__event__event_datetime", "event_team_photo_id")
        .first()
    )
    if not hero_photo and team_photos:
        hero_photo = team_photos[0]

    instagram=TeamInfo.objects.filter(team=team,info_type=TeamInfo.InfoTypes.INSTAGRAM).first()
    facebook=TeamInfo.objects.filter(team=team,info_type=TeamInfo.InfoTypes.FACEBOOK).first()
    linkedin=TeamInfo.objects.filter(team=team,info_type=TeamInfo.InfoTypes.LINKEDIN).first()
    bio=TeamInfo.objects.filter(team=team,info_type=TeamInfo.InfoTypes.BIO).first()
    website=TeamInfo.objects.filter(team=team,info_type=TeamInfo.InfoTypes.WEBSITE).first()
    youtube=TeamInfo.objects.filter(team=team,info_type=TeamInfo.InfoTypes.YOUTUBE).first()
    nickname=TeamInfo.objects.filter(team=team,info_type=TeamInfo.InfoTypes.NICKNAME).first()

    # Build chart data from event_teams that have scores
    labels = []
    scores = []
    for et in event_teams:
        if et.total_score is not None and et.event:
            # Label: event name (you could also add date here)
            labels.append(et.event.event_name)
            scores.append(et.total_score)
    
    from awards.models import Award as TeamAward
    _official_photo = EventTeamPhoto.objects.filter(
        event_team=OuterRef('event_team'), official=True, approved=True
    ).order_by('event_team_photo_id').values('photo_path')[:1]
    _any_photo = EventTeamPhoto.objects.filter(
        event_team=OuterRef('event_team'), approved=True
    ).order_by('event_team_photo_id').values('photo_path')[:1]
    team_awards = (
        TeamAward.objects
        .select_related('award_type__team_class', 'event_team__event')
        .filter(event_team__team=team)
        .annotate(team_photo_path=Coalesce(Subquery(_official_photo), Subquery(_any_photo)))
        .order_by('-event_team__event__event_datetime', 'display_order')
    )
    first_place_count = team_awards.filter(placement=1).count()

    team_tractors = (
        team.tractors
        .select_related("primary_photo")
        .distinct()
        .order_by("-year")
    )

    context = {
        "team_tractors": team_tractors,
        "first_place_count": first_place_count,
        "team": team,
        "event_teams": event_teams,
        "team_photos": team_photos,
        "hero_photo": hero_photo,
        "chart_labels": labels,
        "chart_scores": scores,
        "chart_labels_json": json.dumps(labels),
        "chart_scores_json": json.dumps(scores),
        "active_page": "teams",
        "instagram":instagram,
        "facebook":facebook,
        "linkedin":linkedin,
        "bio":bio,
        "youtube":youtube,
        "website":website,
        "nickname":nickname,
        "team_awards": team_awards,
        "run_videos": team_run_videos(team, limit=6),
    }

    return render(request, "events/team_detail.html", context)

def team_name_redirect(request, team_name):
    teams = Team.objects.all()
    team = next((t for t in teams if slugify(t.team_name) == slugify(team_name)), None)
    if team is None:
        raise Http404
    return redirect("events:team_detail", team_id=team.team_id)

@cache_page(300)
def team_event_detail(request, event_id, team_id):
    team = get_object_or_404(Team, pk=team_id)
    event = get_object_or_404(Event, pk=event_id)

    event_team = (
        EventTeam.objects
        .select_related("event", "team")
        .filter(event=event, team=team)
        .first()
    )

    # Top 3 standings for this event, filtered to the same class as this team
    top3 = (
        EventTeam.objects
        .select_related("team")
        .filter(event=event, team__team_class=team.team_class)
        .order_by("-total_score")[:3]
    )
    team_in_top3 = any(et.team_id == team.team_id for et in top3)

    # Best pull overall in this event
    best_pull_overall = (
        Pull.objects
        .select_related("team", "hook")
        .filter(event=event, final_distance__isnull=False)
        .order_by("-final_distance")
        .first()
    )

    # Pulls for this team in this event
    pulls = (
        Pull.objects
        .select_related("hook")
        .filter(event=event, team=team)
        .order_by("hook__hook_name", "pull_id")
    )

    durability_runs = (
        DurabilityRun.objects
        .select_related("tractor", "event")
        .filter(event=event, team=team)
        .order_by("run_order")
    )

    maneuverability_runs = (
        ManeuverabilityRun.objects
        .select_related("event")
        .filter(event=event, team=team)
        .order_by("run_order")
    )
    
    schedule_items=(
        ScheduleItem.objects
        .select_related("type")
        .filter(event=event,team=team)
        .order_by("datetime"))
    
    reports=(
        Report.objects.
        filter(event_team=event_team,released=True).
        order_by("report_type")
    )

    # Chart data: labels = hook name / id, distances = final_distance (0 if None)
    chart_labels = []
    chart_distances = []
    for p in pulls:
        if p.hook and p.hook.hook_name:
            label = p.hook.hook_name
        else:
            label = f"Hook {p.hook_id}"
        chart_labels.append(label)
        chart_distances.append(p.final_distance or 0)

    # Event photos (approved only if you want)
    if event_team:
        event_photos = (
            EventTeamPhoto.objects
            .filter(event_team=event_team, approved=True)
            .order_by("event_team_photo_id")
        )
    else:
        event_photos = []

    # Hero photo: first official photo, fallback to first photo
    hero_photo = None
    if event_photos:
        hero_photo = next((p for p in event_photos if p.official), None)
        if not hero_photo:
            hero_photo = event_photos[0] if event_photos else None

    from awards.models import Award as TeamAward
    event_awards = []
    if event_team:
        _official_photo = EventTeamPhoto.objects.filter(
            event_team=OuterRef('event_team'), official=True, approved=True
        ).order_by('event_team_photo_id').values('photo_path')[:1]
        _any_photo = EventTeamPhoto.objects.filter(
            event_team=OuterRef('event_team'), approved=True
        ).order_by('event_team_photo_id').values('photo_path')[:1]
        event_awards = list(
            TeamAward.objects
            .select_related('award_type__team_class')
            .filter(event_team=event_team)
            .annotate(team_photo_path=Coalesce(Subquery(_official_photo), Subquery(_any_photo)))
            .order_by('display_order')
        )

    # Score breakdown — only shown when scores are publicly released
    score_breakdown = {}
    if event.scores_released:
        cat_scores = (
            ScoreCategoryScore.objects
            .select_related("category_instance__score_category")
            .filter(category_instance__event=event, team=team)
            .order_by("category_instance__display_order")
        )
        sub_scores = (
            ScoreSubCategoryScore.objects
            .select_related("subcategory__score_subcategory", "subcategory__category_instance")
            .filter(subcategory__event=event, team=team)
            .order_by(
                "subcategory__category_instance__display_order",
                "subcategory__score_subcategory__subcategory_name",
            )
        )
        for cs in cat_scores:
            score_breakdown[cs.category_instance_id] = {"cat": cs, "subs": []}
        for ss in sub_scores:
            cat_id = ss.subcategory.category_instance_id
            if cat_id in score_breakdown:
                score_breakdown[cat_id]["subs"].append(ss)

    # This team's own furthest pull in the event (for delta vs. event-best)
    team_pull_distances = [p.final_distance for p in pulls if p.final_distance is not None]
    team_best_pull = max(team_pull_distances) if team_pull_distances else None

    total_max_points = None
    if score_breakdown:
        total_max_points = sum(
            data["cat"].category_instance.max_points for data in score_breakdown.values()
        )

    context = {
        "team": team,
        "event": event,
        "event_team": event_team,
        "top3": top3,
        "team_in_top3": team_in_top3,
        "best_pull_overall": best_pull_overall,
        "team_best_pull": team_best_pull,
        "pulls": pulls,
        "durability_runs": durability_runs,
        "maneuverability_runs": maneuverability_runs,
        "run_videos": team_run_videos(team, event),
        "chart_labels_json": json.dumps(chart_labels),
        "chart_distances_json": json.dumps(chart_distances),
        "event_photos": event_photos,
        "hero_photo": hero_photo,
        "active_page": "events",
        "schedule_items":schedule_items,
        "reports":reports,
        "can_edit": request.user.is_authenticated and can_edit_team(request.user, team),
        "event_awards": event_awards,
        "score_breakdown": score_breakdown,
        "total_max_points": total_max_points,
    }
    return render(request, "events/team_event_detail.html", context)


def allowed_file(filename: str) -> bool:
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


@cache_page(300)
def event_scores(request, event_id):
    event = get_object_or_404(Event, pk=event_id)
    if not event.scores_released and not request.user.is_staff:
        raise Http404
    team_class_id = request.GET.get("class")

    event_teams_qs = (
        EventTeam.objects
        .select_related("team", "team__team_class")
        .filter(event=event)
        .order_by("team__team_class__name", "-total_score")
    )
    if team_class_id:
        event_teams_qs = event_teams_qs.filter(team__team_class_id=team_class_id)

    event_teams = list(event_teams_qs)

    cat_instances = list(
        ScoreCategoryInstance.objects
        .select_related("score_category")
        .filter(event=event, released=True)
        .order_by("display_order")
    )

    team_ids = [et.team_id for et in event_teams]
    cat_scores = ScoreCategoryScore.objects.filter(
        category_instance__event=event,
        category_instance__released=True,
        team_id__in=team_ids,
    )
    # {team_id: {cat_instance_id: score}}
    score_matrix = defaultdict(dict)
    for cs in cat_scores:
        score_matrix[cs.team_id][cs.category_instance_id] = cs.score

    classes = (
        TeamClass.objects
        .filter(teams__event_teams__event=event)
        .distinct()
        .order_by("name")
    )

    context = {
        "event": event,
        "event_teams": event_teams,
        "cat_instances": cat_instances,
        "score_matrix": dict(score_matrix),
        "classes": classes,
        "selected_class": team_class_id,
        "active_page": "events",
    }
    return render(request, "events/event_scores.html", context)


@cache_page(300)
def event_category_breakdown(request, event_id, category_id):
    event = get_object_or_404(Event, pk=event_id)
    if not event.scores_released and not request.user.is_staff:
        raise Http404

    cat_instance = get_object_or_404(
        ScoreCategoryInstance.objects.select_related("score_category"),
        event=event,
        score_category_id=category_id,
        released=True,
    )

    team_class_id = request.GET.get("class")

    event_teams_qs = (
        EventTeam.objects
        .select_related("team", "team__team_class")
        .filter(event=event)
    )
    if team_class_id:
        event_teams_qs = event_teams_qs.filter(team__team_class_id=team_class_id)

    # Order by category score desc
    cat_scores_qs = ScoreCategoryScore.objects.filter(
        category_instance=cat_instance
    ).values("team_id", "score")
    cat_score_map = {row["team_id"]: row["score"] for row in cat_scores_qs}

    event_teams = sorted(
        list(event_teams_qs),
        key=lambda et: cat_score_map.get(et.team_id) or 0,
        reverse=True,
    )

    sub_instances = list(
        ScoreSubCategoryInstance.objects
        .select_related("score_subcategory")
        .filter(category_instance=cat_instance, released=True)
        .order_by("score_subcategory__subcategory_name")
    )

    team_ids = [et.team_id for et in event_teams]
    sub_scores_qs = ScoreSubCategoryScore.objects.filter(
        subcategory__category_instance=cat_instance,
        subcategory__released=True,
        team_id__in=team_ids,
    )
    # {team_id: {sub_inst_id: score}}
    sub_matrix = defaultdict(dict)
    for ss in sub_scores_qs:
        sub_matrix[ss.team_id][ss.subcategory_id] = ss.score

    classes = (
        TeamClass.objects
        .filter(teams__event_teams__event=event)
        .distinct()
        .order_by("name")
    )

    context = {
        "event": event,
        "cat_instance": cat_instance,
        "event_teams": event_teams,
        "sub_instances": sub_instances,
        "cat_score_map": cat_score_map,
        "sub_matrix": dict(sub_matrix),
        "classes": classes,
        "selected_class": team_class_id,
        "active_page": "events",
    }
    return render(request, "events/event_category_breakdown.html", context)


@cache_page(300)
def team_score_history(request, team_id):
    team = get_object_or_404(Team, pk=team_id)

    events = list(
        Event.objects
        .filter(event_teams__team=team, scores_released=True)
        .order_by("event_datetime")
        .distinct()
    )

    if not events:
        return render(request, "events/team_score_history.html", {
            "team": team,
            "events": [],
            "cat_instances_by_event": {},
            "score_matrix": {},
            "total_scores": {},
            "active_page": "events",
        })

    # All category instances across these events (released only)
    cat_instances_qs = (
        ScoreCategoryInstance.objects
        .select_related("score_category")
        .filter(event__in=events, released=True)
        .order_by("display_order")
    )
    # {event_id: [cat_instances]}
    cat_instances_by_event = defaultdict(list)
    all_cat_instances = list(cat_instances_qs)
    for ci in all_cat_instances:
        cat_instances_by_event[ci.event_id].append(ci)

    # Distinct categories across all events (for column headers)
    seen = {}
    all_categories = []
    for ci in all_cat_instances:
        cid = ci.score_category_id
        if cid not in seen:
            seen[cid] = ci.score_category
            all_categories.append(ci.score_category)

    # Category scores: {event_id: {category_id: score}}
    cat_scores_qs = ScoreCategoryScore.objects.filter(
        team=team,
        category_instance__event__in=events,
        category_instance__released=True,
    ).select_related("category_instance__score_category")
    score_matrix = defaultdict(dict)
    for cs in cat_scores_qs:
        score_matrix[cs.category_instance.event_id][cs.category_instance.score_category_id] = cs.score

    # Total scores per event
    total_scores = {
        et.event_id: et.total_score
        for et in EventTeam.objects.filter(team=team, event__in=events)
    }

    context = {
        "team": team,
        "events": events,
        "all_categories": all_categories,
        "cat_instances_by_event": dict(cat_instances_by_event),
        "score_matrix": dict(score_matrix),
        "total_scores": total_scores,
        "active_page": "events",
    }
    return render(request, "events/team_score_history.html", context)


@cache_page(300)
def category_leaderboard(request, category_id):
    category = get_object_or_404(ScoreCategory, pk=category_id)

    released_filter = Q(event__scores_released=True)
    if request.user.is_staff:
        released_filter = Q()

    cat_instances = list(
        ScoreCategoryInstance.objects
        .select_related("event")
        .filter(released_filter, score_category=category, released=True)
        .order_by("-event__event_datetime")
    )

    if not cat_instances:
        return render(request, "events/category_leaderboard.html", {
            "category": category,
            "cat_instances": [],
            "rows": [],
            "active_page": "events",
        })

    # All scores for these instances
    cat_scores_qs = (
        ScoreCategoryScore.objects
        .select_related("team", "category_instance__event")
        .filter(category_instance__in=cat_instances)
        .order_by("category_instance__event__event_datetime")
    )

    # {cat_instance_id: [scores sorted by score desc]}
    scores_by_instance = defaultdict(list)
    for cs in cat_scores_qs:
        scores_by_instance[cs.category_instance_id].append(cs)
    for lst in scores_by_instance.values():
        lst.sort(key=lambda x: x.score or 0, reverse=True)

    # Per-team normalized average across all events
    # {team_id: {"team": team, "scores": {cat_instance_id: score}, "avg_pct": float}}
    team_data = {}
    for cs in cat_scores_qs:
        tid = cs.team_id
        if tid not in team_data:
            team_data[tid] = {"team": cs.team, "scores": {}, "total_pct": 0.0, "count": 0}
        pct = (cs.score / cs.category_instance.max_points * 100) if cs.category_instance.max_points and cs.score is not None else None
        team_data[tid]["scores"][cs.category_instance_id] = {"score": cs.score, "pct": pct}
        if pct is not None:
            team_data[tid]["total_pct"] += pct
            team_data[tid]["count"] += 1

    for td in team_data.values():
        td["avg_pct"] = td["total_pct"] / td["count"] if td["count"] else 0

    rows = sorted(team_data.values(), key=lambda x: x["avg_pct"], reverse=True)

    context = {
        "category": category,
        "cat_instances": cat_instances,
        "scores_by_instance": dict(scores_by_instance),
        "rows": rows,
        "active_page": "events",
    }
    return render(request, "events/category_leaderboard.html", context)


@csrf_exempt
@require_POST
def upload_team_photo(request, event_id, team_id):
    print("Uploaded Photo")
    # Look up event & team so we can 404 nicely if bad IDs
    event = get_object_or_404(Event, pk=event_id)
    team = get_object_or_404(Team, pk=team_id)
    approved = can_edit_team(request.user, team)

    # Find EventTeam record
    event_team = (
        EventTeam.objects
        .filter(event=event, team=team)
        .first()
    )
    if event_team is None:
        # No matching EventTeam row
        return redirect("events:team_event_detail", event_id=event_id, team_id=team_id)

    # Check file presence
    file = request.FILES.get("photo")
    if not file or not file.name:
        return redirect("events:team_event_detail", event_id=event_id, team_id=team_id)

    # Client IP (respect X-Forwarded-For like in your Flask version)
    xff = request.META.get("HTTP_X_FORWARDED_FOR")
    if xff:
        ip = xff.split(",")[0].strip()
    else:
        ip = request.META.get("REMOTE_ADDR")

    filename = file.name

    if not allowed_file(filename):
        # Bad extension – just bounce back for now
        return redirect("events:team_event_detail", event_id=event_id, team_id=team_id)

    # Sanitize filename a bit
    name_root, ext = os.path.splitext(filename)
    ext = ext.lower()

    # Optionally prefix with event/team to reduce collisions
    safe_root = "".join(c for c in name_root if c.isalnum() or c in ("-", "_"))
    if not safe_root:
        safe_root = "photo"

    filename = f"event{event_id}_team{team_id}_{safe_root}{ext}"

    # Store in the iqs-media bucket under photos/<filename> and save
    # "photos/<filename>" in photo_path so /media/{{ photo_path }} serves it.
    storage = MediaStorage()
    storage.save(f"photos/{filename}", file)
    # Path relative to /media (iqs-media bucket)
    rel_path = f"photos/{filename}"

    # Create DB row; approved=False so you can moderate later if you want
    EventTeamPhoto.objects.create(
        event_team=event_team,
        photo_path=rel_path,
        submitted_from_ip=ip,
        approved=approved,
    )

    return redirect("events:team_event_detail", event_id=event_id, team_id=team_id)

@cache_page(300)
def event_detail(request, event_id):
    event = get_object_or_404(
        Event.objects.select_related(),  # tweak as needed
        pk=event_id,
    )

    # Event teams with team + class info, sorted by total_score desc
    event_teams = list(
        event.event_teams.select_related("team__team_class").all()
    )
    event_teams.sort(key=lambda et: et.total_score or 0, reverse=True)

    # rankings_by_class: { "Comp A": [EventTeam, ...], "Comp B": [...] }
    rankings_by_class = OrderedDict()
    rankings_by_class["A Team"]=[]

    for et in event_teams:
        team_class = getattr(et.team, "team_class", None)
        class_name = team_class.name if team_class else "Unclassified"
        rankings_by_class.setdefault(class_name, []).append(et)

    # Hooks + pulls (sorted by final_distance desc)
    hooks_qs = (
        event.hooks
        .prefetch_related("pulls__team")
        .all()
    )

    schedule_items=(ScheduleItem.objects
                    .filter(event=event)
                    .order_by("datetime")
                    .filter(type=5)
    )

    event_hooks = []
    for hook in hooks_qs:
        pulls = list(hook.pulls.all())
        pulls.sort(key=lambda p: p.final_distance or 0, reverse=True)
        hook.pull_entries = pulls
        hook.best_pull = pulls[0] if pulls else None
        event_hooks.append(hook)

    durability_runs = (
        DurabilityRun.objects
        .filter(event=event)
        .select_related("team", "tractor")
        .order_by("-total_laps", "run_order")
    )

    maneuverability_runs = (
        ManeuverabilityRun.objects
        .filter(event=event)
        .select_related("team")
        .order_by("run_order")
    )

    context = {
        "event": event,
        "event_teams": event_teams,
        "rankings_by_class": rankings_by_class,
        "event_hooks": event_hooks,
        "durability_runs": durability_runs,
        "maneuverability_runs": maneuverability_runs,
        "active_page": "events",
        "schedule_items":schedule_items,
    }
    return render(request, "events/event_detail.html", context)

def _keep_fresh(response, run, has_data):
    """Don't cache a run's page while its chart may still be on its way."""
    if not has_data and run.event and run.event.event_active:
        add_never_cache_headers(response)
    return response


@cache_page(300)
def pull_detail(request, pull_id):
    pull = (
        Pull.objects
        .select_related("team", "event")
        .get(pk=pull_id)
    )

    # PullData rows for this pull, ordered by distance (or whatever you used before)
    data_qs = (
        PullData.objects
        .filter(pull=pull)
        .order_by("distance")   # adjust if you had a different order
    )

    distances = []
    speeds = []
    forces = []

    for row in data_qs:
        # guard against None
        if row.distance is None or row.speed is None or row.chain_force is None:
            continue
        distances.append(float(row.distance))
        speeds.append(float(row.speed))
        forces.append(float(row.chain_force))

    has_data = bool(distances) and bool(speeds) and bool(forces)

    pull_name=pull.team.team_abbreviation+" " + pull.hook.hook_name
    #media=PullMedia.objects.filter(pull_media_type=PullMedia.types.YOUTUBE_VIDEO)
    #print(media)
    yt_vids = PerformanceEventMedia.objects.filter(
        performance_event_type=PerformanceEventMedia.EventTypes.PULL,
        performance_event_id=pull.pull_id,
        media_type=PerformanceEventMedia.MediaTypes.YOUTUBE_VIDEO,
    )
    if not yt_vids.exists():
        yt_vids = pull.pull_media.all().filter(pull_media_type=PullMedia.types.YOUTUBE_VIDEO)

    photos = PerformanceEventMedia.objects.filter(
        performance_event_type=PerformanceEventMedia.EventTypes.PULL,
        performance_event_id=pull.pull_id,
        media_type=PerformanceEventMedia.MediaTypes.IMAGE,
        approved=True,
    ).order_by("-created_at")

    can_upload = can_edit_team(request.user, pull.team) if request.user.is_authenticated else False

    context = {
        "yt_embed":yt_vids,
        "pull_name":pull_name,
        "pull": pull,
        "run_videos": run_videos(pull),
        "has_data": has_data,
        "distances_json": json.dumps(distances),
        "speeds_json": json.dumps(speeds),
        "forces_json": json.dumps(forces),
        "photos": photos,
        "can_upload": can_upload,
        "active_page": "events",
    }

    return _keep_fresh(render(request, "events/pull_detail.html", context), pull, has_data)

@cache_page(300)
def durability_run_detail(request, run_id: int):
    durability_run = (
        DurabilityRun.objects
        .select_related("team", "event", "tractor")
        .get(pk=run_id)
    )

    data_qs = (
        DurabilityData.objects
        .filter(durability_run=durability_run)
        .order_by("durability_data_id")
        .only("durability_data_id", "speed", "pressure", "power")
    )

    rows = list(data_qs)

    x_values = []
    speeds = []
    pressures = []
    powers = []

    for idx, row in enumerate(rows):
        if row.speed is None or row.pressure is None or row.power is None:
            continue
        x_values.append(float(idx))
        speeds.append(float(row.speed))
        pressures.append(float(row.pressure))
        powers.append(float(row.power))

    total_points = len(x_values)
    max_points = 5000
    sampled = False

    if total_points > max_points and max_points > 0:
        step = (total_points // max_points) + 1
        x_values = x_values[::step]
        speeds = speeds[::step]
        pressures = pressures[::step]
        powers = powers[::step]
        sampled = True

    has_data = bool(x_values) and bool(speeds) and bool(pressures) and bool(powers)
    table_rows = list(zip(x_values, speeds, pressures, powers))

    yt_vids = PerformanceEventMedia.objects.filter(
        performance_event_type=PerformanceEventMedia.EventTypes.DURABILITY,
        performance_event_id=durability_run.durability_run_id,
        media_type=PerformanceEventMedia.MediaTypes.YOUTUBE_VIDEO,
    )

    photos = PerformanceEventMedia.objects.filter(
        performance_event_type=PerformanceEventMedia.EventTypes.DURABILITY,
        performance_event_id=durability_run.durability_run_id,
        media_type=PerformanceEventMedia.MediaTypes.IMAGE,
        approved=True,
    ).order_by("-created_at")

    can_upload = can_edit_team(request.user, durability_run.team) if request.user.is_authenticated else False

    context = {
        "durability_run": durability_run,
        "run_videos": run_videos(durability_run),
        "yt_embed": yt_vids,
        "has_data": has_data,
        "sampled": sampled,
        "total_points": total_points,
        "shown_points": len(x_values),
        "x_label": "Sample #",
        "x_values_json": json.dumps(x_values),
        "speeds_json": json.dumps(speeds),
        "pressures_json": json.dumps(pressures),
        "powers_json": json.dumps(powers),
        "table_rows": table_rows,
        "photos": photos,
        "can_upload": can_upload,
        "active_page": "events",
    }

    return _keep_fresh(render(request, "events/durability_run_detail.html", context),
                       durability_run, has_data)

@cache_page(300)
def maneuverability_run_detail(request, run_id: int):
    maneuverability_run = (
        ManeuverabilityRun.objects
        .select_related("team", "event")
        .get(pk=run_id)
    )

    yt_vids = PerformanceEventMedia.objects.filter(
        performance_event_type=PerformanceEventMedia.EventTypes.MANEUVERABILITY,
        performance_event_id=maneuverability_run.maneuverability_run_id,
        media_type=PerformanceEventMedia.MediaTypes.YOUTUBE_VIDEO,
    )

    photos = PerformanceEventMedia.objects.filter(
        performance_event_type=PerformanceEventMedia.EventTypes.MANEUVERABILITY,
        performance_event_id=maneuverability_run.maneuverability_run_id,
        media_type=PerformanceEventMedia.MediaTypes.IMAGE,
        approved=True,
    ).order_by("-created_at")

    can_upload = can_edit_team(request.user, maneuverability_run.team) if request.user.is_authenticated else False

    context = {
        "maneuverability_run": maneuverability_run,
        "run_videos": run_videos(maneuverability_run),
        "yt_embed": yt_vids,
        "photos": photos,
        "can_upload": can_upload,
        "active_page": "events",
    }

    return render(request, "events/maneuverability_run_detail.html", context)

@login_required
def pull_export(request):
    if request.method == "POST":
        filters = _extract_pull_export_filters(request.POST)
        filtered_qs = _build_pull_export_queryset(filters)
        export_all = request.POST.get("export_all_filtered") == "1"

        if export_all:
            selected_pull_ids = list(filtered_qs.values_list("pull_id", flat=True))
        else:
            selected_pull_ids = []
            for raw_id in request.POST.getlist("selected_pulls"):
                try:
                    selected_pull_ids.append(int(raw_id))
                except (TypeError, ValueError):
                    continue

            if selected_pull_ids:
                valid_ids = set(
                    filtered_qs
                    .filter(pull_id__in=selected_pull_ids)
                    .values_list("pull_id", flat=True)
                )
                selected_pull_ids = [pid for pid in selected_pull_ids if pid in valid_ids]

        if not selected_pull_ids:
            messages.error(request, "Select at least one pull or use Export all filtered pulls.")
            return redirect(_build_pull_export_redirect(filters))

        now = timezone.now()
        job = PullExportJob.objects.create(
            user=request.user,
            status=PullExportJob.Statuses.QUEUED,
            filters_json=json.dumps(filters),
            total_pulls=len(selected_pull_ids),
            processed_pulls=0,
            created_at=now,
        )

        PullExportJobItem.objects.bulk_create(
            [
                PullExportJobItem(
                    pull_export_job=job,
                    pull_id=pull_id,
                )
                for pull_id in selected_pull_ids
            ],
            batch_size=1000,
        )

        async_result = generate_pull_export_zip.delay(job.pull_export_job_id)
        job.task_id = async_result.id
        job.save(update_fields=["task_id"])

        messages.success(
            request,
            f"Export job #{job.pull_export_job_id} queued for {len(selected_pull_ids)} pull(s).",
        )
        return redirect(_build_pull_export_redirect(filters, job.pull_export_job_id))

    filters = _extract_pull_export_filters(request.GET)
    pulls = _build_pull_export_queryset(filters)
    jobs = _pull_export_jobs_for_user(request.user)[:25]

    active_job = None
    active_job_status_url = None
    active_job_id_raw = request.GET.get("job")
    if active_job_id_raw:
        try:
            active_job_id = int(active_job_id_raw)
        except (TypeError, ValueError):
            active_job_id = None

        if active_job_id is not None:
            active_job = PullExportJob.objects.filter(
                pull_export_job_id=active_job_id,
                user=request.user,
            ).first()

        if active_job:
            active_job_status_url = reverse(
                "events:pull_export_job_status",
                args=[active_job.pull_export_job_id],
            )

    context = {
        "filters": filters,
        "pulls": pulls,
        "jobs": jobs,
        "active_job": active_job,
        "active_job_status_url": active_job_status_url,
        "active_page": "events",
    }
    return render(request, "events/pull_export.html", context)


@login_required
@require_GET
def pull_export_job_status(request, job_id: int):
    job = get_object_or_404(
        PullExportJob,
        pull_export_job_id=job_id,
        user=request.user,
    )

    total = job.total_pulls or 0
    processed = job.processed_pulls or 0
    if total > 0:
        percent = int((processed / total) * 100)
    else:
        percent = 100 if job.status in {
            PullExportJob.Statuses.SUCCEEDED,
            PullExportJob.Statuses.EXPIRED,
        } else 0

    payload = {
        "job_id": job.pull_export_job_id,
        "status": job.status,
        "total_pulls": total,
        "processed_pulls": processed,
        "percent": max(0, min(100, percent)),
        "download_url": job.download_url,
        "expires_at": job.expires_at.isoformat() if job.expires_at else None,
        "error_message": job.error_message,
    }
    return JsonResponse(payload)

@cache_page(300)
def tractor_detail(request, tractor_id):
    # Grab the tractor, along with its original_team and all TractorEvent rows
    tractor = get_object_or_404(
        Tractor.objects
        .select_related("original_team", "primary_photo")
        .prefetch_related(
            Prefetch(
                "tractor_events",
                queryset=TractorEvent.objects.select_related("event", "team"),
            )
        ),
        pk=tractor_id,
    )

    # All pulls for this tractor, with event/team/hook info
    pulls = (
        Pull.objects
        .filter(tractor=tractor)
        .select_related("event", "team", "hook")
        .order_by("event__event_datetime", "pull_id")
    )

    # Distinct events this tractor has appeared in (via TractorEvent / pulls)
    events = (
        Event.objects
        .filter(tractor_events__tractor=tractor)
        .distinct()
        .order_by("event_datetime")
    )

    # Distinct teams that have used this tractor
    teams = (
        Team.objects
        .filter(tractor_events__tractor=tractor)
        .distinct()
        .order_by("team_name")
    )

    # Usages table for the "Teams & Years Used" card.
    # There is no "year" field, so we derive year from event.event_datetime.year.
    tractor_events = (
        TractorEvent.objects
        .filter(tractor=tractor)
        .select_related("team", "event")
        .order_by("event__event_datetime", "team__team_name")
    )

    instagram=TractorInfo.objects.filter(tractor=tractor,info_type=TractorInfo.InfoTypes.INSTAGRAM).first()
    facebook=TractorInfo.objects.filter(tractor=tractor,info_type=TractorInfo.InfoTypes.FACEBOOK).first()
    linkedin=TractorInfo.objects.filter(tractor=tractor,info_type=TractorInfo.InfoTypes.LINKEDIN).first()
    bio=TractorInfo.objects.filter(tractor=tractor,info_type=TractorInfo.InfoTypes.BIO).first()
    website=TractorInfo.objects.filter(tractor=tractor,info_type=TractorInfo.InfoTypes.WEBSITE).first()
    youtube=TractorInfo.objects.filter(tractor=tractor,info_type=TractorInfo.InfoTypes.YOUTUBE).first()
    nickname=TractorInfo.objects.filter(tractor=tractor,info_type=TractorInfo.InfoTypes.NICKNAME).first()


    usages = []
    for te in tractor_events:
        if te.event and te.event.event_datetime:
            year = te.event.event_datetime.year
        else:
            year = None
        usages.append({
            "team": te.team,
            "event": te.event,
            "year": year,
        })

    # Photos: EventTeamPhoto -> EventTeam (event, team).
    # We want photos where the (event, team) pair matches a TractorEvent for this tractor.
    #This line does not work, it needs to specfically look for photos where this tractor was present and look for the team that it represented.
    #This presents a bug with A/X teams

    photo_filter = Q()
    for te in tractor_events:
        photo_filter |= Q(
            event_team__event=te.event,
            event_team__team=te.team,
        )

    tractor_photos = (
        EventTeamPhoto.objects
        .filter(photo_filter)
        .select_related("event_team__event","event_team__team")
        .distinct()
        .order_by("created_at")
    )

    for te in tractor_events:
        photos=EventTeamPhoto.objects.filter(event_team__event=te.event,event_team__team=te.team)

    # Get tractor-specific media (images)
    tractor_media = (
        TractorMedia.objects
        .filter(tractor=tractor, approved=True, media_type=TractorMedia.MediaTypes.IMAGE)
        .select_related("uploaded_by")
        .order_by("-created_at")
    )

    # Best pull (furthest final_distance) for the stat strip / highlight banner
    pulls_with_distance = [p for p in pulls if p.final_distance is not None]
    best_pull = max(pulls_with_distance, key=lambda p: p.final_distance, default=None)

    context = {
        "tractor": tractor,
        "pulls": pulls,
        "events": events,
        "teams": teams,
        "usages": usages,
        "tractor_photos": tractor_photos,
        "tractor_media": tractor_media,
        "active_page": "tractors",
        "nickname":nickname,
        "website":website,
        "bio":bio,
        "best_pull": best_pull,
        "pulls_count": len(pulls),
        "events_count": events.count(),
    }
    return render(request, "events/tractor_detail.html", context)

def durability_event_results(request, event_id: int):
    event = get_object_or_404(Event, event_id=event_id)

    runs = (
        DurabilityRun.objects
        .filter(event=event)
        .select_related("team", "tractor", "event")
        .order_by(
            "-total_laps",
            "run_order",
            "team__team_name",
            "tractor__tractor_name"
        )
    )

    # Optional: assign ranks only to runs with laps recorded
    ranked_rows = []
    rank = 0
    for r in runs:
        if r.total_laps is not None and r.total_laps > 0:
            rank += 1
            display_rank = rank
        else:
            display_rank = None
        ranked_rows.append((display_rank, r))

    return render(
        request,
        "events/durability_event_results.html",
        {
            "event": event,
            "ranked_rows": ranked_rows,
        },
    )

# def team_detail(request, team_id):
#     team = get_object_or_404(Team, team_id=team_id)

#     # Fetch all infos for this team once
#     infos = TeamInfo.objects.filter(team=team, info_type__in=INFO_MAP.values())
#     info_by_type = {ti.info_type: ti for ti in infos}

#     context = {
#         "team": team,
#         "can_edit": can_edit_team(request.user, team),

#         # match your template variables
#         "nickname": info_by_type.get(TeamInfo.InfoTypes.NICKNAME),
#         "bio": info_by_type.get(TeamInfo.InfoTypes.BIO),
#         "website": info_by_type.get(TeamInfo.InfoTypes.WEBSITE),
#         "instagram": info_by_type.get(TeamInfo.InfoTypes.INSTAGRAM),
#         "facebook": info_by_type.get(TeamInfo.InfoTypes.FACEBOOK),
#         "linkedin": info_by_type.get(TeamInfo.InfoTypes.LINKEDIN),
#         "youtube": info_by_type.get(TeamInfo.InfoTypes.YOUTUBE),

#         # keep your existing stuff too (event_teams, team_photos, chart_*, etc.)
#         # ...
#     }
#     return render(request, "events/team_detail.html", context)

def _initial_from_teaminfo(team):
    qs = TeamInfo.objects.filter(team=team, info_type__in=INFO_MAP.values())
    by_type = {row.info_type: row.info for row in qs}
    return {
        key: by_type.get(int(info_type), "")
        for key, info_type in INFO_MAP.items()
    }

def _resolve_field_name(info_type, info_map):
    for name, itype in info_map.items():
        if int(itype) == int(info_type):
            return name
    return str(info_type)


def _upsert_teaminfo(team, info_type, value: str, user=None):
    value = (value or "").strip()
    field_name = _resolve_field_name(info_type, INFO_MAP)

    qs = TeamInfo.objects.filter(team=team, info_type=int(info_type)).order_by("team_info_id")
    existing = qs.first()
    old_value = existing.info if existing else ""

    if value == old_value:
        return

    # If blank => delete any existing row(s) for tidiness
    if value == "":
        qs.delete()
    elif existing:
        # delete any accidental duplicates
        qs.exclude(team_info_id=existing.team_info_id).delete()
        existing.info = value
        existing.save(update_fields=["info"])
    else:
        TeamInfo.objects.create(team=team, info_type=int(info_type), info=value)

    EditLog.objects.create(
        user=user,
        entity_type="team_info",
        team=team,
        field_name=field_name,
        old_value=old_value or None,
        new_value=value or None,
    )

@login_required
def team_profile_edit(request, team_id: int):
    team = get_object_or_404(Team, team_id=team_id)

    if not can_edit_team(request.user, team):
        raise PermissionDenied

    if request.method == "POST":
        form = TeamProfileEditForm(request.POST)
        if form.is_valid():
            for field_name, info_type in INFO_MAP.items():
                _upsert_teaminfo(team, info_type, form.cleaned_data.get(field_name, ""), request.user)

            messages.success(request, "Team profile updated.")
            return redirect("events:team_detail", team.team_id)
    else:
        form = TeamProfileEditForm(initial=_initial_from_teaminfo(team))

    return render(request, "events/team_profile_edit.html", {
        "team": team,
        "form": form,
    })

def _tractor_initial(tractor):
    qs = TractorInfo.objects.filter(
        tractor=tractor,
        info_type__in=TRACTOR_INFO_MAP.values(),
    )
    by_type = {row.info_type: row.info for row in qs}
    return {k: by_type.get(int(t), "") for k, t in TRACTOR_INFO_MAP.items()}

def _tractor_upsert(tractor, info_type, value: str, user=None):
    value = (value or "").strip()
    field_name = _resolve_field_name(info_type, TRACTOR_INFO_MAP)

    qs = TractorInfo.objects.filter(tractor=tractor, info_type=int(info_type)).order_by("tractor_info_id")
    existing = qs.first()
    old_value = existing.info if existing else ""

    if value == old_value:
        return

    if value == "":
        qs.delete()
    elif existing:
        qs.exclude(tractor_info_id=existing.tractor_info_id).delete()
        existing.info = value
        existing.save(update_fields=["info"])
    else:
        TractorInfo.objects.create(tractor=tractor, info_type=int(info_type), info=value)

    EditLog.objects.create(
        user=user,
        entity_type="tractor_info",
        tractor=tractor,
        field_name=field_name,
        old_value=old_value or None,
        new_value=value or None,
    )

@login_required
def tractor_profile_edit(request, tractor_id: int):
    tractor = get_object_or_404(Tractor, tractor_id=tractor_id)

    if not can_edit_tractor(request.user, tractor):
        raise PermissionDenied  # shows your 403 template

    # Load existing photos for selection
    existing_photos = (
        TractorMedia.objects
        .filter(tractor=tractor, approved=True, media_type=TractorMedia.MediaTypes.IMAGE)
        .order_by("-created_at")
    )

    if request.method == "POST":
        form = TractorProfileEditForm(request.POST)
        if form.is_valid():
            for field_name, info_type in TRACTOR_INFO_MAP.items():
                _tractor_upsert(tractor, info_type, form.cleaned_data.get(field_name, ""), request.user)

            # Handle caption updates for existing photos
            for photo in existing_photos:
                caption_key = f"caption_{photo.media_id}"
                new_caption = request.POST.get(caption_key, "").strip()
                old_caption = photo.caption or ""
                if new_caption != old_caption:
                    photo.caption = new_caption if new_caption else None
                    photo.save()
                    EditLog.objects.create(
                        user=request.user,
                        entity_type="tractor_photo",
                        tractor=tractor,
                        field_name=f"caption (photo {photo.media_id})",
                        old_value=old_caption or None,
                        new_value=new_caption or None,
                    )

            # Handle primary photo selection
            primary_photo_id = request.POST.get("primary_photo")
            if primary_photo_id:
                old_primary = str(tractor.primary_photo.media_id) if tractor.primary_photo else "none"
                if primary_photo_id == "none":
                    tractor.primary_photo = None
                else:
                    try:
                        media = TractorMedia.objects.get(
                            media_id=int(primary_photo_id),
                            tractor=tractor,
                            approved=True,
                            media_type=TractorMedia.MediaTypes.IMAGE
                        )
                        tractor.primary_photo = media
                    except (TractorMedia.DoesNotExist, ValueError):
                        messages.error(request, "Invalid primary photo selection.")
                new_primary = str(tractor.primary_photo.media_id) if tractor.primary_photo else "none"
                if old_primary != new_primary:
                    EditLog.objects.create(
                        user=request.user,
                        entity_type="tractor_primary_photo",
                        tractor=tractor,
                        field_name="primary_photo",
                        old_value=old_primary,
                        new_value=new_primary,
                    )
                tractor.save()

            # Get client IP (used for both photo and STEP uploads)
            xff = request.META.get("HTTP_X_FORWARDED_FOR")
            ip = xff.split(",")[0].strip() if xff else request.META.get("REMOTE_ADDR")

            # Handle photo upload if present
            photo_file = request.FILES.get("photo")
            if photo_file and photo_file.name:
                approved = can_edit_tractor(request.user, tractor)

                filename = photo_file.name
                photo_caption = request.POST.get("photo_caption", "").strip()

                # Validate file extension (reuses existing allowed_file function)
                if allowed_file(filename):
                    # Sanitize filename
                    name_root, ext = os.path.splitext(filename)
                    ext = ext.lower()
                    safe_root = "".join(c for c in name_root if c.isalnum() or c in ("-", "_"))
                    if not safe_root:
                        safe_root = "photo"

                    filename = f"tractor{tractor_id}_{safe_root}{ext}"
                    storage = MediaStorage()
                    storage.save(f"photos/{filename}", photo_file)

                    # Create database record using PerformanceEventMedia pattern
                    rel_path = f"photos/{filename}"
                    TractorMedia.objects.create(
                        tractor=tractor,
                        media_type=TractorMedia.MediaTypes.IMAGE,
                        link=rel_path,
                        caption=photo_caption if photo_caption else None,
                        uploaded_by=request.user,
                        submitted_from_ip=ip,
                        approved=approved,
                    )
                    EditLog.objects.create(
                        user=request.user,
                        entity_type="tractor_photo",
                        tractor=tractor,
                        field_name="photo_upload",
                        old_value=None,
                        new_value=rel_path,
                    )
                    messages.success(request, "Photo uploaded successfully!")
                else:
                    messages.error(request, "Invalid file type. Please upload an image (png, jpg, jpeg, gif, webp).")

            # Handle STEP file upload if present
            step_file = request.FILES.get("step_file")
            if step_file and step_file.name:
                ext = step_file.name.rsplit(".", 1)[-1].lower() if "." in step_file.name else ""
                if ext in ALLOWED_STEP_EXTENSIONS:
                    safe_name = f"tractor{tractor_id}_model.{ext}"
                    storage = MediaStorage()
                    step_key = f"step_files/{safe_name}"
                    storage.save(step_key, step_file)

                    step_media = TractorMedia.objects.create(
                        tractor=tractor,
                        media_type=TractorMedia.MediaTypes.STEP_MODEL,
                        link=step_key,
                        caption="STEP model",
                        uploaded_by=request.user,
                        submitted_from_ip=ip,
                        approved=True,
                    )
                    EditLog.objects.create(
                        user=request.user,
                        entity_type="tractor_step_file",
                        tractor=tractor,
                        field_name="step_upload",
                        old_value=None,
                        new_value=step_key,
                    )
                    from .tasks import render_step_file
                    render_step_file.delay(step_media.media_id)
                    messages.success(request, "STEP file uploaded — a rendered image will appear in your photos shortly.")
                else:
                    messages.error(request, "Invalid file type. Please upload a .step or .stp file.")

            messages.success(request, "Tractor profile updated.")
            return redirect("events:tractor_detail", tractor.tractor_id)
    else:
        form = TractorProfileEditForm(initial=_tractor_initial(tractor))

    return render(request, "events/tractor_profile_edit.html", {
        "tractor": tractor,
        "form": form,
        "existing_photos": existing_photos,
    })


def _upload_performance_photo(request, team, event_type, event_id, redirect_view, redirect_arg):
    """Shared handler for uploading a photo to a performance event (pull/durability/maneuverability)."""
    if not can_edit_team(request.user, team):
        raise PermissionDenied

    photo_file = request.FILES.get("photo")
    if not photo_file or not photo_file.name:
        messages.error(request, "No photo file provided.")
        return redirect(redirect_view, redirect_arg)

    if not allowed_file(photo_file.name):
        messages.error(request, "Invalid file type. Please upload an image (png, jpg, jpeg, gif, webp).")
        return redirect(redirect_view, redirect_arg)

    approved = can_edit_team(request.user, team)

    xff = request.META.get("HTTP_X_FORWARDED_FOR")
    ip = xff.split(",")[0].strip() if xff else request.META.get("REMOTE_ADDR")

    caption = request.POST.get("photo_caption", "").strip()

    name_root, ext = os.path.splitext(photo_file.name)
    ext = ext.lower()
    safe_root = "".join(c for c in name_root if c.isalnum() or c in ("-", "_"))
    if not safe_root:
        safe_root = "photo"

    type_prefix = PerformanceEventMedia.EventTypes(event_type).label.lower()
    filename = f"{type_prefix}{event_id}_{safe_root}{ext}"
    storage = MediaStorage()
    storage.save(f"photos/{filename}", photo_file)

    PerformanceEventMedia.objects.create(
        performance_event_type=event_type,
        performance_event_id=event_id,
        media_type=PerformanceEventMedia.MediaTypes.IMAGE,
        link=f"photos/{filename}",
        caption=caption if caption else None,
        uploaded_by=request.user,
        submitted_from_ip=ip,
        approved=approved,
    )

    messages.success(request, "Photo uploaded successfully!")
    return redirect(redirect_view, redirect_arg)


@login_required
@require_POST
def upload_pull_photo(request, pull_id):
    pull = get_object_or_404(Pull.objects.select_related("team"), pk=pull_id)
    return _upload_performance_photo(
        request,
        team=pull.team,
        event_type=PerformanceEventMedia.EventTypes.PULL,
        event_id=pull.pull_id,
        redirect_view="events:pull_detail",
        redirect_arg=pull.pull_id,
    )


@login_required
@require_POST
def upload_durability_photo(request, run_id):
    run = get_object_or_404(DurabilityRun.objects.select_related("team"), pk=run_id)
    return _upload_performance_photo(
        request,
        team=run.team,
        event_type=PerformanceEventMedia.EventTypes.DURABILITY,
        event_id=run.durability_run_id,
        redirect_view="events:durability_run_detail",
        redirect_arg=run.durability_run_id,
    )


@login_required
@require_POST
def upload_maneuverability_photo(request, run_id):
    run = get_object_or_404(ManeuverabilityRun.objects.select_related("team"), pk=run_id)
    return _upload_performance_photo(
        request,
        team=run.team,
        event_type=PerformanceEventMedia.EventTypes.MANEUVERABILITY,
        event_id=run.maneuverability_run_id,
        redirect_view="events:maneuverability_run_detail",
        redirect_arg=run.maneuverability_run_id,
    )


def all_photos(request):
    """
    Compile all photos from event teams, tractors, and performance events into a single gallery.
    """
    all_photos_list = []

    # Get all approved event team photos
    event_team_photos = (
        EventTeamPhoto.objects
        .filter(approved=True)
        .select_related("event_team__event", "event_team__team")
        .order_by("-created_at")
    )

    for photo in event_team_photos:
        all_photos_list.append({
            "src": f"/media/{photo.photo_path}",
            "thumb": photo_url(photo.photo_path),
            "caption": photo.caption or "",
            "source_type": "Event Team",
            "source_name": f"{photo.event_team.team.team_name} at {photo.event_team.event.event_name}" if photo.event_team and photo.event_team.team and photo.event_team.event else "Unknown",
            "created_at": photo.created_at,
            "url": reverse("events:team_event_detail", args=[photo.event_team.event_id, photo.event_team.team_id]) if photo.event_team else None,
        })

    # Get all approved tractor media (images only)
    tractor_photos = (
        TractorMedia.objects
        .filter(approved=True, media_type=TractorMedia.MediaTypes.IMAGE)
        .select_related("tractor")
        .order_by("-created_at")
    )

    for photo in tractor_photos:
        all_photos_list.append({
            "src": f"/media/{photo.link}",
            "thumb": photo_url(photo.link),
            "caption": photo.caption or "",
            "source_type": "Tractor",
            "source_name": photo.tractor.tractor_name if photo.tractor else "Unknown Tractor",
            "created_at": photo.created_at,
            "url": reverse("events:tractor_detail", args=[photo.tractor.tractor_id]) if photo.tractor else None,
        })

    # Get all approved performance event media (images only)
    performance_photos = (
        PerformanceEventMedia.objects
        .filter(media_type=PerformanceEventMedia.MediaTypes.IMAGE)
        .order_by("media_id")
    )

    for photo in performance_photos:
        event_type_name = dict(PerformanceEventMedia.EventTypes.choices).get(photo.performance_event_type, "Unknown")
        all_photos_list.append({
            "src": f"/media/{photo.link}",
            "thumb": photo_url(photo.link),
            "caption": photo.caption or "",
            "source_type": "Performance Event",
            "source_name": f"{event_type_name} Event",
            "created_at": photo.created_at,
            "url": None,
        })

    # Sort all photos by created_at (most recent first)
    all_photos_list.sort(key=lambda x: x["created_at"] if x["created_at"] else timezone.datetime.min, reverse=True)

    context = {
        "photos": all_photos_list,
        "total_count": len(all_photos_list),
        "active_page": "photos",
    }

    return render(request, "events/photo_all.html", context)
    



# ─────────────────────────────────────────────────────────────────────────
# Centralized photo upload
#
# A single page where a logged-in user picks a photo type (tractor, team-event,
# pull, durability, maneuverability), selects the relevant target (scoped to
# teams they can edit), and uploads. Permissions are re-checked server-side
# before any record is created.
# ─────────────────────────────────────────────────────────────────────────

PHOTO_UPLOAD_TYPES = [
    ("tractor", "Tractor photo"),
    ("team_event", "Team / event photo"),
    ("pull", "Pull photo"),
    ("durability", "Durability run photo"),
    ("maneuverability", "Maneuverability run photo"),
]


def _save_uploaded_photo(photo_file, prefix):
    """Sanitize, store the image in the iqs-media bucket, return its rel path."""
    name_root, ext = os.path.splitext(photo_file.name)
    ext = ext.lower()
    safe_root = "".join(c for c in name_root if c.isalnum() or c in ("-", "_")) or "photo"
    rel_path = f"photos/{prefix}_{safe_root}{ext}"
    MediaStorage().save(rel_path, photo_file)
    return rel_path


@login_required
@require_GET
def photo_upload_targets(request):
    """
    JSON list of upload targets for a given photo type, scoped to the teams the
    current user is allowed to edit. Used to populate the dependent dropdown.
    """
    ptype = request.GET.get("type", "")
    team_ids = editable_team_ids(request.user)  # None => all teams

    # Non-admin with no team memberships has nothing to upload to.
    if team_ids is not None and not team_ids:
        return JsonResponse({"targets": []})

    def scoped(qs, field="team_id"):
        if team_ids is None:
            return qs
        return qs.filter(**{f"{field}__in": team_ids})

    targets = []

    if ptype == "tractor":
        qs = scoped(
            Tractor.objects.select_related("original_team"),
            field="original_team_id",
        ).order_by("-year", "tractor_name")
        targets = [
            {"value": t.tractor_id, "label": f"{t.display_name or t.tractor_id} ({t.year})"}
            for t in qs
        ]

    elif ptype == "team_event":
        qs = scoped(
            EventTeam.objects.select_related("event", "team")
        ).order_by("-event_id")
        targets = [
            {"value": et.event_team_id,
             "label": f"{et.team.team_name} @ {et.event.event_name}"}
            for et in qs if et.team and et.event
        ]

    elif ptype == "pull":
        qs = scoped(
            Pull.objects.select_related("team", "event").order_by("-pull_id")
        )[:500]
        targets = [
            {"value": p.pull_id,
             "label": f"Pull {p.pull_id} — {p.team.team_name}"
                      + (f" @ {p.event.event_name}" if p.event else "")}
            for p in qs
        ]

    elif ptype == "durability":
        qs = scoped(
            DurabilityRun.objects.select_related("team", "event")
            .order_by("-durability_run_id")
        )[:500]
        targets = [
            {"value": r.durability_run_id,
             "label": f"Durability #{r.durability_run_id} — {r.team.team_name}"
                      + (f" @ {r.event.event_name}" if r.event else "")}
            for r in qs
        ]

    elif ptype == "maneuverability":
        qs = scoped(
            ManeuverabilityRun.objects.select_related("team", "event")
            .order_by("-maneuverability_run_id")
        )[:500]
        targets = [
            {"value": r.maneuverability_run_id,
             "label": f"Maneuverability #{r.maneuverability_run_id} — {r.team.team_name}"
                      + (f" @ {r.event.event_name}" if r.event else "")}
            for r in qs
        ]

    else:
        return JsonResponse({"error": "Unknown photo type."}, status=400)

    return JsonResponse({"targets": targets})


def _create_photo_record(request, ptype, target_id, rel_path, caption, ip):
    """Create the right DB record for an uploaded photo. Raises PermissionDenied."""
    caption = caption or None

    if ptype == "tractor":
        tractor = get_object_or_404(Tractor, pk=target_id)
        if not can_edit_tractor(request.user, tractor):
            raise PermissionDenied
        TractorMedia.objects.create(
            tractor=tractor,
            media_type=TractorMedia.MediaTypes.IMAGE,
            link=rel_path,
            caption=caption,
            uploaded_by=request.user,
            submitted_from_ip=ip,
            approved=True,
        )
        return

    if ptype == "team_event":
        event_team = get_object_or_404(
            EventTeam.objects.select_related("team", "event"), pk=target_id
        )
        if not can_edit_team(request.user, event_team.team):
            raise PermissionDenied
        EventTeamPhoto.objects.create(
            event_team=event_team,
            photo_path=rel_path,
            caption=caption,
            submitted_from_ip=ip,
            approved=True,
        )
        return

    if ptype in ("pull", "durability", "maneuverability"):
        if ptype == "pull":
            obj = get_object_or_404(Pull.objects.select_related("team"), pk=target_id)
            team, event_type, event_id = obj.team, PerformanceEventMedia.EventTypes.PULL, obj.pull_id
        elif ptype == "durability":
            obj = get_object_or_404(DurabilityRun.objects.select_related("team"), pk=target_id)
            team, event_type, event_id = obj.team, PerformanceEventMedia.EventTypes.DURABILITY, obj.durability_run_id
        else:
            obj = get_object_or_404(ManeuverabilityRun.objects.select_related("team"), pk=target_id)
            team, event_type, event_id = obj.team, PerformanceEventMedia.EventTypes.MANEUVERABILITY, obj.maneuverability_run_id

        if not can_edit_team(request.user, team):
            raise PermissionDenied
        PerformanceEventMedia.objects.create(
            performance_event_type=event_type,
            performance_event_id=event_id,
            media_type=PerformanceEventMedia.MediaTypes.IMAGE,
            link=rel_path,
            caption=caption,
            uploaded_by=request.user,
            submitted_from_ip=ip,
            approved=True,
        )
        return

    raise Http404("Unknown photo type.")


@login_required
def photo_upload(request):
    """Centralized photo upload page (GET shows form, POST handles upload)."""
    if request.method == "POST":
        ptype = request.POST.get("photo_type", "")
        target_id = request.POST.get("target_id", "")
        caption = (request.POST.get("caption") or "").strip()
        photo_file = request.FILES.get("photo")

        valid_types = {key for key, _ in PHOTO_UPLOAD_TYPES}
        if ptype not in valid_types:
            messages.error(request, "Please choose a valid photo type.")
        elif not target_id:
            messages.error(request, "Please select what this photo is of.")
        elif not photo_file or not photo_file.name:
            messages.error(request, "Please choose a photo to upload.")
        elif not allowed_file(photo_file.name):
            messages.error(request, "Invalid file type. Use png, jpg, jpeg, gif, or webp.")
        else:
            xff = request.META.get("HTTP_X_FORWARDED_FOR")
            ip = xff.split(",")[0].strip() if xff else request.META.get("REMOTE_ADDR")

            # Build a filename prefix matching the existing per-type conventions.
            prefix = {
                "tractor": "tractor",
                "team_event": "team_event",
                "pull": "pull",
                "durability": "durability",
                "maneuverability": "maneuverability",
            }[ptype]
            rel_path = _save_uploaded_photo(photo_file, f"{prefix}{target_id}")
            _create_photo_record(request, ptype, target_id, rel_path, caption, ip)
            messages.success(request, "Photo uploaded successfully!")
            return redirect("events:photo_upload")

        return redirect("events:photo_upload")

    return render(request, "events/photo_upload.html", {
        "photo_types": PHOTO_UPLOAD_TYPES,
        "active_page": None,
    })


ALLOWED_REPORT_EXTENSIONS = {"pdf"}


def _allowed_report(filename: str) -> bool:
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_REPORT_EXTENSIONS


@login_required
def team_event_edit(request, event_id: int, team_id: int):
    event = get_object_or_404(Event, pk=event_id)
    team = get_object_or_404(Team, pk=team_id)

    if not can_edit_team(request.user, team):
        raise PermissionDenied

    event_team = EventTeam.objects.filter(event=event, team=team).first()
    if event_team is None:
        raise Http404("This team is not registered for this event.")

    existing_photos = (
        EventTeamPhoto.objects
        .filter(event_team=event_team)
        .order_by("event_team_photo_id")
    )
    existing_reports = (
        Report.objects
        .filter(event_team=event_team)
        .order_by("report_type")
    )

    if request.method == "POST":
        xff = request.META.get("HTTP_X_FORWARDED_FOR")
        ip = xff.split(",")[0].strip() if xff else request.META.get("REMOTE_ADDR")
        approved = request.user.has_perm("events.can_auto_approve_team_photos")

        # --- Photo caption updates ---
        for photo in existing_photos:
            caption_key = f"caption_{photo.event_team_photo_id}"
            new_caption = request.POST.get(caption_key, "").strip()
            old_caption = photo.caption or ""
            if new_caption != old_caption:
                photo.caption = new_caption if new_caption else None
                photo.save(update_fields=["caption"])

        # --- Photo upload ---
        photo_file = request.FILES.get("photo")
        if photo_file and photo_file.name:
            if allowed_file(photo_file.name):
                name_root, ext = os.path.splitext(photo_file.name)
                ext = ext.lower()
                safe_root = "".join(c for c in name_root if c.isalnum() or c in ("-", "_"))
                if not safe_root:
                    safe_root = "photo"
                filename = f"event{event_id}_team{team_id}_{safe_root}{ext}"
                storage = MediaStorage()
                storage.save(f"photos/{filename}", photo_file)
                EventTeamPhoto.objects.create(
                    event_team=event_team,
                    photo_path=f"photos/{filename}",
                    submitted_from_ip=ip,
                    approved=approved,
                )
                if approved:
                    messages.success(request, "Photo uploaded successfully!")
                else:
                    messages.success(request, "Photo uploaded — waiting for approval before it appears publicly.")
            else:
                messages.error(request, "Invalid file type. Please upload an image (png, jpg, jpeg, gif, webp).")

        # --- Report upload ---
        report_file = request.FILES.get("report")
        if report_file and report_file.name:
            if _allowed_report(report_file.name):
                name_root, ext = os.path.splitext(report_file.name)
                ext = ext.lower()
                safe_root = "".join(c for c in name_root if c.isalnum() or c in ("-", "_"))
                if not safe_root:
                    safe_root = "report"
                filename = f"event{event_id}_team{team_id}_{safe_root}{ext}"
                storage = get_report_storage()
                storage.save(filename, report_file)
                report_type = int(request.POST.get("report_type", 1))
                if report_type not in (1, 2, 3):
                    report_type = 1
                Report.objects.create(
                    event_team=event_team,
                    report_type=report_type,
                    report_link=filename,
                )
                messages.success(request, "Report uploaded successfully!")
            else:
                messages.error(request, "Invalid file type. Please upload a PDF.")

        return redirect("events:team_event_detail", event_id=event_id, team_id=team_id)

    return render(request, "events/team_event_edit.html", {
        "team": team,
        "event": event,
        "event_team": event_team,
        "existing_photos": existing_photos,
        "existing_reports": existing_reports,
        "active_page": "events",
    })

@csrf_exempt
@require_POST
def upload_report(request, event_id: int, team_id: int):
    # Allow internal scripts via token, otherwise require a logged-in team editor.
    internal_token = getattr(settings, "INTERNAL_REPORT_TOKEN", "")
    is_internal = internal_token and request.headers.get("X-Internal-Token") == internal_token

    if not is_internal:
        if not request.user.is_authenticated:
            from django.contrib.auth.views import redirect_to_login
            return redirect_to_login(request.get_full_path())
        event = get_object_or_404(Event, pk=event_id)
        team = get_object_or_404(Team, pk=team_id)
        if not can_edit_team(request.user, team):
            raise PermissionDenied
    else:
        event = get_object_or_404(Event, pk=event_id)
        team = get_object_or_404(Team, pk=team_id)

    event_team = EventTeam.objects.filter(event=event, team=team).first()
    if event_team is None:
        if is_internal:
            return JsonResponse({"error": "No EventTeam for this event/team pair."}, status=404)
        raise Http404("This team is not registered for this event.")

    report_file = request.FILES.get("report")
    if not report_file or not report_file.name:
        if is_internal:
            return JsonResponse({"error": "No file provided."}, status=400)
        messages.error(request, "No file selected.")
        return redirect("events:team_event_edit", event_id=event_id, team_id=team_id)

    if not _allowed_report(report_file.name):
        if is_internal:
            return JsonResponse({"error": "Invalid file type; only PDF allowed."}, status=400)
        messages.error(request, "Invalid file type. Please upload a PDF.")
        return redirect("events:team_event_edit", event_id=event_id, team_id=team_id)

    report_type_raw = request.POST.get("report_type", "0")
    report_type = int(report_type_raw) if report_type_raw.isdigit() else 0
    if report_type not in (1, 2, 3):
        if is_internal:
            return JsonResponse({"error": "Invalid report_type; must be 1, 2, or 3."}, status=400)
        messages.error(request, "Invalid report type.")
        return redirect("events:team_event_edit", event_id=event_id, team_id=team_id)

    name_root, ext = os.path.splitext(report_file.name)
    ext = ext.lower()
    safe_root = "".join(c for c in name_root if c.isalnum() or c in ("-", "_")) or "report"
    filename = f"event{event_id}_team{team_id}_{safe_root}{ext}"

    storage = get_report_storage()
    storage.save(filename, report_file)

    report = Report.objects.create(
        event_team=event_team,
        report_type=report_type,
        report_link=filename,
    )

    if is_internal:
        return JsonResponse({"ok": True, "report_id": report.pk, "filename": filename})

    messages.success(request, "Report uploaded successfully!")
    return redirect("events:team_event_edit", event_id=event_id, team_id=team_id)
