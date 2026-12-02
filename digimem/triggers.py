"""Noticing that a library changed, and waiting for the changes to stop.

Someone renaming twenty faces should get one sync afterwards, not twenty while
they work. So a change does not start a run; it sets a time, and further
changes push that time out, up to a limit.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

LOG = logging.getLogger(__name__)

DIGIKAM_CHANGED = "digikam_changed"
DIGIKAM_CLOSED = "digikam_closed"
MEMORIES_CHANGED = "memories_changed"
INTERVAL = "interval"

# However busy a library is, it still syncs about this often.
QUIET_CAP_MINUTES = 60

# Where the watcher keeps what it knows between ticks.
PENDING = "pending_trigger"
DIGIKAM_FINGERPRINT = "last_synced_digikam_fingerprint"
MEMORIES_FINGERPRINT = "last_synced_memories_fingerprint"
DIGIKAM_MTIME = "last_digikam_mtime"
MEMORIES_CHECKED_AT = "last_memories_check_at"
IN_FLIGHT = "in_flight_fingerprints"
# What the last poll saw, as opposed to what was last synced. Without this, a
# change that is already waiting would be re-noticed on every poll and keep
# pushing its own start time further away.
DIGIKAM_SEEN = "last_seen_digikam_fingerprint"
MEMORIES_SEEN = "last_seen_memories_fingerprint"
LAST_COMPLETED_AT = "last_completed_at"
# The same four values again, per person. A change that names one person can
# be synced by looking at that person, which is minutes of scanning saved.
DIGIKAM_PEOPLE = "last_synced_digikam_people"
MEMORIES_PEOPLE = "last_synced_memories_people"
DIGIKAM_PEOPLE_SEEN = "last_seen_digikam_people"
MEMORIES_PEOPLE_SEEN = "last_seen_memories_people"

# A run that reached one of these told us the truth about both libraries.
SETTLED_STATUSES = frozenset(
    {"applied", "applied_with_issues", "no_changes", "previewed", "deferred", "apply_failed"}
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _tags_enabled(settings: dict[str, Any]) -> bool:
    """Whether a tag change in digiKam is worth a sync."""
    return bool((settings.get("sync") or {}).get("tags_to_memories"))


def _parse(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


@dataclass
class Pending:
    """Changes seen but not yet acted on."""

    reasons: list[str] = field(default_factory=list)
    first_change_at: datetime | None = None
    start_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "reasons": list(self.reasons),
            "first_change_at": self.first_change_at.isoformat() if self.first_change_at else None,
            "start_at": self.start_at.isoformat() if self.start_at else None,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "Pending":
        if not isinstance(data, dict):
            return cls()
        reasons = data.get("reasons")
        return cls(
            reasons=[str(item) for item in reasons] if isinstance(reasons, list) else [],
            first_change_at=_parse(data.get("first_change_at")),
            start_at=_parse(data.get("start_at")),
        )

    @property
    def waiting(self) -> bool:
        return bool(self.reasons)


def note_change(
    pending: Pending,
    reason: str,
    now: datetime,
    quiet_minutes: float,
    cap_minutes: float = QUIET_CAP_MINUTES,
) -> Pending:
    """Record a change and work out when the sync should start.

    Each new change pushes the start out by the quiet period, but never past
    the cap measured from the first change, so an afternoon of editing still
    syncs hourly.
    """
    first = pending.first_change_at or now
    reasons = list(pending.reasons)
    if reason not in reasons:
        reasons.append(reason)
    latest = first + timedelta(minutes=max(0.0, cap_minutes))
    start = min(now + timedelta(minutes=max(0.0, quiet_minutes)), latest)
    return Pending(reasons=reasons, first_change_at=first, start_at=start)


def is_due(pending: Pending, now: datetime) -> bool:
    return bool(pending.reasons) and pending.start_at is not None and pending.start_at <= now


def primary_reason(pending: Pending) -> str:
    """The reason to show. The first one seen started the wait."""
    return pending.reasons[0] if pending.reasons else INTERVAL


class TriggerWatcher:
    """Polls both libraries and decides when a sync is due."""

    def __init__(self, app: Any):
        self.app = app
        self.state = app.state

    # ------------------------------------------------------------- settings

    def automation(self) -> dict[str, Any]:
        return dict(self.app.settings.load().get("automation") or {})

    # --------------------------------------------------------------- memory

    def pending(self) -> Pending:
        return Pending.from_dict(self.state.get_state(PENDING))

    def save_pending(self, pending: Pending) -> None:
        if pending.waiting:
            self.state.set_state(PENDING, pending.to_dict())
        else:
            self.state.clear_state(PENDING)

    def clear(self) -> None:
        self.state.clear_state(PENDING)

    def observe(
        self,
        pending: Pending,
        reason: str,
        current: str,
        seen_key: str,
        synced_key: str,
        now: datetime,
    ) -> Pending:
        """Fold one observation into the pending state.

        A value that differs from the last sync is work to do. A value that
        also differs from the previous poll is a *fresh* change, and only that
        extends the quiet period.
        """
        previously_seen = self.state.get_state(seen_key)
        self.state.set_state(seen_key, current)
        if current == self.state.get_state(synced_key):
            return pending
        if current == previously_seen and reason in pending.reasons:
            return pending
        LOG.info("%s since the last sync", reason.replace("_", " ").capitalize())
        return note_change(
            pending, reason, now,
            float(self.automation().get("quiet_period_minutes") or 10),
        )

    # ---------------------------------------------------------- the checks

    def check_digikam(self, pending: Pending, now: datetime, digikam_running: bool) -> Pending:
        """Look at digiKam, but never while it is open and mid-write."""
        if digikam_running:
            return pending
        settings = self.app.settings.load()
        database = settings.get("digikam_db")
        if not database:
            return pending
        from . import fingerprint as fingerprint_module

        mtime = fingerprint_module.source_mtime(database)
        if mtime and mtime == self.state.get_state(DIGIKAM_MTIME):
            return pending
        self.state.set_state(DIGIKAM_MTIME, mtime)
        try:
            seen = fingerprint_module.read_digikam(
                database, include_tags=_tags_enabled(settings)
            )
        except Exception:
            LOG.exception("Could not read the digiKam library")
            return pending
        self.state.set_state(DIGIKAM_PEOPLE_SEEN, seen.people)
        return self.observe(
            pending, DIGIKAM_CHANGED, seen.value, DIGIKAM_SEEN, DIGIKAM_FINGERPRINT, now
        )

    def check_memories(self, pending: Pending, now: datetime) -> Pending:
        """Ask Nextcloud whether anything moved, no more often than configured."""
        interval = float(self.automation().get("check_interval_minutes") or 5)
        last = _parse(self.state.get_state(MEMORIES_CHECKED_AT))
        if last is not None and (now - last) < timedelta(minutes=interval):
            return pending
        self.state.set_state(MEMORIES_CHECKED_AT, now.isoformat())
        try:
            seen = self.app.memories_changes()
        except Exception as error:
            LOG.debug("Could not read the Memories fingerprint: %s", error)
            return pending
        if seen is None:
            return pending
        self.state.set_state(MEMORIES_PEOPLE_SEEN, dict(seen.people))
        return self.observe(
            pending, MEMORIES_CHANGED, seen.value, MEMORIES_SEEN, MEMORIES_FINGERPRINT, now
        )

    def check_interval(self, pending: Pending, now: datetime) -> Pending:
        """The safety net for anything the fingerprints miss."""
        hours = float(self.automation().get("fallback_interval_hours") or 24)
        last = _parse(self.state.get_state(LAST_COMPLETED_AT))
        if last is None:
            self.state.set_state(LAST_COMPLETED_AT, now.isoformat())
            return pending
        if (now - last) < timedelta(hours=hours):
            return pending
        if INTERVAL in pending.reasons:
            return pending
        LOG.info("The fallback interval has elapsed since the last sync")
        # No quiet period: nothing is changing, so there is nothing to wait for.
        return note_change(pending, INTERVAL, now, 0.0)

    # ------------------------------------------------------------- who changed

    def changed_people(self) -> set[str] | None:
        """Who has changed since the last sync, or None if it cannot be said.

        None is the answer whenever a library has moved but cannot attribute
        the movement: an older companion app, or a digiKam change outside any
        person's faces. The caller then looks at everyone, as it always did.
        """
        from . import fingerprint as fingerprint_module

        names: set[str] = set()
        for value_seen, value_synced, people_seen, people_synced in (
            (DIGIKAM_SEEN, DIGIKAM_FINGERPRINT, DIGIKAM_PEOPLE_SEEN, DIGIKAM_PEOPLE),
            (MEMORIES_SEEN, MEMORIES_FINGERPRINT, MEMORIES_PEOPLE_SEEN, MEMORIES_PEOPLE),
        ):
            moved = self.state.get_state(value_seen) != self.state.get_state(value_synced)
            side = fingerprint_module.changed_people(
                self.state.get_state(people_synced), self.state.get_state(people_seen)
            )
            if moved and not side:
                return None
            if fingerprint_module.TAGS_KEY in side:
                # Tags belong to no one, and only a full run sends them.
                return None
            names |= side
        return names

    def scope_for(self, reason: str) -> str | None:
        """The one person this sync can look at, or None for everyone.

        A full preview of this library takes minutes, and most of what
        triggers one is a single person being named or corrected.
        """
        if reason == INTERVAL:
            # The fallback is there to catch what the fingerprints missed, so
            # it must not let them narrow it.
            return None
        names = self.changed_people()
        if names is None or len(names) != 1:
            return None
        return next(iter(names)) or None

    # --------------------------------------------------- fingerprint bookkeeping

    def _read_both(self) -> dict[str, Any]:
        """Measure both libraries. None for one that could not be read."""
        from . import fingerprint as fingerprint_module

        settings = self.app.settings.load()
        database = settings.get("digikam_db")
        digikam = None
        if database:
            try:
                digikam = fingerprint_module.read_digikam(
                    database, include_tags=_tags_enabled(settings)
                )
            except Exception:
                digikam = None
        memories = None
        try:
            memories = self.app.memories_changes()
        except Exception:
            memories = None
        return {"digikam": digikam, "memories": memories}

    def stash_for_run(self, run_id: int) -> None:
        """Remember both libraries as they were when this run started.

        This is what the run looked at, so it is the most it can claim to have
        synced. What it claims is worked out against a second reading once it
        finishes, in ``promote_finished``.
        """
        seen = self._read_both()
        digikam, memories = seen["digikam"], seen["memories"]
        self.state.set_state(
            IN_FLIGHT,
            {
                "run_id": int(run_id),
                "digikam": digikam.value if digikam else None,
                "memories": memories.value if memories else None,
                "digikam_people": dict(digikam.people) if digikam else {},
                "memories_people": dict(memories.people) if memories else {},
            },
        )

    @staticmethod
    def _keyed(mapping: Any) -> dict[str, tuple[str, str]]:
        """Index a per-person map by a name that survives a change of case."""
        indexed: dict[str, tuple[str, str]] = {}
        if isinstance(mapping, dict):
            for name, digest in mapping.items():
                indexed[str(name).strip().lower()] = (str(name), str(digest))
        return indexed

    def _settle_side(
        self,
        value_key: str,
        people_key: str,
        stashed_value: Any,
        stashed_people: Any,
        post: Any,
        written: set[str],
        scope: set[str] | None,
    ) -> None:
        """Record what this run leaves behind as synced, for one library.

        A person is claimed when the run looked at them and either nothing
        moved while it ran, or the run moved it itself. Anything else is left
        exactly as it was, so the next poll still sees it and names them.

        When nothing is left over, the whole-library value moves too. That is
        what stops a sync from being chased by another one over its own
        writes, and what lets a person-scoped run finish the job rather than
        leaving the library permanently out of step with itself.
        """
        synced = self._keyed(self.state.get_state(people_key))
        before = self._keyed(stashed_people)
        after = self._keyed(post.people) if post is not None else before
        written_keys = {name.strip().lower() for name in written}
        scope_keys = None if scope is None else {name.strip().lower() for name in scope}

        result: dict[str, str] = {}
        outstanding = False
        for key in set(synced) | set(before) | set(after):
            was, now = before.get(key), after.get(key)
            looked = scope_keys is None or key in scope_keys
            moved_while_running = (was[1] if was else None) != (now[1] if now else None)
            if looked and (key in written_keys or not moved_while_running):
                # Claimed. A person missing from the new reading has no faces
                # left, so they lose their entry rather than keeping a stale one.
                if now is not None:
                    result[now[0]] = now[1]
                continue
            keep = synced.get(key)
            if keep is not None:
                result[keep[0]] = keep[1]
            if (keep[1] if keep else None) != (now[1] if now else None):
                outstanding = True

        self.state.set_state(people_key, result)
        # A library that could not be read again can still claim what the run
        # looked at, which is what this did before it measured twice.
        value = stashed_value if post is None else post.value
        if value and not outstanding:
            self.state.set_state(value_key, value)
        # Otherwise the value stays as it was, so the next poll still reads the
        # library as changed and works out who from the per-person entries.

    def promote_finished(self) -> bool:
        """Once a run settles, treat what it accounted for as synced."""
        stashed = self.state.get_state(IN_FLIGHT)
        if not isinstance(stashed, dict):
            return False
        run_id = int(stashed.get("run_id") or 0)
        run = self.state.run(run_id)
        if run is None or str(run.get("status")) not in SETTLED_STATUSES:
            return False
        person = str(run.get("person") or "") if str(run.get("mode")) == "person" else ""
        scope = {person} if person else None
        written = self.state.people_written_by(run_id)
        post = self._read_both()
        self._settle_side(
            DIGIKAM_FINGERPRINT, DIGIKAM_PEOPLE,
            stashed.get("digikam"), stashed.get("digikam_people"),
            post["digikam"], written.get("digikam", set()), scope,
        )
        self._settle_side(
            MEMORIES_FINGERPRINT, MEMORIES_PEOPLE,
            stashed.get("memories"), stashed.get("memories_people"),
            post["memories"], written.get("memories", set()), scope,
        )
        if not person:
            # Only a run that looked at the whole library resets the clock that
            # forces one.
            self.state.set_state(LAST_COMPLETED_AT, _now().isoformat())
        self.state.clear_state(IN_FLIGHT)
        return True

    # ------------------------------------------------------------------ tick

    def poll(self, now: datetime | None = None, *, digikam_running: bool = False) -> str | None:
        """Return the reason a sync should start now, or None."""
        now = now or _now()
        self.promote_finished()
        automation = self.automation()
        if not automation.get("enabled"):
            self.clear()
            return None

        pending = self.pending()
        pending = self.check_digikam(pending, now, digikam_running)
        pending = self.check_memories(pending, now)
        pending = self.check_interval(pending, now)
        self.save_pending(pending)

        if not is_due(pending, now):
            return None
        # Reported, not consumed. A gate may still refuse, and the trigger has
        # to survive that rather than being silently dropped.
        return primary_reason(pending)

    def consume(self) -> None:
        """Called once a run has actually started for the reported reason."""
        self.clear()
