"""Check channel scopes, sponsor namespaces, expiry and permissions by epoch."""
from service.domain import audiences
from tests.test_cycle import EvidenceCase


class AudienceTests(EvidenceCase):
    def test_sponsor_scope_is_separate_from_general_grants(self):
        reader = audiences.Reader("shelf", "reader", 2, "editor", frozenset({"published"}),
                                  frozenset({"desk"}), "oak-rescue", 17)
        self.assertTrue(reader.permits("published"))
        self.assertTrue(reader.permits("sponsor-oak-rescue"))
        self.assertFalse(reader.permits("sponsor-willow-rescue"))

    def test_reader_expiry_is_exclusive(self):
        self.seed()
        request = self.sample["request"]
        self.call("advance-evidence-clock", {"shelf": request["shelf"], "expected": 10, "clock": 80})
        self.expect_error(self.sample["search"], request, 403, "profile_unavailable")

    def test_channel_and_scope_export_checks_are_distinct(self):
        self.seed()
        request = {key: value for key, value in self.sample["request"].items() if key != "query"}
        report = self.call("check-audience-export", request | {"required_scopes": ["published", "closed"]})
        self.assertEqual(report["missing"], ["closed"])
        self.assertFalse(report["ready"])
        self.expect_error("check-audience-export", request | {"required_scopes": ["published"], "channel": "invalid"},
                          403, "channel_denied")

    def test_applying_same_grant_is_idempotent_but_collision_rejects(self):
        self.seed()
        grant = self.sample["grant"]
        self.assertFalse(self.call("register-audience", grant)["changed"])
        self.expect_error("register-audience", grant | {"scopes": ["closed"]}, 409, "profile_conflict")
        self.expect_error("register-audience", grant | {"expected_epoch": 4}, 409, "profile_moved")

    def test_compare_epochs_reconciles_scope_changes(self):
        self.seed()
        grant = self.sample["grant"]
        self.call("register-audience", grant | {"expected_epoch": 1, "scopes": ["closed"], "expires": 70})
        status = self.call("compare-audience-epoch", {"shelf": grant["shelf"], "actor": grant["actor"], "from_epoch": 1})
        self.assertEqual((status["old_epoch"], status["epoch"]), (1, 2))
        self.assertEqual(status["removed_scopes"], ["published"])
        self.assertEqual(status["added_scopes"], ["closed"])

    def test_scope_transfer_rechecks_both_readers(self):
        self.seed()
        grant = self.sample["grant"]
        request = {"shelf": grant["shelf"], "actor": grant["actor"], "receiver": "other-reader",
                   "channel": grant["channels"][0], "required_scopes": ["published"]}
        result = self.call("review-audience-transfer", request)
        self.assertEqual(result["reason"], "receiver_unavailable")
        self.call("register-audience", grant | {"actor": "other-reader", "expires": 50})
        result = self.call("review-audience-transfer", request)
        self.assertEqual(result["common_until"], 50)
        self.assertTrue(result["ready"])
