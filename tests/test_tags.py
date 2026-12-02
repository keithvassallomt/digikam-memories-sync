"""Sending digiKam tags to Memories."""
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from digimem import fingerprint, tags
from digimem.app_service import AppService
from digimem.apply import build_apply_plan, plan_summary
from digimem.models import NextcloudRequirements, SyncReport
from digimem.nextcloud_http import NextcloudConnectionError, NextcloudHTTP
from digimem.settings import SettingsStore
from digimem.state_store import StateStore


def make_tagged_digikam(path: Path) -> None:
    """A small library with keywords, people and digiKam's own bookkeeping."""
    with closing(sqlite3.connect(path)) as connection:
        connection.executescript(
            """
            CREATE TABLE Images (
                id INTEGER PRIMARY KEY, album INTEGER, name TEXT NOT NULL,
                status INTEGER NOT NULL, category INTEGER NOT NULL DEFAULT 1,
                fileSize INTEGER, uniqueHash TEXT, UNIQUE(album, name)
            );
            CREATE TABLE Albums (
                id INTEGER PRIMARY KEY, albumRoot INTEGER NOT NULL, relativePath TEXT NOT NULL
            );
            CREATE TABLE AlbumRoots (id INTEGER PRIMARY KEY, specificPath TEXT);
            CREATE TABLE ImageInformation (
                imageid INTEGER PRIMARY KEY, orientation INTEGER, width INTEGER, height INTEGER
            );
            CREATE TABLE Tags (
                id INTEGER PRIMARY KEY, pid INTEGER, name TEXT NOT NULL,
                icon INTEGER, iconkde TEXT, UNIQUE(name, pid)
            );
            CREATE TABLE TagsTree (id INTEGER NOT NULL, pid INTEGER NOT NULL, UNIQUE(id, pid));
            CREATE TABLE TagProperties (tagid INTEGER, property TEXT, value TEXT);
            CREATE TABLE ImageTags (
                imageid INTEGER NOT NULL, tagid INTEGER NOT NULL, UNIQUE(imageid, tagid)
            );
            CREATE TABLE ImageTagProperties (
                imageid INTEGER, tagid INTEGER, property TEXT, value TEXT
            );

            INSERT INTO AlbumRoots VALUES (1, '/library');
            INSERT INTO Albums VALUES (2, 1, '/2026');
            INSERT INTO Albums VALUES (3, 1, '/2025/Trip');
            INSERT INTO Images(id, album, name, status) VALUES
                (10, 2, 'dublin.jpg', 1),
                (11, 2, 'beach.jpg', 1),
                (12, 3, 'cork.jpg', 1),
                (13, 2, 'deleted.jpg', 3),
                (14, 3, 'offline.jpg', 1);

            -- digiKam's bookkeeping
            INSERT INTO Tags VALUES (1, 0, '_Digikam_Internal_Tags_', NULL, NULL);
            INSERT INTO Tags VALUES (2, 1, 'Pick Label Accepted', NULL, NULL);
            INSERT INTO TagProperties VALUES (1, 'internalTag', '');
            INSERT INTO TagProperties VALUES (2, 'internalTag', '');
            -- People, found by its special children, as its name is translated
            INSERT INTO Tags VALUES (4, 0, 'Personen', NULL, NULL);
            INSERT INTO Tags VALUES (5, 4, 'Unknown', NULL, NULL);
            INSERT INTO TagProperties VALUES (5, 'unknownPerson', '');
            INSERT INTO Tags VALUES (6, 4, 'Gail Vassallo', NULL, NULL);
            INSERT INTO TagProperties VALUES (6, 'person', 'Gail Vassallo');
            -- Keywords
            INSERT INTO Tags VALUES (20, 0, 'Places', NULL, NULL);
            INSERT INTO Tags VALUES (21, 20, 'Europe', NULL, NULL);
            INSERT INTO Tags VALUES (22, 21, 'Ireland', NULL, NULL);
            INSERT INTO Tags VALUES (23, 0, 'Beach', NULL, NULL);
            INSERT INTO Tags VALUES (24, 0, 'rubber,duck,yellow,bath,toy,duckling,plastic,water,baby,toddler,cute,adorable', NULL, NULL);

            INSERT INTO ImageTags VALUES
                (10, 22), (10, 6), (10, 2),
                (11, 23), (11, 24),
                (12, 22),
                (13, 23),
                (14, 23);
            """
        )
        connection.commit()


class FakeBackend:
    """A Nextcloud that holds tags in memory."""

    def __init__(self):
        # Nextcloud has these photos; offline.jpg is not in it.
        self.folders = {
            "Photos/2026": {"dublin.jpg": 100, "beach.jpg": 101},
            "Photos/2025/Trip": {"cork.jpg": 102},
        }
        self.tags = {"Beach": 7}
        self.next_id = 50
        self.assigned: set[tuple[int, int]] = set()
        self.refuse_create: set[str] = set()
        self.fail_assign = False
        self.folder_reads = 0

    def connection_requirements(self):
        return NextcloudRequirements(True, True, "")

    def list_named_faces(self, person=None, **kwargs):
        return []

    def close(self):
        pass

    def folder_file_ids(self, folder):
        self.folder_reads += 1
        return self.folders.get(folder)

    def list_system_tags(self):
        return dict(self.tags)

    def create_system_tag(self, name):
        if name in self.refuse_create:
            raise NextcloudConnectionError("Nextcloud only lets administrators create tags")
        if name in self.tags:
            return None
        self.next_id += 1
        self.tags[name] = self.next_id
        return self.next_id

    def assign_system_tag(self, file_id, tag_id):
        if self.fail_assign:
            raise NextcloudConnectionError("HTTP 503")
        if (file_id, tag_id) in self.assigned:
            return False
        self.assigned.add((file_id, tag_id))
        return True

    def unassign_system_tag(self, file_id, tag_id):
        if (file_id, tag_id) not in self.assigned:
            return False
        self.assigned.discard((file_id, tag_id))
        return True

    def names_on(self, file_id):
        ids = {tag_id for f, tag_id in self.assigned if f == file_id}
        return {name for name, tag_id in self.tags.items() if tag_id in ids}


class TagTestCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.database = self.root / "digikam4.db"
        make_tagged_digikam(self.database)
        self.connection = sqlite3.connect(self.database)
        self.state = StateStore(self.root / "state.sqlite3")
        self.backend = FakeBackend()

    def tearDown(self):
        self.connection.close()
        self.state.close()
        self.temporary.cleanup()

    def tag(self, image_id, tag_id):
        self.connection.execute("INSERT INTO ImageTags VALUES (?, ?)", (image_id, tag_id))
        self.connection.commit()

    def untag(self, image_id, tag_id):
        self.connection.execute(
            "DELETE FROM ImageTags WHERE imageid = ? AND tagid = ?", (image_id, tag_id)
        )
        self.connection.commit()

    def preview(self, run_id):
        plan = tags.plan(self.connection, self.backend, self.state, photos_path="Photos")
        self.state.save_tag_changes(run_id, plan.rows())
        return plan

    def sync(self):
        run_id = self.state.create_run("all")
        plan = self.preview(run_id)
        return plan, tags.apply_saved(run_id, self.backend, self.state)


class ReadingDigikamTests(TagTestCase):
    def test_keywords_are_named_by_their_whole_path(self):
        names = tags.tag_names(self.connection)
        self.assertEqual(names.usable[22], "Places/Europe/Ireland")
        self.assertEqual(names.usable[23], "Beach")

    def test_people_and_bookkeeping_are_left_out(self):
        names = tags.tag_names(self.connection)
        for left_out in (1, 2, 4, 5, 6):
            self.assertNotIn(left_out, names.usable)
            self.assertNotIn(left_out, names.too_long)

    def test_a_tag_longer_than_nextcloud_allows_is_set_aside_whole(self):
        names = tags.tag_names(self.connection)
        self.assertNotIn(24, names.usable)
        self.assertGreater(len(names.too_long[24]), tags.MAX_NAME_LENGTH)

    def test_each_active_photo_gets_its_keywords(self):
        desired = tags.read_digikam(self.connection)
        self.assertEqual(
            desired.photos["2026/dublin.jpg"], ("2026/dublin.jpg", frozenset({"Places/Europe/Ireland"}))
        )
        self.assertEqual(desired.photos["2026/beach.jpg"][1], frozenset({"Beach"}))
        self.assertNotIn("2026/deleted.jpg", desired.photos)
        self.assertEqual(list(desired.too_long.values()), [1])

    def test_photos_at_a_shared_path_get_no_tags(self):
        desired = tags.read_digikam(self.connection, left_out=frozenset({"2026/beach.jpg"}))
        self.assertNotIn("2026/beach.jpg", desired.photos)


class PlanTests(TagTestCase):
    def test_a_first_preview_adds_every_tag_on_photos_nextcloud_has(self):
        plan = tags.plan(self.connection, self.backend, self.state, photos_path="Photos")
        added = {(item.path, item.tag, item.file_id) for item in plan.additions}
        self.assertEqual(added, {
            ("2026/dublin.jpg", "Places/Europe/Ireland", 100),
            ("2026/beach.jpg", "Beach", 101),
            ("2025/Trip/cork.jpg", "Places/Europe/Ireland", 102),
        })
        self.assertEqual(plan.missing, 1)
        self.assertEqual(plan.changes, 3)
        # One request per folder, not per photo.
        self.assertEqual(self.backend.folder_reads, 2)

    def test_the_summary_counts_what_nextcloud_will_see(self):
        plan = tags.plan(self.connection, self.backend, self.state, photos_path="Photos")
        self.assertEqual(plan.summary(), {
            "tags_to_add": 3, "tags_to_remove": 0, "tag_photos_missing": 1, "tags_too_long": 1,
        })


class ApplyTests(TagTestCase):
    def test_apply_puts_the_tags_on_and_records_them_as_its_own(self):
        _plan, outcome = self.sync()
        self.assertEqual(outcome["added"], 3)
        self.assertEqual(self.backend.names_on(100), {"Places/Europe/Ireland"})
        self.assertEqual(self.backend.names_on(101), {"Beach"})
        links = self.state.tag_links()
        self.assertEqual(len(links), 3)
        self.assertTrue(all(link["owned"] for link in links.values()))

    def test_nothing_is_left_to_do_afterwards(self):
        self.sync()
        plan = tags.plan(self.connection, self.backend, self.state, photos_path="Photos")
        self.assertEqual(plan.changes, 0)

    def test_a_tag_dropped_in_digikam_is_removed_from_nextcloud(self):
        self.sync()
        self.untag(11, 23)
        plan, outcome = self.sync()
        self.assertEqual(plan.summary()["tags_to_remove"], 1)
        self.assertEqual(outcome["removed"], 1)
        self.assertEqual(self.backend.names_on(101), set())
        self.assertNotIn(("2026/beach.jpg", "Beach"), self.state.tag_links())

    def test_a_tag_that_was_already_there_is_never_removed(self):
        # Somebody tagged this photo in Nextcloud before DigiMem did.
        self.backend.assigned.add((101, 7))
        _plan, outcome = self.sync()
        self.assertEqual(outcome["already_there"], 1)
        self.assertFalse(self.state.tag_links()[("2026/beach.jpg", "Beach")]["owned"])

        self.untag(11, 23)
        plan, outcome = self.sync()
        self.assertEqual(plan.changes, 0)
        self.assertEqual(outcome["removed"], 0)
        self.assertIn((101, 7), self.backend.assigned)
        # The ledger lets it go, but Nextcloud keeps it.
        self.assertNotIn(("2026/beach.jpg", "Beach"), self.state.tag_links())

    def test_apply_makes_only_the_changes_its_preview_saved(self):
        run_id = self.state.create_run("all")
        self.preview(run_id)
        # Tagged after the preview: this run did not see it, so it waits.
        self.tag(12, 23)
        tags.apply_saved(run_id, self.backend, self.state)
        self.assertEqual(self.backend.names_on(102), {"Places/Europe/Ireland"})
        later = tags.plan(self.connection, self.backend, self.state, photos_path="Photos")
        self.assertEqual([(a.path, a.tag) for a in later.additions], [("2025/Trip/cork.jpg", "Beach")])

    def test_a_change_another_run_already_made_is_skipped(self):
        first = self.state.create_run("all")
        second = self.state.create_run("all")
        self.preview(first)
        self.preview(second)
        tags.apply_saved(first, self.backend, self.state)
        outcome = tags.apply_saved(second, self.backend, self.state)
        self.assertEqual(outcome["skipped"], 3)
        self.assertEqual(outcome["added"], 0)
        self.assertEqual(self.state.tag_change_counts(second), {"skipped": 3})

    def test_an_add_sent_before_a_stop_is_still_ours_on_the_retry(self):
        run_id = self.state.create_run("all")
        self.preview(run_id)
        # The first attempt reached Nextcloud, but stopped before writing down
        # the answer.
        pending = self.state.pending_tag_changes(run_id)
        self.state.mark_tag_changes_sent([change["id"] for change in pending])
        self.backend.assigned.update({(100, 51), (101, 7), (102, 51)})
        self.backend.tags["Places/Europe/Ireland"] = 51
        outcome = tags.apply_saved(run_id, self.backend, self.state)
        self.assertEqual(outcome["already_there"], 3)
        self.assertTrue(all(link["owned"] for link in self.state.tag_links().values()))

    def test_a_tag_nextcloud_will_not_create_fails_without_holding_up_the_rest(self):
        self.backend.refuse_create.add("Places/Europe/Ireland")
        run_id = self.state.create_run("all")
        self.preview(run_id)
        with self.assertRaises(tags.TagSyncError) as raised:
            tags.apply_saved(run_id, self.backend, self.state)
        self.assertIn("administrators", str(raised.exception))
        self.assertEqual(raised.exception.outcome["added"], 1)
        self.assertEqual(raised.exception.outcome["remaining"], 2)
        self.assertEqual(self.backend.names_on(101), {"Beach"})

        # Retrying picks up only what failed.
        self.backend.refuse_create.clear()
        outcome = tags.apply_saved(run_id, self.backend, self.state)
        self.assertEqual(outcome["added"], 2)

    def test_repeated_failures_stop_the_run_and_leave_the_rest_pending(self):
        original = tags.GIVE_UP_AFTER
        tags.GIVE_UP_AFTER = 2
        self.addCleanup(setattr, tags, "GIVE_UP_AFTER", original)
        original_chunk = tags.LEDGER_FLUSH_EVERY
        tags.LEDGER_FLUSH_EVERY = 2
        self.addCleanup(setattr, tags, "LEDGER_FLUSH_EVERY", original_chunk)
        self.backend.fail_assign = True
        run_id = self.state.create_run("all")
        self.preview(run_id)
        with self.assertRaises(tags.TagSyncError) as raised:
            tags.apply_saved(run_id, self.backend, self.state, workers=1)
        self.assertIn("Stopped after repeated failures", str(raised.exception))
        self.assertEqual(raised.exception.outcome["remaining"], 3)
        self.assertEqual(self.state.tag_change_counts(run_id), {"failed": 2, "pending": 1})


class PlanCountingTests(unittest.TestCase):
    def test_the_tag_entry_counts_as_the_tags_it_moves(self):
        result = {
            "summary": {"assigned": 1},
            "actions": [
                {"action": "assign", "path": "a.jpg", "person": "Gail"},
                {"action": "sync_tags", "path": "", "changes": 40},
            ],
        }
        plan = build_apply_plan(result, {"conflicts": []})
        self.assertEqual([entry["operation"] for entry in plan], ["assign_memories", "sync_tags"])
        self.assertEqual(plan_summary(plan), {"total": 41, "memories": 41, "digikam": 0})

    def test_the_journal_counts_the_same_way(self):
        with tempfile.TemporaryDirectory() as root:
            state = StateStore(Path(root) / "state.sqlite3")
            try:
                run_id = state.create_run("all")
                state.initialize_apply(run_id, [
                    {"target": "memories", "operation": "assign_memories", "path": "a.jpg"},
                    {"target": "memories", "operation": "sync_tags", "path": "", "changes": 40},
                ])
                self.assertEqual(state.apply_counts(run_id)["pending"], 41)
                tag_row = state.pending_apply_actions(run_id)[1]
                state.finish_apply_action(
                    tag_row["id"], "failed", error="x",
                    result={"changes": 37, "remaining": 3},
                )
                self.assertEqual(state.apply_counts(run_id)["failed"], 3)
                self.assertEqual(state.remaining_apply_counts(run_id)["memories"], 4)
            finally:
                state.close()


class FingerprintTests(TagTestCase):
    def read(self):
        return fingerprint.read_digikam(self.database, include_tags=True)

    def test_tags_are_left_out_unless_asked_for(self):
        plain = fingerprint.read_digikam(self.database)
        self.assertNotIn(fingerprint.TAGS_KEY, plain.people)
        self.assertNotEqual(plain.value, self.read().value)

    def test_a_tag_change_moves_the_tag_entry_and_no_one_else(self):
        before = self.read()
        self.tag(12, 23)
        after = self.read()
        self.assertNotEqual(before.value, after.value)
        self.assertEqual(
            fingerprint.changed_people(before.people, after.people), {fingerprint.TAGS_KEY}
        )

    def test_digikam_bookkeeping_does_not_count_as_a_change(self):
        before = self.read()
        self.tag(12, 2)
        self.assertEqual(before.value, self.read().value)


class NextcloudTagHTTPTests(unittest.TestCase):
    def make_backend(self, answer):
        backend = NextcloudHTTP.__new__(NextcloudHTTP)
        backend.user_id = "keith"
        backend.calls = []

        def request(method, path, **kwargs):
            backend.calls.append((method, path, kwargs))
            return answer

        backend._request = request
        return backend

    def test_lists_only_tags_this_account_can_see_and_assign(self):
        body = b"""<?xml version="1.0"?>
<d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
  <d:response><d:href>/remote.php/dav/systemtags/</d:href>
    <d:propstat><d:prop/><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>
  <d:response><d:href>/remote.php/dav/systemtags/3</d:href>
    <d:propstat><d:prop><oc:id>3</oc:id><oc:display-name>Places/Europe/Ireland</oc:display-name>
      <oc:user-visible>true</oc:user-visible><oc:can-assign>true</oc:can-assign></d:prop>
    <d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>
  <d:response><d:href>/remote.php/dav/systemtags/4</d:href>
    <d:propstat><d:prop><oc:id>4</oc:id><oc:display-name>Restricted</oc:display-name>
      <oc:user-visible>true</oc:user-visible><oc:can-assign>false</oc:can-assign></d:prop>
    <d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>
</d:multistatus>"""
        backend = self.make_backend((207, {}, body))
        self.assertEqual(backend.list_system_tags(), {"Places/Europe/Ireland": 3})

    def test_creating_a_tag_reads_its_id_from_the_answer(self):
        backend = self.make_backend(
            (201, {"content-location": "/remote.php/dav/systemtags/42"}, b"")
        )
        self.assertEqual(backend.create_system_tag("Beach"), 42)
        method, path, kwargs = backend.calls[0]
        self.assertEqual(method, "POST")
        self.assertEqual(
            json.loads(kwargs["body"]),
            {"name": "Beach", "userVisible": True, "userAssignable": True},
        )

    def test_a_tag_that_exists_already_is_not_an_error(self):
        self.assertIsNone(self.make_backend((409, {}, b"")).create_system_tag("Beach"))

    def test_assigning_tells_new_from_already_there(self):
        self.assertTrue(self.make_backend((201, {}, b"")).assign_system_tag(100, 3))
        self.assertFalse(self.make_backend((409, {}, b"")).assign_system_tag(100, 3))
        with self.assertRaises(NextcloudConnectionError):
            self.make_backend((404, {}, b"")).assign_system_tag(100, 3)

    def test_assigning_uses_the_relations_endpoint(self):
        backend = self.make_backend((201, {}, b""))
        backend.assign_system_tag(100, 3)
        self.assertEqual(
            backend.calls[0][:2], ("PUT", "remote.php/dav/systemtags-relations/files/100/3")
        )

    def test_a_folder_that_is_not_there_has_no_files(self):
        self.assertIsNone(self.make_backend((404, {}, b"")).folder_file_ids("Photos/none"))

    def test_a_folder_lists_its_files_by_lowercased_name(self):
        body = b"""<?xml version="1.0"?>
<d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
  <d:response><d:href>/remote.php/dav/files/keith/Photos/2026/</d:href>
    <d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype><oc:fileid>9</oc:fileid></d:prop>
    <d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>
  <d:response><d:href>/remote.php/dav/files/keith/Photos/2026/Dublin%20Bay.JPG</d:href>
    <d:propstat><d:prop><d:resourcetype/><oc:fileid>100</oc:fileid></d:prop>
    <d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>
</d:multistatus>"""
        backend = self.make_backend((207, {}, body))
        self.assertEqual(backend.folder_file_ids("Photos/2026"), {"dublin bay.jpg": 100})


class ServiceTests(unittest.TestCase):
    """A preview freezes the tag changes, and apply makes exactly those."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.library = self.root / "library"
        self.library.mkdir()
        make_tagged_digikam(self.library / "digikam4.db")
        self.settings = SettingsStore(self.root / "config", use_keyring=False)
        self.settings.save(
            {
                "digikam_library": str(self.library),
                "digikam_db": str(self.library / "digikam4.db"),
                "nextcloud_url": "https://cloud.test",
                "nc_user": "keith",
                "nc_photos_path": "Photos",
            },
            "secret",
        )
        self.state = StateStore(self.root / "state.sqlite3")
        self.backend = FakeBackend()
        self.service = AppService(
            self.settings,
            self.state,
            backend_factory=lambda *a, **k: self.backend,
            sync_function=lambda *a, **k: k["report"],
        )

    def tearDown(self):
        self.state.close()
        self.temporary.cleanup()

    def test_tags_stay_out_until_switched_on(self):
        result = self.service.preview({"scope": "all"})
        self.assertNotIn("tags_to_add", result["summary"])
        self.assertEqual(self.service.long_tags(), [])

    def test_a_full_preview_plans_tags_and_apply_sends_them(self):
        self.service.update_sync({"tags_to_memories": True})
        result = self.service.preview({"scope": "all"})
        self.assertEqual(result["summary"]["tags_to_add"], 3)
        self.assertEqual(
            [action["action"] for action in result["actions"]], ["sync_tags"]
        )
        review = self.service.apply_review(result["run_id"])
        self.assertEqual(review["memories"], 3)

        self.state.initialize_apply(
            result["run_id"], build_apply_plan(result, {"conflicts": []})
        )
        self.service._apply_job(result["run_id"])
        run = self.state.run(result["run_id"])
        self.assertEqual(run["status"], "applied")
        self.assertEqual(run["apply"]["applied"], 3)
        self.assertEqual(self.backend.names_on(101), {"Beach"})

    def test_a_person_scoped_preview_leaves_tags_alone(self):
        self.service.update_sync({"tags_to_memories": True})
        result = self.service.preview({"scope": "person", "person": "Gail Vassallo"})
        self.assertNotIn("tags_to_add", result["summary"])

    def test_long_tags_wait_for_attention_until_left_out(self):
        self.service.update_sync({"tags_to_memories": True})
        self.service.preview({"scope": "all"})
        inbox = self.service.attention()
        self.assertEqual(inbox["long_tag_count"], 1)
        self.assertEqual(inbox["long_tags"][0]["photos"], 1)
        self.assertEqual(self.service.attention_counts()["long_tags"], 1)

        self.service.dismiss_long_tags()
        self.assertEqual(self.service.attention()["long_tag_count"], 0)


if __name__ == "__main__":
    unittest.main()
