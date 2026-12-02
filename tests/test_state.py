from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from vks.state import StateStore


class StateStoreTests(unittest.TestCase):
    def test_revision_replaces_only_selected_fragment_and_undoes(self):
        with tempfile.TemporaryDirectory() as td:
            store = StateStore(Path(td))
            before = "前文。要修正的局部句子。后文。"
            applied = store.revision("course", "episode", {
                "act": "apply",
                "draft": {
                    "kid": "E01:core:0",
                    "before": before,
                    "original": "要修正的局部句子",
                    "replacement": "更准确的新句子",
                    "reason": "test",
                },
            })
            self.assertEqual(applied["overrides"]["E01:core:0"], "前文。更准确的新句子。后文。")
            revision_id = applied["revisions"][-1]["id"]
            undone = store.revision("course", "episode", {
                "act": "undo", "revisionId": revision_id,
            })
            self.assertEqual(undone["overrides"]["E01:core:0"], before)

    def test_annotation_add_and_delete(self):
        with tempfile.TemporaryDirectory() as td:
            store = StateStore(Path(td))
            state = store.annotation("course", "episode", {
                "text": "side note", "kid": "E01:core:0", "time": 12,
            })
            self.assertEqual(len(state["annotations"]), 1)
            aid = state["annotations"][0]["id"]
            state = store.annotation("course", "episode", {
                "act": "del", "annotationId": aid,
            })
            self.assertEqual(state["annotations"], [])

    def test_annotation_normalizes_and_truncates_fields(self):
        with tempfile.TemporaryDirectory() as td:
            store = StateStore(Path(td))
            state = store.annotation("course", "episode", {
                "text": "x" * 2000,
                "kid": "k" * 200,
                "kind": "n" * 30,
            })
            row = state["annotations"][-1]
            self.assertEqual(len(row["text"]), 1200)
            self.assertEqual(len(row["kid"]), 160)
            self.assertEqual(len(row["kind"]), 24)
            self.assertEqual(len(row["id"]), 12)
            self.assertEqual(row["time"], 0.0)

            plain = store.annotation("course", "episode", {"text": "plain"})
            row = plain["annotations"][-1]
            self.assertEqual(row["kid"], "")
            self.assertEqual(row["kind"], "ai")

    def test_apply_requires_replacement_and_undo_requires_applied_revision(self):
        with tempfile.TemporaryDirectory() as td:
            store = StateStore(Path(td))
            with self.assertRaises(ValueError):
                store.revision("course", "episode", {"act": "apply", "draft": {"kid": "k"}})
            state = store.revision("course", "episode", {
                "act": "apply", "draft": {"kid": "k", "replacement": "v"},
            })
            revision_id = state["revisions"][-1]["id"]
            store.revision("course", "episode", {"act": "undo", "revisionId": revision_id})
            with self.assertRaises(KeyError):
                store.revision("course", "episode", {"act": "undo", "revisionId": revision_id})

    def test_annotation_history_is_capped_at_500(self):
        with tempfile.TemporaryDirectory() as td:
            store = StateStore(Path(td))
            store.save("course", "episode", {
                "annotations": [{"id": f"a{i}", "text": "x"} for i in range(499)],
            })
            store.annotation("course", "episode", {"text": "one"})
            state = store.annotation("course", "episode", {"text": "two"})
            self.assertEqual(len(state["annotations"]), 500)
            self.assertEqual(state["annotations"][-1]["text"], "two")
            self.assertEqual(state["annotations"][0]["id"], "a1")

    def test_revision_history_is_capped_at_300(self):
        with tempfile.TemporaryDirectory() as td:
            store = StateStore(Path(td))
            store.save("course", "episode", {
                "revisions": [{"id": f"r{i}", "status": "applied", "kid": "k"} for i in range(299)],
            })
            for text in ("one", "two"):
                store.revision("course", "episode", {
                    "act": "apply", "draft": {"kid": "k", "replacement": text},
                })
            state = store.load("course", "episode")
            self.assertEqual(len(state["revisions"]), 300)
            self.assertEqual(state["revisions"][-1]["after"], "two")
            self.assertEqual(state["revisions"][0]["id"], "r1")

    def test_revision_truncates_draft_fields(self):
        with tempfile.TemporaryDirectory() as td:
            store = StateStore(Path(td))
            state = store.revision("course", "episode", {
                "act": "apply",
                "draft": {
                    "kid": "k" * 200,
                    "original": "o" * 6000,
                    "replacement": "r" * 6000,
                    "reason": "why" * 800,
                    "before": "b" * 13000,
                },
            })
            row = state["revisions"][-1]
            self.assertEqual(len(row["kid"]), 160)
            self.assertEqual(len(row["original"]), 5000)
            self.assertEqual(len(row["reason"]), 1500)
            self.assertEqual(len(row["before"]), 12000)
            self.assertEqual(row["after"], "r" * 5000)

    def test_revision_replaces_only_the_first_occurrence(self):
        with tempfile.TemporaryDirectory() as td:
            store = StateStore(Path(td))
            state = store.revision("course", "episode", {
                "act": "apply",
                "draft": {"kid": "k", "before": "ab ab ab", "original": "ab", "replacement": "XY"},
            })
            self.assertEqual(state["overrides"]["k"], "XY ab ab")


if __name__ == "__main__":
    unittest.main()
