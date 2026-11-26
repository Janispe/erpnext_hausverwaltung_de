import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

import frappe
import requests
from frappe.permissions import has_controller_permissions
from frappe.tests import IntegrationTestCase
from PIL import Image
from process_engine.process_engine.processes import ProcessEngine
from werkzeug.wrappers import Request

from hausverwaltung.hausverwaltung.integrations import paperless
from hausverwaltung.hausverwaltung.overrides.file import HeizkostenRuecklaufFileMixin
from hausverwaltung.hausverwaltung.test_booking_safeguards import fixture
from hausverwaltung.hausverwaltung.wohnungsschaden.permissions import FileMixin

from .doctype.wohnungsabnahme import process, wohnungsabnahme as abnahme

DAY = "2026-01-01"


def _fixtures():
	_, _, _, flat, old = fixture(compact=True, with_contact=True)
	old.bis = "2025-12-31"
	old.save()
	contact = frappe.get_doc({
		"doctype": "Contact", "first_name": "Einzug", "last_name": frappe.generate_hash(length=10),
	}).insert()
	new = frappe.get_doc({
		"doctype": "Mietvertrag", "wohnung": flat.name, "von": DAY,
		"mieter": [{"mieter": contact.name, "rolle": "Hauptmieter"}],
	}).insert()
	meter = frappe.get_doc({
		"doctype": "Zaehler", "zaehlerart": "Strom", "zaehlernummer": frappe.generate_hash(length=12),
	}).insert()
	frappe.get_doc({
		"doctype": "Zaehler Zuordnung", "zaehler": meter.name,
		"bezugsobjekt_typ": "Wohnung", "bezugsobjekt": flat.name, "von": "2025-01-01",
	}).insert()
	return flat, old, new, meter


def _process_fixture(flat, old, new):
	if not frappe.db.exists("Prozess Typ", "mieterwechsel"):
		frappe.get_doc({
			"doctype": "Prozess Typ", "name1": "mieterwechsel", "label": "Mieterwechsel",
		}).insert()
	doc = frappe.get_doc({
		"doctype": process.PROCESS, "name": "TEST-MW-" + frappe.generate_hash(length=10),
		"prozess_typ": "mieterwechsel", "status": "Entwurf", "orchestrator_backend": "local",
		"payload_json": json.dumps({
			"wohnung": flat.name, "alter_mietvertrag": old.name, "neuer_mietvertrag": new.name,
		}),
		"aufgaben": [{
			"aufgabe": "Abnahmeprotokoll", "step_key": "abnahmeprotokoll", "task_type": "paperless_export",
			"pflicht": 1, "status": "Offen",
		}],
	})
	# The public app need not install a Mieterwechsel version. Supply the
	# same runtime task as the real definition, without the private plugins.
	doc.set_user_and_timestamp()
	doc.db_insert()
	for row in doc.aufgaben:
		row.db_insert()
	return doc


def seed_mobile_test():
	from hausverwaltung.cypress_fixtures import _check_disposable_site

	_check_disposable_site()
	flat, old, new, meter = _fixtures()
	assert old.kunde != new.kunde
	return {
		"wohnung": flat.name, "old": old.name, "new": new.name, "meter": meter.name, "day": DAY,
		"prozess": _process_fixture(flat, old, new).name,
	}


class TestWohnungsabnahme(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self.addCleanup(frappe.set_user, frappe.session.user)
		frappe.set_user("Administrator")
		self.flat, self.old, self.new, self.meter = _fixtures()
		self.assertNotEqual(self.old.kunde, self.new.kunde)

	def _draft(self, contract, direction, value="45,5", stand=0, **overrides):
		content = {
			"rooms": [{"id": "zimmer", "label": "Wohnzimmer", "condition": "Sauber", "defects": "Kratzer"}],
			"keys": [{"label": "Haustür", "count": 2}],
			"meters": [{"name": self.meter.name, "date": DAY, "value": value}],
			**overrides,
		}
		return abnahme.save_draft(contract.name, direction, DAY, json.dumps(content), stand)

	def _photo(self, view):
		image = BytesIO()
		Image.new("RGB", (30, 20), "#334455").save(image, "PNG")
		image.seek(0)
		previous = getattr(frappe.local, "request", None)
		frappe.local.request = Request.from_values(method="POST", data={"photo": (image, "testfoto.png")})
		try:
			return abnahme.upload_photo(view["name"], view["stand"], "zimmer")
		finally:
			frappe.local.request = previous

	def _complete(self, draft):
		return abnahme.complete(draft["name"], draft["stand"])

	def _reading_rows(self):
		return frappe.get_all("Zaehlerstand", filters={"parent": self.meter.name, "datum": DAY}, pluck="zaehlerstand")

	def test_combined_file_controller_and_permissions(self):
		draft = self._photo(self._draft(self.old, "Auszug"))
		photo = frappe.get_doc("File", draft["rooms"][0]["photos"][0]["name"])
		controller = type(photo).__mro__
		self.assertLess(controller.index(HeizkostenRuecklaufFileMixin), controller.index(FileMixin))
		self.assertEqual(frappe.get_hooks("has_permission", app_name="hausverwaltung")["File"], [
			"hausverwaltung.hausverwaltung.wohnungsschaden.permissions.has_file_permission",
			f"{abnahme.__name__}.file_permission",
			"hausverwaltung.hausverwaltung.services.receipt_batch.file_permission",
		])
		self.assertIn(f"{abnahme.__name__}.guard_attachment", frappe.get_hooks("doc_events")["File"]["before_validate"])
		self.assertTrue(has_controller_permissions(photo, "read"))
		self.assertFalse(has_controller_permissions(photo, "write"))
		with self.assertRaises(frappe.PermissionError):
			photo.run_method("before_validate")

		ordinary = frappe.get_doc({
			"doctype": "File", "file_name": "ordinary.txt",
			"content": b"synthetic ordinary attachment", "is_private": 1,
		}).insert()
		self.assertTrue(has_controller_permissions(ordinary, "read"))
		self.assertTrue(has_controller_permissions(ordinary, "write"))
		self.assertTrue(ordinary.is_downloadable())

	def test_ordinary_alias_cannot_retarget_private_handover_photo(self):
		draft = self._photo(self._draft(self.old, "Auszug"))
		photo = frappe.get_doc("File", draft["rooms"][0]["photos"][0]["name"])
		url = photo.file_url
		alias = frappe.get_doc({
			"doctype": "File", "file_name": "public-alias.png",
			"content": photo.get_content(encodings=[]), "is_private": 0,
		}).insert()
		self.assertEqual(alias.content_hash, photo.content_hash)

		alias.is_private = 1
		with self.assertRaisesRegex(frappe.ValidationError, "gemeinsam verwendeten Dateien"):
			alias.save()
		self.assertEqual(photo.reload().file_url, url)
		self.assertEqual(alias.reload().is_private, 0)

	def test_two_protocols_conflict_retry_and_paperless(self):
		out = self._photo(self._draft(self.old, "Auszug"))
		resumed = abnahme.load(self.old.name, "Auszug")["draft"]
		self.assertEqual(out, resumed)
		photo = frappe.get_doc("File", out["rooms"][0]["photos"][0]["name"])
		self.assertTrue(photo.is_private)
		self.assertTrue(photo.file_url.startswith("/private/files/"))
		self.assertEqual(photo.attached_to_name, out["name"])

		export_config = SimpleNamespace(url="https://paperless.example/")
		with patch.object(abnahme, "render_pdf", side_effect=RuntimeError("simulierter PDF-Fehler")):
			with self.assertRaisesRegex(RuntimeError, "PDF-Fehler"):
				self._complete(out)
		self.assertFalse(frappe.db.get_value(abnahme.DOCTYPE, out["name"], "protokoll"))
		self.assertEqual(self._reading_rows(), [])

		out_done = self._complete(out)
		self.assertEqual(self._complete(out), out_done)
		in_draft = self._draft(self.new, "Einzug", "46")
		conflict = self._complete(in_draft)
		self.assertIn("45.5", conflict["klaerfall"])
		self.assertIn("46", conflict["klaerfall"])
		self.assertFalse(conflict["protokoll"])
		self.assertEqual(self._reading_rows(), [45.5])
		in_done = self._complete(self._draft(self.new, "Einzug", stand=conflict["stand"]))
		self.assertNotEqual(in_done["protokoll"], out_done["protokoll"])
		self.assertEqual(self._reading_rows(), [45.5])
		for item in (in_done, out_done):
			file = frappe.get_doc("File", {"file_url": item["protokoll"]})
			self.assertEqual(file.attached_to_name, item["name"])
			self.assertTrue(file.is_private)
			self.assertTrue(file.get_content(encodings=[]).startswith(b"%PDF"))

		change = _process_fixture(self.flat, self.old, self.new)
		self.assertEqual({step["name"] for step in abnahme.load(self.old.name, "Auszug")["steps"]}, {change.name})
		self.assertEqual(process.process_contracts(change.name), {"Einzug": self.new.name, "Auszug": self.old.name})
		engine = ProcessEngine.for_instance(change)
		task = change.aufgaben[0].name
		process.select_protocol(out_done["name"], change.name)
		with self.assertRaisesRegex(frappe.ValidationError, "bereits eine Datei"):
			process.select_protocol(in_done["name"], change.name)

		with (
			patch.object(paperless.PaperlessConfig, "from_conf", return_value=export_config),
			patch.object(paperless, "_ensure_tag_ids", return_value=[]),
			patch.object(paperless, "_find_protocol_document", side_effect=[None, 22]),
			patch.object(paperless, "_post_to_paperless", return_value=(True, 21, None)) as post,
		):
			first = engine.export_file_task_to_paperless(change.name, task)["link"]
			self.assertEqual(engine.export_file_task_to_paperless(change.name, task)["link"], first)
			process.select_protocol(in_done["name"], change.name)
			second = engine.export_file_task_to_paperless(change.name, task)["link"]
			self.assertNotEqual(first, second)
			process.select_protocol(out_done["name"], change.name)
			self.assertEqual(engine.export_file_task_to_paperless(change.name, task)["link"], first)
			post.assert_called_once()

	def test_validation_and_access(self):
		employee = frappe.get_doc({
			"doctype": "User", "email": f"{frappe.generate_hash(length=12)}@example.invalid",
			"first_name": "Hausverwalter", "send_welcome_email": 0,
			"roles": [{"role": "Hausverwalter"}],
		}).insert()
		frappe.set_user(employee.name)
		draft = self._photo(self._draft(self.old, "Auszug"))
		self.assertEqual(abnahme.load(self.old.name, "Auszug")["draft"], draft)
		photo = frappe.get_doc("File", draft["rooms"][0]["photos"][0]["name"])
		self.assertTrue(photo.is_downloadable())
		self.assertFalse(photo.has_permission("write"))
		self.assertNotEqual(photo.owner, employee.name)
		with self.assertRaisesRegex(frappe.ValidationError, "inzwischen geändert"):
			self._draft(self.old, "Auszug")
		with self.assertRaisesRegex(frappe.ValidationError, "nicht zugeordnet"):
			self._complete(self._draft(self.old, "Auszug", stand=draft["stand"], meters=[
				{"name": self.meter.name, "date": "2024-12-31", "value": "10"},
			]))
		frappe.set_user("Administrator")
		doc = frappe.get_doc(abnahme.DOCTYPE, draft["name"])
		doc.protokoll = "/private/files/manipuliert.pdf"
		with self.assertRaisesRegex(frappe.ValidationError, "Formular Wohnungsabnahme"):
			doc.save()
		user = frappe.get_doc({
			"doctype": "User", "email": f"{frappe.generate_hash(length=12)}@example.invalid",
			"first_name": "Ohne Berechtigung", "send_welcome_email": 0,
		}).insert()
		frappe.set_user(user.name)
		with self.assertRaises(frappe.PermissionError):
			abnahme.load(self.old.name, "Auszug")
		with self.assertRaises(frappe.PermissionError):
			abnahme.complete(draft["name"], draft["stand"])
		self.assertFalse(photo.is_downloadable())


	def test_pending_archive_is_retried_without_reupload(self):
		upload = paperless.PaperlessUpload(file_name="test.pdf", content=b"pdf", checksum=paperless._checksum(b"pdf"))
		name = frappe.generate_hash(length=12)
		key = paperless._protocol_key(name)
		self.addCleanup(frappe.cache.delete_value, key)
		with (
			patch.object(paperless, "_find_protocol_document", return_value=None),
			patch.object(paperless, "_post_to_paperless", return_value=(True, None, "test-task")) as post,
			patch.object(paperless, "_paperless_get", side_effect=[
				[{"task_id": "test-task", "task_file_name": "test.pdf", "status": "STARTED"}],
				[{"task_id": "test-task", "task_file_name": "test.pdf", "status": "SUCCESS", "related_document": "42"}],
				{"original_checksum": upload.checksum},
			]),
		):
			with self.assertRaisesRegex(frappe.ValidationError, "noch nicht bestätigt"):
				paperless._export_protocol(None, name, None, upload, [], None)
			paperless._export_protocol(None, name, None, upload, [], None)
			self.assertEqual(upload.paperless_id, 42)
			post.assert_called_once()

	def test_archive_lookup_checks_the_original_bytes(self):
		upload = paperless.PaperlessUpload(file_name="test.pdf", content=b"pdf", checksum=paperless._checksum(b"pdf"))
		with patch.object(paperless, "_paperless_get", side_effect=[
			{"results": [{"id": 41, "original_file_name": "test.pdf"}, {"id": 42, "original_file_name": "test.pdf"}]},
			{"original_checksum": "wrong"},
			{"original_checksum": upload.checksum},
		]):
			self.assertEqual(paperless._find_protocol_document(None, upload), 42)

	def test_export_rejects_references_outside_the_selected_protocol(self):
		out = self._photo(self._draft(self.old, "Auszug"))
		photo = out["rooms"][0]["photos"][0]
		change = _process_fixture(self.flat, self.old, self.new)
		engine = ProcessEngine.for_instance(change)
		task = change.aufgaben[0].name
		ref = engine.get_task_detail(change.name, task)
		with patch.object(paperless, "_post_to_paperless") as post:
			for reference in (photo["name"], photo["url"]):
				frappe.db.set_value(process.DETAIL, ref["name"], "file_url", reference)
				with self.assertRaises(frappe.PermissionError):
					engine.export_file_task_to_paperless(change.name, task)
			post.assert_not_called()

	def test_connect_timeout_can_retry_the_upload(self):
		upload = paperless.PaperlessUpload(file_name="test.pdf", content=b"pdf", checksum=paperless._checksum(b"pdf"))
		name = frappe.generate_hash(length=12)
		key = paperless._protocol_key(name)
		self.addCleanup(frappe.cache.delete_value, key)
		with (
			patch.object(paperless, "_find_protocol_document", return_value=None),
			patch.object(paperless, "_post_to_paperless", side_effect=[
				requests.ConnectTimeout(), (True, 42, None),
			]) as post,
		):
			with self.assertRaisesRegex(frappe.ValidationError, "nicht aufgebaut"):
				paperless._export_protocol(None, name, None, upload, [], None)
			self.assertIsNone(frappe.cache.get_value(key))
			paperless._export_protocol(None, name, None, upload, [], None)
			self.assertEqual(upload.paperless_id, 42)
			self.assertEqual(post.call_count, 2)

	def test_ambiguous_upload_is_reconciled_before_manual_release(self):
		protocol = SimpleNamespace(name=frappe.generate_hash(length=12))
		key = paperless._protocol_key(protocol.name)
		self.addCleanup(frappe.cache.delete_value, key)
		content = b"synthetic pdf"
		attachment = SimpleNamespace(file_name="test.pdf", get_content=lambda **_: content)
		upload = paperless._attachment_upload(attachment)
		config = SimpleNamespace(url="https://paperless.example/")
		with (
			patch.object(paperless.PaperlessConfig, "from_conf", return_value=config),
			patch.object(paperless, "_find_protocol_document", return_value=None),
			patch.object(paperless, "_post_to_paperless", side_effect=requests.ReadTimeout) as post,
			patch.object(paperless, "_paperless_get", side_effect=[
				[], [{"task_file_name": "test.pdf", "task_id": "recovered", "status": "STARTED"}], [],
			]),
		):
			with self.assertRaisesRegex(frappe.ValidationError, "nicht bestätigt"):
				paperless._export_protocol(config, protocol.name, None, upload, [], None)
			self.assertTrue(paperless.protocol_export_unconfirmed(protocol.name))
			with self.assertRaisesRegex(frappe.ValidationError, "ungeklärt"):
				paperless._export_protocol(config, protocol.name, None, upload, [], None)
			with self.assertRaisesRegex(frappe.ValidationError, "kennt den Upload bereits"):
				paperless.reset_unconfirmed_protocol_export(protocol, attachment)
			paperless.reset_unconfirmed_protocol_export(protocol, attachment)
			self.assertIsNone(frappe.cache.get_value(key))
			post.assert_called_once()

	def test_missing_known_task_needs_explicit_release_after_complete_checks(self):
		protocol = SimpleNamespace(name=frappe.generate_hash(length=12))
		key = paperless._protocol_key(protocol.name)
		self.addCleanup(frappe.cache.delete_value, key)
		file = SimpleNamespace(file_name="test.pdf", get_content=lambda **_: b"synthetic pdf")
		upload = paperless._attachment_upload(file)
		config = SimpleNamespace(url="https://paperless.example/")
		frappe.cache.set_value(key, {"task_id": "missing"})
		with (
			patch.object(paperless.PaperlessConfig, "from_conf", return_value=config),
			patch.object(paperless, "_paperless_get") as get,
			patch.object(paperless, "_post_to_paperless", return_value=(True, 42, None)) as post,
		):
			get.side_effect = [{"results": []}, []]
			with self.assertRaisesRegex(frappe.ValidationError, "ungeklärt"):
				paperless._export_protocol(config, protocol.name, None, upload, [], None)
			self.assertTrue(paperless.protocol_export_unconfirmed(protocol.name))

			get.side_effect = [{"results": [], "next": "/page-2"}]
			with self.assertRaisesRegex(frappe.ValidationError, "keine vollständige Dokumentenliste"):
				paperless.reset_unconfirmed_protocol_export(protocol, file)
			get.side_effect = [{"results": []}, requests.ReadTimeout()]
			with self.assertRaises(requests.ReadTimeout):
				paperless.reset_unconfirmed_protocol_export(protocol, file)
			get.side_effect = [
				{"results": []}, [], [{"task_file_name": "test.pdf", "task_id": "new", "status": "STARTED"}],
			]
			with self.assertRaisesRegex(frappe.ValidationError, "kennt den Upload bereits"):
				paperless.reset_unconfirmed_protocol_export(protocol, file)
			self.assertEqual(frappe.cache.get_value(key), {"task_id": "missing", "task_missing": True})
			post.assert_not_called()

			get.side_effect = [
				{"results": []}, [],
				[
					{"task_file_name": "test.pdf", "task_id": "failed", "status": "FAILURE"},
					{"task_file_name": "test.pdf", "task_id": "revoked", "status": "REVOKED"},
				],
				{"results": []},
			]
			paperless.reset_unconfirmed_protocol_export(protocol, file)
			self.assertIsNone(frappe.cache.get_value(key))
			paperless._export_protocol(config, protocol.name, None, upload, [], None)
			self.assertEqual(upload.paperless_id, 42)
			post.assert_called_once()

	def test_task_lookup_negotiates_v9_and_prefers_active_uploads(self):
		upload = paperless.PaperlessUpload(file_name="test.pdf", content=b"pdf", checksum=paperless._checksum(b"pdf"))
		config = SimpleNamespace(url="https://paperless.example/", token="fake", timeout=5, verify_ssl=True)
		response = Mock()
		response.json.side_effect = [
			[
				{"task_id": "aborted", "task_file_name": "test.pdf", "status": "REVOKED"},
				{"task_id": "active", "task_file_name": "test.pdf", "status": "PENDING"},
			],
			{"count": 2, "results": [{"task_id": "active", "input_data": {"filename": "test.pdf"}, "status": "pending"}]},
		]
		with patch.object(paperless.requests, "get", return_value=response) as get:
			self.assertEqual(paperless._find_protocol_task(config, upload)["task_id"], "active")
			self.assertEqual(get.call_args.kwargs["headers"]["Accept"], "application/json; version=9")
			with self.assertRaisesRegex(frappe.ValidationError, "keine vollständige Task-Liste"):
				paperless._find_protocol_task(config, upload)

	def test_failed_or_revoked_upload_allows_retry(self):
		for status in ("FAILURE", "REVOKED"):
			with self.subTest(status=status):
				upload = paperless.PaperlessUpload(
					file_name="test.pdf", content=b"pdf", checksum=paperless._checksum(b"pdf"),
				)
				name = frappe.generate_hash(length=12)
				key = paperless._protocol_key(name)
				self.addCleanup(frappe.cache.delete_value, key)
				with (
					patch.object(paperless, "_find_protocol_document", return_value=None),
					patch.object(paperless, "_post_to_paperless", side_effect=[
						(True, None, "terminated-task"), (True, 42, None),
					]) as post,
					patch.object(paperless, "_paperless_get", return_value=[
						{"task_id": "terminated-task", "task_file_name": "test.pdf", "status": status},
					]),
				):
					with self.assertRaisesRegex(frappe.ValidationError, "Export kann wiederholt werden"):
						paperless._export_protocol(None, name, None, upload, [], None)
					self.assertIsNone(frappe.cache.get_value(key))
					paperless._export_protocol(None, name, None, upload, [], None)
					self.assertEqual(upload.paperless_id, 42)
					self.assertEqual(post.call_count, 2)
