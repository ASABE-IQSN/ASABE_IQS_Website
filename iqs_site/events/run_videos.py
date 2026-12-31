"""Puts each run's recorded video on the website.

The video server records every run and lists the finished videos in /runs/index.json. A
scheduled task reads that list and adds a PerformanceEventMedia row for each new video.
The files stay on the video server, and browsers play them from there.

To hide a video, untick "approved" on it in the admin. A deleted row comes back for as
long as the video server still has the file.
"""
import logging
import re
from collections import defaultdict

import requests
from django.conf import settings

from .models import DurabilityRun, ManeuverabilityRun, PerformanceEventMedia, Pull

logger = logging.getLogger(__name__)

EventTypes = PerformanceEventMedia.EventTypes
RUN_VIDEO = PerformanceEventMedia.MediaTypes.RUN_VIDEO
RUN_TYPES = {
    "pull": (EventTypes.PULL, Pull),
    "maneuverability": (EventTypes.MANEUVERABILITY, ManeuverabilityRun),
    "durability": (EventTypes.DURABILITY, DurabilityRun),
}
# <event_id>/<run type>_<run_id>/<stream>.mp4
FILE = re.compile(r"(\d+)/(pull|maneuverability|durability)_(\d+)/[A-Za-z0-9._-]+\.mp4")


def add_new_videos():
    """Add the videos that the website doesn't have yet. Returns how many it added."""
    try:
        reply = requests.get(f"{settings.VIDEO_INTERNAL_URL}/runs/index.json", timeout=10)
        reply.raise_for_status()
        listed = reply.json()["videos"]
    except (requests.RequestException, ValueError, KeyError, TypeError) as e:
        logger.warning("Could not get the list of run videos: %s", e)
        return 0

    known = set(PerformanceEventMedia.objects.filter(media_type=RUN_VIDEO).values_list("link", flat=True))
    added = 0
    for video in listed:
        file = video.get("file") or ""
        parts = FILE.fullmatch(file)
        if file in known or not parts or len(file) > 255:
            continue
        event_id, (run_type, model), run_id = int(parts[1]), RUN_TYPES[parts[2]], int(parts[3])
        if not model.objects.filter(pk=run_id, event_id=event_id).exists():
            continue
        PerformanceEventMedia.objects.create(
            media_type=RUN_VIDEO, link=file, caption=(video.get("camera") or "")[:255],
            performance_event_type=run_type, performance_event_id=run_id, approved=True)
        known.add(file)
        added += 1
    if added:
        logger.info("Added %s run videos", added)
    return added


def _players(rows):
    """What the page needs to play one run's videos, the main camera first."""
    def order(row):
        # main_2.mp4 is the rest of main.mp4, and main_10.mp4 comes after both.
        numbers = [int(n) for n in re.findall(r"_(\d+)\.mp4$", row.link)]
        return row.caption != "main", row.caption or "", numbers or [1]

    players, parts = [], defaultdict(int)
    for row in sorted(rows, key=order):
        parts[row.caption] += 1
        label = (row.caption or "Video").replace("_", " ")
        label = label[0].upper() + label[1:]
        if parts[row.caption] > 1:
            label += f", part {parts[row.caption]}"
        url = f"{settings.VIDEOURL.rstrip('/')}/runs/{row.link}"
        players.append({"label": label, "url": url, "picture": url[:-len("mp4")] + "jpg"})
    return players


def _videos(run_type, run_ids):
    rows = defaultdict(list)
    for row in PerformanceEventMedia.objects.filter(
            media_type=RUN_VIDEO, approved=True, performance_event_type=run_type,
            performance_event_id__in=run_ids):
        rows[row.performance_event_id].append(row)
    return rows


def _entry(run, rows):
    if isinstance(run, Pull):
        title, page = (run.hook and run.hook.hook_name) or "Pull", "events:pull_detail"
    elif isinstance(run, ManeuverabilityRun):
        title, page = "Maneuverability", "events:maneuverability_run_detail"
    else:
        title, page = "Durability", "events:durability_run_detail"
    return {"title": title, "page": page, "run_id": run.pk, "event": run.event,
            "videos": _players(rows), "newest": max(row.media_id for row in rows)}


def run_videos(run):
    """The videos for one run's own page, as a list with one entry or none."""
    run_type = next(t for t, model in RUN_TYPES.values() if isinstance(run, model))
    rows = _videos(run_type, [run.pk])[run.pk]
    return [_entry(run, rows)] if rows else []


def team_run_videos(team, event=None, limit=None):
    """A team's runs that have video, newest first."""
    entries = []
    for run_type, model in RUN_TYPES.values():
        runs = model.objects.filter(team=team).select_related("event")
        if event is not None:
            runs = runs.filter(event=event)
        if model is Pull:
            runs = runs.select_related("event", "hook")
        videos = _videos(run_type, runs.order_by().values("pk"))
        entries += [_entry(run, videos[run.pk]) for run in runs.filter(pk__in=list(videos))]
    entries.sort(key=lambda entry: entry["newest"], reverse=True)
    return entries[:limit]
