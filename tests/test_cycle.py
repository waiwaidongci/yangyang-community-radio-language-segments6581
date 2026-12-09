"""Share a real temporary evidence store and exercise public workflows."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import workflow
from service.errors import ServiceError
from service.scenario import load_steps, play


FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


class EvidenceCase(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = Path(temporary.name) / "evidence.sqlite3"
        self.sample = json.loads((FIXTURES / "intake.json").read_text(encoding="utf-8"))
        self.steps = load_steps(FIXTURES / "demo.json")
        self.reopen()

    def reopen(self):
        self.app = Application(self.db, workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)

    def call(self, operation, data):
        return self.app.dispatch(operation, data)[0]

    def action(self, name, payload):
        return self.call(self.sample[name], payload)

    def seed(self):
        play(self.app, self.steps[:5])

    def find(self, **changes):
        req = self.sample["request"]
        return self.action("search", req | {"query": req["query"] | changes})

    def open_file(self):
        return self.action("open", self.sample["request"] | self.sample["file"])

    def publish(self, draft):
        return self.action("publish", {key: draft[key] for key in ("shelf", "edition", "expected_generation")})

    def amend(self, document, changes, source_index=0, outer=None):
        basis = self.sample["initial"]["rows"][source_index]
        row = basis | {"document": document, "record": basis["record"] | changes} | (outer or {})
        return self.patch(document, [row])

    def patch(self, edition, rows):
        shelf = self.sample["request"]["shelf"]
        with self.app.storage.connection() as conn:
            current = conn.execute("SELECT generation FROM live_shelf WHERE id=?", (shelf,)).fetchone()[0]
        edit = {"shelf": shelf, "edition": edition, "expected_generation": current, "rows": rows}
        staged = self.action("stage", edit)
        self.assertEqual(staged["accepted"], len(rows), staged)
        return self.publish(edit)

    def expect_error(self, action, body, status, code):
        with self.assertRaises(ServiceError) as caught:
            self.call(action, body)
        self.assertEqual((caught.exception.status, caught.exception.code), (status, code))


class OperationTests(EvidenceCase):
    def test_complete_demo_as_documented(self):
        result = play(self.app, self.steps)
        self.assertEqual(result["passed"], 25)
        self.assertEqual(result["steps"][13]["result"]["error"]["code"], "copy_stale")
        self.assertEqual(result["steps"][-1]["result"]["error"]["code"], "profile_unavailable")

    def test_committed_state_survives_reconnect(self):
        self.seed()
        before = self.open_file()
        self.reopen()
        result = self.call("read-current-evidence", self.sample["file"] | {"turn": 1})
        self.assertEqual(before["proof"], result["proof"])
        self.assertEqual(before["citations"], result["citations"])
        self.assertFalse(result["changed"])
        self.assertTrue(self.app.storage.ready())

    def test_cached_request_identifier_cannot_revive_old_decision(self):
        self.seed()
        action, request = self.sample["search"], self.sample["request"]
        previous, replayed = self.app.dispatch(action, request, "same-request")
        self.assertFalse(replayed)
        revised = self.sample["revised"]
        self.action("stage", revised)
        self.publish(revised)
        fresh, replayed = self.app.dispatch(action, request, "same-request")
        self.assertFalse(replayed)
        self.assertNotEqual(previous["proof"], fresh["proof"])
        self.assertEqual(fresh["decision"], self.sample["second"])

    def test_demo_sets_up_all_primary_actions(self):
        actions = self.app.actions
        for key in ("stage", "publish", "search", "open", "diagnose"):
            with self.subTest(key=key):
                self.assertIn(self.sample[key], workflow.ACTIONS)
                self.assertIn(self.sample[key], actions)

    def test_corrected_edition_preserves_diagnostic_history_but_not_old_copy(self):
        self.seed()
        self.open_file()
        copy = self.sample["handoff"]
        self.call("prepare-evidence-copy", copy | {"turn": 1})
        diagnostic = self.sample["file"] | {"turn": 1, "check": "daily-diagnostic"}
        revision, repaired = self.sample["revised"], self.sample["repaired"]
        self.action("stage", revision)
        self.publish(revision)
        broken = self.call("record-evidence-diagnostic", diagnostic)
        self.assertFalse(broken["issuable"])
        self.assertTrue(broken["diagnostic"]["failed"])
        self.assertEqual(broken["diagnostic"], self.sample["second"]["diagnostic"])
        self.action("stage", repaired)
        self.publish(repaired)
        restored = self.call("record-evidence-diagnostic", diagnostic)
        self.assertTrue(restored["issuable"])
        self.assertEqual(restored["diagnostic"]["failed"], [])
        self.assertNotEqual(broken["proof"], restored["proof"])
        self.expect_error("issue-evidence-copy", copy, 410, "copy_stale")
        history = self.call("diagnostic-run-history", self.sample["file"] | {"check": "daily-diagnostic"})
        self.assertEqual([(row["generation"], row["state"]) for row in history["runs"]], [
            (3, self.sample["first"]["state"]), (2, self.sample["second"]["state"])])
