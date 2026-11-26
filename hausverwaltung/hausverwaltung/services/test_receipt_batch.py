"""Isolated ERPNext tests with generated receipt media and controlled providers."""

import base64
import hashlib
import hmac
import io
import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.client import get as read_doc
from frappe.core.doctype.file.utils import find_file_by_url
from frappe.tests import IntegrationTestCase
from PIL import Image, ImageDraw, PngImagePlugin

from hausverwaltung.hausverwaltung.agent_tools import accounting_evidence, proposal_tools
from hausverwaltung.hausverwaltung.services import bulk_extraction
from hausverwaltung.hausverwaltung.services import receipt_batch as batch
from hausverwaltung.hausverwaltung.services import receipt_evidence
from hausverwaltung.hausverwaltung.services import receipt_supplier
from hausverwaltung.proposals import domain, frappe_service as engine, receipt_action


class TestReceiptBatch(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		self.flags = {
			"hv_receipt_pilot": 1, "hv_receipt_batch": 1, "hv_receipt_codex": 0,
			"hv_receipt_webhook_url": "https://paperclip.invalid/fire",
			"hv_receipt_webhook_secret": "synthetic-webhook-key",
		}
		settings = patch.dict(frappe.conf, self.flags)
		settings.start()
		self.addCleanup(settings.stop)

	def fixture(self, is_pdf=False):
		pages = [Image.new("RGB", (300, 180), "white") for _ in range(3 if is_pdf else 1)]
		for index, page in enumerate(pages):
			draw = ImageDraw.Draw(page)
			if is_pdf:
				draw.text((15, 20), ["TESTMARKT Teil 1", "TESTMARKT Teil 2: EUR 15,50", "TESTKASSE: EUR 24,10"][index], fill="black")
			else:
				for column, value in enumerate(["15,50", "24,10", "31,70"]):
					x = column * 100 + 10
					draw.rectangle((x, 10, x + 80, 160), outline="black")
					draw.text((x + 2, 40), f"EUR {value}", fill="black")
		stream = io.BytesIO()
		if is_pdf:
			pages[0].save(stream, format="PDF", save_all=True, append_images=pages[1:])
		else:
			pages[0].save(stream, format="PNG")
		return stream.getvalue()

	def upload(self, content, request_id=None, note="Synthetisch vorgestreckt", is_pdf=False, context=None):
		filename = "test.pdf" if is_pdf else "test.png"
		upload = SimpleNamespace(stream=io.BytesIO(content), filename=filename)
		request = SimpleNamespace(files={"file": upload}, host="qa.example.invalid", headers={})
		with patch.object(frappe.local, "request", request, create=True):
			return batch.upload(request_id or str(uuid.uuid4()), note=note, context=context)["name"]

	def raw_analysis(self, amount):
		return {
			"haendler": "TESTMARKT", "datum": "2026-10-08", "waehrung": "EUR", "gesamtbetrag": amount,
			"positionen": [{"beschreibung": "Testposition", "betrag": amount, "kostenart": "1"}],
		}

	def scope(self, name, *, run_created=None):
		# The run lookup itself has a separate provider-bound test below.
		scope = {"issue_id": str(uuid.uuid4()), "run_id": str(uuid.uuid4()),
			"run_created": run_created or frappe.utils.now_datetime().isoformat()}
		return patch.object(batch, "_agent_job", side_effect=lambda: (frappe.get_doc(batch.JOB, name, for_update=True), scope))

	def codex_save(self, key, task, regions, raw, *, content=None, extension="png", **evidence):
		return batch.codex_save_receipt(key, task["original"]["digest"], regions, raw,
			{"format": extension, "content": base64.b64encode(content or self.fixture()).decode()}, **evidence)

	def submit(self, task, raw, forged=False, shortlist=None):
		if task["step"] == 0:
			return batch.submit_step(0, result=raw)
		crops = []
		for page, left, top, right, bottom in task["regions"]:
			with Image.open(io.BytesIO(base64.b64decode(task["pages"][page]))) as image:
				w, h = image.size
				crop = image.crop((left*w//1000, top*h//1000, (right*w+999)//1000, (bottom*h+999)//1000))
				if forged:
					crop.paste("magenta", box=(0, 0, crop.width, crop.height))
				payload = io.BytesIO()
				crop.convert("RGB").save(payload, format="PNG")
				crops.append(base64.b64encode(payload.getvalue()).decode("ascii"))
		step = task["step"]
		attempt = receipt_evidence.start(step, raw.get("haendler"))["attempt"]
		checked = receipt_evidence.tools(step, "tools/call", {
			"name": "verify_shortlist", "arguments": {"shortlist": shortlist or []},
		}, attempt)["structuredContent"]
		payload = {"result": raw, "crops": crops, "evidence_digest": checked["digest"], "evidence_attempt": attempt}
		if forged:
			return batch.submit_step(step, **payload)

		def show_failure(_job, exc):
			raise AssertionError("Valid receipt step failed") from exc

		with patch.object(batch, "_step_error", side_effect=show_failure):
			return batch.submit_step(step, **payload)

	def test_photo_retry_resume_and_revision_preserve_other_receipts(self):
		raw = self.fixture()
		name = self.upload(raw)
		self.assertEqual(name, self.upload(raw, request_id=name))
		with self.assertRaises(frappe.ValidationError):
			self.upload(raw, request_id=name, note="Anderer Upload")
		other = self.upload(raw)
		self.assertNotEqual(name, other)
		upload = frappe.get_doc(batch.UPLOAD, name)
		self.assertEqual(raw, batch.private_attachment(upload, upload.file_url, upload.receipt_digest)[1])

		regions = [[1, 0, 0, 320, 1000], [1, 335, 0, 660, 1000], [1, 675, 0, 1000, 1000]]
		inventory = {"bons": [{"ausschnitte": [r], "frage": ""} for r in regions], "leere_seiten": []}
		with self.scope(name):
			task = batch.next_step()["task"]
			self.assertEqual(task["context"]["upload_notiz"], "Synthetisch vorgestreckt")
			self.assertEqual(set(task["pages"]), {1})
			self.submit(task, inventory)
			first_step = batch.next_step()["task"]
			self.assertEqual(self.submit(first_step, self.raw_analysis(15.50))["status"], "Running")
			first = frappe.get_doc(batch.JOB, name)
			self.assertEqual(batch._progress(first)["processed"], 1)
			first_bon = json.loads(first.results)[0]["proposal"]
		# A distinct Paperclip run after interruption resumes at the next receipt.
		with self.scope(name):
			batch.submit_step(first_step["step"])
			self.assertEqual(frappe.db.count(batch.pilot.PROPOSAL, {"receipt_upload": name}), 1)
			second = batch.next_step()["task"]
			self.assertEqual(second["step"], 2)
			self.assertEqual(self.submit(second, self.raw_analysis(24.10), forged=True)["status"], "AnalysisError")
			self.assertEqual(frappe.db.count(batch.pilot.PROPOSAL, {"receipt_upload": name}), 1)
			self.submit(batch.next_step()["task"], self.raw_analysis(24.10))
			self.submit(batch.next_step()["task"], self.raw_analysis(31.70))
			self.assertEqual(batch.next_step()["status"], "Questions")
		done = frappe.get_doc(batch.JOB, name)
		self.assertEqual(batch._progress(done)["processed"], 3)
		results = json.loads(done.results)
		self.assertEqual([r["data"]["belegsumme"] for r in results], [15.5, 24.1, 31.7])
		self.assertEqual(len({r["proposal"] for r in results}), 3)
		self.assertEqual(frappe.db.count(batch.pilot.PROPOSAL, {"receipt_upload": other}), 0)

		proposal = frappe.get_doc(batch.pilot.PROPOSAL, first_bon)
		source = receipt_action._source(proposal)
		prior_crop = proposal.file_url
		revision = str(uuid.uuid4())
		self.assertEqual(batch.revise(first_bon, revision, name, "Rand korrigieren")["name"], revision)
		self.assertEqual(batch.revise(first_bon, revision, name, "Rand korrigieren")["name"], revision)
		with self.scope(revision):
			old_task = batch.next_step()["task"]
		newer = str(uuid.uuid4())
		batch.revise(first_bon, newer, revision, "Weiter links")
		with self.scope(revision):
			self.assertEqual(self.submit(old_task, inventory)["status"], "Superseded")
		proposal.reload()
		self.assertNotEqual(source, receipt_action._source(proposal))
		with self.assertRaises(frappe.ValidationError):
			batch.require_bookable(proposal)

		with self.scope(newer):
			self.submit(batch.next_step()["task"], {"bons": [{"ausschnitte": [[1, 0, 0, 310, 1000]]}], "leere_seiten": []})
			self.assertEqual(self.submit(batch.next_step()["task"], self.raw_analysis(16.25))["status"], "Questions")
		proposal.reload()
		current, previous = batch.inbox_detail(proposal)["revisions"]
		self.assertEqual((current["belegsumme"], previous["belegsumme"]), (16.25, 15.50))
		self.assertEqual(current["analysis"]["previous_job"], name)
		self.assertEqual(previous["analysis"]["crop_url"], prior_crop)
		self.assertEqual(current["analysis"]["revision_note"], "Weiter links")
		attachment, _ = batch.verified_crop(proposal)
		self.assertEqual(attachment.is_private, 1)
		for other_receipt in results[1:]:
			stored = frappe.get_doc(batch.pilot.PROPOSAL, other_receipt["proposal"])
			self.assertEqual(json.loads(stored.extracted_data), other_receipt["data"])
		self.assertFalse(proposal.linked_purchase_invoice)

	def test_private_file_download_ignores_old_analysis_user_ownership(self):
		name = self.upload(self.fixture())
		upload = frappe.get_doc(batch.UPLOAD, name)
		with self.scope(name):
			self.submit(batch.next_step()["task"], {
				"bons": [{"ausschnitte": [[1, 0, 0, 1000, 1000]]}], "leere_seiten": [],
			})
			self.submit(batch.next_step()["task"], self.raw_analysis(15.50))
		proposal = frappe.get_doc(batch.pilot.PROPOSAL, {"receipt_upload": name})
		original = find_file_by_url(upload.file_url)
		crop = find_file_by_url(proposal.file_url)
		self.assertEqual(frappe.db.count("File", {"file_url": upload.file_url}), 1)
		duplicate = original.create_attachment_copy(proposal.doctype, proposal.name, ignore_permissions=True)
		user = f"receipt-analysis-{uuid.uuid4().hex}@example.invalid"
		frappe.get_doc({"doctype": "User", "email": user, "first_name": "Analyse", "send_welcome_email": 0}).insert()
		for file in (original, duplicate, crop):
			file.db_set("owner", user)
		frappe.set_user(user)
		try:
			for file in (original, duplicate, crop):
				self.assertIsNone(find_file_by_url(file.file_url))
				self.assertIsNone(find_file_by_url(file.file_url, name=file.name))
				self.assertFalse(frappe.has_permission("File", "read", doc=file.name))
		finally:
			frappe.set_user("Administrator")
		self.assertTrue(find_file_by_url(upload.file_url))
		self.assertTrue(find_file_by_url(proposal.file_url))

	def test_codex_assignment_saves_unchanged_worker_attachment_without_erpnext_rendering(self):
		with io.BytesIO() as stream:
			from reportlab.pdfgen.canvas import Canvas

			pdf = Canvas(stream)
			for page in range(1, 21):
				pdf.drawString(20, 50, f"Synthetic {page}")
				pdf.showPage()
			pdf.save()
			content = stream.getvalue()
		name = self.upload(content, is_pdf=True)
		old = self.scope(name, run_created="2026-01-01T00:00:00.000000+00:00")
		new = self.scope(name, run_created="2026-01-01T00:00:01.000000+00:00")
		regions = [[20, 0, 0, 500, 1000]]
		raw = self.raw_analysis(12.50)
		with io.BytesIO() as stream:
			metadata = PngImagePlugin.PngInfo()
			metadata.add_text("Worker", "Synthetic exact byte marker")
			Image.new("RGB", (64, 128), "navy").save(stream, "PNG", pnginfo=metadata)
			attachment = stream.getvalue()
		with old, self.assertRaises(frappe.PermissionError):
			batch.codex_assignment()
		with (
			patch.dict(frappe.conf, {"hv_receipt_codex": 1}),
			patch.object(batch, "_pages", side_effect=AssertionError("ERPNext render")),
			patch.object(batch, "_verified_crops", side_effect=AssertionError("ERPNext pixel check")),
			patch.object(batch, "_attachment_bytes", side_effect=AssertionError("ERPNext encoding")),
			patch.object(batch, "pdf_page_count", side_effect=AssertionError("Re-parse original")),
			patch.object(receipt_supplier, "prepare", side_effect=AssertionError("Automatic supplier proposal")),
		):
			with old:
				task = batch.codex_assignment()["task"]
				self.assertEqual(task["upload_note"], "Synthetisch vorgestreckt")
				self.assertEqual(task["page_count"], 20)
				self.assertEqual(base64.b64decode(task["original"]["content"]), content)
				self.assertNotIn("pages", task)
				attempt = receipt_evidence.start(0, raw["haendler"])["attempt"]
				receipt_evidence.tools(0, "tools/call", {"name": "lookup_supplier", "arguments": {}}, attempt)
				receipt_evidence.tools(0, "tools/call", {"name": "list_allowed_accounts", "arguments": {}}, attempt)
				checked = receipt_evidence.tools(0, "tools/call", {
					"name": "verify_shortlist", "arguments": {"shortlist": []},
				}, attempt)["structuredContent"]
				with patch.object(batch, "_original", side_effect=AssertionError("Re-read original")):
					first = self.codex_save("p20-left", task, regions, raw, content=attachment,
						evidence_attempt=attempt, evidence_digest=checked["digest"])
					self.assertEqual(self.codex_save("p20-left", task, regions, raw, content=attachment), first)
					self.assertEqual(batch.codex_fail()["status"], "AnalysisError")
			with new:
				resumed = batch.codex_assignment()["task"]
				self.assertEqual(resumed["saved_receipts"], [{
					"receipt_id": first["receipt_id"], "receipt_key": "p20-left", "regions": regions,
					"supplier_requested": False,
				}])
			with old:
				for operation in (
					batch.codex_assignment, batch.codex_fail, lambda: receipt_evidence.start(0, raw["haendler"]),
					lambda: self.codex_save("p20-old", task, [[20, 505, 0, 1000, 1000]], raw),
					lambda: batch.codex_complete(list(range(1, 20))),
				):
					with self.assertRaises(frappe.PermissionError):
						operation()
			with new, patch.object(batch, "_original", side_effect=AssertionError("Re-read original")):
				conflict = self.codex_save("p20-shifted", resumed, [[20, 10, 0, 510, 1000]], raw)
				self.assertEqual(conflict["status"], "ReceiptConflict")
				self.assertEqual(conflict["receipt_id"], first["receipt_id"])
				partial_overlap = self.codex_save("p20-overlap", resumed, [[20, 495, 0, 1000, 1000]], raw)
				self.assertEqual(partial_overlap["status"], "ReceiptConflict")
				self.assertEqual(partial_overlap["receipt_id"], first["receipt_id"])
				self.assertEqual(frappe.db.count(batch.pilot.PROPOSAL, {"receipt_upload": name}), 1)
				bon = frappe.get_doc(batch.pilot.PROPOSAL, first["receipt_id"])
				self.assertIsNone(batch.booking_blocker(bon, frappe.get_doc(batch.JOB, name)))
				with self.assertRaises(ValueError):
					batch.codex_complete([])
				second = self.codex_save("p20-right", resumed, [[20, 510, 0, 1000, 1000]], raw)
				self.assertNotEqual(second["receipt_id"], first["receipt_id"])
				self.assertEqual(batch.codex_complete(list(range(1, 20)))["status"], "Questions")
		bon = frappe.get_doc(batch.pilot.PROPOSAL, first["receipt_id"])
		self.assertEqual(bon.receipt_upload, name)
		analysis = json.loads(bon.extracted_data)["analysis"]
		_, stored = batch.private_attachment(bon, analysis["crop_url"], analysis["crop_digest"])
		self.assertEqual(stored, attachment)
		self.assertEqual(frappe.db.count(batch.pilot.PROPOSAL, {"receipt_upload": name}), 2)
		self.assertEqual(json.loads(frappe.db.get_value(batch.JOB, name, "checked_empty_pages")), list(range(1, 20)))

	def test_legacy_submit_cannot_supersede_open_codex_revision(self):
		upload = self.upload(self.fixture())
		regions = [[1, 0, 0, 1000, 1000]]
		raw = self.raw_analysis(12.50)
		with patch.dict(frappe.conf, {"hv_receipt_codex": 1}):
			with self.scope(upload):
				first = self.codex_save("photo", batch.codex_assignment()["task"], regions, raw)
				batch.codex_complete([])
			bon = first["receipt_id"]
			revision = batch.revise(bon, str(uuid.uuid4()), upload, "Testkorrektur")["name"]
			older = self.scope(revision, run_created="2026-01-01T00:00:00.000000+00:00")
			current = self.scope(revision, run_created="2026-01-01T00:00:01.000000+00:00")
			with older:
				batch.codex_assignment()
			with current:
				task = batch.codex_assignment()["task"]
				self.assertEqual(self.codex_save("photo-revised", task, regions, raw)["receipt_id"], bon)
			with older, self.assertRaises(frappe.PermissionError):
				batch.submit_step(0)
			self.assertEqual(frappe.db.get_value(batch.JOB, revision, "status"), "Running")
			with current:
				self.assertEqual(batch.codex_complete([])["status"], "Questions")

	def test_no_receipts_finishes_with_manual_review_request_at_upload(self):
		upload = self.upload(self.fixture(is_pdf=True), is_pdf=True)
		with self.scope(upload), patch.dict(frappe.conf, {"hv_receipt_codex": 1}):
			batch.codex_assignment()
			self.assertEqual(batch.codex_complete([1, 2, 3])["status"], "Questions")
			row = next(row for row in batch.list_uploads() if row["name"] == upload)
			self.assertTrue(frappe.db.get_value(batch.UPLOAD, upload, "file_url"))
			job, = row["jobs"]
			self.assertIn("Bitte das private Original manuell prüfen", job["error"])
			self.assertEqual(job["processed"], 0)

	def test_saved_codex_revision_closes_after_manual_booking(self):
		regions = [[1, 0, 0, 1000, 1000]]
		raw = self.raw_analysis(12.50)
		with patch.dict(frappe.conf, {"hv_receipt_codex": 1}):
			for finish in (lambda: batch.codex_complete([]), batch.codex_fail, batch.codex_assignment):
				with self.subTest(finish=finish):
					upload = self.upload(self.fixture())
					with self.scope(upload):
						first = self.codex_save("photo", batch.codex_assignment()["task"], regions, raw)
						batch.codex_complete([])
					bon = first["receipt_id"]
					revision = batch.revise(bon, str(uuid.uuid4()), upload, "Testkorrektur")["name"]
					with self.scope(revision):
						task = batch.codex_assignment()["task"]
						self.assertEqual(self.codex_save("photo-revised", task, regions, raw)["receipt_id"], bon)
						job = frappe.get_doc(batch.JOB, revision)
						proposal = frappe.get_doc(batch.pilot.PROPOSAL, bon)
						self.assertIsNone(batch.booking_blocker(proposal, job))
						# Insert the state that a successful manual booking commits.
						proposal.db_set({"status": "Booked", "linked_purchase_invoice": "SYNTHETIC-INVOICE"})
						saved_file = proposal.file_url
						saved_results = job.results
						self.assertEqual(finish()["status"], "Done")
						job.reload()
						proposal.reload()
						self.assertEqual(job.status, "Done")
						self.assertEqual(job.results, saved_results)
						self.assertEqual(proposal.status, "Booked")
						self.assertEqual(proposal.linked_purchase_invoice, "SYNTHETIC-INVOICE")
						self.assertEqual(proposal.file_url, saved_file)

	def test_pdf_pages_and_overlaps_are_checked(self):
		name = self.upload(self.fixture(is_pdf=True), is_pdf=True)
		cases = {"bons": [
			{"ausschnitte": [[1, 0, 0, 1000, 1000], [2, 0, 0, 1000, 1000]]},
			{"ausschnitte": [[3, 0, 0, 1000, 1000]], "frage": "Endbetrag am unteren Rand unlesbar."},
		], "leere_seiten": []}
		with self.scope(name):
			overview = batch.next_step()["task"]
			self.assertEqual(set(overview["pages"]), {1, 2, 3})
			self.assertEqual(overview["context"]["upload_notiz"], "Synthetisch vorgestreckt")
			self.submit(overview, cases)
			first_task = batch.next_step()["task"]
			self.assertEqual(set(first_task["pages"]), {1, 2})
			self.submit(first_task, self.raw_analysis(15.50))
			second_task = batch.next_step()["task"]
			self.assertEqual(set(second_task["pages"]), {3})
			self.assertEqual(self.submit(second_task, self.raw_analysis(24.10))["status"], "Questions")
		first, second = json.loads(frappe.get_doc(batch.JOB, name).results)
		proposal = frappe.get_doc(batch.pilot.PROPOSAL, first["proposal"])
		_, generated = batch.verified_crop(proposal)
		self.assertEqual(len(batch.render_pages(generated, "pdf", 2)), 2)
		self.assertIn("unlesbar", second["data"]["analysis"]["question"])
		with self.assertRaises(frappe.ValidationError):
			batch.require_bookable(frappe.get_doc(batch.pilot.PROPOSAL, second["proposal"]))
		overlap = batch._inventory({
			"bons": [{"ausschnitte": [[1, 0, 0, 550, 1000]]}, {"ausschnitte": [[1, 500, 0, 1000, 1000]]}],
			"leere_seiten": [],
		}, 1, None)
		self.assertTrue(all("überlappen" in case["question"] for case in overlap))
		with self.assertRaises(ValueError):
			batch._inventory(cases, 4, None)

	def test_large_pdf_and_inventory_stay_in_one_upload(self):
		from reportlab.pdfgen.canvas import Canvas

		def pdf(pages, padding=0):
			with io.BytesIO() as output:
				canvas = Canvas(output, pagesize=(36, 36), pageCompression=0)
				if padding:
					canvas.addLiteral("%" + "x" * padding)
				for page in range(pages):
					canvas.drawString(8, 16, str(page + 1))
					canvas.showPage()
				canvas.save()
				return output.getvalue()

		with patch.dict(frappe.conf, {"max_file_size": 40 * 1024**2}):
			content = pdf(20, 11 * 1024**2)
			self.assertGreater(len(content), 10 * 1024**2)
			name = self.upload(content, is_pdf=True)
			with self.assertRaisesRegex(frappe.ValidationError, "höchstens 20 Seiten"):
				self.upload(pdf(21), is_pdf=True)
		self.assertEqual(frappe.db.count(batch.JOB, {"upload": name}), 1)
		bons = [
			{"ausschnitte": [[page, left, 0, right, 1000]]}
			for page in range(20, 0, -1)
			for left, right in ((0, 330), (330, 660), (660, 1000))
		]
		with self.scope(name):
			batch.next_step()
			self.assertEqual(batch.submit_step(0, {"bons": bons, "leere_seiten": []})["status"], "Running")
		self.assertEqual(frappe.db.get_value(batch.JOB, name, "total_receipts"), 60)
		with self.assertRaises(ValueError):
			batch._inventory({"bons": [*bons, bons[0]], "leere_seiten": []}, 20, None)
		fallback, = batch._inventory({"bons": [], "leere_seiten": list(range(1, 21))}, 20, None)
		self.assertEqual(fallback["regions"], [[1, 0, 0, 1000, 1000]])

	def test_upload_question_is_idempotent_and_keeps_one_scoped_thread(self):
		upload = self.upload(self.fixture(is_pdf=True), is_pdf=True)
		other_upload = self.upload(self.fixture())
		first_id = str(uuid.uuid4())
		question = "Wie viele Bons sind auf Seite 2 zu sehen?"
		with self.assertRaises(frappe.PermissionError):
			batch.ask_upload_question(upload, first_id, question)
		with patch.dict(frappe.conf, {"hv_receipt_codex": 1}):
			for _ in range(2):
				self.assertEqual(batch.ask_upload_question(upload, first_id, question), {"name": first_id})
			with self.assertRaises(frappe.ValidationError):
				batch.ask_upload_question(other_upload, first_id, question)
			self.assertEqual(frappe.db.count(batch.JOB, {"upload": upload, "is_upload_question": 1}), 1)

			with self.scope(first_id):
				task = batch.codex_assignment()["task"]
				self.assertEqual(task["mode"], batch.UPLOAD_QUESTION_MODE)
				self.assertEqual(task["rueckfrage"], question)
				self.assertEqual(task["verlauf"], [])
				self.assertEqual(task["original"]["extension"], "pdf")
				self.assertEqual(batch.codex_catalogue(), [])
				with self.assertRaises(frappe.ValidationError):
					batch.submit_step(0, result={"bons": [], "leere_seiten": [1, 2, 3]})
			with self.scope(first_id):
				with self.assertRaises(frappe.PermissionError):
					batch.submit_step(0, answer="Antwort aus einem alten Lauf")
				batch.codex_assignment()
				self.assertEqual(batch.submit_step(0, answer="Ein Bon setzt sich auf Seite 2 fort.")["status"], "Answered")
				self.assertEqual(batch.submit_step(0, answer="Darf die Antwort nicht ersetzen")["status"], "Answered")
			second_id = batch.ask_upload_question(upload, str(uuid.uuid4()), "Und auf Seite 3?")["name"]
			with self.scope(second_id):
				self.assertEqual(batch.codex_assignment()["task"]["verlauf"], [{
					"question": question, "answer": "Ein Bon setzt sich auf Seite 2 fort.",
				}])
				self.assertEqual(batch.submit_step(0, failed=True)["status"], "AnalysisError")
			other_id = batch.ask_upload_question(other_upload, str(uuid.uuid4()), "Was ist hier zu sehen?")["name"]
			with self.scope(other_id):
				self.assertEqual(batch.codex_assignment()["task"]["verlauf"], [])
			record = next(row for row in batch.list_uploads() if row.name == upload)
			self.assertTrue(record.can_ask)
			saved = next(job for job in record.jobs if job["name"] == first_id)
			self.assertEqual((saved["question"], saved["answer"]), (question, "Ein Bon setzt sich auf Seite 2 fort."))
			self.assertFalse(frappe.db.exists(batch.pilot.PROPOSAL, {"receipt_upload": upload}))
			self.assertEqual(frappe.db.get_value(batch.JOB, upload, "status"), "Queued")

	def test_account_comparison_verifies_sources_and_company(self):
		suffix = uuid.uuid4().hex[:10]
		company = frappe.get_all("Company", pluck="name", limit=1)[0]
		currency = frappe.db.get_value("Company", company, "default_currency")
		merchant = f"Bon-Vergleich {suffix}"

		def insert(doctype, name, **fields):
			row = frappe.get_doc({"doctype": doctype, "name": name, **fields})
			row.db_insert()
			return row.name

		supplier_id = insert("Supplier", f"Interne Lieferanten-ID {suffix}", supplier_name=merchant, disabled=0)
		other_supplier = insert("Supplier", f"Fremd {suffix}", supplier_name=f"Fremd {suffix}", disabled=0)
		account = insert("Account", f"Bon Aufwand {suffix}", account_name=f"Bon Aufwand {suffix}", company=company,
			account_currency=currency, root_type="Expense", is_group=0, disabled=0)
		insert("Kostenart nicht umlagefaehig", f"Bonart {suffix}", konto=account, artikel="Synthetischer Artikel")
		center = insert("Cost Center", f"Bonobjekt {suffix}", cost_center_name=f"Bonobjekt {suffix}", company=company,
			is_group=0, disabled=0)
		correct = f"Gleicher Lieferant {suffix}"
		for invoice, supplier, line, cost_center in [
			(correct, supplier_id, "correct", center),
			(f"Fremdbeleg {suffix}", other_supplier, "foreign", center),
			(f"Fremdes Objekt {suffix}", supplier_id, "foreign-object", "Andere Kostenstelle"),
		]:
			insert("Purchase Invoice", invoice, supplier=supplier, company=company, docstatus=1,
				posting_date="2026-01-01", is_return=0)
			insert("Purchase Invoice Item", f"{line}-{suffix}", parent=invoice, parenttype="Purchase Invoice",
				parentfield="items", item_name="Synthetischer Artikel", expense_account=account, cost_center=cost_center, idx=1)

		access = accounting_evidence.AccountingAccess("Administrator", company, center, True)
		self.assertEqual(accounting_evidence.supplier(access, merchant)["match"]["name"], supplier_id)
		self.assertIn(account, {row["account"] for row in accounting_evidence.allowed_accounts(access)["accounts"]})
		history = accounting_evidence.prior_receipts(access, merchant)
		self.assertEqual([row["receipt"] for row in history["positions"]], [correct])
		verified = accounting_evidence.verify(access, merchant, [{"account": account, "positions": [f"correct-{suffix}"]}])
		self.assertEqual(verified["candidates"][0]["sources"][0]["receipt"], correct)
		self.assertTrue(verified["candidates"][0]["sources"][0]["same_object"])
		self.assertFalse(verified["questions"])
		for foreign in ("foreign", "foreign-object"):
			with self.assertRaises(frappe.ValidationError):
				accounting_evidence.verify(access, merchant, [{"account": account, "positions": [f"{foreign}-{suffix}"]}])
		self.assertFalse(accounting_evidence.prior_receipts(
			accounting_evidence.AccountingAccess("Administrator", None, None), merchant,
		)["positions"])

		upload = self.upload(self.fixture(), context={"kostenstelle": center})
		inventory = {"bons": [{"ausschnitte": [[1, 0, 0, 1000, 1000]]}], "leere_seiten": []}
		with (
			self.scope(upload),
			patch.object(receipt_evidence, "_access", return_value=access),
			patch.object(batch.pilot, "review_context", return_value={"fragen": []}),
		):
			self.submit(batch.next_step()["task"], inventory)
			completed = self.submit(batch.next_step()["task"], self.raw_analysis(18) | {"haendler": merchant},
				shortlist=[{"account": account, "positions": [f"correct-{suffix}"]}])
			self.assertEqual(completed["status"], "Done")
		record = json.loads(frappe.get_doc(batch.JOB, upload).results)[0]
		proposal = record["proposal"]
		stored = read_doc(batch.pilot.PROPOSAL, proposal).extracted_data
		self.assertNotIn(correct, stored)
		self.assertNotIn(supplier_id, stored)
		full = bulk_extraction.get_vorschlag_full(proposal)
		self.assertEqual(full["data"]["fields"]["lieferant"], supplier_id)
		detail = full["receipt_batch"]
		self.assertEqual(detail["revisions"][0]["fields"]["lieferant"], supplier_id)
		self.assertEqual(detail["account_comparison"]["candidates"][0]["sources"][0]["receipt"], correct)
		self.assertFalse(detail["comparison_stale"])

		role = frappe.get_doc({"doctype": "Role", "role_name": f"Bon Leser {suffix}"}).insert()
		for doctype in (batch.pilot.PROPOSAL, batch.UPLOAD, "Account"):
			frappe.get_doc({
				"doctype": "Custom DocPerm", "parent": doctype, "role": role.name, "permlevel": 0, "read": 1,
			}).insert()
			frappe.clear_cache(doctype=doctype)
			self.addCleanup(frappe.clear_cache, doctype=doctype)
		reader = frappe.get_doc({
			"doctype": "User", "email": f"{suffix}@bon-test.invalid", "first_name": "Bon Leser",
			"send_welcome_email": 0, "user_type": "System User", "roles": [{"role": role.name}],
		}).insert()
		try:
			frappe.set_user(reader.name)
			self.assertTrue(frappe.has_permission("Account", "read", doc=account))
			self.assertFalse(frappe.has_permission("Purchase Invoice", "read", doc=correct))
			self.assertFalse(frappe.has_permission("Supplier", "read", doc=supplier_id))
			restricted = bulk_extraction.get_vorschlag_full(proposal)
			self.assertNotIn(correct, json.dumps(restricted, default=str))
			self.assertNotIn(supplier_id, json.dumps(restricted, default=str))
			self.assertEqual(restricted["data"]["llm_lieferant"], merchant)
			self.assertEqual(restricted["receipt_batch"]["account_comparison"]["candidates"], [])
			self.assertNotIn(correct, read_doc(batch.pilot.PROPOSAL, proposal).extracted_data)
			self.assertNotIn(supplier_id, read_doc(batch.pilot.PROPOSAL, proposal).extracted_data)
			with self.assertRaises(frappe.PermissionError):
				read_doc(batch.JOB, upload)
		finally:
			frappe.set_user("Administrator")

		batch.pilot.update_context(proposal, {"kostenstelle": "Andere Kostenstelle"})
		history = bulk_extraction.get_vorschlag_full(proposal)["receipt_batch"]
		self.assertTrue(history["comparison_stale"])
		self.assertIsNone(history["account_comparison"])
		self.assertEqual(history["revisions"][0]["account_comparison"]["candidates"][0]["sources"][0]["receipt"], correct)
		self.assertTrue(history["revisions"][0]["comparison_stale"])
		new_job = batch.revise(proposal, str(uuid.uuid4()), history["source"], "Neue Kostenstelle abgleichen")
		self.assertNotEqual(new_job["name"], upload)

	def test_evidence_retry_replaces_ocr_merchant_and_rejects_old_attempt(self):
		upload = self.upload(self.fixture())
		inventory = {"bons": [{"ausschnitte": [[1, 0, 0, 1000, 1000]]}], "leere_seiten": []}
		with self.scope(upload):
			self.submit(batch.next_step()["task"], inventory)
			batch.next_step()
			old = receipt_evidence.start(1, "Händler zuerst unsicher")["attempt"]
			self.assertEqual(batch.submit_step(1, failed=True, evidence_attempt=old)["status"], "AnalysisError")
		with self.scope(upload):
			batch.next_step()
			current = receipt_evidence.start(1, "Korrigierter Händler")["attempt"]
			self.assertNotEqual(old, current)
			with self.assertRaises(frappe.PermissionError):
				receipt_evidence.tools(1, "tools/list", {}, old)
			with self.assertRaises(frappe.PermissionError):
				batch.submit_step(1, evidence_attempt=old)
			with self.assertRaises(frappe.PermissionError):
				batch.submit_step(1, failed=True, evidence_attempt=old)
			self.assertEqual(frappe.get_doc(batch.JOB, upload).evidence_merchant, "Korrigierter Händler")
			self.assertEqual(frappe.get_doc(batch.JOB, upload).status, "Running")
			task = batch.next_step()["task"]
			result = self.submit(task, self.raw_analysis(18) | {"haendler": "Korrigierter Händler"})
			self.assertEqual(result["status"], "Questions")


	def test_issue_links_from_confirmed_assignment_only(self):
		issue = str(uuid.uuid4())
		flags = {"hv_receipt_paperclip_web_url": "https://paperclip.invalid", "hv_receipt_paperclip_company_prefix": "HVTEST"}
		with patch.dict(frappe.conf, flags):
			self.assertIsNone(batch._issue_link(None))
			self.assertEqual(batch._issue_link(issue), f"https://paperclip.invalid/HVTEST/issues/{issue}")
		with patch.dict(frappe.conf, flags | {"hv_receipt_paperclip_web_url": "https://paperclip.invalid/?token=private"}):
			self.assertIsNone(batch._issue_link(issue))

	def test_webhook_reuses_body_idempotency_and_signature_after_timeout(self):
		upload = self.upload(self.fixture())
		job = frappe.get_doc(batch.JOB, upload)
		issue = str(uuid.uuid4())
		response = SimpleNamespace(status_code=202, json=lambda: {"status": "issue_created", "linkedIssueId": issue})
		with patch.object(batch.requests, "post", side_effect=[batch.requests.Timeout, response]) as post:
			with self.assertRaises(batch.requests.Timeout):
				batch._webhook(job)
			self.assertEqual(batch._webhook(job), issue)
		self.assertEqual(post.call_args_list[0], post.call_args_list[1])
		payload = post.call_args.kwargs["data"]
		headers = post.call_args.kwargs["headers"]
		self.assertEqual(headers["Idempotency-Key"], upload)
		self.assertEqual(json.loads(payload), {"upload_id": upload, "job_id": upload})
		self.assertEqual(headers["X-Hub-Signature-256"],
			"sha256=" + hmac.new(self.flags["hv_receipt_webhook_secret"].encode(), payload, hashlib.sha256).hexdigest())

	def test_run_scope_uses_own_paperclip_run_and_assigned_issue(self):
		agent, company, run, issue = (str(uuid.uuid4()) for _ in range(4))
		claims = {"sub": agent, "company_id": company, "run_id": run}
		token = "header." + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=") + ".signature"
		identity = {"id": agent, "companyId": company}
		record = {"agentId": agent, "companyId": company, "status": "running",
			"createdAt": "2026-01-01T12:00:00.000Z", "contextSnapshot": {"issueId": issue}}
		with (
			patch.dict(frappe.conf, {"hv_receipt_paperclip_agent": agent}),
			patch.object(batch, "_paperclip_get", side_effect=[identity, record]) as api,
		):
			self.assertEqual(batch._run_scope(token), (issue, run, "2026-01-01T12:00:00.000000+00:00"))
			self.assertEqual(api.call_args_list[1].args, (f"/api/heartbeat-runs/{run}", token))
		with (
			patch.dict(frappe.conf, {"hv_receipt_paperclip_agent": agent}),
			patch.object(batch, "_paperclip_get", side_effect=[identity, record | {"agentId": str(uuid.uuid4())}]),
			self.assertRaises(frappe.PermissionError),
		):
			batch._run_scope(token)

	def test_supplier_proposal_waits_for_human_execution_and_resumes(self):
		suffix = uuid.uuid4().hex[:10]
		if not frappe.db.exists("Role", batch.AGENT_ROLE):
			frappe.get_doc({"doctype": "Role", "role_name": batch.AGENT_ROLE}).insert()
		agent = frappe.get_doc({
			"doctype": "User", "email": f"receipt-{suffix}@hv-test.invalid", "first_name": "Bon Test",
			"send_welcome_email": 0, "user_type": "System User",
			"roles": [{"role": engine.AGENT}, {"role": batch.AGENT_ROLE}],
		}).insert().name
		fac_agent = frappe.get_doc({
			"doctype": "User", "email": f"fac-{suffix}@hv-test.invalid", "first_name": "FAC Test",
			"send_welcome_email": 0, "user_type": "System User", "roles": [{"role": engine.AGENT}],
		}).insert().name
		frappe.permissions.add_permission("Supplier", engine.AGENT, ptype="read")
		self.addCleanup(frappe.clear_cache, doctype="Supplier")
		self.addCleanup(frappe.set_user, "Administrator")
		known, unknown, rejected, ambiguous, changed, replacement = (f"Bon {kind} {suffix}" for kind in (
			"Bekannt", "Neu", "Abgelehnt", "Mehrdeutig", "Geändert", "Ersatz",
		))
		for name, label in ((known, known), (ambiguous, ambiguous), (ambiguous + " 2", ambiguous)):
			frappe.get_doc({
				"doctype": "Supplier", "name": name, "supplier_name": label, "disabled": 0,
			}).db_insert()
		image = self.fixture()
		first, repeated = self.upload(image), self.upload(image)
		merchants = [known, unknown, rejected, ambiguous, changed]
		regions = [[1, start, 0, start + 195, 1000] for start in range(0, 1000, 200)]
		inventory = {"bons": [{"ausschnitte": [region]} for region in regions], "leere_seiten": []}
		one_receipt = {"bons": [{"ausschnitte": [[1, 0, 0, 1000, 1000]]}], "leere_seiten": []}

		with patch.dict(frappe.conf, hv_receipt_codex=1, hv_receipt_supplier_proposals=1, hv_proposals_enabled=1):
			frappe.set_user(fac_agent)
			fac_proposal = proposal_tools.submit_doc(
				key=f"fac-{suffix}", package=f"fac-{suffix}", package_meta={"title": "FAC Test"},
				operation="create", doctype="Supplier", values={"supplier_name": changed},
				metadata={"title": "Lieferant anlegen", "summary": changed},
			)
			with self.assertRaises(frappe.PermissionError):
				proposal_tools.submit_doc(
					key=f"foreign-{suffix}", package=domain.receipt_upload_package(first),
					package_meta=domain.receipt_upload_package_meta(first), operation="create", doctype="Supplier",
					values={"supplier_name": changed}, metadata={"title": "Lieferant anlegen", "summary": changed},
				)
			frappe.set_user(agent)
			self.assertFalse(frappe.has_permission("Supplier", "create"))
			for job_id, cases, names in ((first, inventory, merchants), (repeated, one_receipt, [unknown])):
				with self.scope(job_id):
					task = batch.codex_assignment()["task"]
					for index, (case, merchant) in enumerate(zip(cases["bons"], names, strict=True)):
						attempt = receipt_evidence.start(0, merchant)["attempt"]
						checked = receipt_evidence.tools(0, "tools/call", {"name": "verify_shortlist",
							"arguments": {"shortlist": []}}, attempt)["structuredContent"]
						result = self.codex_save(f"receipt-{index}", task, case["ausschnitte"],
							self.raw_analysis(12.50) | {"haendler": merchant},
							evidence_attempt=attempt, evidence_digest=checked["digest"])
						self.assertFalse(result["supplier_requested"])
						batch.codex_suggest_supplier(result["receipt_id"])
					self.assertEqual(batch.codex_complete([])["status"], receipt_supplier.WAITING)
			results = json.loads(frappe.db.get_value(batch.JOB, first, "results"))
			known_bon, unknown_bon, rejected_bon, ambiguous_bon, changed_bon = results
			self.assertEqual(known_bon["comparison"]["supplier"]["name"], known)
			self.assertFalse(ambiguous_bon.get("supplier_proposal"))
			self.assertIn(accounting_evidence.SUPPLIER_QUESTION, ambiguous_bon["comparison"]["questions"])
			self.assertEqual(changed_bon["supplier_proposal"], fac_proposal["id"])
			self.assertEqual(changed_bon["supplier_binding"], [fac_proposal["revision"], fac_proposal["hash"]])
			pid = unknown_bon["supplier_proposal"]
			self.assertEqual(json.loads(frappe.db.get_value(batch.JOB, repeated, "results"))[0]["supplier_proposal"], pid)
			package = domain.receipt_upload_package(first)
			self.assertEqual(frappe.db.get_value(engine.PROPOSAL, pid, "package"), package)
			self.assertEqual(frappe.db.get_value(engine.PROPOSAL, rejected_bon["supplier_proposal"], "package"), package)
			self.assertEqual(frappe.db.get_value(engine.PACKAGE, package, "reference_name"), first)
			self.assertFalse(frappe.db.exists("Supplier", {"supplier_name": unknown}))
			self.assertFalse(frappe.db.exists("Purchase Invoice", {"supplier": unknown}))
			with self.assertRaises(frappe.PermissionError):
				engine.view(rejected_bon["supplier_proposal"])
			with self.assertRaises(frappe.PermissionError):
				engine.list_packages()
			self.assertEqual(batch.list_uploads(), [])

			bind = lambda detail: {key: detail[key] for key in ("id", "revision", "hash")}
			frappe.set_user(fac_agent)
			revised = proposal_tools.revise_doc(
				binding=bind(fac_proposal), operation="create", doctype="Supplier",
				values={"supplier_name": replacement}, metadata={"title": "Lieferant anlegen", "summary": replacement},
			)
			frappe.set_user("Administrator")
			links = next(upload for upload in batch.list_uploads() if upload.name == first).jobs[0]["supplier_proposals"]
			self.assertEqual(len(links), 3)
			self.assertIn(pid, next(link["url"] for link in links if link["bon"] == unknown_bon["proposal"]))
			self.assertEqual(next(link["status"] for link in links if link["bon"] == changed_bon["proposal"]), "Stale")
			batch.require_bookable(frappe.get_doc(batch.pilot.PROPOSAL, known_bon["proposal"]))
			with self.assertRaises(frappe.ValidationError):
				batch.require_bookable(frappe.get_doc(batch.pilot.PROPOSAL, unknown_bon["proposal"]))
			accepted, declined = [engine.view(result["supplier_proposal"]) for result in (unknown_bon, rejected_bon)]
			sid = "test-receipt-review"
			with (
				patch.object(frappe.local, "request", SimpleNamespace(cookies={"sid": sid}, headers={}), create=True),
				patch.object(frappe.local, "login_manager", SimpleNamespace(user="Administrator"), create=True),
				patch.dict(frappe.session, sid=sid),
			):
				engine.review(bind(accepted), True)
				engine.review(bind(declined), False, "Synthetische Ablehnung")
				engine.review(bind(revised), True)
				self.assertEqual(engine.execute(bind(revised))["status"], "Succeeded")
				self.assertFalse(frappe.db.exists("Supplier", {"supplier_name": unknown}))
				with patch.object(engine.doc_actions, "execute", side_effect=frappe.ValidationError):
					self.assertFalse(engine.execute_ready(accepted["package"], [bind(accepted)])[0]["ok"])
				self.assertTrue(engine.view(pid)["execution_failed"])
				supplier_id = engine.execute(bind(accepted))["result"]["id"]
			frappe.set_user(agent)
			with self.scope(first):
				self.assertEqual(batch.codex_assignment()["status"], "Questions")
			frappe.set_user("Administrator")
			full = bulk_extraction.get_vorschlag_full(unknown_bon["proposal"])
			self.assertEqual(full["data"]["fields"]["lieferant"], supplier_id)
			self.assertEqual(full["receipt_batch"]["supplier_proposal"]["status"], "Succeeded")
			stored = json.loads(frappe.db.get_value(batch.pilot.PROPOSAL, unknown_bon["proposal"], "extracted_data"))
			self.assertFalse(stored["fields"]["lieferant"])
			with patch.object(receipt_evidence, "_may_read", return_value=False):
				hidden = bulk_extraction.get_vorschlag_full(unknown_bon["proposal"])
				self.assertFalse(hidden["data"]["fields"]["lieferant"])
			self.assertFalse(frappe.db.exists("Purchase Invoice", {"supplier": supplier_id}))
			with (
				patch.object(frappe.local, "request", SimpleNamespace(cookies={"sid": sid}, headers={}), create=True),
				patch.object(frappe.local, "login_manager", SimpleNamespace(user="Administrator"), create=True),
				patch.dict(frappe.session, sid=sid),
				patch.object(receipt_action, "_plan", return_value=({"source": "test"},)),
				patch.object(receipt_action, "_booking", return_value={}),
			):
				for bon in (known_bon, unknown_bon):
					receipt = frappe.get_doc(batch.pilot.PROPOSAL, bon["proposal"])
					approval = receipt_action.approve(receipt.name, receipt_action._source(receipt), {})
					self.assertEqual(frappe.db.get_value(engine.PROPOSAL, approval["binding"]["id"], "package"), package)
			full = bulk_extraction.get_vorschlag_full(rejected_bon["proposal"])
			self.assertEqual(full["receipt_batch"]["supplier_proposal"]["status"], "Rejected")
			self.assertFalse(frappe.db.exists("Supplier", {"supplier_name": rejected}))
			full = bulk_extraction.get_vorschlag_full(changed_bon["proposal"])
			self.assertFalse(full["data"]["fields"]["lieferant"])
			self.assertEqual(full["receipt_batch"]["supplier_proposal"]["status"], "Stale")
			with self.assertRaises(frappe.ValidationError):
				batch.require_bookable(frappe.get_doc(batch.pilot.PROPOSAL, changed_bon["proposal"]))

	def test_transcription_crop_question_requires_manual_review(self):
		name = self.upload(self.fixture())
		with self.scope(name):
			self.submit(batch.next_step()["task"], {
				"bons": [{"ausschnitte": [[1, 0, 0, 1000, 1000]]}], "leere_seiten": [],
			})
			self.submit(batch.next_step()["task"], self.raw_analysis(15.50) | {
				"frage": "Der untere Rand ist abgeschnitten.", "hinweis": "Händlerschreibweise prüfen.",
			})
		result, = json.loads(frappe.db.get_value(batch.JOB, name, "results"))
		self.assertEqual(result["data"]["analysis"]["question"], "Der untere Rand ist abgeschnitten.")
		self.assertIn("Händlerschreibweise prüfen.", result["data"]["warnings"])
		proposal = frappe.get_doc(batch.pilot.PROPOSAL, result["proposal"])
		with self.assertRaisesRegex(frappe.ValidationError, "Zuschnitt oder die Aufteilung"):
			receipt_action._plan(proposal, {})
		batch.require_bookable(proposal, manual_review=True)
		original, _ = batch.verified_upload_original(proposal)
		self.assertEqual(original.attached_to_name, name)
		self.assertNotEqual(original.file_url, proposal.file_url)
