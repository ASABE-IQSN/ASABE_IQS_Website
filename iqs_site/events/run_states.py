"""Run-state groupings for pulls, durability and maneuverability runs.

Rows are written by this site *and* by the event-side software, which uses its
own vocabulary (CHECKED_IN, ON_DECK, STARTED, FINISHED). Compare against these
groups rather than a single literal.

A STARTED row is not proof that a run is happening now: runs are often left at
STARTED after they end. Use the live feed (see live.views) for "on track now".
"""

UPCOMING = frozenset({"SCHEDULED", "CHECKED_IN", "ON_DECK"})
ACTIVE = frozenset({"RUNNING", "STARTED"})
DONE = frozenset({"COMPLETED", "FINISHED"})
SCRATCHED = "SCRATCHED"
