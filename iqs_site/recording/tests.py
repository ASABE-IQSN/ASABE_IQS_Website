import json
from unittest import mock

from django.db import OperationalError
from django.test import TransactionTestCase
from django.utils import timezone

from events.models import (
    DurabilityData, DurabilityRun, EngineData, Event, Hook, Pull, PullData, Team)
from live.models import LiveState
from recording import results
from recording.management.commands.record_ingest import Command
from recording.models import (
    EngineDataPoint, LoadToadDataPoint, PullDataPoint, PylonPass, SavedRun)
from recording.streams import REGISTRY


class RecorderTests(TransactionTestCase):  # a failed insert would poison TestCase's own transaction
    def setUp(self):
        self.redis = mock.Mock()
        self.command = Command(stdout=mock.Mock())

    def save(self, stream, *payloads):
        entries = [(f"{i}-0", p if p is None else {"data": p if isinstance(p, str) else json.dumps(p)})
                   for i, p in enumerate(payloads, 1)]
        return self.command._persist(self.redis, stream, entries)

    def acked(self):
        return [i for call in self.redis.xack.call_args_list for i in call.args[2:]]

    def test_saves_and_acknowledges(self):
        self.assertEqual(self.save("ingest:pull:data", {"pull_id": 7, "force": 900.5, "ts": 1800000000.25}), 1)
        row = PullDataPoint.objects.get()
        self.assertEqual((row.pull_id, row.force, row.event_ts.timestamp()), (7, 900.5, 1800000000.25))
        self.assertEqual(self.acked(), ["1-0"])

    def test_reading_given_twice_is_saved_once(self):
        self.save("ingest:load_toad", {"speed": 1})
        self.save("ingest:load_toad", {"speed": 1}, {"speed": 2})
        self.assertEqual(LoadToadDataPoint.objects.count(), 2)

    def test_bad_reading_does_not_hold_up_the_rest(self):
        saved = self.save("ingest:pull:data", {"force": 1}, {"force": "abc"}, "not json", "[1]", None,
                          '{"force": NaN, "speed": 1e999}', {"force": 2, "ts": 1e30})
        self.assertEqual(saved, 4)
        self.assertEqual(len(self.acked()), 7)
        self.assertEqual(PullDataPoint.objects.get(stream_id="2-0").raw, {"force": "abc"})
        self.assertEqual(PullDataPoint.objects.get(stream_id="6-0").raw, {"force": None, "speed": None})
        self.assertIsNone(PullDataPoint.objects.get(stream_id="7-0").event_ts)

    def test_nothing_acknowledged_when_the_database_is_down(self):
        with mock.patch.object(PullDataPoint.objects, "bulk_create",
                               side_effect=OperationalError(2006, "gone away")):
            with self.assertRaises(OperationalError):
                self.save("ingest:pull:data", {"force": 1})
        self.assertEqual(self.acked(), [])

    def test_engine_and_pylon_columns(self):
        self.save("ingest:engine:data", {"run_type": "durability", "run_id": 3, "eng_speed": 2100})
        self.save("ingest:pylon:pass", {"pylon_id": 2, "boot_id": "a", "seq": 9, "ts": 1.5, "distance_cm": 40})
        self.assertEqual(EngineDataPoint.objects.get().run_type, "durability")
        self.assertEqual(PylonPass.objects.get().seq, 9)

    def test_every_stream_has_its_own_table(self):
        # stream ids are only unique within one stream
        models = [model for model, _ in REGISTRY.values()]
        self.assertEqual(len(models), len(set(models)))


T0 = 1800000000


class SavedRunTests(TransactionTestCase):
    """What a finished run leaves in the tables the website reads."""

    def setUp(self):
        self.event = Event.objects.create(event_name="IQS", event_active=True)
        self.team = Team.objects.create(team_name="A", team_number="1", team_abbreviation="A")
        hook = Hook.objects.create(event=self.event, hook_name="Hook 1")
        self.pull = Pull.objects.create(team=self.team, event=self.event, hook=hook)
        self.dur = DurabilityRun.objects.create(team=self.team, event=self.event, run_order=1,
                                                updated_at=timezone.now())
        self.command = Command(stdout=mock.Mock())
        self.sent = 0

    def record(self, stream, *payloads):
        entries = []
        for p in payloads:
            self.sent += 1
            entries.append((f"{self.sent}-0", {"data": json.dumps(p)}))
        self.command._persist(mock.Mock(), stream, entries)

    def sled(self, *readings):
        self.record("ingest:pull:data", *(
            {"pull_id": self.pull.pk, "ts": T0 + t, "speed": v, "force": f, "distance": d}
            for t, v, f, d in readings))

    def finish(self, quiet=True):
        """Let the recorder look for finished runs, as if the last reading was a while ago."""
        if quiet:
            self.command.last_reading = {}
        self.command.next_check = 0
        self.command._save_finished_runs()

    def chart(self):
        return list(PullData.objects.filter(pull=self.pull).order_by("data_id")
                    .values_list("pull_time", "speed", "chain_force", "distance"))

    def saved(self):
        return SavedRun.objects.get(kind="pull")

    def test_pull(self):
        # Out of order, and with one reading sent twice.
        self.sled((0.5, 1.5, 300, 4), (0, 1, 100, 0), (0.5, 1.5, 300, 4), (2.75, 0, 50, 9.5))
        self.record("ingest:pull:data", {"pull_id": None, "ts": T0 + 9, "speed": 9, "distance": 99})
        self.finish()
        self.assertEqual(self.chart(),
                         [(0, 6.82, 100, 0), (0.5, 10.23, 300, 4), (2.75, 0, 50, 9.5)])
        self.pull.refresh_from_db()
        self.assertEqual((self.pull.final_distance, self.pull.top_speed, self.pull.start_time,
                          self.pull.end_time), (9.5, 10.23, T0, T0 + 3))
        self.assertFalse(self.saved().stale)

    def test_speed_is_the_one_ingest_worked_out(self):
        self.record("ingest:pull:data", {"pull_id": self.pull.pk, "ts": T0, "speed": 1,
                                         "speed_mph": 6.5, "force": 1, "distance": 1})
        self.finish()
        self.assertEqual(self.chart()[0][1], 6.5)
        self.assertTrue(results.speed_is_mph(self.pull.pk))

    def test_a_pull_saved_before_speeds_were_in_mph(self):
        """It is known to be the old kind, until it is saved again."""
        self.sled((0, 1, 100, 1))
        PullData.objects.create(pull=self.pull, pull_time=0, speed=1, chain_force=100, distance=1)
        Pull.objects.filter(pk=self.pull.pk).update(top_speed=1, final_distance=1)
        SavedRun.objects.filter(kind="pull").update(
            stale=False, rows={"pull_data": 1}, results={"top_speed": 1, "final_distance": 1})
        self.assertFalse(results.speed_is_mph(self.pull.pk))
        SavedRun.objects.update(stale=True)
        self.finish()
        self.assertEqual(self.chart()[0][1], 6.82)
        self.pull.refresh_from_db()
        self.assertEqual(self.pull.top_speed, 6.82)
        self.assertTrue(results.speed_is_mph(self.pull.pk))

    def test_waits_until_the_run_is_over(self):
        self.sled((0, 1, 100, 1))
        self.finish(quiet=False)
        self.assertEqual(self.chart(), [])
        state = LiveState.objects.create(
            pk=1, runs={"pull": {"run_id": self.pull.pk, "open": True, "track": "held"}})
        self.finish()
        self.assertEqual(self.chart(), [])
        state.runs["pull"]["open"] = False
        state.save()
        self.finish()
        self.assertEqual(len(self.chart()), 1)

    def test_late_reading_is_added(self):
        self.sled((0, 1, 100, 1), (2, 1, 100, 5))
        self.finish()
        self.sled((1, 3, 200, 3))
        self.finish()
        self.assertEqual([d for *_, d in self.chart()], [1, 3, 5])
        self.pull.refresh_from_db()
        self.assertEqual((self.pull.final_distance, self.pull.top_speed), (5, 20.45))

    def test_a_restarted_recorder_still_saves_the_run(self):
        self.sled((0, 1, 100, 1))
        self.command = Command(stdout=mock.Mock())
        self.finish(quiet=False)
        self.assertEqual(len(self.chart()), 1)

    def test_rows_from_pull_recorder_are_left_alone(self):
        self.sled((0, 1, 100, 1))
        PullData.objects.create(pull=self.pull, distance=2, speed=2, chain_force=2, pull_time=0)
        self.finish()
        self.assertEqual(len(self.chart()), 1)
        self.pull.refresh_from_db()
        self.assertIsNone(self.pull.final_distance)
        self.assertIn("pull_data left alone", self.saved().note)
        self.assertEqual(self.saved().results["final_distance"], 1)  # to compare the two
        self.assertFalse(results.speed_is_mph(self.pull.pk))

    def test_a_result_typed_in_by_hand_is_kept(self):
        self.sled((0, 1, 100, 1))
        self.finish()
        Pull.objects.filter(pk=self.pull.pk).update(final_distance=1.25)
        for t in (1, 2):  # still kept the second time
            self.sled((t, 4, 100, 7))
            self.finish()
        self.pull.refresh_from_db()
        self.assertEqual((self.pull.final_distance, self.pull.top_speed), (1.25, 27.27))
        self.assertIn("final_distance kept", self.saved().note)

    def test_durability(self):
        def clock(t, laps, left):
            return {"run_id": self.dur.pk, "ts": T0 + t, "lap_count": laps, "time_remaining": left}

        self.record("ingest:dur:clock", clock(1, 0, 1200), clock(3, 1, 1198), clock(9, 0, 1200))
        self.record("ingest:load_toad", *(
            {"run_id": self.dur.pk, "ts": T0 + t, "speed": 2, "drive_pressure": p}
            for t, p in ((0, 10), (4, 30), (2, 20), (5, None))))
        self.finish()
        self.assertEqual(
            list(DurabilityData.objects.order_by("durability_data_id")
                 .values_list("speed", "pressure", "power", "lap_count", "time_remaining")),
            [(2, 10, 20, None, None), (2, 20, 40, 0, 1200), (2, 30, 60, 1, 1198)])
        self.dur.refresh_from_db()
        self.assertEqual(self.dur.total_laps, 1)

    def test_laps_counted_by_the_website(self):
        def clock(t, laps, **kw):
            return {"run_id": self.dur.pk, "ts": T0 + t, "lap_count": laps, "time_remaining": 1200 - t, **kw}

        def laps_now(*reports):
            self.record("ingest:dur:clock", *reports)
            self.record("ingest:load_toad", {"run_id": self.dur.pk, "ts": reports[-1]["ts"] + 0.1,
                                             "speed": 2, "drive_pressure": 9})
            self.finish()
            self.dur.refresh_from_db()
            return self.dur.total_laps

        web = {"source": "website"}
        # Side by side, the website's count is the one that is used, even if it corrects itself down.
        self.assertEqual(laps_now(clock(1, 1, **web), clock(1.2, 1), clock(9, 4, **web), clock(9.2, 5),
                                  clock(10, 3, **web)), 3)
        self.assertEqual(DurabilityData.objects.get().lap_count, 3)
        # Switched back to the on-site counter before the end, so that one is right.
        self.assertEqual(laps_now(clock(60, 9), clock(61, 0)), 9)

    def test_engine(self):
        for kind, run in (("pull", self.pull), ("durability", self.dur), (None, None)):
            self.record("ingest:engine:data", {"run_type": kind, "run_id": run and run.pk,
                                               "ts": T0, "eng_speed": 2100, "oil_temp": "hot"})
        self.finish()
        self.assertEqual(
            sorted(EngineData.objects.values_list("time", "eng_speed", "oil_temp", "pull_id",
                                                  "durability_run_id"), key=str),
            sorted([(T0, 2100, None, self.pull.pk, None), (T0, 2100, None, None, self.dur.pk)],
                   key=str))

    def test_one_bad_run_does_not_stop_the_others(self):
        self.record("ingest:pull:data", {"pull_id": 999, "ts": T0}, {"pull_id": "x", "ts": T0})
        self.sled((0, 1, 100, 1))
        real = results._SAVE["pull"]

        def save(saved):
            if saved.run_id == 999:
                raise ValueError("broken")
            real(saved)

        with mock.patch.dict(results._SAVE, pull=save):
            self.finish()
        self.assertIn("broken", SavedRun.objects.get(run_id=999).note)
        self.assertEqual(len(self.chart()), 1)
        self.assertFalse(SavedRun.objects.filter(stale=True).exists())

    def test_a_page_with_no_chart_yet_is_not_cached(self):
        url = f"/pulls/{self.pull.pk}"
        self.assertIn("no-store", self.client.get(url, follow=True)["Cache-Control"])
        self.sled((0, 1, 100, 1))
        self.finish()
        self.assertNotIn("no-store", self.client.get(url, follow=True)["Cache-Control"])
