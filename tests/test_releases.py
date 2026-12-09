"""Validate optimistic draft publication, source removal and late effective windows."""
from service.domain import releases
from tests.test_cycle import EvidenceCase


class ReleaseTests(EvidenceCase):
    def test_ids_and_intervals_reject_noncanonical_values(self):
        for value in ["a b", "../anything", 1, "-leading", ""]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                releases.key(value)
        for value in [-1, True, 3.1, "11"]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                releases.integer(value)

    def test_partial_stage_preserves_valid_sources_not_dirty_data(self):
        self.seed()
        with self.app.storage.connection() as conn:
            dirty = conn.execute("SELECT 1 FROM document_revisions WHERE document='damaged-import'").fetchone()
            indexed = conn.execute("SELECT 1 FROM document_terms WHERE document='damaged-import'").fetchone()
            count = conn.execute("SELECT COUNT(*) FROM edition_contents").fetchone()[0]
        self.assertIsNone(dirty)
        self.assertIsNone(indexed)
        self.assertEqual(count, len(self.sample["initial"]["rows"]) - 1)

    def test_stage_replay_does_not_accept_mutated_draft(self):
        self.seed()
        body = self.sample["initial"]
        self.assertTrue(self.action("stage", body)["replayed"])
        self.expect_error(self.sample["stage"], body | {"rows": body["rows"][:1]}, 409, "edition_conflict")

    def test_sibling_draft_loses_optimistic_commit(self):
        self.seed()
        revision = self.sample["revised"]
        rival = revision | {"edition": "rival-draft"}
        self.action("stage", revision)
        self.action("stage", rival)
        self.assertEqual(self.publish(revision)["generation"], 2)
        body = {key: rival[key] for key in ("shelf", "edition", "expected_generation")}
        self.expect_error(self.sample["publish"], body, 409, "draft_stale")
        self.assertFalse(self.publish(revision)["changed"])

    def test_removed_document_remains_only_in_previous_edition(self):
        self.seed()
        original = self.sample["initial"]["edition"]
        self.patch("remove-one", [{"operation": "remove", "document": "bulletin-1"}])
        with self.app.storage.connection() as conn:
            edition = conn.execute("SELECT edition FROM edition_contents WHERE document='bulletin-1'").fetchall()
            historical = conn.execute("SELECT term FROM document_terms WHERE document='bulletin-1'").fetchall()
        self.assertEqual([row["edition"] for row in edition], [original])
        self.assertTrue(historical)
        self.assertNotIn("bulletin-1", [row["document"] for row in self.find()["citations"]])

    def test_effective_clock_supports_replay_but_not_stale_cas(self):
        self.seed()
        shelf = self.sample["request"]["shelf"]
        move = {"shelf": shelf, "expected": 10, "clock": 12}
        self.assertTrue(self.call("advance-evidence-clock", move)["changed"])
        self.assertFalse(self.call("advance-evidence-clock", move)["changed"])
        self.expect_error("advance-evidence-clock", move | {"clock": 13}, 409, "clock_moved")

    def test_all_dirty_draft_cannot_publish(self):
        self.seed()
        revised = self.sample["revised"] | {"rows": [self.sample["initial"]["rows"][-1]]}
        self.assertEqual(self.action("stage", revised)["accepted"], 0)
        body = {key: revised[key] for key in ("shelf", "edition", "expected_generation")}
        self.expect_error(self.sample["publish"], body, 422, "draft_empty")

    def test_change_summary_compares_draft_against_its_immutable_parent(self):
        self.seed()
        draft = self.sample["revised"]
        self.action("stage", draft)
        request = {"shelf": draft["shelf"], "edition": draft["edition"]}
        info = self.call("edition-change-summary", request)
        self.assertEqual(info["replacement_count"], 1)
        self.assertEqual(info["addition_count"], 0)
        self.assertIsNone(info["generation"])
        self.publish(draft)
        self.assertEqual(self.call("edition-change-summary", request)["generation"], 2)
