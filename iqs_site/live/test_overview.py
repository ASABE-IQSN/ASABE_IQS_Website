import json
import time
from unittest import mock

import redis
from django.contrib.auth import get_user_model
from django.urls import NoReverseMatch, reverse

from engagement.models import CrowdSubmission
from engagement.urls import urlpatterns as engagement_urls
from live.tests import LiveTestCase
from live.urls import urlpatterns as live_urls

URL = "/live/api/overview"


class OverviewTests(LiveTestCase):
    def setUp(self):
        super().setUp()
        self.staff = get_user_model().objects.create_user("staff", is_staff=True)

    def test_staff_only(self):
        self.assertEqual(self.client.get(URL).status_code, 403)
        self.assertEqual(self.client.get("/live/overview").status_code, 302)
        self.client.force_login(get_user_model().objects.create_user("fan"))
        self.assertEqual(self.client.get(URL).status_code, 403)
        self.client.force_login(self.staff)
        self.assertContains(self.client.get("/live/overview"), "/api/v1/announcer/pull/0/")

    def test_nothing_set_up_yet(self):
        self.client.force_login(self.staff)
        data = self.client.get(URL).json()
        self.assertEqual((data["obs"], data["replays"], data["submissions"]), (None, [None, None], 0))
        self.assertIsNone(data["devices"]["camera_recorder"])

    def test_everything(self):
        self.client.force_login(self.staff)
        now = time.time()
        self.redis.kv["device:status:latest"] = {
            name: json.dumps({"device": name, "ok": True, "details": {"scene": "Low_Track"}, "ts": now - 3})
            for name in ("obs", "gopro", "can_parse")}
        self.redis.kv["replay:2:clock:latest"] = json.dumps(
            {"run_type": "pull", "run_id": 7, "t": 6.4, "speed": 0.5, "playing": True, "ts": now - 1})
        for status in ("pending", "pending", "approved"):
            CrowdSubmission.objects.create(submission_type="comment", status=status)
        data = self.client.get(URL).json()
        self.assertEqual(data["obs"]["details"]["scene"], "Low_Track")
        self.assertAlmostEqual(data["devices"]["gopro"]["age_s"], 3, delta=1)
        self.assertNotIn("can_parse", data["devices"])
        self.assertIsNone(data["replays"][0])
        self.assertEqual(data["replays"][1]["run_id"], 7)
        self.assertAlmostEqual(data["replays"][1]["age_s"], 1, delta=1)
        self.assertEqual(data["submissions"], 2)
        self.assertFalse(data["rule"]["on"])

    def test_redis_down(self):
        self.client.force_login(self.staff)
        with mock.patch("live.overview.report", side_effect=redis.RedisError):
            self.assertEqual(self.client.get(URL).status_code, 503)


class HomePageTests(LiveTestCase):
    def test_every_operator_page_is_one_click_away(self):
        """A new staff page needs a link on the staff tools page."""
        pages = set()
        for app, patterns in (("live", live_urls), ("engagement", engagement_urls)):
            for pattern in patterns:
                try:
                    url = reverse(f"{app}:{pattern.name}")
                except NoReverseMatch:
                    continue  # about one thing, such as a poll
                answer = self.client.get(url)
                if answer.status_code == 302 and "/admin/login/" in answer["Location"]:
                    pages.add(url)
        self.client.force_login(get_user_model().objects.create_user("staff", is_staff=True))
        pages = {url for url in pages if self.client.get(url).status_code == 200}
        self.assertIn("/live/scenes", pages)
        home = self.client.get(reverse("users:admin_tools")).content.decode()
        self.assertEqual({url for url in pages if f'href="{url}"' not in home}, set())
