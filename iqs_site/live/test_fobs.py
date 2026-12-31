from datetime import timedelta

from django.utils import timezone

from devices.models import DeviceKey, FobPress, KeyFob
from live.models import StateChange
from live.test_run_state import MAN, PULL, RunStateTestCase


class FobTests(RunStateTestCase):
    def setUp(self):
        super().setUp()
        self.fob, self.key = self.make_fob("fob-man-1", MAN)
        self.press(MAN, "select_run", run_id=self.mans[0].pk)
        self.press(PULL, "select_run", run_id=self.pulls[0].pk)
        # Selected well before anyone presses a button.
        StateChange.objects.update(at=timezone.now() - timedelta(minutes=1))
        self.client.logout()
        self.seq = 0

    def make_fob(self, name, event):
        fob = KeyFob(name=name, event=event)
        key = fob.set_new_key()
        fob.save()
        return fob, key

    def send(self, button, expect=200, key=None, **extra):
        self.seq += 1
        r = self.client.post(
            "/live/api/state/fob",
            {"button": button, "boot_id": "a1", "seq": self.seq, "age_ms": 50, **extra},
            content_type="application/json", headers={"X-Ingest-Key": key or self.key})
        self.assertEqual(r.status_code, expect, r.content)
        return r.json()

    def track(self, event=MAN):
        return self.state()[event]["track"]

    def operator(self, *args, **kwargs):
        self.client.force_login(self.staff)
        self.press(*args, **kwargs)
        self.client.logout()

    def test_whole_run_with_history(self):
        for button, track, state in (("start", "running", "RUNNING"), ("hold", "held", "RUNNING"),
                                     ("start", "running", "RUNNING"), ("stop", "stopped", "COMPLETED")):
            self.assertEqual(self.send(button), {"ok": True})
            self.assertEqual((self.track(), self.row_state(self.mans[0])), (track, state))
        changes = StateChange.objects.filter(by_device=True, made_by="fob-man-1")
        self.assertEqual(list(changes.order_by("id").values_list("action", flat=True)),
                         ["start", "hold", "start", "finish"])

    def test_only_its_own_event(self):
        self.send("start", event=PULL, run_id=self.pulls[0].pk)
        self.assertEqual((self.track(), self.track(PULL)), ("running", "stopped"))
        self.assertEqual(self.row_state(self.mans[0]), "RUNNING")

    def test_only_an_active_fob_key(self):
        _, other = self.make_fob("fob-man-2", MAN)
        device = DeviceKey(name="pylon-1")
        device_key = device.set_new_key()
        device.save()
        KeyFob.objects.filter(pk=self.fob.pk).update(active=False)
        for key in (self.key, device_key, "wrong"):
            self.send("start", expect=401, key=key)
        self.assertEqual(self.track(), "stopped")
        self.assertEqual(self.send("start", key=other), {"ok": True})

    def test_pressing_twice_changes_nothing_more(self):
        for button in ("start", "hold", "stop"):
            self.send(button)
            seq = self.state()["seq"]
            self.assertEqual(self.send(button), {"ok": True})
            self.assertEqual(self.state()["seq"], seq)

    def test_repeat_gets_the_first_answer(self):
        self.send("start", seq=1)
        self.send("stop", seq=2)
        self.operator(MAN, "select_run", run_id=self.mans[1].pk)
        seq = self.state()["seq"]
        # Even when it is old by now.
        self.assertEqual(self.send("start", seq=1, age_ms=9000), {"ok": True})
        self.assertEqual(self.send("stop", seq=2), {"ok": True})
        self.assertEqual((self.state()["seq"], self.track()), (seq, "stopped"))

    def test_repeat_of_a_refused_press_stays_refused(self):
        refused = self.send("stop", seq=1)
        self.assertFalse(refused["ok"])
        self.send("start", seq=2)
        self.assertEqual(self.send("stop", seq=1), refused)
        self.assertEqual(self.track(), "running")

    def test_old_and_overtaken_presses_are_refused(self):
        self.assertIn("too late", self.send("start", age_ms=5001)["error"])
        self.send("hold", seq=20)
        self.assertIn("later press", self.send("start", seq=19)["error"])
        self.assertEqual(self.track(), "stopped")
        # Counting starts again when the fob restarts.
        self.assertEqual(self.send("start", seq=1, boot_id="b2"), {"ok": True})

    def test_press_from_before_someone_elses_change_is_refused(self):
        self.send("start")
        self.operator(MAN, "finish")
        self.operator(MAN, "start", run_id=self.mans[1].pk)
        self.assertIn("changed after", self.send("stop", age_ms=3000)["error"])
        self.assertEqual(self.track(), "running")

    def test_its_own_change_or_a_check_in_does_not_get_in_the_way(self):
        self.send("start", age_ms=0)
        self.operator(MAN, "check_in", run_id=self.mans[2].pk)
        self.assertEqual(self.send("stop", age_ms=3000), {"ok": True})

    def test_refusals_say_why(self):
        self.operator(PULL, "start")
        self.assertIn("pull run is still live", self.send("start")["error"])
        self.assertIn("isn't live", self.send("stop")["error"])
        self.assertEqual(FobPress.objects.exclude(error="").count(), 2)

    def test_never_starts_the_run_after(self):
        self.send("start")
        self.send("stop")
        self.assertFalse(self.send("start")["ok"])
        self.assertEqual(self.row_state(self.mans[1]), "SCHEDULED")

    def test_bad_messages(self):
        for bad in ({"button": "dnc"}, {"button": ["start"]}, {"seq": -1}, {"seq": True},
                    {"age_ms": None}, {"age_ms": 1.5}, {"boot_id": ""}, {"boot_id": "x" * 33}):
            self.send(**{"button": "start", **bad}, expect=400)
        r = self.client.post("/live/api/state/fob", "[", content_type="application/json",
                             headers={"X-Ingest-Key": self.key})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.track(), "stopped")
