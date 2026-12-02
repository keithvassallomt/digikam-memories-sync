"""A preview that finds nothing to do is finished, not waiting to be applied."""
import tempfile
import unittest
from pathlib import Path

from digimem.state_store import StateStore

NOTHING = {"assigned": 0, "inserted": 0, "created_in_digikam": 0,
           "reassigned_in_digikam": 0, "skipped": 14110, "conflicts": 0}


class EmptyPreviewTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.path = Path(self.temporary.name) / "state.sqlite3"
        self.state = StateStore(self.path)

    def tearDown(self):
        self.state.close()
        self.temporary.cleanup()

    def previewed(self, **summary):
        run_id = self.state.create_run("all")
        self.state.finish_run(run_id, "previewed", {**NOTHING, **summary})
        return run_id

    def status(self, run_id):
        return self.state.run(run_id)["status"]

    def test_a_preview_with_nothing_to_apply_is_settled(self):
        run_id = self.previewed()
        self.assertEqual(self.state.settle_empty_previews(run_id), 1)
        self.assertEqual(self.status(run_id), "no_changes")
        self.assertIsNone(self.state.latest_actionable_run())

    def test_a_preview_with_changes_still_waits(self):
        faces = self.previewed(assigned=2)
        tags = self.previewed(tags_to_add=5)
        self.state.settle_empty_previews()
        self.assertEqual(self.status(faces), "previewed")
        self.assertEqual(self.status(tags), "previewed")

    def test_a_preview_carrying_a_decision_still_waits(self):
        run_id = self.previewed()
        self.state.conn.execute(
            """INSERT INTO conflicts(run_id, status, resolution, detail_json)
               VALUES (?, 'resolved', 'digikam', '{}')""",
            (run_id,),
        )
        self.state.conn.commit()
        self.state.settle_empty_previews(run_id)
        self.assertEqual(self.status(run_id), "previewed")

    def test_empty_previews_recorded_before_are_tidied_on_opening(self):
        empty = self.previewed()
        busy = self.previewed(inserted=1)
        self.state.close()
        self.state = StateStore(self.path)
        self.assertEqual(self.status(empty), "no_changes")
        self.assertEqual(self.status(busy), "previewed")
        self.assertEqual(self.state.latest_actionable_run()["id"], busy)


if __name__ == "__main__":
    unittest.main()
