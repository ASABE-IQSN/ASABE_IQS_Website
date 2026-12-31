from django.urls import reverse
from django.shortcuts import render
from django.contrib.admin.views.decorators import staff_member_required
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.csrf import csrf_exempt, ensure_csrf_cookie
from django.views.decorators.http import require_POST
import datetime
import logging
from zoneinfo import ZoneInfo

import redis as redis_lib
import requests
from events.models import (
    Team, Event, EventTeam, Hook, Pull,
    TractorEvent, ManeuverabilityRun, DurabilityRun,
)
from events.run_states import ACTIVE, DNC, DONE, OUT, SCRATCHED, label
from techin.models import RuleCategory, EventTractorRuleStatus
from schedule.models import ScheduleItem
from . import cameras, devices, engines, fobs, overview, rules, run_state, scene_rules, scenes
from django.conf import settings
from django.db.models import Max
from compforms.models import OverlayScene
from .health import report as health_report
from django.contrib.staticfiles import finders
import os
import json
# Create your views here.

logger = logging.getLogger(__name__)


def _asset_version(*static_paths):
    """Cache-busting token for static assets served from the (un-hashed)
    seaweedfs bucket. Returns the newest source mtime so a normal browser
    reload re-fetches the JS/CSS after a deploy + collectstatic, instead of
    running a stale cached copy (e.g. a long-lived OBS overlay source)."""
    latest = 0
    for path in static_paths:
        fp = finders.find(path)
        if fp and os.path.exists(fp):
            latest = max(latest, int(os.path.getmtime(fp)))
    return latest


# ── Live landing helpers ───────────────────────────────────────────────────────

LEADERBOARD_LIMIT = 10
LEADERS_LIMIT = 5  # on the overlay's leaderboard cards
RUNS_LIMIT = 8

# Latest status published by the live feed (keys match Flask SSE_app.py).
_LIVE_STATUS = {
    "pull": ("pull:status:latest", "pull_id"),
    "man": ("man:status:latest", "run_id"),
    "dur": ("dur:status:latest", "run_id"),
}
# A feed that died mid-run leaves status=1 behind; stop believing it after this.
_LIVE_STATUS_MAX_AGE = 2 * 60 * 60


def _live_run_id(kind):
    """ID of the run on track right now according to the live feed, else None.

    The DB state can't answer this: runs are often left at STARTED after they end.
    """
    key, id_field = _LIVE_STATUS[kind]
    try:
        raw = redis_lib.Redis.from_url(
            settings.REDIS_URL, decode_responses=True, socket_timeout=1,
            socket_connect_timeout=1,
        ).get(key)
        status = json.loads(raw) if raw else {}
        if status.get("status") != 1:
            return None
        ts = status.get("ts")
        if ts and timezone.now().timestamp() - float(ts) > _LIVE_STATUS_MAX_AGE:
            return None
        return int(status[id_field])
    except (redis_lib.RedisError, ValueError, TypeError, KeyError, AttributeError):
        logger.warning("Could not read live status %s", key, exc_info=True)
        return None


def _leaderboard(event):
    pulls = (
        Pull.objects
        .select_related("team", "team__team_class", "hook")
        .filter(event=event, final_distance__isnull=False)
        .order_by("-final_distance")[:LEADERBOARD_LIMIT]
    )
    return [
        {
            "team_name": p.team.team_name if p.team else "",
            "team_number": p.team.team_number if p.team else "",
            "hook_name": (p.hook.hook_name if p.hook and p.hook.hook_name
                          else (f"Hook {p.hook_id}" if p.hook_id else "")),
            "distance": round(p.final_distance, 2) if p.final_distance is not None else None,
            "team_class": p.team.team_class.name if (p.team and p.team.team_class) else "",
        }
        for p in pulls
    ]


def _current_pull(event):
    pull_id = _live_run_id("pull")
    if pull_id is None:
        return None
    p = (
        Pull.objects
        .select_related("team", "hook")
        .filter(event=event, pk=pull_id)
        .first()
    )
    if not p:
        return None
    return {
        "team_name": p.team.team_name if p.team else "",
        "hook_name": (p.hook.hook_name if p.hook and p.hook.hook_name
                      else (f"Hook {p.hook_id}" if p.hook_id else "")),
    }


def _run_summary(qs, live_id, fields=()):
    """Up to RUNS_LIMIT rows centred on "now": live run, next up, latest done.

    fields: list of model attributes to include in addition to team/state/run_order.
    `state` is normalised to RUNNING / COMPLETED / DNC / the upcoming state.
    """
    live, upcoming, done = [], [], []
    for r in qs.select_related("team").exclude(state=SCRATCHED).order_by("run_order"):
        if r.pk == live_id:
            live.append((r, "RUNNING"))
        elif r.state in DONE or r.state in ACTIVE:
            # STARTED but not the run the feed says is on track: it's over.
            done.append((r, "COMPLETED"))
        elif r.state in DNC:
            done.append((r, "DNC"))
        else:
            upcoming.append((r, r.state))

    done.reverse()  # most recent first
    room = RUNS_LIMIT - len(live)
    next_up = upcoming[:max(room // 2, room - len(done))]
    rows = live + next_up + done[:room - len(next_up)]

    out = []
    for r, state in rows:
        row = {
            "team_name": r.team.team_name if r.team_id else "",
            "team_number": r.team.team_number if r.team_id else "",
            "run_order": r.run_order,
            "state": state,
            "state_label": label(state),
        }
        for f in fields:
            row[f] = getattr(r, f, None)
        out.append(row)
    return out


def _maneuverability_summary(event):
    return _run_summary(
        ManeuverabilityRun.objects.filter(event=event), _live_run_id("man"))


def _durability_summary(event):
    return _run_summary(
        DurabilityRun.objects.filter(event=event), _live_run_id("dur"), ["total_laps"])


def _tech_status(event):
    """One overall % per team across all rules (Pass=3 or Corrected=2 → complete)."""
    tractor_events = list(
        TractorEvent.objects
        .filter(event=event, team__team_class=1)
        .select_related("team")
        .order_by("team__team_name")
    )
    if not tractor_events:
        return []

    total_rules = 0
    for cat in RuleCategory.objects.prefetch_related("subcategories__rules"):
        for sub in cat.subcategories.all():
            total_rules += sub.rules.count()
    if total_rules == 0:
        return []

    complete_by_te = {}
    for rs in (
        EventTractorRuleStatus.objects
        .filter(event_tractor__in=tractor_events, status__in=(2, 3))
        .values_list("event_tractor_id", flat=True)
    ):
        complete_by_te[rs] = complete_by_te.get(rs, 0) + 1

    rows = []
    for te in tractor_events:
        done = complete_by_te.get(te.pk, 0)
        rows.append({
            "team_name": te.team.team_name,
            "team_number": te.team.team_number,
            "percent": round(done / total_rules * 100) if total_rules else 0,
        })
    return rows


def _event_now():
    return timezone.localtime(timezone=ZoneInfo(settings.EVENT_TIME_ZONE))


def _classify_schedule_type(name: str) -> str:
    n = (name or "").lower()
    if "design" in n:
        return "dod"
    if "presentation" in n:
        return "presentation"
    return "general"


def _resolve_today(request):
    """Allow ?date=YYYY-MM-DD to override 'today' for DEBUG or staff testing."""
    date_str = request.GET.get("date")
    if date_str and (settings.DEBUG or request.user.is_staff):
        try:
            return datetime.date.fromisoformat(date_str)
        except ValueError:
            pass
    return _event_now().date()


def _schedule_today(event, today):
    items = (
        ScheduleItem.objects
        .select_related("type", "team", "location")
        .filter(event=event, datetime__date=today)
        .order_by("datetime")
    )
    general, dod, pres = [], [], []
    for it in items:
        bucket = _classify_schedule_type(it.type.name if it.type_id else "")
        row = {
            "time": timezone.localtime(it.datetime).strftime("%H:%M") if it.datetime else "",
            "name": it.name,
            "team_name": it.team.team_name if it.team_id else "",
            "location": it.location.name if it.location_id else "",
        }
        if bucket == "dod":
            dod.append(row)
        elif bucket == "presentation":
            pres.append(row)
        else:
            general.append(row)
    return general, dod, pres


def live_landing(request):
    event = Event.objects.filter(event_active=True).first()
    context = {
        "active_event": event,
        "api_url": settings.APIURL,
    }
    if event:
        today = _resolve_today(request)
        general, dod, pres = _schedule_today(event, today)
        durability_summary = _durability_summary(event)
        context["schedule_date"] = today
        context["schedule_date_overridden"] = today != _event_now().date()
        context.update({
            "leaderboard": _leaderboard(event),
            "current_pull": _current_pull(event),
            "maneuverability_summary": _maneuverability_summary(event),
            "durability_summary": durability_summary,
            "durability_active": any(r.get("state") == "RUNNING" for r in durability_summary),
            "tech_status": _tech_status(event),
            "schedule_today": general,
            "dod_today": dod,
            "presentations_today": pres,
            "last_updated": _event_now().strftime("%H:%M:%S"),
        })
    return render(request, "live_landing.html", context)


def live_leaderboard_json(request):
    event = Event.objects.filter(event_active=True).first()
    if not event:
        return JsonResponse({"leaderboard": [], "current_pull": None})
    return JsonResponse({
        "leaderboard": _leaderboard(event),
        "current_pull": _current_pull(event),
    })


def live_hook_leaders(request):
    """The top five teams on one hook, each at its best distance, for the overlay.

    Takes hook_id, or pull_id for that pull's hook. Public, like the results pages.
    """
    try:
        ids = {k: int(request.GET[k]) for k in ("hook_id", "pull_id") if request.GET.get(k)}
    except ValueError:
        return JsonResponse({"error": "hook_id and pull_id must be numbers."}, status=400)
    hook = None
    if "hook_id" in ids:
        hook = Hook.objects.filter(pk=ids["hook_id"]).first()
    elif "pull_id" in ids:
        hook = Hook.objects.filter(pulls__pk=ids["pull_id"]).first()
    leaders = (
        Pull.objects.filter(hook=hook, final_distance__gt=0).exclude(state__in=OUT)
        # order_by also drops the model's own ordering, which would split up the teams.
        .values("team__team_name", "team__team_number")
        .annotate(best=Max("final_distance"))
        .order_by("-best", "team__team_name")[:LEADERS_LIMIT]
    ) if hook else []
    res = JsonResponse({
        "hook_id": hook.pk if hook else None,
        "hook_name": (hook.hook_name or f"Hook {hook.pk}") if hook else None,
        "leaders": [{"team_name": x["team__team_name"], "team_number": x["team__team_number"],
                     "distance": round(x["best"], 2)} for x in leaders],
    })
    res["Cache-Control"] = "no-store"
    return res


def live_durability_leaders(request):
    """The top five teams in durability at the active event, by laps, for the overlay."""
    leaders = (
        DurabilityRun.objects.filter(event__event_active=True, total_laps__gt=0)
        .exclude(state__in=OUT)
        .values("team__team_name", "team__team_number")
        .annotate(best=Max("total_laps"))
        .order_by("-best", "team__team_name")[:LEADERS_LIMIT]
    )
    res = JsonResponse({"leaders": [
        {"team_name": x["team__team_name"], "team_number": x["team__team_number"], "laps": x["best"]}
        for x in leaders]})
    res["Cache-Control"] = "no-store"
    return res


def live_runs_json(request):
    event = Event.objects.filter(event_active=True).first()
    if not event:
        return JsonResponse({"maneuverability": [], "durability": []})
    return JsonResponse({
        "maneuverability": _maneuverability_summary(event),
        "durability": _durability_summary(event),
    })


def live_techin_json(request):
    event = Event.objects.filter(event_active=True).first()
    if not event:
        return JsonResponse({"tech_status": []})
    return JsonResponse({"tech_status": _tech_status(event)})

def _state_reply(request, status=200, **extra):
    state = run_state.message(staff=request.user.is_staff)
    res = JsonResponse({**extra, "state": state} if extra else state, status=status)
    res["Cache-Control"] = "no-store"
    return res


def live_state(request):
    """The current run of each event. Public; only staff see flags."""
    return _state_reply(request)


@require_POST
def live_state_action(request):
    """One run control button press. See the mega repo's docs/spec/interfaces.md."""
    if not request.user.is_staff:
        return JsonResponse({"error": "Staff login required."}, status=403)
    try:
        data = json.loads(request.body)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return JsonResponse({"error": "Expected a JSON object."}, status=400)
    if type(data.get("seen_seq")) is not int:
        return JsonResponse({"error": "seen_seq is required."}, status=400)
    try:
        published = run_state.act(
            data.get("event"), data.get("action"), data,
            made_by=request.user.get_username(), seen_seq=data["seen_seq"])
    except run_state.OutOfDate as e:
        return _state_reply(request, 409, error=str(e))
    except run_state.Refused as e:
        return _state_reply(request, 400, error=str(e))
    return _state_reply(request, ok=True, published=published)


@csrf_exempt  # a key fob sends its key, not a login
@require_POST
def live_state_fob(request):
    """One key fob button press. See the mega repo's docs/spec/interfaces.md."""
    fob = fobs.find(request.headers.get("X-Ingest-Key", ""))
    if fob is None:
        return JsonResponse({"error": "Unknown key, or this fob is turned off."}, status=401)
    try:
        error = fobs.press(fob, json.loads(request.body))
    except ValueError as e:
        return JsonResponse({"error": str(e)}, status=400)
    return JsonResponse({"ok": False, "error": error} if error else {"ok": True})


def live_state_runs(request):
    """The state and every run of the active event, for the run control page."""
    if not request.user.is_staff:
        return JsonResponse({"error": "Staff login required."}, status=403)
    run_state.check_clock()
    # The state first: if a change lands in between, its live message brings the page back.
    state = run_state.message(staff=True)
    res = JsonResponse({"state": state, **run_state.run_lists(),
                        "engines": devices.engines(), "auto_works": rules.is_alive()})
    res["Cache-Control"] = "no-store"
    return res


@staff_member_required
@ensure_csrf_cookie
def run_control(request):
    """Run all three events from a phone."""
    return render(request, "run_control.html", {
        "api_url": settings.APIURL,
        "asset_v": _asset_version("live/js/run_control.js", "live/css/run_control.css"),
    })


def live_devices(request):
    """What every on-site device last said, for the sensors page. Staff only."""
    if not request.user.is_staff:
        return JsonResponse({"error": "Staff login required."}, status=403)
    res = JsonResponse(devices.report())
    res["Cache-Control"] = "no-store"
    return res


@staff_member_required
def sensors(request):
    return render(request, "sensors.html", {
        "api_url": settings.APIURL,
        "asset_v": _asset_version("live/js/sensors.js", "live/css/sensors.css",
                                  "live/js/operator.js", "live/css/operator.css"),
    })


def live_scenes(request):
    """The scene that is on, and the scenes there are. Staff only."""
    if not request.user.is_staff:
        return JsonResponse({"error": "Staff login required."}, status=403)
    res = JsonResponse({**scenes.report(), "rule": scene_rules.report(),
                        "rules_running": rules.is_alive()})
    res["Cache-Control"] = "no-store"
    return res


@require_POST
def live_scene_change(request):
    if not request.user.is_staff:
        return JsonResponse({"error": "Staff login required."}, status=403)
    try:
        scene = json.loads(request.body)["scene"]
    except (ValueError, KeyError, TypeError):
        return JsonResponse({"error": "scene is required."}, status=400)
    try:
        request_id = scenes.change(scene, request.user.get_username())
    except scenes.Refused as e:
        return JsonResponse({"error": str(e)}, status=400)
    except redis_lib.RedisError:
        logger.exception("Could not send the scene change")
        return JsonResponse({"error": "The website couldn't send the change. Try again."}, status=503)
    return JsonResponse({"ok": True, "id": request_id})


@require_POST
def live_scene_rule(request):
    """Settings for changing the scene by itself during a pull."""
    if not request.user.is_staff:
        return JsonResponse({"error": "Staff login required."}, status=403)
    try:
        scene_rules.save(json.loads(request.body), request.user.get_username())
    except ValueError:
        return JsonResponse({"error": "Expected a JSON object."}, status=400)
    except scenes.Refused as e:
        return JsonResponse({"error": str(e)}, status=400)
    return JsonResponse({"ok": True, "rule": scene_rules.report()})


@staff_member_required
@ensure_csrf_cookie
def scenes_page(request):
    """Change the scene in the stream OBS."""
    return render(request, "scenes.html", {
        "asset_v": _asset_version("live/js/scenes.js", "live/css/scenes.css",
                                  "live/js/operator.js", "live/css/operator.css"),
    })


def live_cameras(request):
    """Which cameras track, and what each joystick moves. Staff only."""
    if not request.user.is_staff:
        return JsonResponse({"error": "Staff login required."}, status=403)
    res = JsonResponse(cameras.report())
    res["Cache-Control"] = "no-store"
    return res


@require_POST
def live_camera_change(request):
    if not request.user.is_staff:
        return JsonResponse({"error": "Staff login required."}, status=403)
    try:
        request_id = cameras.change(json.loads(request.body), request.user.get_username())
    except ValueError:
        return JsonResponse({"error": "Expected a JSON object."}, status=400)
    except scenes.Refused as e:
        return JsonResponse({"error": str(e)}, status=400)
    except redis_lib.RedisError:
        logger.exception("Could not send the camera settings")
        return JsonResponse({"error": "The website couldn't send the change. Try again."}, status=503)
    return JsonResponse({"ok": True, "id": request_id})


@staff_member_required
@ensure_csrf_cookie
def cameras_page(request):
    """Switch tracking, and choose which joystick moves which camera or replay."""
    return render(request, "cameras.html", {
        "asset_v": _asset_version("live/js/cameras.js", "live/css/cameras.css",
                                  "live/js/operator.js", "live/css/operator.css"),
    })


def live_overview(request):
    """The scene, cameras, replays and submissions, for the overview page. Staff only."""
    if not request.user.is_staff:
        return JsonResponse({"error": "Staff login required."}, status=403)
    try:
        res = JsonResponse({**overview.report(), "rule": scene_rules.report(),
                            "rules_running": rules.is_alive()})
    except redis_lib.RedisError:
        logger.exception("Could not read what the devices sent")
        res = JsonResponse({"error": "The website can't read what the devices sent."}, status=503)
    res["Cache-Control"] = "no-store"
    return res


@staff_member_required
def overview_page(request):
    """Everything going on, on one page for a large monitor."""
    return render(request, "overview.html", {
        "api_url": settings.APIURL,
        "asset_v": _asset_version("live/js/overview.js", "live/css/overview.css",
                                  "live/js/operator.js", "live/css/operator.css",
                                  "live/js/track.js", "live/js/durability_clock.js"),
    })


@staff_member_required
@ensure_csrf_cookie
def engines_page(request):
    """Assign engines to tractors."""
    return render(request, "engines.html", {
        "asset_v": _asset_version("live/js/engines.js", "live/css/engines.css",
                                  "live/js/operator.js", "live/css/operator.css"),
    })


def live_engines(request):
    """The engines seen lately and the tractors at the active event. Staff only."""
    if not request.user.is_staff:
        return JsonResponse({"error": "Staff login required."}, status=403)
    res = JsonResponse(engines.report())
    res["Cache-Control"] = "no-store"
    return res


@require_POST
def live_engines_assign(request):
    """Put an engine on a tractor: {"serial": "...", "tractor_id": 1}. Staff only."""
    if not request.user.is_staff:
        return JsonResponse({"error": "Staff login required."}, status=403)
    try:
        data = json.loads(request.body)
        serial, tractor_id = data["serial"], data["tractor_id"]
    except (ValueError, KeyError, TypeError):
        serial = tractor_id = None
    if not isinstance(serial, str) or type(tractor_id) is not int:
        return JsonResponse({"error": "serial and tractor_id are required."}, status=400)
    try:
        engines.assign(serial, tractor_id, request.user)
    except engines.Refused as e:
        return JsonResponse({"error": str(e)}, status=400)
    return JsonResponse({"ok": True})


def live_pull(request):
    context={}
    context["api_url"]=settings.APIURL
    return render(request,"live_pull.html",context)

def live_maneuverability(request):
    context = {}
    context["api_url"] = settings.APIURL
    return render(request, "live_maneuverability.html", context)

def live_durability(request):
    context = {}
    context["api_url"] = settings.APIURL
    return render(request, "live_durability.html", context)

@xframe_options_sameorigin  # the producer page shows it in frames
def overlay(request):
    context = {
        "api_url": settings.APIURL,
        # "preview" or "stream" when shown on the producer page, which then feeds it.
        "embed": request.GET.get("embed", ""),
        "replay": _replay_number(request),
        "asset_v": _asset_version("live/js/live_overlay.js", "live/js/track.js",
                                  "live/js/durability_clock.js", "live/js/replay_overlay.js"),
    }
    return render(request, "overlay.html", context)


def live_health(request):
    """What has stopped, and what is ready for the event. Staff only."""
    if not request.user.is_staff:
        return JsonResponse({"error": "Staff login required."}, status=403)
    try:
        res = JsonResponse(health_report())
    except redis_lib.RedisError:
        logger.exception("Could not read what the devices sent")
        res = JsonResponse({"error": "The website can't read what the devices sent."}, status=503)
    res["Cache-Control"] = "no-store"
    return res


@staff_member_required
def pre_event_check(request):
    """Everything the event needs, in green or red."""
    return render(request, "check.html", {
        "asset_v": _asset_version("live/js/check.js", "live/css/check.css",
                                  "live/js/operator.js", "live/css/operator.css"),
    })


def _replay_number(request):
    """Which replay's overlay a page is about, or 0 for the live one."""
    return {"1": 1, "2": 2}.get(request.GET.get("replay"), 0)


def live_replay(request, n):
    """What a replay shows, for the overlay producer page. Staff only."""
    if not request.user.is_staff:
        return JsonResponse({"error": "Staff login required."}, status=403)
    if n not in (1, 2):
        return JsonResponse({"error": "replay must be 1 or 2"}, status=404)
    res = JsonResponse(devices.replay(n))
    res["Cache-Control"] = "no-store"
    return res


@staff_member_required
def live_monitor(request):
    """Staff-only preview of the video stream — plays the HLS feed and shows
    live publisher status from the rtmp /stat endpoint, so you can confirm an
    ingest is actually arriving and being distributed."""
    context = {
        "video_url": settings.VIDEOURL.rstrip("/"),
        "default_stream": request.GET.get("stream", "main"),
    }
    return render(request, "live_monitor.html", context)


@staff_member_required
@ensure_csrf_cookie
def overlay_producer(request):
    replay = _replay_number(request)
    context = {
        "replay": replay,
        "where": f"replay {replay}" if replay else "the stream",
        "obs_url": request.build_absolute_uri(reverse("live:pull_overlay")) + f"?replay={replay}#key=",
        "api_url": settings.APIURL,
        "asset_v": _asset_version("live/js/overlay_producer.js", "live/css/overlay_producer.css",
                                  "live/js/operator.js", "live/css/operator.css",
                                  "live/js/track.js"),
    }
    return render(request, "overlay_producer.html", context)


@staff_member_required
def producer_pull(request):
    active_event = Event.objects.filter(event_active=True).first()
    hooks_data = []
    if active_event:
        hooks = Hook.objects.filter(event=active_event).order_by("start_time", "hook_id")
        for h in hooks:
            pulls = (
                Pull.objects.filter(hook=h)
                .select_related("team", "tractor", "event")
                .order_by("run_order", "pull_id")
            )
            hooks_data.append({
                "hook_id": h.hook_id,
                "hook_name": h.hook_name or f"Hook {h.hook_id}",
                "pulls": [
                    {
                        "pull_id": p.pull_id,
                        "label": f"#{p.run_order} – {p.team.team_name} (pull {p.pull_id})",
                        "state": p.shown_state,
                    }
                    for p in pulls
                ],
            })
    context = {
        "api_url": settings.APIURL,
        "active_event": active_event,
        "hooks_json": json.dumps(hooks_data),
    }
    return render(request, "producer_pull.html", context)


@staff_member_required
@require_POST
def producer_pull_send(request):
    """Relay a manual pull status to ingest, keeping the ingest key off the browser."""
    try:
        pull_id = int(request.POST["pull_id"])
        status = int(request.POST["status"])
        if status not in (0, 1):
            raise ValueError
    except (KeyError, ValueError):
        return JsonResponse({"error": "pull_id and status (0 or 1) required"}, status=400)
    try:
        res = requests.post(
            f"{settings.INGEST_URL}/api/ingest/pull/status",
            json={"pull_id": pull_id, "status": status},
            headers={"X-Ingest-Key": settings.INGEST_KEY},
            timeout=5,
        )
    except requests.RequestException:
        logger.warning("Manual pull status: ingest unreachable", exc_info=True)
        return JsonResponse({"error": "ingest service unreachable"}, status=502)
    if not res.ok:
        return JsonResponse({"error": f"ingest returned {res.status_code}"}, status=502)
    return JsonResponse({"ok": True})


@staff_member_required
def announcer_pull(request):
    context = {"api_url": settings.APIURL}
    return render(request, "announcer_pull.html", context)


@staff_member_required
def announcer_maneuverability(request):
    context = {"api_url": settings.APIURL}
    return render(request, "announcer_maneuverability.html", context)


@staff_member_required
def announcer_durability(request):
    context = {"api_url": settings.APIURL}
    return render(request, "announcer_durability.html", context)


@staff_member_required
def overlay_scene_list(request):
    if request.method == 'POST':
        name = request.POST.get('name', 'New Scene').strip() or 'New Scene'
        canvas_width = int(request.POST.get('canvas_width', 1920))
        canvas_height = int(request.POST.get('canvas_height', 1080))
        scene = OverlayScene.objects.create(name=name, canvas_width=canvas_width, canvas_height=canvas_height)
        from django.shortcuts import redirect
        return redirect('live:overlay_scene_editor', scene_id=scene.scene_id)
    scenes = OverlayScene.objects.all().order_by('-updated_at')
    return render(request, 'overlay_scene_list.html', {'scenes': scenes})


@staff_member_required
def overlay_scene_editor(request, scene_id):
    from django.shortcuts import get_object_or_404
    scene = get_object_or_404(OverlayScene, pk=scene_id)
    scene_json = json.dumps({
        'name': scene.name,
        'canvas_width': scene.canvas_width,
        'canvas_height': scene.canvas_height,
        'elements': scene.elements,
    })
    return render(request, 'overlay_scene_editor.html', {
        'scene': scene,
        'scene_json': scene_json,
    })


@staff_member_required
def overlay_scene_save(request, scene_id):
    from django.shortcuts import get_object_or_404
    from django.http import JsonResponse
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=405)
    scene = get_object_or_404(OverlayScene, pk=scene_id)
    try:
        data = json.loads(request.body)
        if 'name' in data:
            scene.name = data['name'].strip() or scene.name
        if 'elements' in data:
            scene.elements = data['elements']
        scene.save(update_fields=['name', 'elements', 'updated_at'])
        return JsonResponse({'ok': True, 'name': scene.name})
    except Exception as e:
        return JsonResponse({'error': str(e)}, status=400)