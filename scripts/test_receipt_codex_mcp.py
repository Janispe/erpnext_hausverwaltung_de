"""Deterministic contracts for the Paperclip Codex receipt tools."""

import base64
import hashlib
import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from PIL import Image
from reportlab.pdfgen.canvas import Canvas
from paperclip_codex_receipts import command_for, public_event
from receipt_codex_mcp import ReceiptJob

TOOLS = ["lookup_supplier", "list_booked_receipts", "list_allowed_accounts", "verify_shortlist"]
SCOPE = {"issue_id": "assigned-issue", "run_id": "assigned-run"}


class TestReceiptCodexMcp(unittest.TestCase):
	def setUp(self):
		self.erp = Mock()
		self.paperclip = Mock()
		self.erp.request.return_value = ({"message": [{"name": name} for name in TOOLS]}, {})
		self.paperclip.request.return_value = ({"status": "todo"}, {})
		directory = TemporaryDirectory()
		self.addCleanup(directory.cleanup)
		self.job = ReceiptJob(self.erp, self.paperclip, "test-token", "assigned-agent", directory.name)

	def assign(self, content, extension, count, **fields):
		self.erp.request.return_value = ({"message": SCOPE | {
			"status": "Running", "task": {
				"original": {"extension": extension, "content": base64.b64encode(content).decode(),
					"digest": hashlib.sha256(content).hexdigest()},
				"page_count": count, "mode": "analysis", "upload_note": "Notiz", "saved_receipts": [], **fields,
			},
		}}, {})
		return self.job.dispatch("tools/call", {"name": "get_assignment", "arguments": {}})

	def pdf(self):
		with io.BytesIO() as output:
			pdf = Canvas(output, pagesize=(100, 100))
			for number in range(1, 21):
				pdf.drawString(10, 70, f"Synthetic {number}")
				pdf.showPage()
			pdf.save()
			return output.getvalue()

	def test_twenty_pages_with_real_text_and_precise_worker_attachment(self):
		content = self.pdf()
		assignment = self.assign(content, "pdf", 20)
		self.assertNotIn("content", assignment)
		task = assignment["structuredContent"]
		self.assertEqual(task["upload_note"], "Notiz")
		self.assertEqual(Path(task["original_path"]).read_bytes(), content)
		self.assertEqual(Path(task["original_path"]).stat().st_mode & 0o777, 0o400)
		self.assertEqual(self.job.call("read_page_text", {"page": 20, "offset": 0})["text"], "Synthetic 20")
		with self.assertRaises(ValueError):
			self.job.call("read_page_text", {"page": 21, "offset": 0})
		view = self.job.call("view_page", {"page": 20, "bounds": [0, 0, 1000, 500], "max_side": 1000})
		image_data, = view["content"]
		with Image.open(io.BytesIO(base64.b64decode(image_data["data"]))) as image:
			self.assertEqual(image.size, (1000, 500))
		regions = [[20, 0, 0, 1000, 500], [19, 0, 0, 1000, 500]]
		attachment = self.job.call("prepare_attachment", {"regions": regions, "max_side": 800})
		path = Path(attachment["path"])
		content = path.read_bytes()
		self.assertEqual(attachment["format"], "pdf")
		self.erp.request.return_value = ({"message": SCOPE | {
			"status": "Running", "receipt_id": "saved", "receipt_key": "p20-19",
			"regions": regions, "processed_receipts": 1, "supplier_requested": False,
		}}, {})
		result = self.job.call("submit_receipt", {"receipt": {}, "receipt_key": "p20-19",
			"attachment_id": attachment["attachment_id"], "use_comparison": False})
		self.assertEqual(result["receipt_id"], "saved")
		self.assertEqual(base64.b64decode(self.erp.request.call_args.kwargs["data"]["attachment"]["content"]), content)
		self.assertNotIn("evidence_attempt", self.erp.request.call_args.kwargs["data"])
		self.assertFalse(path.exists())
		self.assertEqual(self.job.assignment()["saved_receipts"][0]["receipt_id"], "saved")

	def test_upload_question_can_read_last_page_and_saves_answer_only_to_erp(self):
		assignment = self.assign(self.pdf(), "pdf", 20, mode="upload_question")
		self.assertEqual(assignment["structuredContent"]["mode"], "upload_question")
		self.assertEqual(self.job.call("read_page_text", {"page": 20, "offset": 0})["text"], "Synthetic 20")
		with self.assertRaises(ValueError):
			self.job.call("prepare_attachment", {"regions": [[20, 0, 0, 1000, 500]], "max_side": 400})
		self.erp.request.return_value = ({"message": SCOPE | {"status": "Answered"}}, {})
		answer = "Diese synthetische Antwort steht nur in ERPNext."
		self.assertEqual(self.job.call("answer_upload_question", {"answer": answer}), {"status": "Answered"})
		self.assertEqual(self.erp.request.call_args.kwargs["data"], {"step": 0, "answer": answer})
		self.assertEqual(self.paperclip.request.call_args.kwargs["data"], {
			"status": "done", "comment": "Rückfrage beantwortet. Die Antwort steht in ERPNext.",
		})

	def test_analysis_error_records_owner_and_retry_action(self):
		self.assign(self.pdf(), "pdf", 20)
		self.erp.request.return_value = ({"message": SCOPE | {"status": "AnalysisError"}}, {})
		self.assertEqual(self.job.call("fail_analysis", {}), {"status": "AnalysisError"})
		patch = self.paperclip.request.call_args
		self.assertEqual(patch.args, ("PATCH", "/api/issues/assigned-issue"))
		self.assertEqual(patch.kwargs["data"]["status"], "blocked")
		self.assertEqual(patch.kwargs["data"]["unblockDescriptor"]["owner"], {"agentId": "assigned-agent"})

	def test_raw_codex_events_do_not_reach_paperclip(self):
		for item_type in ("mcp_tool_call", "reasoning", "agent_message"):
			event = {"type": "item.completed", "item": {"type": item_type, "text": "SYNTHETIC_RAW_TEXT"}}
			self.assertIsNone(public_event(json.dumps(event)))
		self.assertEqual(public_event('{"type":"turn.completed","usage":{"input_tokens":3}}'),
			{"type": "turn.completed", "usage": {"input_tokens": 3}})
		self.assertNotIn("SYNTHETIC_RAW_TEXT", str(public_event('{"type":"error","message":"SYNTHETIC_RAW_TEXT"}')))

	def test_native_adapter_exec_uses_receipt_tools_with_global_overrides(self):
		prefix = ["-c", 'shell_environment_policy.inherit="none"']
		args = prefix + ["exec", "--json", "--skip-git-repo-check",
			"resume", "01999b8a-2d3d-7cc0-81b9-cbaefc1eab94", "-"]
		command, filtered = command_for("/test/codex", args, assigned=True, workdir="/test/run")
		self.assertTrue(filtered)
		self.assertEqual(command[:6], ["/test/codex", "-a", "never", *prefix, "exec"])
		self.assertIn("code_mode", command)
		self.assertNotIn("resume", command)
		self.assertEqual(command.count("--skip-git-repo-check"), 1)
		self.assertEqual(command[-1], "-")

	def test_native_hello_probe_does_not_load_the_receipt_catalogue(self):
		args = ["exec", "--ephemeral", "-c", "project_doc_max_bytes=0",
			"-c", "features.remote_plugin=false", "-"]
		command, filtered = command_for("/test/codex", args, assigned=False)
		self.assertFalse(filtered)
		self.assertEqual(command.count("--ephemeral"), 1)
		self.assertFalse(any("mcp_servers.barauslagen" in arg for arg in command))
		with self.assertRaises(ValueError):
			command_for("/test/codex", ["exec", "-"], assigned=False)


if __name__ == "__main__":
	unittest.main()
