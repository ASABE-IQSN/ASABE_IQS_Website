from unittest import mock

import requests
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import (
    DurabilityRun, Event, Hook, ManeuverabilityRun, PerformanceEventMedia, Pull, Team,
)
from .tasks import add_run_videos


@override_settings(VIDEOURL="https://video.example.org", VIDEO_INTERNAL_URL="http://video:8080")
class RunVideoTests(TestCase):
    def setUp(self):
        self.event = Event.objects.create(event_id=31, event_name="IQS 2027")
        self.team = Team.objects.create(team_id=5, team_name="Example State", team_number="5",
                                        team_abbreviation="EXS")
        hook = Hook.objects.create(event=self.event, hook_name="1000 lb")
        self.pull = Pull.objects.create(pull_id=7, team=self.team, event=self.event, hook=hook)
        self.maneuverability = ManeuverabilityRun.objects.create(
            maneuverability_run_id=7, team=self.team, event=self.event, run_order=1, updated_at=timezone.now())
        self.durability = DurabilityRun.objects.create(
            durability_run_id=8, team=self.team, event=self.event, run_order=1, updated_at=timezone.now())

    def add(self, *files, camera="main"):
        listed = {"videos": [{"file": f, "camera": camera, "duration_s": 44.0} for f in files]}
        with mock.patch("events.run_videos.requests.get") as get:
            get.return_value.json.return_value = listed
            added = add_run_videos()
        get.assert_called_once_with("http://video:8080/runs/index.json", timeout=10)
        return added

    def pages(self):
        return {name: self.client.get(url) for name, url in {
            "team": reverse("events:team_detail", args=[5]),
            "event": reverse("events:team_event_detail", args=[31, 5]),
            "pull": reverse("events:pull_detail", args=[7]),
            "maneuverability": reverse("events:maneuverability_run_detail", args=[7]),
            "durability": reverse("events:durability_run_detail", args=[8]),
        }.items()}

    def test_each_run_shows_only_its_own_video(self):
        self.assertEqual(self.add("31/pull_7/main.mp4", "31/maneuverability_7/main.mp4",
                                  "31/durability_8/main.mp4"), 3)
        pages = self.pages()
        for kind, file in [("pull", "pull_7"), ("maneuverability", "maneuverability_7"),
                           ("durability", "durability_8")]:
            url = f'src="https://video.example.org/runs/31/{file}/main.mp4"'
            for page in ("team", "event", kind):
                self.assertContains(pages[page], url)
            self.assertContains(pages[kind], "<video ", 1)

    def test_pages_without_video(self):
        for page in self.pages().values():
            self.assertNotContains(page, "<video")

    def test_added_once(self):
        self.assertEqual(self.add("31/pull_7/main.mp4"), 1)
        self.assertEqual(self.add("31/pull_7/main.mp4", "31/pull_7/main_2.mp4"), 1)

    def test_ignores_what_it_does_not_know(self):
        self.assertEqual(self.add(
            "31/pull_999/main.mp4",         # no such run
            "30/pull_7/main.mp4",           # the run is in another event
            "31/pull_7/../../secret.mp4",
            '31/pull_7/"onerror=x.mp4',
            "31/pull_7/main.part.mkv"), 0)

    def test_hidden_video_stays_hidden(self):
        self.add("31/pull_7/main.mp4")
        PerformanceEventMedia.objects.update(approved=False)
        self.assertEqual(self.add("31/pull_7/main.mp4"), 0)
        for page in self.pages().values():
            self.assertNotContains(page, "<video")

    def test_main_camera_first_and_parts_in_order(self):
        self.add("31/pull_7/drone.mp4", camera="drone")
        self.add(*[f"31/pull_7/main_{n}.mp4" for n in (10, 2)], "31/pull_7/main.mp4")
        self.add("31/pull_7/low_track.mp4", camera="low_track")
        [run] = self.client.get(reverse("events:pull_detail", args=[7])).context["run_videos"]
        self.assertEqual([v["label"] for v in run["videos"]],
                         ["Main", "Main, part 2", "Main, part 3", "Drone", "Low track"])
        self.assertTrue(run["videos"][2]["url"].endswith("main_10.mp4"))

    def test_video_server_does_not_answer(self):
        with mock.patch("events.run_videos.requests.get", side_effect=requests.ConnectionError):
            self.assertEqual(add_run_videos(), 0)
