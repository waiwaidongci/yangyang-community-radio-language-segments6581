"""Check Unicode postings and current citation proofs against active editions."""
from service.domain import index
from tests.test_cycle import EvidenceCase


class IndexTests(EvidenceCase):
    def test_unicode_width_and_accents_converge(self):
        self.assertEqual(index.words("RÉGION Ｄ０３ 校园"), ["region", "d03", "校", "园"])

    def test_weighted_title_dominates_and_repeats_are_bounded(self):
        payload = self.sample["initial"]["rows"][0]["record"] | {
            "heading": "captioning captioning", "quotation": "alignment " * 30,
        }
        data = index.vector(payload)
        self.assertEqual(data["captioning"], 8)
        self.assertEqual(data["alignment"], 5)

    def test_proof_uses_active_edition_only(self):
        self.seed()
        old = self.find()
        revision = self.sample["revised"]
        self.action("stage", revision)
        draft = self.find()
        self.assertEqual(old["proof"], draft["proof"])
        self.publish(revision)
        after = self.find()
        self.assertNotEqual(old["proof"], after["proof"])
        self.assertEqual(after["edition"], self.sample["revised"]["edition"])

    def test_reference_can_be_verified_until_permission_epoch_changes(self):
        self.seed()
        original = self.find()["citations"][0]
        data = self.sample["request"] | {"reference": original["reference"]}
        result = self.call("verify-reference", data)
        self.assertEqual(result["citation"], original)
        self.call("register-audience", self.sample["grant"] | {"expected_epoch": 1})
        result = self.call("verify-reference", data)
        self.assertEqual(result["profile_epoch"], 2)
        self.assertFalse(result["valid"])
        self.assertNotIn("citation", result)

    def test_private_sources_prevent_export_without_exposing_quotes(self):
        self.seed()
        self.amend("private-doc", {"quotation": "RESTRICTED EXTRACT"}, outer={"scope": "restricted"})
        answer = self.find()
        self.assertEqual(answer["decision"], {"state": "evidence_unavailable", "issuable": False})
        self.assertFalse(answer["citations"])
        self.assertNotIn("RESTRICTED", str(answer))
        report = self.call("explain-retrieved-excerpts", self.sample["request"])
        self.assertEqual(report["scores"], [])

    def test_proof_queue_reports_edition_change_without_old_text(self):
        self.seed()
        before = self.find()
        question = self.sample["request"]
        data = {key: value for key, value in question.items() if key != "query"}
        data["questions"] = [{"query": question["query"], "proof": before["proof"]}]
        self.assertFalse(self.call("recheck-proof-set", data)["report"][0]["changed"])
        self.action("stage", self.sample["revised"])
        self.publish(self.sample["revised"])
        report = self.call("recheck-proof-set", data)["report"][0]
        self.assertTrue(report["changed"])
        self.assertNotIn("quotation", report)

    def test_diagnostics_derive_from_current_visible_proof(self):
        self.seed()
        query = self.sample["request"]
        value = self.action("diagnose", query)
        full = self.find()
        self.assertEqual((value["proof"], value["diagnostic"]), (full["proof"], full["decision"]["diagnostic"]))
        self.amend("private-diagnostic", {"quotation": "Private figures"}, outer={"scope": "restricted"})
        hidden = self.action("diagnose", query)
        self.assertIsNone(hidden["diagnostic"])
        self.assertFalse(hidden["issuable"])
