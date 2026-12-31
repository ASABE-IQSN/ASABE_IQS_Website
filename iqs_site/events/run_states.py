"""Run-state names for pulls, durability and maneuverability runs.

The names are SCHEDULED, CHECKED_IN, ON_DECK, RUNNING, COMPLETED, SCRATCHED and
DNC. The event-side software still writes older names for three of them (see
OLD_NAMES), so rows can hold either. To test a row, use the groups below rather
than a single literal. To show one, use `shown_state` or `state_label`.

A STARTED row is not proof that a run is happening now: runs are often left at
STARTED after they end. Use the live feed (see live.views) for "on track now".
"""

OLD_NAMES = {
    "STARTED": "RUNNING",
    "FINISHED": "COMPLETED",
    "DID_NOT_COMPETE": "DNC",
}

UPCOMING = frozenset({"SCHEDULED", "CHECKED_IN", "ON_DECK"})
ACTIVE = frozenset({"RUNNING", "STARTED"})
DONE = frozenset({"COMPLETED", "FINISHED"})
SCRATCHED = "SCRATCHED"
DNC = frozenset({"DNC", "DID_NOT_COMPETE"})
# Won't run, so it takes no time in the schedule.
OUT = DNC | {SCRATCHED}


def current_name(state):
    """The current name for `state`, which may be an old one."""
    return OLD_NAMES.get(state, state)


def label(state):
    """`state` as people read it, such as "On deck"."""
    state = current_name(state) or ""
    return state if state == "DNC" else state.replace("_", " ").capitalize()


class RunStateMixin:
    """How a run model's `state` is shown on pages and in the API."""

    @property
    def shown_state(self):
        state = current_name(self.state)
        # Left behind by a past event, so it can't still be running.
        if state == "RUNNING" and self.event and not self.event.event_active:
            return "COMPLETED"
        return state

    @property
    def state_label(self):
        return label(self.shown_state)
