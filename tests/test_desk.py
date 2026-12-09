"""Follow saved inquiries with current permissions and revocable evidence copies."""
from service.domain import desk
from tests.test_cycle import EvidenceCase


class DeskTests(EvidenceCase):
    def test_only_actor_can_open_existing_file(self):
        self.seed()
        self.open_file()
        data = self.sample["file"] | {"actor": "unknown-actor", "turn": 1}
        self.expect_error("read-current-evidence", data, 404, "question_file_unknown")
        with self.app.storage.connection() as conn:
            own = desk.own_file(conn, self.sample["file"]["file"], self.sample["file"]["actor"])
        self.assertEqual(own["last_turn"], 1)

    def test_follow_up_advances_with_expected_turn(self):
        self.seed()
        self.open_file()
        turn = self.sample["file"] | {"expected_turn": 1, "change": self.sample["changes"]}
        self.assertEqual(self.call("refine-evidence-question", turn)["turn"], 2)
        self.expect_error("refine-evidence-question", turn, 409, "question_moved")

    def test_query_context_cannot_inject_reader(self):
        self.seed()
        self.open_file()
        turn = self.sample["file"] | {"expected_turn": 1, "change": {"actor": "other-actor"}}
        self.expect_error("refine-evidence-question", turn, 422, "invalid_action_input")

    def test_withdraw_after_issue_blocks_further_access(self):
        self.seed()
        self.open_file()
        copy = self.sample["handoff"]
        self.assertEqual(self.call("prepare-evidence-copy", copy | {"turn": 1})["status"], "pending")
        first = self.call("issue-evidence-copy", copy)
        self.assertEqual(first["status"], "issued")
        self.assertEqual(first["receipt"], self.call("issue-evidence-copy", copy)["receipt"])
        self.assertTrue(self.call("withdraw-evidence-copy", copy)["changed"])
        self.expect_error("issue-evidence-copy", copy, 410, "copy_withdrawn")

    def test_draft_intake_does_not_change_copy_until_publish(self):
        self.seed()
        self.open_file()
        copy = self.sample["handoff"]
        self.call("prepare-evidence-copy", copy | {"turn": 1})
        self.action("stage", self.sample["revised"])
        self.assertEqual(self.call("issue-evidence-copy", copy)["status"], "issued")
        self.publish(self.sample["revised"])
        self.expect_error("issue-evidence-copy", copy, 410, "copy_stale")

    def test_turn_listing_stores_only_version_metadata(self):
        self.seed()
        self.open_file()
        digest = self.call("list-evidence-turns", self.sample["file"])
        self.assertEqual(digest["turns"], [{"turn": 1, "edition": "morning-edition", "epoch": 1}])
        self.assertNotIn("quotation", digest)

    def test_diagnostic_history_is_idempotent_and_scoped_to_current_epoch(self):
        self.seed()
        self.open_file()
        file = self.sample["file"] | {"check": "first-diagnostic"}
        request = file | {"turn": 1}
        first = self.call("record-evidence-diagnostic", request)
        self.assertEqual(first, self.call("record-evidence-diagnostic", request))
        status = self.call("diagnostic-run-history", file)
        self.assertEqual(len(status["runs"]), 1)
        self.assertNotIn("diagnostic", status["runs"][0])
        self.call("register-audience", self.sample["grant"] | {"expected_epoch": 1})
        self.assertEqual(self.call("diagnostic-run-history", file)["runs"], [])
