"""Key fobs: handheld buttons that start, hold and stop runs at the track.

The message is in the mega repo's docs/spec/interfaces.md. A press acts on the run
that is selected on run control. The fob has no screen, so where an operator sends
the last state they saw, a fob says how long ago its button was pressed.
"""
from datetime import timedelta

from django.db import IntegrityError
from django.utils import timezone

from devices.models import FobPress, KeyFob, hash_key
from events.run_states import DNC, DONE

from . import run_state

MAX_AGE_MS = 5000
# Each button's action on run control. Stop ends the run, as Finish does there.
BUTTONS = {"start": "start", "hold": "hold", "stop": "finish"}


class _Repeat(Exception):
    """This press was already answered."""


def find(key):
    """The fob with this key, unless it is turned off."""
    return KeyFob.objects.filter(key_hash=hash_key(key), active=True).first()


def _whole(data, name):
    value = data.get(name)
    if type(value) is not int or not 0 <= value < 2**31:
        raise ValueError(f"{name} must be a whole number, 0 or more.")
    return value


def _already_so(kind, button, run):
    """The run is already how this button would leave it, such as after a double press."""
    if button == "stop":
        return not run["open"] and run_state.MODELS[kind].objects.filter(
            pk=run["run_id"], state__in=DONE | DNC).exists()
    return run["track"] == {"start": "running", "hold": "held"}[button]


def _changed_since(fob, pressed_at):
    """Whether anyone else changed the run after the button was pressed."""
    changes = (run_state.StateChange.objects.filter(kind=fob.event, at__gt=pressed_at)
               .exclude(by_device=True, made_by=fob.name))
    return any({"run_id", "track", "state"} & new.keys()
               for new in changes.values_list("new", flat=True))


def press(fob, data):
    """Do what one press asks. Returns why it was refused, or "" if it worked.

    Raises ValueError if the message is bad.
    """
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object.")
    button, boot_id = data.get("button"), data.get("boot_id")
    if not isinstance(button, str) or button not in BUTTONS:
        raise ValueError(f"button must be one of: {', '.join(BUTTONS)}.")
    if not isinstance(boot_id, str) or not 0 < len(boot_id) <= 32:
        raise ValueError("boot_id must be text, up to 32 characters.")
    seq, age_ms = _whole(data, "seq"), _whole(data, "age_ms")
    pressed_at = timezone.now() - timedelta(milliseconds=age_ms)
    this = {"fob": fob, "boot_id": boot_id, "seq": seq}

    def check(run):
        if FobPress.objects.filter(**this).exists():
            raise _Repeat
        if FobPress.objects.filter(fob=fob, boot_id=boot_id, seq__gt=seq).exists():
            raise run_state.Refused("A later press got here first.")
        # Looked at again here, because this may have waited for another change.
        if timezone.now() - pressed_at > timedelta(milliseconds=MAX_AGE_MS):
            raise run_state.Refused("This press got here too late.")
        try:
            FobPress.objects.create(**this, button=button)
        except IntegrityError:  # another copy was refused just now
            raise _Repeat from None
        if _already_so(fob.event, button, run):
            return False
        if _changed_since(fob, pressed_at):
            raise run_state.Refused("The run changed after the button was pressed.")
        return True

    error = ""
    try:
        run_state.act(fob.event, BUTTONS[button], {}, made_by=fob.name, by_device=True, check=check)
    except _Repeat:
        pass
    except run_state.Refused as e:
        error = str(e)
    # A press that worked is already saved, together with its change.
    saved, _ = FobPress.objects.get_or_create(**this, defaults={"button": button, "error": error})
    return saved.error
