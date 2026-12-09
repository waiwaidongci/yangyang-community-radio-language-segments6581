"""Validate concrete source-backed decisions and case-specific degradation."""
from service.domain import decisions
from tests.test_cycle import EvidenceCase


class SharedDecisionTests(EvidenceCase):
    def test_validation_rejects_bad_fixture_document(self):
        with self.assertRaises(ValueError):
            decisions.validate(self.sample["initial"]["rows"][-1]["record"])

    def test_foreign_question_fields_are_rejected(self):
        with self.assertRaises(ValueError):
            decisions.query(self.sample["request"]["query"] | {"secret": "not-a-question"})

    def test_issued_quotes_are_exact_indexed_text(self):
        self.seed()
        result = self.find()
        originals = {entry["document"]: entry["record"] for entry in self.sample["initial"]["rows"]}
        self.assertEqual(result["decision"], self.sample["first"])
        self.assertTrue(result["citations"])
        for citation in result["citations"]:
            with self.subTest(document=citation["document"]):
                self.assertEqual(citation["quotation"], originals[citation["document"]]["quotation"])
                self.assertEqual(len(citation["reference"]), 64)
                self.assertEqual(citation["edition"], "morning-edition")

    def test_business_constraints_cannot_be_replaced_with_keywords(self):
        self.seed()
        value = self.find(words="unrelated lexical wording")
        self.assertEqual(value["decision"], self.sample["first"])
        self.action("stage", self.sample["revised"])
        self.publish(self.sample["revised"])
        current = self.find(words="unrelated lexical wording")
        self.assertEqual(current["decision"], self.sample["second"])

    def test_first_query_and_follow_up_differ_after_refinement(self):
        self.seed()
        request = self.sample["request"]
        result = self.call("compare-evidence-questions", request | {"against": request["query"] | self.sample["changes"]})
        self.assertNotEqual(result["first"], result["second"])


class RadioAlignmentTests(EvidenceCase):
    def test_removing_segment_measures_language_specific_gap(self):
        self.seed()
        self.patch("drop-segment", [{"operation": "remove", "document": "bulletin-6"}])
        metrics = self.find()["decision"]["diagnostic"]
        self.assertEqual(metrics["observed"]["languages"]["es"]["covered_seconds"], 45)
        self.assertEqual(metrics["observed"]["languages"]["zh"]["covered_seconds"], 90)
        self.assertEqual(metrics["failed"], ["coverage", "anchor_pairs"])

    def test_covered_language_pair_does_not_authorize_entire_span(self):
        self.seed()
        permission = self.sample["initial"]["rows"][1]
        details = permission["record"]["details"] | {"range": [20, 110]}
        self.patch("short-grant", [permission | {"record": permission["record"] | {"details": details}}])
        self.assertEqual(self.find()["decision"]["state"], "excerpt_permission_missing")

    def test_duplicate_anchor_can_be_detected_without_missing_coverage(self):
        self.seed()
        self.amend("repeated-anchor", {}, source_index=5)
        report = self.find()["decision"]["diagnostic"]
        observed = report["observed"]["languages"]["es"]
        self.assertEqual(observed["repeated_anchors"], 1)
        self.assertEqual(observed["covered_seconds"], 90)
        self.assertEqual(observed["overlap_seconds"], 45)

    def test_projection_clips_seconds_to_requested_window(self):
        self.seed()
        answer = self.find(range=[20, 40])["decision"]
        self.assertEqual(answer["seconds"], 20)
        self.assertEqual(answer["anchors"], ["greeting"])
