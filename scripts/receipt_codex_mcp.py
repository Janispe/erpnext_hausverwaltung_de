#!/usr/bin/env python3
"""Bind one native Codex turn to its assigned receipt job and FAC catalogue."""

import base64
import json
import os
import sys
import time
from pathlib import Path

from paperclip_receipts import BATCH_API, DISPOSITIONS, report_batch_status
from paperclip_sync import JsonClient, SyncError, base_url
from ptc_mcp_stdio import serve
from receipt_batch_agent import EVIDENCE_API, checked_evidence_calls, evidence_rpc
from receipt_codex_media import ReceiptSource

from hausverwaltung.receipt_media import _encoded


def tool(name, description, **properties):
	return {
		"name": name, "description": description,
		"inputSchema": {
			"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False,
		},
	}


OBJECT = {"type": "object"}
PAGE = {"type": "integer", "minimum": 1}
BOUNDS = {"type": "array", "items": {"type": "integer", "minimum": 0, "maximum": 1000}}
REGIONS = {"type": "array", "items": BOUNDS, "minItems": 1, "maxItems": 10}
RESOLUTION = {"type": "integer", "minimum": 64, "maximum": 3000}
JOB_TOOLS = [
	tool("get_assignment", "Open the assigned upload. Returns the local original path, upload note, page count and saved receipt references."),
	tool("read_page_text", "Read up to 3000 characters from a single PDF page. Use offset 0 initially and next_offset to continue.",
		page=PAGE, offset={"type": "integer", "minimum": 0}),
	tool("view_page", "Render one selected page or zoom into a region [left, top, right, bottom] (0-1000, top-left origin). "
		"Use [0,0,1000,1000] for the whole page. The longest side is limited to 1400 pixels. "
		"Pass the MCP image block to the Code Mode image helper only when needed.",
		page=PAGE, bounds=BOUNDS, max_side={"type": "integer", "minimum": 64, "maximum": 1400}),
	tool("prepare_attachment", "Make a local final PNG (one region) or PDF (several regions, in reading order). "
		"Each region is [page,left,top,right,bottom] on the same 0-1000 grid as view_page. "
		"Returns an attachment ID and path, with no image payload.",
		regions=REGIONS, max_side=RESOLUTION),
	tool("submit_receipt", "Save one finished receipt with its prepared attachment. If you have verified accounting evidence "
		"for this merchant, set use_comparison=true. Receipts can be saved as soon as they are ready.",
		receipt=OBJECT, receipt_key={"type": "string"}, attachment_id={"type": "string"}, use_comparison={"type": "boolean"}),
	tool("suggest_supplier", "Explicitly propose creation of the merchant's Supplier for a saved receipt, when needed.",
		receipt_id={"type": "string"}),
	tool("complete_analysis", "Close an analysis after all receipts are saved. List the pages with no receipts. "
		"For a single-receipt revision use an empty list.",
		empty_pages={"type": "array", "items": PAGE}),
	tool("answer_upload_question", "Save a plain-text answer to the assigned question about this complete receipt upload.",
		answer={"type": "string", "maxLength": 4000}),
	tool("start_accounting_comparison", "Bind optional FAC lookups to the transcribed merchant.",
		merchant={"type": "string"}),
	tool("fail_analysis", "Record a technical failure while keeping already saved receipts resumable."),
]
JOB_ARGS = {entry["name"]: set(entry["inputSchema"]["required"]) for entry in JOB_TOOLS}


class ReceiptJob:
	def __init__(self, erp, paperclip, token, agent, directory):
		self.erp = erp
		self.paperclip = paperclip
		self.headers = {"X-HV-Paperclip-Run": token}
		self.agent = agent
		self.directory = directory
		self.task = None
		self.terminal = None
		self.source = None
		self.attempt = self.evidence = self.digest = None
		self.catalogue = self.post(BATCH_API, "codex_catalogue")
		self.accounting_tools = {entry["name"] for entry in self.catalogue}

	def post(self, api, method, data=None):
		return self.erp.request("POST", f"{api}.{method}", headers=self.headers, data=data)[0]["message"]

	def assignment(self):
		if self.terminal or self.task:
			return self.terminal or self.task
		for _ in range(30):
			result = self.post(BATCH_API, "codex_assignment")
			if result["status"] != "AwaitingDelivery":
				break
			time.sleep(1)
		else:
			raise ValueError("Paperclip issue assignment has not reached ERPNext.")
		path = f"/api/issues/{result['issue_id']}"
		issue = self.paperclip.request("GET", path)[0]
		if issue["status"] in {"done", "cancelled"} and result["status"] in DISPOSITIONS:
			self.terminal = {"status": result["status"]}
			(Path(self.directory) / "completed").touch()
			return self.terminal
		self.paperclip.request("POST", f"{path}/checkout",
			headers={"X-Paperclip-Run-Id": result["run_id"]},
			data={"agentId": self.agent, "expectedStatuses": ["todo", "backlog", "in_progress", "blocked"]})
		if result["status"] in DISPOSITIONS:
			return self.status(result)
		task = result["task"].copy()
		original = task.pop("original")
		try:
			self.source = ReceiptSource(self.directory, base64.b64decode(original["content"], validate=True),
				original["extension"], original["digest"], task["page_count"])
		except (RuntimeError, ValueError, OSError):
			return self.status(self.post(BATCH_API, "codex_fail"))
		self.task = {"status": "Running", **task, "original_path": str(self.source.path),
			"original_sha256": self.source.digest}
		return self.task

	def status(self, result):
		state = result["status"]
		if state in DISPOSITIONS:
			report_batch_status(self.paperclip, result, self.agent, state)
			self.terminal = {"status": state}
			(Path(self.directory) / "completed").touch()
		return {"status": state}

	def start_comparison(self, merchant):
		if not isinstance(merchant, str) or len(merchant) > 140:
			raise ValueError("Invalid merchant.")
		self.digest = None
		self.attempt = self.post(EVIDENCE_API, "start", {"step": 0, "merchant": merchant})["attempt"]
		self.evidence = checked_evidence_calls(evidence_rpc(self.erp, self.headers, 0, self.attempt))
		return {"ready": True}

	def submit_receipt(self, receipt, receipt_key, attachment_id, use_comparison):
		if type(use_comparison) is not bool or (use_comparison and not self.digest):
			raise ValueError("Verify the comparison before using it.")
		path, regions = self.source.attachments[attachment_id]
		result = self.post(BATCH_API, "codex_save_receipt", {
			"receipt_key": receipt_key, "source_digest": self.source.digest, "regions": regions, "receipt": receipt,
			"attachment": {"format": path.suffix[1:], "content": base64.b64encode(path.read_bytes()).decode("ascii")},
			**({"evidence_attempt": self.attempt, "evidence_digest": self.digest} if use_comparison else {}),
		})
		self.attempt = self.evidence = self.digest = None
		saved = {key: result[key] for key in ("receipt_id", "receipt_key", "regions", "supplier_requested")}
		if all(item["receipt_id"] != saved["receipt_id"] for item in self.task["saved_receipts"]):
			self.task["saved_receipts"].append(saved)
		path.unlink()
		del self.source.attachments[attachment_id]
		return saved | {"status": result["status"], "processed_receipts": result["processed_receipts"]}

	def dispatch(self, method, params):
		if method == "tools/list" and not params:
			return {"tools": [*JOB_TOOLS, *self.catalogue]}
		if method != "tools/call" or set(params) != {"name", "arguments"}:
			raise ValueError("Invalid tool call.")
		name, args = params["name"], params["arguments"]
		if not isinstance(args, dict):
			raise ValueError("Invalid tool arguments.")
		try:
			result = self.call(name, args)
			return result if "structuredContent" in result else {"structuredContent": result}
		except SyncError as error:
			# The HTTP wrapper omits bodies and credentials.
			print(error, file=sys.stderr)
			raise RuntimeError("Receipt API request failed.") from None

	def call(self, name, args):
		if name in self.accounting_tools:
			if self.evidence is None or self.terminal:
				raise ValueError("Start the comparison for this receipt first.")
			result = self.evidence(name, args)
			if name == "verify_shortlist":
				self.digest = result["digest"]
				return json.loads(result["verified_json"])
			return result
		if set(args) != JOB_ARGS.get(name):
			raise ValueError("Unexpected receipt tool arguments.")
		if name == "get_assignment":
			return self.assignment()
		if not self.task or self.terminal:
			raise ValueError("Open the active assignment first.")
		if name == "read_page_text":
			return self.source.text(args["page"], args["offset"])
		if name in {"view_page", "prepare_attachment"}:
			size = args["max_side"]
			if type(size) is not int or not 64 <= size <= (1400 if name == "view_page" else 3000):
				raise ValueError("Invalid image resolution.")
			if name == "prepare_attachment" and self.task["mode"] != "upload_question":
				return self.source.prepare(args["regions"], size)
			if name == "view_page":
				view = self.source.render(args["page"], args["bounds"], size)
				return {"structuredContent": {"page": args["page"], "bounds": args["bounds"], "size": view.size},
					"content": [{"type": "image", "mimeType": "image/jpeg",
						"data": base64.b64encode(_encoded(view, "JPEG")).decode("ascii")}]}
		if name == "fail_analysis":
			return self.status(self.post(BATCH_API, "codex_fail"))
		if self.task["mode"] == "upload_question":
			if name == "answer_upload_question":
				return self.status(self.post(BATCH_API, "submit_step", {"step": 0, "answer": args["answer"]}))
			raise ValueError("This assignment only accepts an answer to the upload question.")
		if name == "start_accounting_comparison":
			return self.start_comparison(args["merchant"])
		if name == "submit_receipt":
			return self.submit_receipt(**args)
		if name == "suggest_supplier":
			result = self.post(BATCH_API, "codex_suggest_supplier", args)
			for saved in self.task["saved_receipts"]:
				if saved["receipt_id"] == args["receipt_id"]:
					saved["supplier_requested"] = bool(result["supplier_proposal"])
			return result
		if name == "complete_analysis":
			return self.status(self.post(BATCH_API, "codex_complete", args))
		raise ValueError("Tool does not match the active assignment.")


def main():
	try:
		token = os.environ["PAPERCLIP_API_KEY"]
		erp = JsonClient(base_url(os.environ["HV_RECEIPT_PILOT_URL"]),
			f"token {os.environ['HV_RECEIPT_PILOT_KEY']}:{os.environ['HV_RECEIPT_PILOT_SECRET']}",
			"ERPNext Barauslagen", timeout=90)
		paperclip = JsonClient(base_url(os.environ["PAPERCLIP_API_URL"]), f"Bearer {token}", "Paperclip Barauslagen")
		job = ReceiptJob(erp, paperclip, token, os.environ["PAPERCLIP_AGENT_ID"], os.environ["HV_RECEIPT_WORKDIR"])
		serve(job.dispatch, name="hv-barauslagen")
	except (KeyError, ValueError, TypeError, OSError, SyncError):
		print("Barauslagen: Konfiguration oder zugewiesener Paperclip-Lauf nicht verfügbar.", file=sys.stderr)
		return 1
	return 0


if __name__ == "__main__":
	sys.exit(main())
