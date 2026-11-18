# import frappe
import re
from datetime import date
from urllib.parse import urlencode

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, getdate, today

from hausverwaltung.hausverwaltung.doctype.wohnung.wohnung import (
	_build_paperless_tag_name as _build_wohnung_paperless_tag_name,
)
from hausverwaltung.hausverwaltung.doctype.wohnung.wohnung import (
	_ensure_paperless_tag,
)
from hausverwaltung.hausverwaltung.integrations.paperless import PaperlessConfig
from hausverwaltung.hausverwaltung.utils import customer as customer_utils
from hausverwaltung.hausverwaltung.utils.betriebskostenregelung import (
	BK_REGELUNG_VORAUSZAHLUNG,
	get_bk_regelung_from_rows,
	normalize_bk_regelung,
)
from hausverwaltung.hausverwaltung.utils.document_naming import make_document_name
from hausverwaltung.hausverwaltung.utils.mietberechnung import (
	FIXED,
	KOSTENART_BK,
	KOSTENART_MIETE,
	KOSTENARTEN,
	STAFFEL_FIELD_BY_KOSTENART,
	calculate_monthly_charge,
	monthly_charge_reference_date,
	part_month_kostenart,
	validate_contract_charges,
)
from hausverwaltung.hausverwaltung.utils.mieter_name import (
	get_hauptmieter_display_name,
	get_hauptmieter_last_names,
)
from hausverwaltung.hausverwaltung.utils.display_titles import label_with_id


@frappe.whitelist()
def vorschau_teilmonatsmiete(document, month, kostenart=KOSTENART_MIETE):
	"""Preview one Kostenart of the unsaved contract without creating any accounting document."""
	values = frappe.parse_json(document)
	if not isinstance(values, dict) or values.get("doctype") != "Mietvertrag":
		frappe.throw(_("Für die Vorschau muss ein Mietvertrag übergeben werden."))
	name = values.get("name")
	if name and not values.get("__islocal") and frappe.db.exists("Mietvertrag", name):
		frappe.get_doc("Mietvertrag", name).check_permission("write")
	else:
		frappe.has_permission("Mietvertrag", "create", throw=True)
	if not values.get("von"):
		frappe.throw(_("Für die Vorschau bitte zuerst den Vertragsbeginn angeben."))
	if not month:
		frappe.throw(_("Für die Vorschau bitte einen Monat angeben."))
	kostenart = kostenart or KOSTENART_MIETE
	if kostenart not in KOSTENARTEN:
		frappe.throw(_("Unbekannte Kostenart {0}.").format(kostenart))
	result = calculate_monthly_charge(
		values.get("von"), values.get("bis"), month,
		values.get(STAFFEL_FIELD_BY_KOSTENART[kostenart]) or [], values.get("miete_teilmonate") or [],
		kostenart=kostenart,
	)
	result["kostenart"] = kostenart
	if kostenart == KOSTENART_BK:
		rule = get_bk_regelung_from_rows(
			values.get("betriebskostenregelungen") or [],
			monthly_charge_reference_date(values.get("von"), month),
		)
		if rule != BK_REGELUNG_VORAUSZAHLUNG:
			# The generator invoices no separate BK advance for this regime.
			result.update(amount=0.0, segments=[], hinweis=_(
				"Für diesen Monat gilt die Betriebskostenregelung „{0}“; es wird keine separate BK-Vorauszahlung berechnet."
			).format(rule))
	result["breakdown"] = result["segments"]
	return result


def update_contract_end(contract_name, target, expected_wohnung):
	"""Change only the end date under the flat's interval lock; never commit.

	Process consumers must use this operation instead of bypassing the normal
	interval/charge guards with db.set_value. The caller owns the transaction.
	"""
	if not contract_name or not expected_wohnung or not target:
		frappe.throw(_("Mietvertrag, Wohnung und Auszugsdatum müssen angegeben werden."))
	end = getdate(target)
	locked = frappe.db.sql(
		"SELECT name FROM `tabWohnung` WHERE name = %s FOR UPDATE", (expected_wohnung,)
	)
	if not locked:
		frappe.throw(_("Die ausgewählte Wohnung wurde nicht gefunden."))
	contract = frappe.get_doc("Mietvertrag", contract_name, for_update=True)
	contract.check_permission("write")
	if contract.wohnung != expected_wohnung or int(contract.docstatus or 0) == 2:
		frappe.throw(_("Der Mietvertrag gehört nicht zur ausgewählten Wohnung oder ist storniert."))
	if not contract.von or end < getdate(contract.von):
		frappe.throw(_("Das Auszugsdatum darf nicht vor dem Vertragsbeginn liegen."))
	previous = contract.bis
	contract.bis = end
	contract._validate_wohnung_contract_period()
	validate_contract_charges(
		contract.von, end,
		{kostenart: contract.get(fieldname) or [] for kostenart, fieldname in STAFFEL_FIELD_BY_KOSTENART.items()},
		contract.get("miete_teilmonate") or [],
	)
	# Even an unchanged date must pass all checks, including current conflicts.
	if not previous or getdate(previous) != end:
		frappe.db.set_value("Mietvertrag", contract.name, "bis", end, update_modified=False)
	return end


class Mietvertrag(Document):
	"""DocType controller for Mietvertrag."""

	def before_update_after_submit(self) -> None:
		"""Apply all domain checks to the fields editable after submission.

		Frappe skips ``validate`` on this save path. In particular, changing
		``bis`` must not create overlapping leases, and BK rules must not
		allow advances during a flat-rate/inclusive period.
		"""
		self.validate()

	def before_validate(self) -> None:
		"""Give an amendment its own Customer instead of copying the old link."""
		if self.is_new() and (self.amended_from or "").strip():
			self.kunde = None

	def _sort_staffel_table_by_von(self, fieldname: str) -> None:
		"""Sort a Staffelmiete child table by `von` ascending and fix `idx`."""
		table = getattr(self, fieldname, None)
		if not table or len(table) < 2:
			return

		def key(row) -> tuple[int, date]:
			von = getattr(row, "von", None)
			if not von:
				return (1, date.max)
			try:
				return (0, getdate(von))
			except Exception:
				return (1, date.max)

		table.sort(key=key)
		for idx, row in enumerate(table, start=1):
			row.idx = idx

	def _sort_betriebskostenregelungen(self) -> None:
		rows = list(getattr(self, "betriebskostenregelungen", None) or [])
		rows.sort(
			key=lambda row: (
				getdate(row.gueltig_von) if getattr(row, "gueltig_von", None) else date.max
			)
		)
		self.set("betriebskostenregelungen", rows)
		for idx, row in enumerate(rows, start=1):
			row.idx = idx

	def _validate_betriebskostenregelungen(self) -> None:
		"""Validiere eine lückenlose, monatsweise änderbare Vertragsregelung."""
		rows = list(getattr(self, "betriebskostenregelungen", None) or [])
		if not rows:
			# Legacy-Verträge bleiben unverändert Vorauszahlungsverträge.
			return
		if not self.von:
			frappe.throw(_("Für Betriebskostenregelungen muss ein Vertragsbeginn gesetzt sein."))

		contract_start = getdate(self.von)
		contract_end = getdate(self.bis) if self.bis else None
		starts: list[date] = []
		previous_rule = None
		for index, row in enumerate(rows):
			if not getattr(row, "gueltig_von", None):
				frappe.throw(_("Jede Betriebskostenregelung benötigt ein Datum 'Gültig ab'."))
			start = getdate(row.gueltig_von)
			rule = normalize_bk_regelung(getattr(row, "abrechnungsart", None))
			row.abrechnungsart = rule
			if start in starts:
				frappe.throw(_(f"Für den {start} existieren mehrere Betriebskostenregelungen."))
			if index == 0 and start != contract_start:
				frappe.throw(
					_(f"Die erste Betriebskostenregelung muss am Vertragsbeginn {contract_start} starten.")
				)
			if index > 0 and start.day != 1:
				frappe.throw(
					_(f"Eine Änderung der Betriebskostenregelung ist nur zum Monatsersten zulässig ({start}).")
				)
			if contract_end and start > contract_end:
				frappe.throw(_(f"Die Betriebskostenregelung ab {start} liegt nach Vertragsende {contract_end}."))
			if previous_rule == rule:
				frappe.throw(_(f"Die Betriebskostenregelung '{rule}' ab {start} wiederholt die vorherige Regelung."))
			starts.append(start)
			previous_rule = rule

		for index, row in enumerate(rows):
			rule = normalize_bk_regelung(row.abrechnungsart)
			if rule == BK_REGELUNG_VORAUSZAHLUNG:
				continue
			start = getdate(row.gueltig_von)
			end = (
				getdate(add_days(rows[index + 1].gueltig_von, -1))
				if index + 1 < len(rows)
				else contract_end
			)
			if self._staffelbetrag_am(self.betriebskosten, start) > 0.004:
				frappe.throw(
					_(
						f"Für '{rule}' ab {start} darf keine BK-Vorauszahlung aktiv sein. "
						"Setzen Sie die BK-Staffel zum Regelungsbeginn auf 0."
					)
				)
			for amount_row in self.betriebskosten or []:
				if not amount_row.von or float(amount_row.miete or 0) <= 0.004:
					continue
				amount_start = getdate(amount_row.von)
				if amount_start >= start and (end is None or amount_start <= end):
					frappe.throw(
						_(f"Die BK-Vorauszahlung ab {amount_start} liegt im Zeitraum der Regelung '{rule}'.")
					)
			for part_month in getattr(self, "miete_teilmonate", None) or []:
				if (
					part_month_kostenart(part_month) != KOSTENART_BK
					or part_month.get("berechnung") != FIXED
					or not part_month.get("von")
					or float(part_month.get("betrag") or 0) <= 0.004
				):
					continue
				part_start = getdate(part_month.von)
				if part_start >= start and (end is None or part_start <= end):
					frappe.throw(
						_(f"Der BK-Festbetrag ab {part_start} liegt im Zeitraum der Regelung '{rule}'.")
					)

	def autoname(self) -> None:
		"""Allocate an immutable contract number; mutable context belongs in the title."""
		if getattr(self, "amended_from", None):
			# Keep Frappe's default "Amended from" naming behavior.
			return
		self.name = make_document_name("Mietvertrag")

	def _staffelbetrag_am(self, staffeln: list, stichtag) -> float:
		"""Return last applicable `miete` value from a Staffelmiete table for a given date."""
		if not staffeln:
			return 0.0

		try:
			stichtag_dt = getdate(stichtag)
		except Exception:
			stichtag_dt = getdate(today())

		best_von = None
		best_value = 0.0
		for row in staffeln:
			if not getattr(row, "von", None):
				continue
			try:
				row_von = getdate(row.von)
			except Exception:
				continue
			if row_von <= stichtag_dt and (best_von is None or row_von > best_von):
				best_von = row_von
				try:
					best_value = float(getattr(row, "miete", 0.0) or 0.0)
				except Exception:
					best_value = 0.0
		return float(best_value or 0.0)

	def _bruttomiete_stichtag(self):
		"""Pick a stable reference date for current amounts (today, bounded by contract start/end)."""
		stichtag = getdate(today())
		if self.von:
			try:
				von = getdate(self.von)
				if von > stichtag:
					stichtag = von
			except Exception:
				pass
		if self.bis:
			try:
				bis = getdate(self.bis)
				if bis < stichtag:
					stichtag = bis
			except Exception:
				pass
		return stichtag

	def compute_status(self) -> str:
		"""Berechne den Status basierend auf Vertragsdaten."""
		return _compute_status_value(self.von, self.bis)

	def onload(self) -> None:
		"""Status beim Öffnen aktualisieren (auch bei Submitted)."""
		try:
			new_status = self.compute_status()
		except Exception:
			return
		current_status = (self.status or "").strip()
		if new_status and new_status != current_status and self.name and not self.is_new():
			try:
				self.db_set("status", new_status, update_modified=False)
			except Exception:
				# Fallback: zumindest im Response anzeigen
				pass
			self.status = new_status

	def after_insert(self) -> None:
		"""Create a Customer automatically after inserting the contract."""
		if self.kunde:
			self._sync_customer_name()
		else:
			cust_id = _build_contract_customer_docname(self)
			display_name = get_hauptmieter_display_name(self.mieter) or self.name
			customer = customer_utils.get_or_create_customer(
				cust_id,
				customer_name=display_name,
				reuse_existing=False,
				hv_display_title=_build_customer_display_title(self),
			)
			self.db_set("kunde", customer, update_modified=False)
			self.kunde = customer

		if not (self.mieterwechsel or "").strip() and _is_system_manager():
			self.add_comment(
				"Info",
				_("Direkte Mietvertrag-Anlage ohne Mieterwechsel-Prozess durch System Manager ({0}).").format(
					frappe.session.user
				),
			)

	def on_update(self) -> None:
		"""Keep the linked Customer display name aligned with the Hauptmieter."""
		if getattr(self.flags, "hv_syncing_names", False):
			return
		self.flags.hv_syncing_names = True
		try:
			self._sync_customer_name()
		finally:
			self.flags.hv_syncing_names = False

	def _sync_customer_name(self) -> str | None:
		"""Keep the authoritative Customer link stable and its display name current.

		Customer document names may already be referenced by posted accounting
		entries.  They are therefore never renamed or merged as a side effect of
		editing a contract or contact.
		"""
		display_name = (
			get_hauptmieter_display_name(self.mieter)
			or _build_customer_docname(self)
			or self.name
		)

		current = (self.kunde or "").strip()
		if not current or not frappe.db.exists("Customer", current):
			target = _build_contract_customer_docname(self)
			customer = customer_utils.get_or_create_customer(
				target,
				customer_name=display_name,
				reuse_existing=False,
				hv_display_title=_build_customer_display_title(self),
			)
			self.db_set("kunde", customer, update_modified=False)
			self.kunde = customer
			return customer

		display_title = _build_customer_display_title(self)
		current_values = frappe.db.get_value(
			"Customer", current, ["customer_name", "hv_display_title"], as_dict=True
		) or {}
		values = {}
		if current_values.get("customer_name") != display_name:
			values["customer_name"] = display_name
		if current_values.get("hv_display_title") != display_title:
			values["hv_display_title"] = display_title
		if values:
			frappe.db.set_value(
				"Customer",
				current,
				values,
				update_modified=False,
			)
		return current

	def _sync_display_title(self) -> str:
		"""Refresh the mutable title without ever changing the document ID."""
		display_title = _build_mietvertrag_display_title(self) or (self.name or "").strip()
		self.bezeichnung = display_title

		name = (self.name or "").strip()
		if not name or self.is_new() or not frappe.db.exists("Mietvertrag", name):
			return display_title

		if frappe.db.get_value("Mietvertrag", name, "bezeichnung") != display_title:
			self.db_set("bezeichnung", display_title, update_modified=False)
		return display_title

	def _validate_customer_mietvertrag_invariant(self) -> None:
		"""Enforce the bidirectional one-to-one Mietvertrag/Customer identity."""
		customer = (self.kunde or "").strip()
		wohnung = (self.wohnung or "").strip()
		# Serialise creation and reassignment checks per Customer.
		frappe.db.sql(
			"SELECT name FROM `tabCustomer` WHERE name = %s FOR UPDATE",
			(customer,),
		)
		persisted = frappe.db.sql(
			"""
			SELECT kunde, wohnung
			FROM `tabMietvertrag`
			WHERE name = %s
			FOR UPDATE
			""",
			((self.name or "").strip(),),
			as_dict=True,
		)
		if persisted:
			previous_customer = (persisted[0].get("kunde") or "").strip()
			previous_wohnung = (persisted[0].get("wohnung") or "").strip()
			if previous_customer and previous_customer != customer:
				frappe.throw(
					_(
						"Der Customer eines bestehenden Mietvertrags ist Teil seiner "
						"buchhalterischen Identität und darf nicht geändert werden."
					),
					frappe.ValidationError,
				)
			if previous_wohnung and wohnung and previous_wohnung != wohnung:
				frappe.throw(
					_(
						"Mietvertrag {0} und Customer {1} sind der Wohnung {2} zugeordnet "
						"und dürfen nicht nachträglich nach {3} verschoben werden."
					).format(self.name, label_with_id("Customer", customer), label_with_id("Wohnung", previous_wohnung), label_with_id("Wohnung", wohnung)),
					frappe.ValidationError,
				)

		if not customer:
			return

		conflicts = frappe.db.sql(
			"""
			SELECT name, wohnung
			FROM `tabMietvertrag`
			WHERE kunde = %(customer)s
			  AND name != %(current_name)s
			ORDER BY name
			LIMIT 1
			FOR UPDATE
			""",
			{
				"customer": customer,
				"current_name": (self.name or "").strip(),
			},
			as_dict=True,
		)
		if not conflicts:
			return

		conflict = conflicts[0]
		frappe.throw(
			_(
				"Customer {0} gehört bereits exklusiv zu Mietvertrag {1} und darf "
				"nicht für einen zweiten Mietvertrag verwendet werden. Bitte einen "
				"eigenen Customer erzeugen."
			).format(label_with_id("Customer", customer), conflict.get("name")),
			frappe.ValidationError,
		)

	def _validate_wohnung_contract_period(self) -> None:
		"""Serialize interval checks per flat, including API writes and future leases."""
		if not self.wohnung or not self.von or int(self.docstatus or 0) == 2:
			return
		frappe.db.sql("SELECT name FROM `tabWohnung` WHERE name = %s FOR UPDATE", (self.wohnung,))
		conflicts = frappe.db.sql(
			"""
			SELECT name, von, bis FROM `tabMietvertrag`
			WHERE wohnung = %(wohnung)s AND name != %(name)s AND docstatus < 2
			  AND von <= %(bis)s AND (bis IS NULL OR bis >= %(von)s)
			ORDER BY name LIMIT 1 FOR UPDATE
			""",
			{"wohnung": self.wohnung, "name": self.name or "", "von": getdate(self.von),
			 "bis": getdate(self.bis) if self.bis else "9999-12-31"}, as_dict=True,
		)
		if conflicts:
			frappe.throw(
				_("Der Zeitraum überschneidet sich mit Mietvertrag {0} derselben Wohnung. Bitte zuerst die Vertragszeiträume berichtigen.").format(conflicts[0].name),
				frappe.ValidationError,
			)

	def validate(self) -> None:
		"""Ensure that contacts are valid and validate 'Gesamter Zeitraum' in staffelmiete."""
		self._validate_creation_via_process()
		self._validate_customer_mietvertrag_invariant()
		self._validate_wohnung_contract_period()
		self.status = self.compute_status()
		self.immobilie = _get_wohnung_immobilie(self.wohnung)
		self.bezeichnung = _build_mietvertrag_display_title(self) or (self.name or "").strip()
		for fieldname in ("miete", "betriebskosten", "heizkosten", "untermietzuschlag", "kaution"):
			self._sort_staffel_table_by_von(fieldname)
		self._sort_betriebskostenregelungen()
		self._validate_betriebskostenregelungen()

		allowed = {row.mieter for row in self.mieter}
		for row in self.kontoverbindungen:
			if row.kontakt and row.kontakt not in allowed:
				frappe.throw(_(f"Kontakt {row.kontakt} ist kein Vertragspartner."))

		validate_contract_charges(
			self.von,
			self.bis,
			{
				kostenart: getattr(self, fieldname, None) or []
				for kostenart, fieldname in STAFFEL_FIELD_BY_KOSTENART.items()
			},
			getattr(self, "miete_teilmonate", None) or [],
		)
		for row in getattr(self, "miete_teilmonate", None) or []:
			row.kostenart = part_month_kostenart(row)
		self._sort_staffel_table_by_von("miete_teilmonate")

	def _validate_creation_via_process(self) -> None:
		mieterwechsel_name = (self.mieterwechsel or "").strip()

		# TEMPORÄR DEAKTIVIERT: Manuelle Mietvertrags-Anlage durch Hausverwalter
		# wieder erlaubt (auf Nutzerwunsch). Zum Reaktivieren der Mieterwechsel-
		# Pflicht: den nachfolgenden Block einkommentieren.
		# if is_new_doc and not mieterwechsel_name and not _is_system_manager():
		# 	frappe.throw(
		# 		_(
		# 			"Neue Mietvertraege duerfen nur ueber einen Mieterwechsel-Prozess (Mieterwechsel/Erstvermietung) angelegt werden. "
		# 			"Bitte den Prozess starten und den Vertrag darueber erzeugen."
		# 		)
		# 	)

		if not mieterwechsel_name:
			return

		# Phase 4c: Mieterwechsel ist jetzt eine Prozess Instanz mit prozess_typ-Feld
		# und domain-Daten in payload_json (statt nativen Feldern).
		import json as _json

		if not frappe.db.exists("Prozess Instanz", mieterwechsel_name):
			frappe.throw(_("Der referenzierte Mieterwechsel '{0}' existiert nicht.").format(mieterwechsel_name))

		pi = frappe.db.get_value(
			"Prozess Instanz",
			mieterwechsel_name,
			["name", "prozess_typ", "payload_json"],
			as_dict=True,
		)
		if not pi:
			frappe.throw(_("Der referenzierte Mieterwechsel '{0}' existiert nicht.").format(mieterwechsel_name))

		prozess_typ_name = (pi.get("prozess_typ") or "").strip()
		# Akzeptiere nur Prozess-Instanzen vom Typ 'mieterwechsel' (heute beide Varianten
		# Mieterwechsel + Erstvermietung leben unter diesem Typ).
		if prozess_typ_name != "mieterwechsel":
			frappe.throw(
				_("Der referenzierte Prozess '{0}' ist kein Mieterwechsel-Prozess (typ={1}).").format(
					mieterwechsel_name, prozess_typ_name
				)
			)

		try:
			payload = _json.loads(pi.get("payload_json") or "{}")
		except (ValueError, TypeError):
			payload = {}
		if not isinstance(payload, dict):
			payload = {}

		mw_wohnung = (payload.get("wohnung") or "").strip()
		if mw_wohnung != (self.wohnung or "").strip():
			frappe.throw(_("Mietvertrag und Mieterwechsel muessen auf dieselbe Wohnung verweisen."))

		einzugsdatum = payload.get("einzugsdatum")
		if self.von and einzugsdatum and getdate(self.von) != getdate(einzugsdatum):
			frappe.throw(
				_("Vertragsbeginn ({0}) muss dem Einzugsdatum des Mieterwechsels ({1}) entsprechen.").format(
					self.von, einzugsdatum
				)
			)

		linked_new = (payload.get("neuer_mietvertrag") or "").strip()
		if linked_new and linked_new != (self.name or "").strip():
			frappe.throw(
				_("Der Mieterwechsel verweist bereits auf einen anderen neuen Mietvertrag ({0}).").format(
					linked_new
				)
			)

	@property
	def aktuelle_nettokaltmiete(self) -> float:
		"""Aktueller Mietbetrag zum Vertrags-Stichtag (Legacy-Feldname)."""
		return self._staffelbetrag_am(self.miete, self._bruttomiete_stichtag())

	@property
	def aktuelle_betriebskostenregelung(self) -> str:
		return get_bk_regelung_from_rows(
			getattr(self, "betriebskostenregelungen", None) or [],
			self._bruttomiete_stichtag(),
		)

	@property
	def aktuelle_betriebskosten(self) -> float:
		"""Aktuelle Betriebskosten zum Vertrags-Stichtag."""
		if self.aktuelle_betriebskostenregelung != BK_REGELUNG_VORAUSZAHLUNG:
			return 0.0
		return self._staffelbetrag_am(self.betriebskosten, self._bruttomiete_stichtag())

	@property
	def aktuelle_heizkosten(self) -> float:
		"""Aktuelle Heizkosten zum Vertrags-Stichtag."""
		return self._staffelbetrag_am(self.heizkosten, self._bruttomiete_stichtag())

	@property
	def bruttomiete(self) -> float:
		"""Aktuelle Bruttomiete (Nettokaltmiete + BK + HK + Untermietzuschlag)."""
		stichtag = self._bruttomiete_stichtag()
		return float(
			(self._staffelbetrag_am(self.miete, stichtag) or 0.0)
			+ (self.aktuelle_betriebskosten or 0.0)
			+ (self._staffelbetrag_am(self.heizkosten, stichtag) or 0.0)
			+ (self._staffelbetrag_am(self.untermietzuschlag, stichtag) or 0.0)
		)

	@property
	def hauptmieter_name(self) -> str:
		"""Anzeigename aller Hauptmieter aus ``mieter[]`` (Vertragspartner →
		Contact, Rolle = Hauptmieter). Mehrere → Komma-getrennt.

		Pfad-Vorlage: ``{{ objekt.hauptmieter_name }}``.
		"""
		return get_hauptmieter_display_name(self.mieter) or ""

	@property
	def vorauszahlung_slots(self) -> list:
		"""Aktive Festbetrag-Vorauszahlungen zum heutigen Datum, sortiert nach
		``idx``. Werte als formatierte EUR-Strings (z.B. „1.234,56 €").

		1-basierte Indizierung — ``vorauszahlung_slots[1]`` ist der erste
		Slot (Slot 0 ist None-Padding). Nicht belegte Slots geben einen leeren
		String zurück, damit Vorlagen mit ``{{ objekt.vorauszahlung_slots[3] }}``
		nicht im Strict-Mode crashen, wenn der Mietvertrag nur 2 Slots hat.

		Pfad-Vorlage: ``{{ objekt.vorauszahlung_slots[1] }}``.
		"""
		from frappe.utils import fmt_money

		rows = list(self.get("festbetraege") or [])
		valid: list = []
		if rows:
			ref_date = getdate(today())
			for r in rows:
				vd = getdate(r.gueltig_von) if r.gueltig_von else None
				bd = getdate(r.gueltig_bis) if r.gueltig_bis else None
				if vd and vd > ref_date:
					continue
				if bd and bd < ref_date:
					continue
				valid.append(r)
			valid.sort(key=lambda r: int(getattr(r, "idx", 0) or 0))

		# 1-basiert: Slot 0 ist None-Padding, danach mind. 4 Slots als leere
		# Strings vorhalten, damit Vorlagen-Pfade auf nicht belegte Slots
		# nicht in Strict-Mode crashen (None würde via _strict_finalize werfen).
		formatted = [fmt_money(float(r.betrag or 0), currency="EUR") for r in valid]
		return [None] + formatted + [""] * max(0, 4 - len(formatted))

	@property
	def miete_pro_qm(self) -> float | None:
		"""Aktuelle Nettokaltmiete pro Quadratmeter."""
		if not self.wohnung:
			return None

		flaeche = frappe.db.get_value(
			"Wohnungszustand",
			{"wohnung": self.wohnung, "ab": ("<=", today())},
			"größe",
			order_by="ab desc",
		)
		miete = frappe.db.get_value(
			"Staffelmiete",
			{
				"parent": self.name,
				"parenttype": "Mietvertrag",
				"parentfield": "miete",
				"von": ("<=", today()),
			},
			"miete",
			order_by="von desc",
		)
		if flaeche and miete:
			try:
				return round(float(miete) / float(flaeche), 2)
			except Exception:
				return None
		return None

	def get_trennstreifen_context(self) -> dict:
		"""Render-Context für das Trennstreifen Print Format."""
		from hausverwaltung.hausverwaltung.utils import trennstreifen as ts
		from hausverwaltung.hausverwaltung.utils.mieter_name import get_hauptmieter_contacts

		hauptmieter = get_hauptmieter_display_name(self.mieter)
		contacts = get_hauptmieter_contacts(self.mieter)
		kontakte = ts.get_contact_kontakte(contacts[0]) if contacts else {}

		wohnung_info = ts.get_wohnung_adresse(self.wohnung)
		vormieter_info = ts.get_vormieter_info(self.wohnung, self.von, exclude=self.name)
		qr_url = ts.get_mietvertrag_qr_url(self.name)

		return {
			"hauptmieter": hauptmieter,
			"wohnung_id": wohnung_info["id"],
			"wohnung_adresse": wohnung_info["adresse"],
			"wohnung_gebaeudeteil": wohnung_info["gebaeudeteil"],
			"wohnung_lage": wohnung_info["lage"],
			"von": self.von,
			"bis": self.bis,
			"telefon": kontakte.get("telefon", ""),
			"mobil": kontakte.get("mobil", ""),
			"email": kontakte.get("email", ""),
			"vormieter": vormieter_info["name"],
			"vormieter_zeitraum": vormieter_info["zeitraum"],
			"nachmieter": ts.get_nachmieter_display_name(
				self.wohnung, self.von, exclude=self.name
			),
			"qr_data_url": ts.make_qr_data_url(qr_url),
		}

def _build_mietvertrag_display_title(doc: object) -> str:
	"""Build a readable, mutable title while keeping ``doc.name`` stable."""
	wohnung_name = (getattr(doc, "wohnung", None) or "").strip()
	if not wohnung_name:
		return (getattr(doc, "name", None) or "").strip()

	wohnung = frappe.db.get_value(
		"Wohnung",
		wohnung_name,
		["immobilie", "gebaeudeteil", "name__lage_in_der_immobilie"],
		as_dict=True,
	) or {}
	immobilie_name = (
		(wohnung.get("immobilie") or "").strip()
		or (getattr(doc, "immobilie", None) or "").strip()
	)
	immobilie = (
		frappe.db.get_value(
			"Immobilie",
			immobilie_name,
			["adresse", "adresse_titel", "bezeichnung", "objekt", "name"],
			as_dict=True,
		)
		if immobilie_name
		else {}
	) or {}
	adresse = (immobilie.get("adresse") or "").strip()
	strasse = (
		frappe.db.get_value("Address", adresse, "address_line1")
		if adresse
		else ""
	) or ""

	objekt = _clean_display_part(
		_clean_address_part(strasse)
		or immobilie.get("adresse_titel")
		or immobilie.get("bezeichnung")
		or immobilie.get("objekt")
		or immobilie.get("name")
		or wohnung_name
	)
	gebaeudeteil = _clean_display_part(
		_normalize_gebaeudeteil(
			(wohnung.get("gebaeudeteil") or "").strip()
			or (wohnung.get("name__lage_in_der_immobilie") or "").strip()
		)
	)
	lage = _clean_display_part(
		_lage_ohne_gebaeudeteil((wohnung.get("name__lage_in_der_immobilie") or "").strip())
	)

	parts = []
	for part in (objekt, gebaeudeteil, lage):
		if part and part.casefold() not in {existing.casefold() for existing in parts}:
			parts.append(part)

	von = getattr(doc, "von", None)
	if von:
		try:
			parts.append(f"seit {getdate(von).strftime('%d.%m.%Y')}")
		except Exception:
			parts.append(f"seit {_clean_display_part(str(von))}")

	title = " · ".join(parts) or wohnung_name
	hauptmieter = _clean_display_part(
		get_hauptmieter_display_name(getattr(doc, "mieter", None)) or ""
	)
	if hauptmieter:
		title = f"{title} — {hauptmieter}"
	return title[:240]


def _clean_display_part(value: str | None) -> str:
	"""Collapse whitespace and line breaks in human-readable title parts."""
	return re.sub(r"\s+", " ", (value or "").strip())


def _clean_address_part(value: str | None) -> str:
	"""Also repair missing whitespace between a street name and house number."""
	cleaned = _clean_display_part(value)
	return re.sub(r"(?<=[A-Za-zÄÖÜäöüß.])(?=\d)", " ", cleaned)


def _build_customer_docname(doc: object) -> str:
	last_names = get_hauptmieter_last_names(getattr(doc, "mieter", None))
	nachname = ", ".join(last_names) or (getattr(doc, "name", None) or "")
	wohn = (getattr(doc, "wohnung", None) or "").strip()
	nm = (nachname or "").strip()
	if wohn and nm:
		return f"{nm} - {wohn}"
	if wohn:
		return wohn
	if nm:
		return nm
	return ""


def _build_customer_display_title(doc: object) -> str:
	"""Disambiguate a Debitor by its contract without changing its billing name."""
	return _build_mietvertrag_display_title(doc)


def _build_contract_customer_docname(doc: object) -> str:
	return customer_utils.build_contract_customer_id(
		_build_customer_docname(doc),
		(getattr(doc, "name", None) or "").strip(),
	)


def _compute_status_value(von: object, bis: object) -> str:
	current = getdate(today())
	if von:
		try:
			start = getdate(von)
			if start > current:
				return "Zukunft"
		except Exception:
			pass

	if bis:
		try:
			end = getdate(bis)
			if end < current:
				return "Vergangenheit"
		except Exception:
			pass

	return "Läuft"


def _get_wohnung_immobilie(wohnung: str | None) -> str | None:
	if not wohnung:
		return None
	return frappe.db.get_value("Wohnung", wohnung, "immobilie")


def _reconcile_statuses(rows: list[dict], *, has_immobilie_column: bool) -> int:
	updated = 0
	for row in rows:
		values = {}
		new_status = _compute_status_value(row.get("von"), row.get("bis"))
		current_status = (row.get("status") or "").strip()
		if new_status and new_status != current_status:
			values["status"] = new_status
		if has_immobilie_column:
			immobilie = _get_wohnung_immobilie(row.get("wohnung"))
			if (immobilie or "") != (row.get("immobilie") or ""):
				values["immobilie"] = immobilie
		if values:
			frappe.db.set_value("Mietvertrag", row["name"], values, update_modified=False)
			updated += 1
	return updated


def reconcile_statuses_scheduled() -> dict:
	"""Nightly global status & property link reconciliation for all non-cancelled contracts."""
	has_immobilie_column = frappe.db.has_column("Mietvertrag", "immobilie")
	fields = ["name", "wohnung", "von", "bis", "status", "docstatus"]
	if has_immobilie_column:
		fields.append("immobilie")
	rows = frappe.get_all(
		"Mietvertrag",
		fields=fields,
		filters={"docstatus": ["!=", 2]},
		limit=0,
	)
	return {"updated": _reconcile_statuses(rows, has_immobilie_column=has_immobilie_column)}


@frappe.whitelist()
def update_statuses_for_list() -> dict:
	frappe.only_for(("System Manager", "Hausverwalter"))
	frappe.has_permission("Mietvertrag", "write", throw=True)
	has_immobilie_column = frappe.db.has_column("Mietvertrag", "immobilie")
	fields = ["name", "wohnung", "von", "bis", "status", "docstatus"]
	if has_immobilie_column:
		fields.append("immobilie")
	rows = frappe.get_list(
		"Mietvertrag",
		fields=fields,
		filters={"docstatus": ["!=", 2]},
		limit=0,
	)
	writable_rows = [
		row for row in rows if frappe.has_permission("Mietvertrag", "write", doc=row["name"])
	]
	return {"updated": _reconcile_statuses(writable_rows, has_immobilie_column=has_immobilie_column)}


def sync_names_for_contact(doc, method: str | None = None) -> None:
	"""Refresh mutable titles for contracts/Customers linked to a Contact."""
	_ = method
	contact = (getattr(doc, "name", None) or "").strip()
	if not contact:
		return

	rows = frappe.get_all(
		"Vertragspartner",
		filters={
			"parenttype": "Mietvertrag",
			"mieter": contact,
		},
		fields=["parent"],
		limit=0,
	)
	for row in rows:
		parent = (row.get("parent") or "").strip()
		if not parent or not frappe.db.exists("Mietvertrag", parent):
			continue
		try:
			mv = frappe.get_doc("Mietvertrag", parent)
			mv._sync_customer_name()
			mv._sync_display_title()
		except Exception:
			frappe.log_error(
				title="Mietvertrag Anzeige-Sync fehlgeschlagen",
				message=frappe.get_traceback(),
			)


@frappe.whitelist()
def get_mietvertrag_paperless_link(mietvertrag: str) -> str | None:
	"""Return a Paperless NGX URL for this Mietvertrag (contract-specific tag + Wohnungstag)."""
	if not mietvertrag:
		frappe.throw(_("Parameter 'mietvertrag' fehlt."))

	conf = getattr(frappe, "conf", {}) or {}
	config = PaperlessConfig.from_conf()

	link_base_url = (
		conf.get("paperless_ngx_public_url")
		or conf.get("paperless_ngx_url")
		or (config.url if config else "")
		or ""
	).rstrip("/")
	if not link_base_url:
		frappe.throw(_("Paperless NGX ist nicht konfiguriert (paperless_ngx_public_url oder paperless_ngx_url)."))

	mv = frappe.db.get_value("Mietvertrag", mietvertrag, ["wohnung", "von", "name"], as_dict=True)
	if not mv:
		frappe.throw(_("Mietvertrag '{0}' wurde nicht gefunden.").format(label_with_id("Mietvertrag", mietvertrag)))
	if not mv.wohnung:
		frappe.throw(_("Dem Mietvertrag ist keine Wohnung zugeordnet."))

	has_paperless_column = frappe.db.has_column("Wohnung", "paperless_tag")
	whg_fields = ["immobilie", "name__lage_in_der_immobilie", "name"]
	if has_paperless_column:
		whg_fields.insert(0, "paperless_tag")
	wohnung = frappe.db.get_value("Wohnung", mv.wohnung, whg_fields, as_dict=True)
	if not wohnung:
		frappe.throw(_("Wohnung '{0}' wurde nicht gefunden.").format(label_with_id("Wohnung", mv.wohnung)))

	if not config:
		frappe.throw(_("Paperless NGX ist nicht vollständig konfiguriert (URL + Token) – Tag konnte nicht abgefragt oder angelegt werden."))

	wohnung_tag = (wohnung.get("paperless_tag") or "").strip() if has_paperless_column else ""
	if not wohnung_tag:
		wohnung_tag = _build_wohnung_paperless_tag_name(
			wohnung.get("immobilie"),
			wohnung.get("name__lage_in_der_immobilie"),
			wohnung.get("name"),
		)
		_ensure_paperless_tag(config, wohnung_tag)

	parent_tag_id = _ensure_paperless_tag(config, "Mietvertrag")
	mietvertrag_tag = _build_mietvertrag_tag_name(
		wohnung.get("immobilie"),
		wohnung.get("name__lage_in_der_immobilie"),
		wohnung.get("name"),
		mv.get("von"),
		mv.get("name"),
	)
	_ensure_paperless_tag(config, mietvertrag_tag, parent_tag_id=parent_tag_id)

	query_parts = [f'tag:"{mietvertrag_tag}"']
	if wohnung_tag:
		query_parts.append(f'tag:"{wohnung_tag}"')
	query = " AND ".join(query_parts)
	return f"{link_base_url}/documents/?{urlencode({'query': query})}"


def _build_mietvertrag_tag_name(
	immobilie: str | None, lage: str | None, wohnung_name: str | None, von: str | None, vertrag_name: str | None
) -> str:
	"""Compose a Paperless tag for a Mietvertrag based on Immobilie path, Wohnung and Vertragsbeginn/Name."""
	base = _build_wohnung_paperless_tag_name(immobilie, lage, wohnung_name)
	von_str = ""
	if von:
		try:
			# Handle date/datetime objects
			von_str = getattr(von, "isoformat", lambda: str(von))()
		except Exception:
			von_str = str(von)
	suffix = (von_str or "").strip() or (vertrag_name or "").strip()
	if base and suffix:
		return f"{base} - Mietvertrag {suffix}"
	if base:
		return f"{base} - Mietvertrag"
	return f"Mietvertrag {suffix}" if suffix else "Mietvertrag"


def _normalize_gebaeudeteil(value: str | None) -> str:
	"""Map inputs like 'Vorderhaus' to 'VH' (also supports 'HH'/'SF')."""
	from hausverwaltung.hausverwaltung.utils.gebaeudeteil import normalize_gebaeudeteil_to_standard

	raw = (value or "").strip()
	if not raw:
		return ""

	# Prefer first part (comma format) and fall back to prefix token.
	head = raw.split(",", 1)[0].strip()
	first_token = head.split(None, 1)[0].strip() if head else ""
	return normalize_gebaeudeteil_to_standard(first_token) or normalize_gebaeudeteil_to_standard(head) or ""


def _lage_ohne_gebaeudeteil(lage: str | None) -> str:
	"""Return 'EG links' from 'Vorderhaus, EG links' (fallback to original)."""
	from hausverwaltung.hausverwaltung.utils.gebaeudeteil import split_lage_gebaeudeteil

	s = (lage or "").strip()
	if not s:
		return ""

	teil, rest = split_lage_gebaeudeteil(s)
	if teil and rest:
		return rest
	if "," in s:
		tail = s.split(",", 1)[1].strip()
		return tail or s
	return s


def _is_system_manager() -> bool:
	roles = set(frappe.get_roles(frappe.session.user) or [])
	return "System Manager" in roles
