import hashlib
import unittest
from unittest.mock import call, patch

from scripts import paperclip_bank_import as worker


class BankWorkerTests(unittest.TestCase):
    def setUp(self):
        self.row = {"name": "ZEILE-1", "buchungstag": "2026-12-01", "betrag": 7.5,
                    "richtung": "Ausgang", "iban": None, "verwendungszweck": "Gebühr 7,50 €"}
        self.statement = {"import_name": "BAI-TEST", "snapshot": "123", "package": "BANK-123", "rows": [self.row]}
        self.decisions = {"snapshot": "123", "lanes": [
            {"row": "ZEILE-1", "steps": [{"action": "journal_entry", "parameters": {"account": "TEST"},
             "title": "Gebühr", "summary": "Kontoführung", "confidence": {"level": "hoch"}}]}]}

    @patch.object(worker, "request", return_value={"message": {"package": "BANK-123"}})
    def test_builds_frappe_fingerprint_from_original_text(self, request):
        self.assertEqual(worker.publish(self.statement, self.decisions), {"package": "BANK-123"})
        lane = request.call_args.args[1]["lanes"][0]
        fingerprint = lane["steps"][0]["payload"]["fingerprint"]
        encoded = br'"Geb\u00fchr 7,50 \u20ac"'
        self.assertEqual(fingerprint["purpose_hash"], hashlib.sha256(encoded).hexdigest())
        self.assertEqual(fingerprint["iban"], "")

    @patch.object(worker, "request")
    def test_automatic_assignment_uses_bound_package_and_server_snapshot(self, request):
        request.side_effect = [
            {"message": {"import_name": "BAI-TEST", "package": "BANK-AUTO-abc",
                         "existing_package": None, "rows": [self.row], "snapshot": "server-snapshot",
                         "bank_account": "Demo Bank"}},
            {"data": {"company": "Demo"}},
            {"message": {"package": "BANK-AUTO-abc"}},
        ]
        statement = worker.read_statement("BAI-TEST", "abc")
        self.assertEqual(request.call_args_list[:2], [
            call("/api/method/hausverwaltung.proposals.bank_dispatch.assignment?import_name=BAI-TEST&dispatch_id=abc"),
            call("/api/resource/Bank%20Account/Demo%20Bank"),
        ])
        self.decisions["snapshot"] = "server-snapshot"
        self.assertEqual(worker.publish(statement, self.decisions), {"package": "BANK-AUTO-abc"})
        self.assertEqual(request.call_args.args[1]["package"], "BANK-AUTO-abc")
        self.assertEqual(request.call_args.args[1]["snapshot"], "server-snapshot")

    @patch.object(worker, "request")
    def test_manual_client_sends_the_server_snapshot(self, request):
        request.side_effect = [
            {"message": {"import_name": "BAI-TEST", "package": "BANK-123",
                         "existing_package": None, "rows": [self.row], "snapshot": "123",
                         "bank_account": "Demo Bank"}},
            {"data": {"company": "Demo"}},
            {"message": {"package": "BANK-123"}},
        ]
        statement = worker.read_statement("BAI-TEST")
        self.assertEqual(worker.publish(statement, self.decisions), {"package": "BANK-123"})
        self.assertEqual(request.call_args_list[0], call(
            "/api/method/hausverwaltung.proposals.bank_dispatch.assignment?import_name=BAI-TEST"))
        self.assertEqual(request.call_args.args[1]["snapshot"], "123")

    @patch.object(worker, "request")
    def test_automatic_retry_confirms_existing_package_even_after_snapshot_changes(self, request):
        request.return_value = {"message": {"import_name": "BAI-TEST", "package": "BANK-AUTO-abc",
                                           "existing_package": "BANK-AUTO-abc"}}
        statement = worker.read_statement("BAI-TEST", "abc")
        self.assertEqual(worker.publish(statement, self.decisions), {"package": "BANK-AUTO-abc"})
        request.assert_called_once()

    @patch.object(worker, "request")
    def test_rejects_stale_input_and_reuses_duplicate(self, request):
        self.statement["snapshot"] = "neu"
        with self.assertRaises(ValueError):
            worker.publish(self.statement, self.decisions)
        self.statement.update(snapshot="123", existing_package="BANK-123")
        self.assertEqual(worker.publish(self.statement, self.decisions), {"package": "BANK-123"})
        request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
