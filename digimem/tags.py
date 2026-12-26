"""Sending digiKam's tags to Memories, one way.

digiKam is where tags are made and kept. Nextcloud gets a copy so Memories can
filter by them, and nothing travels back. DigiMem only ever removes a tag from
a photo when it put it there itself, so a tag somebody adds in Nextcloud, or
one another app puts there, is left alone.

Nextcloud's tags are one flat list, so a nested digiKam tag goes across as its
whole path, ``Places/Europe/Ireland``, which is how digiKam writes it into a
sidecar. Nextcloud keeps at most 64 characters of a name. A longer tag is left
out rather than cut short, because two names cut short can become one.

People are not tags here. digiKam keeps them in the same tree, but DigiMem
already sends them across as faces, and digiKam's own bookkeeping (colour
labels, picks, "Scanned for Faces") is no use to anyone in Memories.

The tag ledger in the state database is the record of what DigiMem put in
Nextcloud. A preview compares digiKam with it and saves the exact changes it
found against the run. Apply makes those changes and no others, checking each
against the ledger first, and marks each one off as Nextcloud confirms it, so
an interrupted apply carries on from where it stopped.
"""
from __future__ import annotations

import logging
import sqlite3
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Callable, Iterable, Mapping, Optional, Protocol

from .digikam import library_path
from .paths import normalize_path

LOG = logging.getLogger(__name__)

#: The longest name Nextcloud's tag table holds.
MAX_NAME_LENGTH = 64
SEPARATOR = "/"

#: A tag carrying one of these, and everything under it, is part of the people
#: tree rather than a keyword.
PERSON_PROPERTIES = frozenset({
    "person",
    "faceEngineId",
    "faceEngineUuid",
    "unknownPerson",
    "unconfirmedPerson",
    "ignoredPerson",
})
#: The special people digiKam keeps directly under its People tag. People has
#: no property of its own and its name is translated, so its children are the
#: reliable way to find it.
PEOPLE_MARKERS = frozenset({"unknownPerson", "unconfirmedPerson", "ignoredPerson"})
INTERNAL_PROPERTY = "internalTag"
INTERNAL_ROOT = "_Digikam_Internal_Tags_"
ROOT_TAG = "_Digikam_root_tag_"

#: How many changes are sent before their outcomes are written down together.
LEDGER_FLUSH_EVERY = 100
#: Failures in a row that mean Nextcloud is not going to take any more.
GIVE_UP_AFTER = 20


class TagSyncError(RuntimeError):
    """Some tag changes could not be made. The rest were, and are recorded.

    ``outcome`` carries the counts, including how many are still to do, so the
    run can say how many failed rather than how many were planned.
    """

    def __init__(self, message: str, outcome: dict[str, Any]):
        super().__init__(message)
        self.outcome = outcome


# ------------------------------------------------------------ reading digiKam


@dataclass(frozen=True)
class TagNames:
    """Every digiKam tag that is a keyword, by id, as Nextcloud would name it."""

    usable: dict[int, str]
    too_long: dict[int, str]


def tag_names(connection: sqlite3.Connection) -> TagNames:
    """Name each keyword tag by its whole path, leaving people and bookkeeping out."""
    tags: dict[int, tuple[int, str]] = {}
    for tag_id, parent, name in connection.execute("SELECT id, pid, name FROM Tags"):
        tags[int(tag_id)] = (int(parent) if parent is not None else -1, str(name or ""))

    excluded: set[int] = set()
    for tag_id, prop in connection.execute(
        "SELECT tagid, property FROM TagProperties WHERE tagid IS NOT NULL"
    ):
        prop = str(prop or "")
        tag_id = int(tag_id)
        if prop in PERSON_PROPERTIES or prop == INTERNAL_PROPERTY:
            excluded.add(tag_id)
        if prop in PEOPLE_MARKERS and tag_id in tags:
            parent = tags[tag_id][0]
            if parent in tags:
                excluded.add(parent)
    for tag_id, (parent, name) in tags.items():
        if name == INTERNAL_ROOT and parent not in tags:
            excluded.add(tag_id)

    usable: dict[int, str] = {}
    too_long: dict[int, str] = {}
    for tag_id in tags:
        parts: list[str] = []
        seen: set[int] = set()
        current = tag_id
        left_out = False
        while current in tags and current not in seen:
            if current in excluded:
                left_out = True
                break
            seen.add(current)
            parent, name = tags[current]
            if name != ROOT_TAG:
                parts.append(name)
            current = parent
        if left_out or current in tags:
            # Excluded, or a loop in the tree, which digiKam should never make.
            continue
        full = SEPARATOR.join(reversed(parts)).strip()
        if not full:
            continue
        if len(full) > MAX_NAME_LENGTH:
            too_long[tag_id] = full
        else:
            usable[tag_id] = full
    return TagNames(usable=usable, too_long=too_long)


@dataclass
class DigikamTags:
    """Which tags each photo should carry in Nextcloud."""

    #: Lowercased library path → (library path, tag names).
    photos: dict[str, tuple[str, frozenset[str]]] = field(default_factory=dict)
    #: Tags too long for Nextcloud → how many photos carry them.
    too_long: dict[str, int] = field(default_factory=dict)


def _tagged_rows(connection: sqlite3.Connection) -> Iterable[tuple[int, int, str, str]]:
    """(tag id, collection id, album path, file name) for every tag on a photo digiKam shows."""
    return connection.execute(
        """SELECT it.tagid, a.albumRoot, a.relativePath, i.name
           FROM ImageTags it
           JOIN Images i ON i.id = it.imageid
           JOIN Albums a ON a.id = i.album
           WHERE i.status = 1"""
    )


def read_digikam(
    connection: sqlite3.Connection,
    *,
    left_out: frozenset[str] = frozenset(),
    collection_folders: Optional[Mapping[int, str]] = None,
) -> DigikamTags:
    """The tags every photo should carry, keyed by its lowercased path.

    ``left_out`` holds lowercased paths that more than one collection has a
    photo at. Nextcloud holds one photo there, and a sync cannot tell which,
    so those photos get no tags, as they get no faces.
    """
    names = tag_names(connection)
    folders = collection_folders or {}
    photos: dict[str, tuple[str, set[str]]] = {}
    too_long: dict[str, set[str]] = defaultdict(set)
    for tag_id, collection_id, album, name in _tagged_rows(connection):
        tag_id = int(tag_id)
        tag = names.usable.get(tag_id)
        long_name = names.too_long.get(tag_id)
        if tag is None and long_name is None:
            continue
        path = library_path(album, str(name), folders.get(collection_id, ""))
        key = path.lower()
        if key in left_out:
            continue
        if long_name is not None:
            too_long[long_name].add(key)
            continue
        entry = photos.get(key)
        if entry is None:
            entry = photos[key] = (path, set())
        entry[1].add(tag)
    return DigikamTags(
        photos={key: (path, frozenset(tags)) for key, (path, tags) in photos.items()},
        too_long={name: len(keys) for name, keys in too_long.items()},
    )


def fingerprint_lines(connection: sqlite3.Connection) -> Iterable[bytes]:
    """What the change fingerprint hashes for tags, in a stable order.

    Covers everything that changes what goes to Nextcloud: a tag added to or
    taken off a photo, a tag renamed or moved, and a photo moved or renamed.
    digiKam's bookkeeping tags are not in it, so marking a photo as picked
    does not start a sync.
    """
    names = tag_names(connection)
    wanted = {**names.usable, **names.too_long}
    lines = []
    for tag_id, _collection_id, album, name in _tagged_rows(connection):
        tag = wanted.get(int(tag_id))
        if tag is not None:
            lines.append(f"{library_path(album, str(name))}\t{tag}\n")
    lines.sort()
    return (line.encode() for line in lines)


# ------------------------------------------------------------ the difference


@dataclass(frozen=True)
class Addition:
    key: str
    path: str
    tag: str
    file_id: int


@dataclass
class TagPlan:
    """What it takes to make Nextcloud carry digiKam's tags."""

    additions: list[Addition] = field(default_factory=list)
    #: Ledger rows for tags digiKam no longer has on that photo.
    removals: list[dict[str, Any]] = field(default_factory=list)
    #: Photos with tags that Nextcloud does not have.
    missing: int = 0
    too_long: dict[str, int] = field(default_factory=dict)

    @property
    def owned_removals(self) -> list[dict[str, Any]]:
        return [row for row in self.removals if row.get("owned")]

    @property
    def changes(self) -> int:
        """Changes Nextcloud will see. Forgetting a tag that was never ours is not one."""
        return len(self.additions) + len(self.owned_removals)

    def rows(self) -> list[dict[str, Any]]:
        """The changes as the preview saves them, which is all an apply will do.

        ``forget`` is bookkeeping: a tag digiKam dropped that was on the file
        before DigiMem came along. Nextcloud keeps it, the ledger lets it go.
        """
        rows: list[dict[str, Any]] = []
        for link in self.removals:
            rows.append({
                "kind": "remove" if link.get("owned") else "forget",
                "path_key": link["path_key"],
                "path": link["path"],
                "tag": link["tag"],
                "nc_file_id": int(link["nc_file_id"]),
                "nc_tag_id": int(link["nc_tag_id"]),
            })
        for item in self.additions:
            rows.append({
                "kind": "add",
                "path_key": item.key,
                "path": item.path,
                "tag": item.tag,
                "nc_file_id": item.file_id,
                "nc_tag_id": None,
            })
        return rows

    def summary(self) -> dict[str, int]:
        return {
            "tags_to_add": len(self.additions),
            "tags_to_remove": len(self.owned_removals),
            "tag_photos_missing": self.missing,
            "tags_too_long": len(self.too_long),
        }


class TagLedger(Protocol):
    def tag_links(self) -> dict[tuple[str, str], dict[str, Any]]: ...


class TagJournal(TagLedger, Protocol):
    def pending_tag_changes(self, run_id: int) -> list[dict[str, Any]]: ...

    def mark_tag_changes_sent(self, ids: list[int]) -> None: ...

    def settle_tag_changes(
        self,
        outcomes: list[dict[str, Any]],
        save: list[dict[str, Any]],
        forget: list[tuple[str, str]],
    ) -> None: ...


def compare(
    desired: DigikamTags, links: dict[tuple[str, str], dict[str, Any]]
) -> tuple[list[tuple[str, str, str]], list[dict[str, Any]]]:
    """(key, path, tag) to add, and the ledger rows to take away."""
    wanted: dict[tuple[str, str], str] = {}
    for key, (path, tags) in desired.photos.items():
        for tag in tags:
            wanted[(key, tag)] = path
    additions = sorted(
        (key, path, tag) for (key, tag), path in wanted.items() if (key, tag) not in links
    )
    removals = [row for pair, row in sorted(links.items()) if pair not in wanted]
    return additions, removals


def nextcloud_path(photos_path: str, path: str) -> str:
    return normalize_path(f"{photos_path}/{path}")


def locate(
    backend: Any,
    photos_path: str,
    paths: dict[str, str],
    *,
    workers: int = 8,
) -> dict[str, int]:
    """Nextcloud file ids for photos, by key, reading each folder once.

    A folder at a time rather than a photo at a time: tagged photos sit
    together in albums, so this is far fewer requests. A photo Nextcloud does
    not have is simply not in the answer.
    """
    folders: dict[str, dict[str, str]] = defaultdict(dict)
    for key, path in paths.items():
        target = PurePosixPath(nextcloud_path(photos_path, path))
        folders[str(target.parent) if str(target.parent) != "." else ""][key] = (
            target.name.lower()
        )

    found: dict[str, int] = {}

    def read(folder: str) -> tuple[str, dict[str, int] | None]:
        return folder, backend.folder_file_ids(folder)

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for future in as_completed([pool.submit(read, folder) for folder in folders]):
            folder, files = future.result()
            if not files:
                continue
            for key, name in folders[folder].items():
                file_id = files.get(name)
                if file_id is not None:
                    found[key] = int(file_id)
    return found


def plan(
    connection: sqlite3.Connection,
    backend: Any,
    ledger: TagLedger,
    *,
    photos_path: str,
    left_out: frozenset[str] = frozenset(),
    collection_folders: Optional[Mapping[int, str]] = None,
    workers: int = 8,
) -> TagPlan:
    """Read digiKam, compare it with the ledger, and find the photos in Nextcloud."""
    desired = read_digikam(
        connection, left_out=left_out, collection_folders=collection_folders
    )
    wanted, removals = compare(desired, ledger.tag_links())
    located = locate(
        backend, photos_path, {key: path for key, path, _tag in wanted}, workers=workers
    )
    additions = [
        Addition(key=key, path=path, tag=tag, file_id=located[key])
        for key, path, tag in wanted
        if key in located
    ]
    missing = len({key for key, _path, _tag in wanted if key not in located})
    LOG.info(
        "Tags: %d photos tagged in digiKam, %d tags to add, %d to remove, "
        "%d photos not in Nextcloud, %d tags too long",
        len(desired.photos), len(additions), sum(1 for r in removals if r.get("owned")),
        missing, len(desired.too_long),
    )
    return TagPlan(
        additions=additions, removals=removals, missing=missing, too_long=desired.too_long
    )


# ------------------------------------------------------------ writing Nextcloud


def _tag_ids(backend: Any, names: set[str], errors: dict[str, str]) -> dict[str, int]:
    """Nextcloud's id for each tag name, creating the ones it does not have.

    A name that cannot be had is left out of the answer, with the reason in
    ``errors``.
    """
    if not names:
        return {}
    existing = backend.list_system_tags()
    ids: dict[str, int] = {}
    for name in sorted(names):
        tag_id = existing.get(name)
        if tag_id is None:
            try:
                tag_id = backend.create_system_tag(name)
            except Exception as error:  # noqa: BLE001 - reported, the rest carry on
                errors[name] = f"could not create the tag in Nextcloud: {error}"
                LOG.warning("Could not create tag %r: %s", name, error)
                continue
            if tag_id is None:
                # Nextcloud has one by that name already, perhaps differing
                # only in case, or created since the list was read.
                refreshed = backend.list_system_tags()
                tag_id = refreshed.get(name)
                if tag_id is None:
                    tag_id = {n.lower(): i for n, i in refreshed.items()}.get(name.lower())
            if tag_id is None:
                errors[name] = "Nextcloud has a tag by this name that this account cannot assign"
                continue
        ids[name] = int(tag_id)
    return ids


def _chunks(items: list[Any], size: int) -> Iterable[list[Any]]:
    for start in range(0, len(items), size):
        yield items[start:start + size]


SETTLED_SINCE = "already settled since the preview"


def apply_saved(
    run_id: int,
    backend: Any,
    journal: TagJournal,
    *,
    workers: int = 4,
    progress: Optional[Callable[[int, int], None]] = None,
) -> dict[str, Any]:
    """Make the changes a preview saved for this run, and no others.

    Each is checked against the ledger first, as every write is checked
    against its target: a change another run has already made, or a link that
    has moved since the preview, is skipped rather than made twice.

    Removals go first, so a photo that moved in digiKam loses its old record
    before it gains the new one, in case both point at the same Nextcloud file.
    """
    changes = journal.pending_tag_changes(run_id)
    links = journal.tag_links()
    total = len(changes)
    done = 0
    added = already = removed = skipped = failed = 0
    messages: list[str] = []
    gave_up = False

    def report() -> None:
        if progress is not None:
            progress(done, total)

    def fail(change: dict[str, Any], reason: str) -> dict[str, Any]:
        nonlocal failed
        failed += 1
        if len(messages) < 3:
            messages.append(f"{change['path']} ({change['tag']}): {reason}")
        return {"id": change["id"], "status": "failed", "error": reason}

    def skip(change: dict[str, Any]) -> dict[str, Any]:
        nonlocal skipped
        skipped += 1
        return {"id": change["id"], "status": "skipped", "error": SETTLED_SINCE}

    report()
    removals = [c for c in changes if c["kind"] in {"remove", "forget"}]
    additions = [c for c in changes if c["kind"] == "add"]

    for chunk in _chunks(removals, LEDGER_FLUSH_EVERY):
        outcomes: list[dict[str, Any]] = []
        forget: list[tuple[str, str]] = []
        for change in chunk:
            done += 1
            pair = (change["path_key"], change["tag"])
            link = links.get(pair)
            if (
                link is None
                or int(link["nc_file_id"]) != int(change["nc_file_id"])
                or int(link["nc_tag_id"]) != int(change["nc_tag_id"])
                or bool(link["owned"]) != (change["kind"] == "remove")
            ):
                outcomes.append(skip(change))
                continue
            if change["kind"] == "remove":
                try:
                    backend.unassign_system_tag(
                        int(change["nc_file_id"]), int(change["nc_tag_id"])
                    )
                except Exception as error:  # noqa: BLE001
                    outcomes.append(fail(change, str(error)))
                    continue
                removed += 1
            outcomes.append({"id": change["id"], "status": "applied"})
            forget.append(pair)
            links.pop(pair, None)
        journal.settle_tag_changes(outcomes, [], forget)
        report()

    outcomes = []
    todo: list[dict[str, Any]] = []
    for change in additions:
        if (change["path_key"], change["tag"]) in links:
            done += 1
            outcomes.append(skip(change))
        else:
            todo.append(change)
    tag_errors: dict[str, str] = {}
    ids = _tag_ids(backend, {c["tag"] for c in todo}, tag_errors)
    work: list[dict[str, Any]] = []
    for change in todo:
        if change["tag"] in ids:
            work.append(change)
        else:
            done += 1
            outcomes.append(fail(change, tag_errors.get(change["tag"], "no such tag")))
    journal.settle_tag_changes(outcomes, [], [])
    report()

    def assign(change: dict[str, Any]) -> tuple[dict[str, Any], Optional[bool], str]:
        try:
            created = backend.assign_system_tag(int(change["nc_file_id"]), ids[change["tag"]])
        except Exception as error:  # noqa: BLE001
            return change, None, str(error)
        return change, bool(created), ""

    in_a_row = 0
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for chunk in _chunks(work, LEDGER_FLUSH_EVERY):
            # Marked before sending, so a stop between Nextcloud saying yes and
            # the outcome being written does not lose who put the tag there.
            journal.mark_tag_changes_sent([c["id"] for c in chunk if not c.get("sent")])
            outcomes, save = [], []
            for future in as_completed([pool.submit(assign, change) for change in chunk]):
                change, created, error = future.result()
                done += 1
                if created is None:
                    in_a_row += 1
                    outcomes.append(fail(change, error))
                    continue
                in_a_row = 0
                if created:
                    added += 1
                else:
                    already += 1
                outcomes.append({"id": change["id"], "status": "applied"})
                save.append({
                    "path_key": change["path_key"],
                    "path": change["path"],
                    "tag": change["tag"],
                    "nc_file_id": int(change["nc_file_id"]),
                    "nc_tag_id": ids[change["tag"]],
                    # Already there means somebody else put it there, unless an
                    # earlier attempt sent it and the answer never came back.
                    "owned": bool(created) or bool(change.get("sent")),
                })
            journal.settle_tag_changes(outcomes, save, [])
            links.update({(row["path_key"], row["tag"]): row for row in save})
            report()
            if in_a_row >= GIVE_UP_AFTER:
                # Nextcloud has gone, or refuses everything. The rest would
                # only fail the same way, slowly, so it stays pending for a retry.
                gave_up = True
                break

    outcome = {
        "added": added,
        "already_there": already,
        "removed": removed,
        "skipped": skipped,
        "failed": failed,
        "changes": added + removed,
    }
    LOG.info(
        "Tags for run %s: added %d, %d already there, removed %d, skipped %d, failed %d",
        run_id, added, already, removed, skipped, failed,
    )
    if failed or gave_up:
        outcome["remaining"] = len(journal.pending_tag_changes(run_id))
        shown = "; ".join(messages)
        more = f" (and {failed - len(messages)} more)" if failed > len(messages) else ""
        stopped = (
            " Stopped after repeated failures, and the rest will be retried."
            if gave_up else ""
        )
        raise TagSyncError(
            f"{failed} tag changes could not be made: {shown}{more}.{stopped}", outcome
        )
    return outcome
