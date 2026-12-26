"""digiKam collections that each have a Nextcloud folder of their own.

Issue #9: several collections, each kept in a different folder in Nextcloud.
Every collection here has a photo at 2026/photo.jpg, because telling those
apart is the whole of the problem: a mix-up would name the wrong photo.
"""
import json
import shutil
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from digimem import health, tags
from digimem.app_service import AppService
from digimem.apply import build_apply_plan
from digimem.digikam import DigikamDB, library_path, list_collections
from digimem.digikam_writer import DigikamChangedError, DigikamWriter
from digimem.local_server import DigiMemHTTPServer
from digimem.matching import digikam_path_candidates
from digimem.models import (
    FaceRegion,
    FileMatch,
    NextcloudFile,
    NextcloudNamedFace,
    NextcloudRequirements,
    Rect,
)
from digimem.settings import SettingsStore, collection_folders
from digimem.state_store import StateStore
from tests.test_apply import make_writable_digikam
from tests.test_web_format import run_js

FOLDERS = {1: "Collection1", 2: "Collection2", 3: "Pictures"}
ANGIE = '<rect x="100" y="80" width="200" height="160"/>'


def make_three_collections(path: Path) -> None:
    """The one-photo fixture, repeated in two more collections.

    Photo 3 is in collection 1 and carries Angie Galea. So does photo 21, in
    collection 2. Photo 31, in collection 3, has no faces.
    """
    make_writable_digikam(path)
    with closing(sqlite3.connect(path)) as connection:
        angie = connection.execute(
            "SELECT tagid FROM ImageTagProperties WHERE imageid = 3"
        ).fetchone()[0]
        connection.executescript(
            f"""
            ALTER TABLE AlbumRoots ADD COLUMN label TEXT;
            UPDATE AlbumRoots SET label = 'Collection1' WHERE id = 1;
            INSERT INTO AlbumRoots VALUES (2, '/home/mark/Second', NULL);
            INSERT INTO AlbumRoots VALUES (3, '/', '');
            INSERT INTO Albums VALUES (20, 2, '/2026');
            INSERT INTO Albums VALUES (30, 3, '/2026');
            INSERT INTO Images(id, album, name, status, fileSize, uniqueHash) VALUES
                (21, 20, 'photo.jpg', 1, 10, 'two'),
                (31, 30, 'photo.jpg', 1, 10, 'three');
            INSERT INTO ImageInformation VALUES (21, 1, 1000, 800);
            INSERT INTO ImageInformation VALUES (31, 1, 1000, 800);
            INSERT INTO ImageTags VALUES (21, {angie});
            INSERT INTO ImageTagProperties VALUES (21, {angie}, 'tagRegion', '{ANGIE}');
            """
        )
        connection.commit()


class LibraryCase(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.library = self.root / "library"
        self.library.mkdir()
        self.database = self.library / "digikam4.db"
        make_three_collections(self.database)

    def tearDown(self):
        self.temporary.cleanup()

    def people_on(self, image_id):
        with closing(sqlite3.connect(self.database)) as connection:
            return {
                row[0]
                for row in connection.execute(
                    """SELECT t.name FROM ImageTagProperties p JOIN Tags t ON t.id = p.tagid
                       WHERE p.imageid = ? AND p.property = 'tagRegion'""",
                    (image_id,),
                )
            }


class ReadingTests(LibraryCase):
    def test_a_path_without_a_collection_folder_is_the_one_in_the_collection(self):
        """Every setup from before this, and all the history kept under these paths."""
        self.assertEqual(library_path("/2026", "photo.jpg"), "2026/photo.jpg")
        self.assertEqual(library_path("/", "photo.jpg"), "photo.jpg")
        self.assertEqual(library_path(None, "photo.jpg"), "photo.jpg")
        self.assertEqual(library_path("/", "photo.jpg", "Shared/Trips"), "Shared/Trips/photo.jpg")

    def test_collections_are_listed_by_the_names_digikam_shows(self):
        self.assertEqual(
            list_collections(self.database),
            [
                {"id": 1, "label": "Collection1"},
                {"id": 2, "label": "Second"},
                {"id": 3, "label": "Collection 3"},
            ],
        )

    def test_each_collection_is_placed_in_its_own_folder(self):
        with DigikamDB(self.database, FOLDERS) as digikam:
            images = [image for batch in digikam.iter_image_batches() for image in batch]
        self.assertEqual(
            {
                image.image_id: digikam_path_candidates(image, [("", "")])
                for image in images
            },
            {3: ["Collection1/2026/photo.jpg"], 21: ["Collection2/2026/photo.jpg"]},
        )

    def test_photos_are_found_again_from_their_nextcloud_path(self):
        with DigikamDB(self.database, FOLDERS) as digikam:
            found = digikam.images_for_relative_paths(
                ["Collection2/2026/photo.jpg", "pictures/2026/PHOTO.jpg", "2026/photo.jpg"]
            )
        self.assertEqual(
            {path: image.image_id for path, image in found.items()},
            {"collection2/2026/photo.jpg": 21, "pictures/2026/photo.jpg": 31},
        )

    def test_the_same_path_in_separate_folders_is_not_shared(self):
        with DigikamDB(self.database, FOLDERS) as digikam:
            self.assertEqual(digikam.shared_relative_paths(), frozenset())

    def test_collections_left_in_one_folder_still_share_paths(self):
        for folders in ({}, {1: "Collection1"}, {1: "Same", 2: "same", 3: "Pictures"}):
            with self.subTest(folders=folders), DigikamDB(self.database, folders) as digikam:
                self.assertEqual(
                    digikam.shared_relative_paths(),
                    {"same/2026/photo.jpg" if len(folders) == 3 else "2026/photo.jpg"},
                )

    def test_a_collection_folder_can_run_into_an_album_of_another(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("INSERT INTO Albums VALUES (32, 3, '/Collection1/2026')")
            connection.execute(
                "INSERT INTO Images(id, album, name, status) VALUES (33, 32, 'photo.jpg', 1)"
            )
            connection.commit()
        with DigikamDB(self.database, {1: "Collection1", 2: "Collection2"}) as digikam:
            self.assertEqual(
                digikam.shared_relative_paths(), {"collection1/2026/photo.jpg"}
            )

    def test_library_issues_name_the_photo_the_same_way(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                """INSERT INTO ImageTagProperties
                   SELECT imageid, tagid, property, '<rect x="600" y="80" width="90" height="90"/>'
                   FROM ImageTagProperties WHERE imageid = 21"""
            )
            connection.commit()
        self.assertEqual(
            [issue.path for issue in health.scan(self.database, FOLDERS)],
            ["Collection2/2026/photo.jpg"],
        )


class WritingTests(LibraryCase):
    def test_a_face_is_written_to_the_photo_in_the_right_collection(self):
        with DigikamWriter(self.database, FOLDERS) as writer:
            writer.create_face(
                "Pictures/2026/photo.jpg", "April Vassallo", (0.6, 0.2, 0.2, 0.3)
            )
        self.assertEqual(self.people_on(31), {"April Vassallo"})
        self.assertEqual(self.people_on(3), {"Angie Galea"})
        self.assertEqual(self.people_on(21), {"Angie Galea"})

    def test_a_photo_is_refused_when_its_path_belongs_to_another_collection(self):
        with DigikamWriter(self.database, FOLDERS) as writer:
            with self.assertRaises(DigikamChangedError):
                writer.create_face(
                    "Collection1/2026/photo.jpg", "April Vassallo",
                    (0.6, 0.2, 0.2, 0.3), image_id=31,
                )
        self.assertEqual(self.people_on(31), set())


class FakeNextcloud:
    """Nextcloud with one photo per collection, and one face named in Memories."""

    supports_insert = True
    supports_confirmed_insert = True

    def __init__(self):
        self.files = {
            path: NextcloudFile(
                file_id=file_id, path=path, name="photo.jpg", size=0, webdav_path=path
            )
            for file_id, path in (
                (101, "Collection1/2026/photo.jpg"),
                (102, "Collection2/2026/photo.jpg"),
                (103, "Pictures/2026/photo.jpg"),
            )
        }
        self.inserted = []
        self.tagged = []

    def april(self):
        return FaceRegion(
            person="April Vassallo", rect=Rect(0.6, 0.2, 0.2, 0.3), source="nextcloud",
            nc_file_id=103, nc_detection_id=9, nc_cluster_id=5,
            dav_parent="April Vassallo", file_name="photo.jpg",
        )

    def connection_requirements(self):
        return NextcloudRequirements(True, True, "")

    def list_named_faces(self, person=None, **kwargs):
        return [NextcloudNamedFace(self.files["Pictures/2026/photo.jpg"], self.april())]

    def list_face_clusters(self):
        return {}

    def resolve_digikam_images(self, images, path_maps):
        matches, unmatched = [], []
        for image in images:
            path = digikam_path_candidates(image, path_maps)[0]
            if path in self.files:
                matches.append(FileMatch(image, self.files[path], "path"))
            else:
                unmatched.append(image)
        return matches, unmatched, {match.nextcloud.file_id: [] for match in matches}

    def resolve_file_with_faces(self, path):
        found = self.files.get(path)
        if found is None:
            return None, []
        return found, [self.april()] if found.file_id == 103 else []

    def get_or_create_cluster(self, person):
        return 5

    def insert_detection(self, **kwargs):
        self.inserted.append((kwargs["file_id"], kwargs["person"]))
        return 50 + len(self.inserted)

    def folder_file_ids(self, folder):
        files = {
            found.name: found.file_id
            for path, found in self.files.items() if path.rpartition("/")[0] == folder
        }
        return files or None

    def list_system_tags(self):
        return {"Beach": 7}

    def assign_system_tag(self, file_id, tag_id):
        self.tagged.append(file_id)
        return True

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


class SyncTests(LibraryCase):
    def setUp(self):
        super().setUp()
        self.settings = SettingsStore(self.root / "config", use_keyring=False)
        self.state = StateStore(self.root / "state.sqlite3")
        self.backend = FakeNextcloud()
        self.service = AppService(
            self.settings, self.state, backend_factory=lambda *a, **k: self.backend
        )
        self.save({"1": "Collection1", "2": "/Collection2/", "3": " Pictures "})

    def tearDown(self):
        self.state.close()
        super().tearDown()

    def save(self, folders=None, **changes):
        payload = {
            "digikam_library": str(self.library),
            "nextcloud_url": "https://cloud.test",
            "nc_user": "mark",
            "password": "secret",
            "nc_photos_path": "/",
            **changes,
        }
        if folders is not None:
            payload["nc_collection_folders"] = folders
        return self.service.save_settings(payload)

    def test_a_sync_goes_both_ways_in_every_collection(self):
        result = self.service.preview({"scope": "all"})
        self.assertEqual(
            sorted((a["action"], a["path"], a["person"]) for a in result["actions"]),
            [
                ("create_digikam", "Pictures/2026/photo.jpg", "April Vassallo"),
                ("insert", "Collection1/2026/photo.jpg", "Angie Galea"),
                ("insert", "Collection2/2026/photo.jpg", "Angie Galea"),
            ],
        )

        self.state.initialize_apply(
            result["run_id"], build_apply_plan(result, {"conflicts": []})
        )
        with patch(
            "digimem.app_service.digikam_is_running", return_value=False
        ):
            self.service._apply_job(result["run_id"])
        run = self.state.run(result["run_id"])
        self.assertEqual((run["status"], run["apply"]["applied"]), ("applied", 3))
        self.assertEqual(
            sorted(self.backend.inserted), [(101, "Angie Galea"), (102, "Angie Galea")]
        )
        self.assertEqual(self.people_on(31), {"April Vassallo"})
        self.assertEqual(self.people_on(3), {"Angie Galea"})

    def test_tags_go_to_the_photo_in_the_right_collection(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("INSERT INTO Tags VALUES (40, 0, 'Beach', NULL, NULL)")
            connection.execute("INSERT INTO ImageTags VALUES (21, 40)")
            connection.commit()
            plan = tags.plan(
                connection, self.backend, self.state,
                photos_path="", collection_folders=FOLDERS,
            )
        self.assertEqual(
            [(item.path, item.tag, item.file_id) for item in plan.additions],
            [("Collection2/2026/photo.jpg", "Beach", 102)],
        )

    def test_a_photo_under_review_is_not_taken_from_the_wrong_place_on_disk(self):
        (self.library / "Collection2" / "2026").mkdir(parents=True)
        (self.library / "Collection2" / "2026" / "photo.jpg").write_bytes(b"another photo")
        run_id = self.state.create_run("all")
        self.state.save_conflicts(
            run_id, [{"path": "Collection2/2026/photo.jpg", "nc_file_id": 102}]
        )
        conflict = self.state.conflicts_for_run(run_id)["conflicts"][0]["id"]
        with patch(
            "digimem.app_service.fetch_file_preview", return_value=(b"the photo", "image/jpeg")
        ) as fetch:
            body, _type = self.service.conflict_photo(run_id, conflict)
        self.assertEqual(body, b"the photo")
        self.assertEqual(fetch.call_args.args[-1], 102)

    # -------------------------------------------------------------- settings

    def test_folders_are_kept_tidy(self):
        self.assertEqual(collection_folders(self.settings.load()), FOLDERS)
        self.save({"1": "./", "2": "Shared\\Trips", "3": "/", "99": "Gone"})
        self.assertEqual(collection_folders(self.settings.load()), {2: "Shared/Trips"})
        self.assertEqual(
            self.settings.load()["nc_collection_folders"],
            {"1": "", "2": "Shared/Trips", "3": ""},
        )

    def test_saving_waits_until_every_collection_has_a_folder(self):
        for folders in ({}, {"1": "Collection1", "2": "  ", "3": "Pictures"}):
            with self.subTest(folders=folders):
                with self.assertRaisesRegex(ValueError, "Enter the Nextcloud folder for the"):
                    self.save(folders)
        self.assertEqual(collection_folders(self.settings.load()), FOLDERS)

    def test_one_collection_is_not_asked_about(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("DELETE FROM AlbumRoots WHERE id > 1")
            connection.commit()
        for folders in ({"1": ""}, {}):
            with self.subTest(folders=folders):
                self.save(folders)
                self.assertEqual(self.settings.load()["nc_collection_folders"], {})

    def test_a_folder_outside_the_photos_folder_is_refused(self):
        with self.assertRaisesRegex(ValueError, "inside the photos folder"):
            self.save({"1": "../Someone"})
        self.assertEqual(collection_folders(self.settings.load()), FOLDERS)

    def test_saying_nothing_about_folders_keeps_them_for_the_same_library_only(self):
        self.save(nc_photos_path="Photos")
        self.assertEqual(collection_folders(self.settings.load()), FOLDERS)
        other = self.root / "other"
        other.mkdir()
        make_three_collections(other / "digikam4.db")
        with self.assertRaisesRegex(ValueError, "for the Collection1 collection"):
            self.save(digikam_library=str(other))

    def test_the_form_is_given_each_collection_with_its_folder(self):
        listed = self.service.digikam_collections({"digikam_library": str(self.library)})
        self.assertEqual(
            [(entry["id"], entry["folder"]) for entry in listed["collections"]],
            list(FOLDERS.items()),
        )
        other = self.root / "other"
        other.mkdir()
        make_three_collections(other / "digikam4.db")
        listed = self.service.digikam_collections({"digikam_library": str(other)})
        self.assertEqual({entry["folder"] for entry in listed["collections"]}, {None})

    def test_the_page_can_ask_for_them(self):
        server = DigiMemHTTPServer(("127.0.0.1", 0), self.service)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def ask(library):
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.server_port}/api/digikam/collections",
                data=json.dumps({"digikam_library": str(library)}).encode(),
                headers={
                    "X-DigiMem-Token": server.api_token, "Content-Type": "application/json",
                },
            )
            with urllib.request.urlopen(request) as response:
                return json.load(response)

        try:
            self.assertEqual(
                ask(self.library)["collections"][1],
                {"id": 2, "label": "Second", "folder": "Collection2"},
            )
            with self.assertRaises(urllib.error.HTTPError) as refused:
                ask(self.root / "nothing-here")
            self.assertEqual(refused.exception.code, 400)
            refused.exception.close()
        finally:
            server.shutdown()
            thread.join(timeout=2)
            server.server_close()


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class PlaceTests(unittest.TestCase):
    def test_the_form_says_where_a_collection_ends_up(self):
        found = run_js("""
console.log(JSON.stringify([
  format.collectionPlace('/', 'Collection1'),
  format.collectionPlace('Photos', ' /Trips/2023/ '),
  format.collectionPlace('Photos', ''),
  format.collectionPlace('/', ''),
]));
""")
        self.assertEqual(found, ["/Collection1", "/Photos/Trips/2023", "/Photos", "/"])


if __name__ == "__main__":
    unittest.main()
