import json
from unittest import mock

from django.db import connection
from django.test import TransactionTestCase
from django.utils import timezone

from events.models import (
    DurabilityRun, Event, Hook, ManeuverabilityRun, Pull, PullData, Team, Tractor, TractorEvent)
from live.models import StateChange
from recording.management.commands.record_ingest import Command
from recording.models import SavedRun

T0 = 1800000000.25


class ReplayRunTests(TransactionTestCase):
    def setUp(self):
        self.event = Event.objects.create(event_name="IQS", event_active=True)
        self.team = Team.objects.create(team_name="Purdue", team_number="103")
        self.hook = Hook.objects.create(event=self.event, hook_name="Hook 1")
        tractor = Tractor.objects.create(tractor_name="Rusty", original_team=self.team, year=2027)
        self.pull = Pull.objects.create(team=self.team, event=self.event, hook=self.hook,
                                        tractor=tractor, state="COMPLETED")
        self.sent = 0

    def add_time_column(self):
        """As in the real pull_data, which has a column that our model leaves out."""
        with connection.cursor() as cursor:
            cursor.execute("ALTER TABLE pull_data ADD COLUMN time double precision NULL")
        self.addCleanup(self.drop_time_column)

    def drop_time_column(self):
        with connection.cursor() as cursor:
            cursor.execute("ALTER TABLE pull_data DROP COLUMN time")

    def record(self, stream, *payloads):
        """Save readings the way the recorder does, and then the finished run."""
        command = Command(stdout=mock.Mock())
        entries = []
        for p in payloads:
            self.sent += 1
            entries.append((f"{self.sent}-0", {"data": json.dumps(p)}))
        command._persist(mock.Mock(), stream, entries)
        return command

    def finish(self, command):
        command.last_reading = {}
        command.next_check = 0
        command._save_finished_runs()

    def sled(self, *readings):
        return self.record("ingest:pull:data", *(
            {"pull_id": self.pull.pk, "ts": T0 + t, "speed": v, "force": f, "distance": d}
            for t, d, v, f in readings))

    def started(self, kind, run_id, at):
        StateChange.objects.create(seq=1, event_id=self.event.pk, kind=kind, action="start",
                                   run_id=run_id, old={}, new={"started_at": at}, made_by="op")

    def ended(self, kind, run_id, at):
        StateChange.objects.create(seq=2, event_id=self.event.pk, kind=kind, action="finish",
                                   run_id=run_id, old={}, new={"ended_at": at}, made_by="op")

    def get(self, run_type, run_id, expect=200):
        r = self.client.get(f"/api/v1/replay/{run_type}/{run_id}/")
        self.assertEqual(r.status_code, expect, r.content)
        return r.json()

    def test_pull_in_time_order(self):
        self.add_time_column()
        self.started("pull", self.pull.pk, T0 - 1.5)
        self.ended("pull", self.pull.pk, T0 + 9)
        # The sled can settle back a little, which sorting by distance would hide.
        self.finish(self.sled((0.5, 9.5, 1.1, 300), (0, 1, 0, 100), (0.75, 9.25, None, 50)))
        self.assertEqual(self.get("pull", self.pull.pk), {
            "run_type": "pull", "run_id": self.pull.pk, "event_id": self.event.pk,
            "team_id": self.team.pk, "team_name": "Purdue", "team_number": "103",
            "tractor_id": self.pull.tractor_id, "tractor_name": "Rusty", "hook_id": self.hook.pk, "hook_name": "Hook 1",
            "state": "COMPLETED", "complete": True, "started_at": T0 - 1.5,
            "ended_at": T0 + 9,
            "samples": {"t": [1.5, 2.0, 2.25], "distance": [1, 9.5, 9.25],
                        "speed_mph": [0, 7.5, None], "force": [100, 300, 50]}})

    def test_pull_from_before_run_control(self):
        """It counts from the start pull_recorder used, to better than a second."""
        self.add_time_column()
        for t in (2.5, 0.25):
            row = PullData.objects.create(pull=self.pull, pull_time=t, distance=t, speed=0,
                                          chain_force=0)
            with connection.cursor() as cursor:
                cursor.execute("UPDATE pull_data SET time = %s WHERE data_id = %s", [T0 + t, row.pk])
        d = self.get("pull", self.pull.pk)
        self.assertEqual((d["started_at"], d["samples"]["t"]), (T0, [0.25, 2.5]))

    def test_speed_from_pull_recorder_is_corrected(self):
        """Its rows have the sled's own speed. Ours, in the first test, are already mph."""
        PullData.objects.create(pull=self.pull, pull_time=0, distance=1, speed=1.1)
        self.assertEqual(self.get("pull", self.pull.pk)["samples"]["speed_mph"], [7.5])

    def test_pull_whose_readings_have_no_time_of_their_own(self):
        for t in (2.5, 0.25):
            PullData.objects.create(pull=self.pull, pull_time=t, distance=t)
        d = self.get("pull", self.pull.pk)
        self.assertEqual((d["started_at"], d["samples"]["t"]), (None, [0.25, 2.5]))
        Pull.objects.filter(pk=self.pull.pk).update(start_time=1800000000)
        d = self.get("pull", self.pull.pk)
        self.assertEqual((d["started_at"], d["samples"]["t"]), (1800000000, [0.25, 2.5]))

    def test_complete_once_everything_is_saved(self):
        Pull.objects.filter(pk=self.pull.pk).update(state="RUNNING")
        self.assertFalse(self.get("pull", self.pull.pk)["complete"])
        command = self.sled((0, 1, 0, 100))
        Pull.objects.filter(pk=self.pull.pk).update(state="FINISHED")
        self.assertFalse(self.get("pull", self.pull.pk)["complete"])
        self.finish(command)
        d = self.get("pull", self.pull.pk)
        self.assertEqual((d["complete"], d["state"], d["samples"]["force"]),
                         (True, "COMPLETED", [100]))

    def test_durability(self):
        run = DurabilityRun.objects.create(team=self.team, event=self.event, run_order=1,
                                           state="COMPLETED", updated_at=timezone.now())
        self.record("ingest:dur:clock", *(
            {"run_id": run.pk, "ts": T0 + t, "lap_count": n, "time_remaining": left}
            for t, n, left in ((0.05, 0, 1200), (0.15, 1, 1199.9))))
        self.finish(self.record("ingest:load_toad", *(
            {"run_id": run.pk, "ts": T0 + i / 100, "speed": 5, "drive_pressure": i}
            for i in range(21))))
        d = self.get("durability", run.pk)
        self.assertEqual((d["complete"], d["started_at"], d["hook_id"]), (True, T0, None))
        self.assertEqual(d["samples"], {
            "t": [0, 0.1, 0.2], "speed_mph": [5, 5, 5], "pressure": [0, 10, 20],
            "lap_count": [None, 0, 1], "time_remaining": [None, 1200, 1199.9]})

    def test_durability_uses_the_counter_that_was_in_charge(self):
        run = DurabilityRun.objects.create(team=self.team, event=self.event, run_order=1,
                                           state="COMPLETED", updated_at=timezone.now())
        self.record("ingest:dur:clock",
                    {"run_id": run.pk, "ts": T0, "lap_count": 7, "time_remaining": 1200},
                    {"run_id": run.pk, "ts": T0 + 0.01, "lap_count": 3, "time_remaining": 1200,
                     "source": "website"})
        self.finish(self.record("ingest:load_toad", {
            "run_id": run.pk, "ts": T0 + 1, "speed": 5, "drive_pressure": 10}))
        self.assertEqual(self.get("durability", run.pk)["samples"]["lap_count"], [3])

    def test_maneuverability(self):
        run = ManeuverabilityRun.objects.create(team=self.team, event=self.event, run_order=1,
                                                state="COMPLETED", updated_at=timezone.now())
        self.started("maneuverability", run.pk, T0)
        self.ended("maneuverability", run.pk, T0 + 61.5)
        d = self.get("maneuverability", run.pk)
        self.assertEqual(d["ended_at"], T0 + 61.5)
        ManeuverabilityRun.objects.update(state="RUNNING")  # reopened
        TractorEvent.objects.create(event=self.event, team=self.team, tractor=self.pull.tractor)
        d2 = self.get("maneuverability", run.pk)
        self.assertEqual((d2["ended_at"], d2["tractor_name"]), (None, "Rusty"))
        self.assertEqual((d["team_name"], d["tractor_name"], d["started_at"], d["samples"]),
                         ("Purdue", None, T0, {"t": []}))

    def test_no_such_run(self):
        self.get("pull", 999, expect=404)
        self.get("tug", self.pull.pk, expect=404)
        self.assertFalse(SavedRun.objects.exists())
