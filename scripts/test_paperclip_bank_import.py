import hashlib
import unittest
from unittest.mock import patch

from scripts import paperclip_bank_import as worker


class BankWorkerTests(unittest.TestCase):
    def setUp(self):
        self.row = {"name": "ZEILE-1", "buchungstag": "2026-12-01", "betrag": 7.5,
                    "richtung": "Ausgang", "iban": None, "verwendungszweck": "Gebühr 7,50 €"}
        self.statement = {"import_name": "BAI-TEST", "snapshot": "123", "rows": [self.row]}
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
    def test_rejects_stale_input_and_reuses_duplicate(self, request):
        self.statement["snapshot"] = "neu"
        with self.assertRaises(ValueError):
            worker.publish(self.statement, self.decisions)
        self.statement.update(snapshot="123", existing_package="BANK-123")
        self.assertEqual(worker.publish(self.statement, self.decisions), {"package": "BANK-123"})
        request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
