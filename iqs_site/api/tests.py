import datetime
from unittest import mock

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.utils import timezone

from events.models import (
    DurabilityRun, Event, EventTeam, EventTeamPhoto, Hook, ManeuverabilityRun,
    PerformanceEventMedia, Pull, ScoreCategory, ScoreCategoryInstance, ScoreCategoryScore,
    ScoreSubCategory, ScoreSubCategoryInstance, ScoreSubCategoryScore, Tractor, TractorEvent,
    TractorMedia,
)
from live import run_state
from live.models import LiveStream
from live.tests import LiveTestCase


class ApiTestCase(LiveTestCase):
    def setUp(self):
        super().setUp()
        # Thumbnails that don't exist yet: the original is served instead.
        p = mock.patch("events.photos._cached_thumbnail", return_value=None)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch("events.photos.queue_thumbnails")
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch("live.run_state.requests.post")
        p.start()
        self.addCleanup(p.stop)
        Event.objects.update(enabled=True)
        cache.clear()

    def get(self, path, expect=200):
        r = self.client.get(f"/api/v1/{path}")
        self.assertEqual(r.status_code, expect, r.content)
        return r.json()

    def act(self, kind, action, **data):
        run_state.act(kind, action, data, "operator")


class LiveTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.hook = Hook.objects.create(event=self.event, hook_name="Hook 1")
        self.pulls = [Pull.objects.create(event=self.event, hook=self.hook, team=t, run_order=i)
                      for i, t in enumerate(self.teams[:8], 1)]
        self.tractor = Tractor.objects.create(
            tractor_name="Rusty", original_team=self.teams[0], year=2027)
        self.tractor.primary_photo = TractorMedia.objects.create(
            tractor=self.tractor, link="tractors/rusty.jpg", approved=True,
            media_type=TractorMedia.MediaTypes.IMAGE)
        self.tractor.save()
        TractorEvent.objects.create(tractor=self.tractor, team=self.teams[0], event=self.event)

    def test_a_pull(self):
        first, second, _, fourth = self.pulls[:4]
        Pull.objects.filter(pk=second.pk).update(state="FINISHED", final_distance=190)
        Pull.objects.filter(pk=self.pulls[2].pk).update(state="COMPLETED", final_distance=210)
        Pull.objects.filter(pk=self.pulls[4].pk).update(state="DNC", final_distance=250)
        self.act("pull", "start", run_id=first.pk)
        self.act("pull", "set_next", run_id=fourth.pk)

        d = self.get("live/")
        self.assertEqual(d["event"]["event_name"], "2027 IQS")
        self.assertEqual(d["hook"], {"hook_id": self.hook.pk, "hook_name": "Hook 1"})
        current = d["current"]["pull"]
        self.assertEqual((current["run_id"], current["state"], current["tractor_name"]),
                         (first.pk, "RUNNING", "Rusty"))
        # The pull has no tractor of its own, so this is the team's.
        self.assertEqual(current["photo"]["full"], "/media/tractors/rusty.jpg")
        self.assertEqual([r["distance"] for r in d["leaders"]["pull"]], [210, 190])
        self.assertEqual([r["run_id"] for r in d["next"]["pull"]],
                         [p.pk for p in (fourth, *self.pulls[5:])])
        self.assertEqual(d["state"]["pull"]["track"], "running")
        self.assertNotIn("flags", d["state"]["pull"])

    def test_durability_and_maneuverability_together(self):
        durs = self.runs(DurabilityRun, ["COMPLETED", "SCHEDULED", "SCHEDULED"])
        mans = self.runs(ManeuverabilityRun, ["SCHEDULED"] * 2)
        DurabilityRun.objects.filter(pk=durs[0].pk).update(total_laps=40)
        self.act("durability", "start", run_id=durs[1].pk)
        self.act("maneuverability", "start", run_id=mans[0].pk)
        d = self.get("live/")
        self.assertEqual(d["current"]["durability"]["run_id"], durs[1].pk)
        self.assertEqual(d["current"]["maneuverability"]["run_id"], mans[0].pk)
        self.assertIsNone(d["current"]["pull"])
        self.assertEqual([r["laps"] for r in d["leaders"]["durability"]], [40])
        self.assertEqual([r["run_id"] for r in d["next"]["maneuverability"]], [mans[1].pk])
        self.assertEqual(d["leaders"]["maneuverability"], [])

    def test_streams(self):
        LiveStream.objects.create(shows="pull", youtube_id="X6kVYh22shk")
        LiveStream.objects.create(shows="durability", youtube_id="lu2NavrNfMA", visible=False)
        self.assertEqual(self.get("live/")["streams"], {"pull": "X6kVYh22shk"})
        self.assertContains(self.client.get("/live/pull"), "/embed/X6kVYh22shk?")
        self.assertNotContains(self.client.get("/live/durability"), "youtube.com/embed")

    def test_between_events(self):
        now = timezone.now()
        Event.objects.update(event_active=False, event_datetime=now - datetime.timedelta(days=200))
        Event.objects.create(event_name="Hidden", enabled=False,
                             event_datetime=now + datetime.timedelta(days=1))
        Event.objects.create(event_name="2028 IQS", enabled=True,
                             event_datetime=now + datetime.timedelta(days=150))
        d = self.get("live/")
        self.assertIsNone(d["event"])
        self.assertNotIn("state", d)
        self.assertEqual((d["last_event"]["event_name"], d["next_event"]["event_name"]),
                         ("2027 IQS", "2028 IQS"))
        self.assertEqual([e["event_name"] for e in self.get("events/")], ["2028 IQS", "2027 IQS"])


class StreamLinkTests(LiveTestCase):
    def test_links_are_shortened(self):
        for link in ("X6kVYh22shk", " https://youtu.be/X6kVYh22shk?si=abc ",
                     "https://www.youtube.com/watch?app=desktop&v=X6kVYh22shk&t=5s",
                     "https://www.youtube.com/live/X6kVYh22shk?feature=share",
                     "https://www.youtube.com/embed/X6kVYh22shk"):
            stream = LiveStream(shows="pull", youtube_id=link)
            stream.full_clean()
            self.assertEqual(stream.youtube_id, "X6kVYh22shk", link)
        for link in ("https://example.com/", "https://www.youtube.com/@asabe", "short"):
            with self.assertRaises(ValidationError):
                LiveStream(shows="pull", youtube_id=link).full_clean()


class ResultsTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        for name, released in (("Design", True), ("Costs", False)):
            category = ScoreCategoryInstance.objects.create(
                score_category=ScoreCategory.objects.create(category_name=name),
                event=self.event, max_points=500, released=released)
            for part, part_released in (("Report", True), ("Secret", False)):
                sub = ScoreSubCategoryInstance.objects.create(
                    score_subcategory=ScoreSubCategory.objects.create(
                        subcategory_name=f"{name} {part}"),
                    event=self.event, category_instance=category, max_points=100,
                    released=part_released)
                ScoreSubCategoryScore.objects.create(team=self.teams[0], subcategory=sub, score=80)
            for team, score in zip(self.teams, (300, 400)):
                ScoreCategoryScore.objects.create(team=team, category_instance=category, score=score)

    def test_nothing_before_release(self):
        d = self.get(f"events/{self.event.pk}/results/")
        self.assertEqual((d["scores_released"], d["categories"]), (False, []))

    def test_only_released_scores(self):
        Event.objects.update(scores_released=True)
        [design] = self.get(f"events/{self.event.pk}/results/")["categories"]
        self.assertEqual([(s["team_name"], s["score"]) for s in design["scores"]],
                         [("Team 2", 400), ("Team 1", 300)])
        self.assertEqual([s["subcategory_name"] for s in design["subcategories"]], ["Design Report"])
        self.assertEqual(design["subcategories"][0]["scores"][0]["score"], 80)


class PhotoTests(ApiTestCase):
    def test_newest_photos_from_everywhere(self):
        start = datetime.datetime(2027, 6, 1, tzinfo=datetime.timezone.utc)
        entry = EventTeam.objects.create(event=self.event, team=self.teams[0])
        tractor = Tractor.objects.create(tractor_name="Rusty", original_team=self.teams[1], year=2027)
        hook = Hook.objects.create(event=self.event, hook_name="Hook 1")
        pull = Pull.objects.create(event=self.event, hook=hook, team=self.teams[2])

        def at(n):
            return start + datetime.timedelta(minutes=n)
        # Uploads made together share a time, which must not lose or repeat any.
        for i in range(25):
            EventTeamPhoto.objects.create(event_team=entry, photo_path=f"a{i}.jpg", approved=True, created_at=start)
            TractorMedia.objects.create(tractor=tractor, link=f"b{i}.jpg", approved=True, created_at=start,
                                        media_type=TractorMedia.MediaTypes.IMAGE)
        PerformanceEventMedia.objects.create(
            performance_event_type=1, performance_event_id=pull.pk, link="pull.jpg", approved=True,
            media_type=PerformanceEventMedia.MediaTypes.IMAGE, created_at=at(5))
        PerformanceEventMedia.objects.create(
            performance_event_type=1, performance_event_id=pull.pk, link="video", approved=True,
            media_type=PerformanceEventMedia.MediaTypes.YOUTUBE_VIDEO, created_at=at(6))
        EventTeamPhoto.objects.create(event_team=entry, photo_path="no.jpg", approved=False, created_at=at(9))

        one, two = self.get("photos/newest/"), self.get("photos/newest/?page=2")
        self.assertEqual((one["next_page"], two["next_page"]), (2, None))
        first = one["photos"][0]
        self.assertEqual((first["photo"]["full"], first["run_type"], first["run_id"], first["team_name"]),
                         ("/media/pull.jpg", "pull", pull.pk, "Team 3"))
        ids = [p["id"] for p in one["photos"] + two["photos"]]
        self.assertEqual((len(ids), len(set(ids))), (51, 51))
        self.assertEqual(self.get("photos/newest/?page=x")["page"], 1)

    def test_sizes(self):
        tractor = Tractor.objects.create(tractor_name="Rusty", original_team=self.teams[0], year=2027)
        self.assertIsNone(self.get("tractors/")[0]["photo"])
        tractor.primary_photo = TractorMedia.objects.create(
            tractor=tractor, link="r.jpg", approved=True, media_type=TractorMedia.MediaTypes.IMAGE)
        tractor.save()
        with mock.patch("events.photos._cached_thumbnail", side_effect=lambda path, width: mock.Mock(url=f"/media/{width}/{path}")):
            [listed] = self.get("tractors/")
            detail = self.get(f"tractors/{tractor.pk}/")
        want = {"thumb": "/media/600/r.jpg", "large": "/media/1600/r.jpg", "full": "/media/r.jpg"}
        self.assertEqual(listed["photo"], want)
        self.assertEqual(detail["photo"], want)
        self.assertEqual(detail["media"][0]["photo"], want)
        self.assertEqual(listed["primary_photo_url"], "r.jpg")

    def test_team_list_does_not_query_each_team(self):
        with self.assertNumQueries(3):
            self.get("teams/")
