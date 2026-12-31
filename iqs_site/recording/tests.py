import json
from unittest import mock

from django.db import OperationalError
from django.test import TransactionTestCase

from recording.management.commands.record_ingest import Command
from recording.models import EngineDataPoint, LoadToadDataPoint, PullDataPoint, PylonPass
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
