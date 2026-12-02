app_name = "hausverwaltung"
app_title = "Hausverwaltung"
app_publisher = "janis"
app_description = "test"
app_email = ""
app_license = "mit"

# Apps
# ------------------

# Phase 8 Stufe 1a: Process Engine ist eigenstaendige App. Frappe liest
# required_apps aus hooks.py (NICHT aus pyproject.toml).
required_apps = ["process_engine", "mail_merge"]

# Optional FAC integration; importing hooks never requires FAC to be installed.
from hausverwaltung.hausverwaltung.agent_tools.fac_contract import FAC_TOOL_HOOKS

assistant_tools = FAC_TOOL_HOOKS

app_logo_url = "/assets/hausverwaltung/icons/desktop_icons/solid/hausverwaltung.svg"
app_home = "/desk/hausverwaltung"
add_to_apps_screen = [
	{
		"name": app_name,
		"logo": app_logo_url,
		"title": app_title,
		"route": app_home,
		"sequence_id": 2,
	}
]

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
app_include_css = [
	"/assets/hausverwaltung/css/hv-tokens.css",
	"/assets/hausverwaltung/css/hv-components.css",
	"/assets/hausverwaltung/css/hv-bridge.css",
]
app_include_js = [
	"/assets/hausverwaltung/js/link_title_hook.js",
	"/assets/hausverwaltung/js/ui_helpers.js",
	"/assets/hausverwaltung/js/payment_reconciliation_shortcut.js",
	"/assets/hausverwaltung/js/role_based_field_visibility.js",
	"/assets/hausverwaltung/js/sales_invoice_writeoff.js",
	"/assets/hausverwaltung/js/buchen_cockpit.js",
	"/assets/hausverwaltung/js/buchungs_inbox.js",
	"/assets/hausverwaltung/js/immobilie_report_filter.js",
	"/assets/hausverwaltung/js/date_range_presets.js",
	"/assets/hausverwaltung/js/hausverwaltung_sidebar_state.js",
	# Phase 8 Stufe 1a: process_triggers.js wird ueber process_engine/hooks.py
	# eingebunden (siehe app_include_js dort) — required_apps stellt sicher,
	# dass process_engine vor hausverwaltung geladen wird.
]

# Phase 8 Stufe 1a: boot_session-Hook lebt jetzt in process_engine/hooks.py.
# Phase 8 Stufe 2: process_engine_runtimes wandert nach hausverwaltung_peters
# (Mieterwechsel-Definition lebt jetzt dort).

# Phase 8 Review-Fixes 3: Email-Workflow-Dispatcher. Loest den verbleibenden
# harten orchestrator → email_workflow-Import in process_engine auf.
process_engine_workflow_dispatchers = [
	"hausverwaltung.hausverwaltung.integrations.temporal.workflow_dispatchers.get_email_workflow_dispatcher",
]

# Phase 8 Review-Fixes 3: Paperless-Export-Handler. Loest den harten
# paperless-Import in process_engine.task_registry auf.
process_engine_paperless_export_handler = [
	"hausverwaltung.hausverwaltung.integrations.paperless.export_attachment_to_paperless",
]

# include js, css files in header of web template
# web_include_css = "/assets/hausverwaltung/css/hausverwaltung.css"
# web_include_js = "/assets/hausverwaltung/js/hausverwaltung.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "hausverwaltung/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
doctype_js = {
	"Account": "public/js/account.js",
	"Bank Account": "public/js/bank_account.js",
	"Bank Reconciliation Tool": "public/js/bank_reconciliation_tool.js",
	"Communication": "public/js/communication.js",
	"Customer": "public/js/customer.js",
	"Dunning": "public/js/dunning.js",
	"Immobilie": "hausverwaltung/doctype/immobilie/immobilie.js",
	"Issue": "public/js/issue.js",
	"Journal Entry": "public/js/journal_entry.js",
	"Payment Entry": "public/js/payment_entry.js",
	# Phase 8 Stufe 1a: Prozess-DocType-JS lebt jetzt in process_engine/hooks.py.
	"Prozess Instanz": "public/js/wohnungsabnahme_prozess.js",
	"Purchase Invoice": "public/js/purchase_invoice.js",
	"Sales Invoice": "public/js/sales_invoice.js",
	"Supplier": "public/js/supplier.js",
}
doctype_list_js = {
	"Issue": "public/js/issue_list.js",
	"Sales Invoice": "public/js/sales_invoice_list.js",
	"Mietvertrag": "hausverwaltung/doctype/mietvertrag/mietvertrag_list.js",
	"Hausverwaltung Problem": "hausverwaltung/doctype/hausverwaltung_problem/hausverwaltung_problem_list.js",
}
doctype_tree_js = {
	"Account": "public/js/account_tree.js",
}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
# app_include_icons = "hausverwaltung/public/icons.svg"

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
# 	"Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# Installation
# ------------

# before_install = "hausverwaltung.install.before_install"
after_install = [
	"hausverwaltung.hausverwaltung.wohnungsschaden.setup.sync_fields",
	"hausverwaltung.install.after_install",
	"hausverwaltung.hausverwaltung.utils.document_naming.seed_document_series",
]
after_migrate = [
	"hausverwaltung.hausverwaltung.wohnungsschaden.setup.sync_fields",
	"hausverwaltung.install.sync_hausverwalter_permissions",
	"hausverwaltung.install.ensure_desk_custom_permissions",
	"hausverwaltung.install.ensure_hausverwalter_extra_permissions",
	"hausverwaltung.install.ensure_anlagenkategorien",
	"hausverwaltung.install.ensure_wartungsmassnahmenarten",
	"hausverwaltung.install.ensure_hausverwalter_blocked_modules",
	"hausverwaltung.install.ensure_hausverwaltung_workspace_layout",
	"hausverwaltung.install.ensure_hausverwaltung_sidebar",
	"hausverwaltung.install.ensure_hausverwalter_workspace_visibility",
	"hausverwaltung.install.ensure_hausverwalter_desktop_icon_visibility",
	"hausverwaltung.install.ensure_hausverwalter_report_roles",
	"hausverwaltung.install.ensure_serienbrief_page_modules",
	"hausverwaltung.install.ensure_dunning_serienbrief_link_fields",
	"hausverwaltung.install.ensure_dunning_fee_invoice_fields",
	"hausverwaltung.install.ensure_hv_dunning_print_format",
	"hausverwaltung.install.ensure_zahlungshistorie_baustein",
	"hausverwaltung.install.ensure_mieter_anrede_vorname_nachname_baustein",
	"hausverwaltung.install.ensure_euer_print_format",
	"hausverwaltung.install.ensure_euer_print_format_default",
	"hausverwaltung.install.ensure_sales_invoice_written_off_status",
	"hausverwaltung.install.ensure_tax_features_disabled",
	"hausverwaltung.install.ensure_eingabequelle_fields",
	"hausverwaltung.install.ensure_contact_phone_dienstlich_field",
	"hausverwaltung.install.ensure_auto_repeat_for_purchase_invoice",
	"hausverwaltung.install.ensure_mietabrechnung_id_backfilled",
	"hausverwaltung.install.ensure_sollstellung_titel_backfilled",
	"hausverwaltung.hausverwaltung.utils.bank_account_naming.sync_all_immobilie_bank_account_names",
	"hausverwaltung.install.ensure_hv_serienbrief_bausteine",
]
# NOTE: We intentionally do not run bootstrap on every migrate.
# If you ever need to re-apply defaults on an existing site, run `./bootstrap_site.sh`.

# Uninstallation
# ------------

# before_uninstall = "hausverwaltung.uninstall.before_uninstall"
# after_uninstall = "hausverwaltung.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "hausverwaltung.utils.before_app_install"
# after_app_install = "hausverwaltung.utils.after_app_install"

# Integration Cleanup
# -------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "hausverwaltung.utils.before_app_uninstall"
# after_app_uninstall = "hausverwaltung.utils.after_app_uninstall"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "hausverwaltung.notifications.get_notification_config"

# Permissions
# -----------
# Permissions evaluated in scripted ways

# permission_query_conditions = {
# 	"Event": "frappe.desk.doctype.event.event.get_permission_query_conditions",
# }
#
# has_permission = {
# 	"Event": "frappe.desk.doctype.event.event.has_permission",
# }

# DocType Class
# ---------------
# Override standard doctype classes

extend_doctype_class = {
	"Issue": ["hausverwaltung.hausverwaltung.wohnungsschaden.issue.IssueMixin"],
	"File": [
		"hausverwaltung.hausverwaltung.wohnungsschaden.permissions.FileMixin",
		"hausverwaltung.hausverwaltung.overrides.file.HeizkostenRuecklaufFileMixin",
		"hausverwaltung.hausverwaltung.services.receipt_batch.ReceiptFileMixin",
	],
	"Web Form": ["hausverwaltung.hausverwaltung.wohnungsschaden.permissions.WebFormMixin"],
	"Company": ["hausverwaltung.hausverwaltung.overrides.company.CompanyDepartmentRootMixin"],
}

override_doctype_class = {
	"Email Queue": "hausverwaltung.hausverwaltung.overrides.email_queue.DunningAwareEmailQueue",
	"Dunning": "hausverwaltung.hausverwaltung.overrides.dunning.CustomDunning",
	"Payment Entry": "hausverwaltung.hausverwaltung.overrides.payment_entry.CustomPaymentEntry",
	"Journal Entry": "hausverwaltung.hausverwaltung.overrides.journal_entry.CustomJournalEntry",
	"Sales Invoice": "hausverwaltung.hausverwaltung.overrides.sales_invoice.CustomSalesInvoice",
	# composite Properties (plz_ort / adresse) für Serienbrief-Pfade
	"Address": "hausverwaltung.hausverwaltung.overrides.address.Address",
	# briefanschrift-Property mit Wohnung-Fallback (Mieter ohne eigene Adresse)
	"Customer": "hausverwaltung.hausverwaltung.overrides.customer.Customer",
}

# Document Events
# ---------------
# Hook on document methods and events

doc_events = {
	"Bank Account": {
		"before_naming": "hausverwaltung.hausverwaltung.utils.bank_account_naming.set_immobilie_bank_account_name",
		"before_validate": "hausverwaltung.hausverwaltung.utils.bank_account_naming.set_immobilie_bank_account_name",
		"on_update": "hausverwaltung.hausverwaltung.utils.bank_account_naming.rename_bank_account_after_save",
	},
	"Communication": {
		"after_insert": "hausverwaltung.hausverwaltung.integrations.paperless.enqueue_paperless_export",
		"validate": "hausverwaltung.hausverwaltung.wohnungsschaden.permissions.validate_communication",
	},
	"DocShare": {
		"validate": "hausverwaltung.hausverwaltung.wohnungsschaden.permissions.validate_share",
	},
	"Issue": {
		"validate": "hausverwaltung.hausverwaltung.wohnungsschaden.issue.validate_issue",
		"on_trash": "hausverwaltung.hausverwaltung.wohnungsschaden.issue.check_issue_delete",
	},
	"Contact": {
		"on_update": "hausverwaltung.hausverwaltung.doctype.mietvertrag.mietvertrag.sync_names_for_contact",
	},
	"Mietvertrag": {
		"after_insert": "hausverwaltung.hausverwaltung.doctype.wohnung.wohnung.update_wohnung_status_from_mietvertrag",
		"on_update": "hausverwaltung.hausverwaltung.doctype.wohnung.wohnung.update_wohnung_status_from_mietvertrag",
		"on_submit": "hausverwaltung.hausverwaltung.doctype.wohnung.wohnung.update_wohnung_status_from_mietvertrag",
		"on_cancel": "hausverwaltung.hausverwaltung.doctype.wohnung.wohnung.update_wohnung_status_from_mietvertrag",
		"on_trash": "hausverwaltung.hausverwaltung.doctype.wohnung.wohnung.update_wohnung_status_from_mietvertrag",
	},
	"Immobilie": {
		"on_update": "hausverwaltung.hausverwaltung.utils.bank_account_naming.sync_bank_account_names_for_immobilie",
	},
	"Wohnungszustand": {
		"after_insert": "hausverwaltung.hausverwaltung.doctype.wohnung.wohnung.update_wohnung_status_from_zustand",
		"on_update": "hausverwaltung.hausverwaltung.doctype.wohnung.wohnung.update_wohnung_status_from_zustand",
		"on_submit": "hausverwaltung.hausverwaltung.doctype.wohnung.wohnung.update_wohnung_status_from_zustand",
		"on_cancel": "hausverwaltung.hausverwaltung.doctype.wohnung.wohnung.update_wohnung_status_from_zustand",
		"on_trash": "hausverwaltung.hausverwaltung.doctype.wohnung.wohnung.update_wohnung_status_from_zustand",
	},
	"Dunning": {
		"before_validate": "hausverwaltung.hausverwaltung.utils.dunning_creation.resolve_legacy_dunning_before_validate",
		"validate": "hausverwaltung.hausverwaltung.doctype.dunning.validate_dunning",
		"before_submit": [
			"hausverwaltung.hausverwaltung.utils.dunning_creation.validate_dunning_before_submit",
			"hausverwaltung.hausverwaltung.doctype.dunning.validate_dunning_fee_booking_before_submit",
		],
		"before_cancel": [
			"hausverwaltung.hausverwaltung.page.mahnung_workflow.mahnung_workflow.validate_dunning_dispatch_can_cancel",
			"hausverwaltung.hausverwaltung.doctype.dunning.validate_dunning_fee_invoice_can_cancel",
		],
		"on_submit": "hausverwaltung.hausverwaltung.doctype.dunning.create_dunning_fee_invoice",
		"on_cancel": "hausverwaltung.hausverwaltung.doctype.dunning.cancel_dunning_fee_invoice",
		"on_trash": "hausverwaltung.hausverwaltung.doctype.hv_dunning_dispatch.hv_dunning_dispatch.delete_dispatch",
	},
	"Dunning Type": {
		"validate": "hausverwaltung.hausverwaltung.doctype.dunning.validate_dunning_type_serienbrief_werte",
	},
	"Sales Invoice": {
		"before_cancel": "hausverwaltung.hausverwaltung.doctype.dunning.prevent_direct_cancel_of_dunning_fee_invoice",
	},
	"Purchase Invoice": {
		"validate": "hausverwaltung.hausverwaltung.overrides.purchase_invoice.default_wertstellungsdatum_from_due_date",
		"before_save": "hausverwaltung.hausverwaltung.overrides.purchase_invoice.default_wertstellungsdatum_from_due_date",
		"before_submit": "hausverwaltung.hausverwaltung.overrides.purchase_invoice.default_wertstellungsdatum_from_due_date",
		# Auto Repeat setzt nur Pflicht-Date-Felder. bill_date, due_date und
		# custom_wertstellungsdatum müssen wir manuell mit dem Schedule
		# mitziehen.
		"on_recurring": "hausverwaltung.hausverwaltung.overrides.purchase_invoice_recurring.shift_dates_for_recurring",
		# Buchungs-Vorschlag synchron halten:
		# - on_cancel: stornierte PI → Vorschlag zurück auf Ready (taucht wieder in der Inbox auf)
		# - on_submit: Amendment → Vorschlag von alter (stornierter) PI auf neue relinken
		"on_submit": "hausverwaltung.hausverwaltung.services.bulk_extraction.on_purchase_invoice_submit",
		"on_cancel": [
			"hausverwaltung.hausverwaltung.services.bulk_extraction.on_purchase_invoice_cancel",
			"hausverwaltung.hausverwaltung.doctype.zahlungsplan.zahlungsplan.on_purchase_invoice_cancel",
		],
	},
	"Payment Entry": {
		"on_submit": "hausverwaltung.hausverwaltung.doctype.versicherungsfall.versicherungsfall.sync_insurance_voucher",
		"validate": "hausverwaltung.hausverwaltung.doctype.dunning.validate_payment_entry_not_against_fee_dunning",
		"on_cancel": [
			"hausverwaltung.hausverwaltung.doctype.versicherungsfall.versicherungsfall.sync_insurance_voucher",
			"hausverwaltung.hausverwaltung.doctype.bankauszug_import.bankauszug_import.on_payment_entry_cancel",
			"hausverwaltung.hausverwaltung.doctype.zahlungsplan.zahlungsplan.on_payment_entry_cancel",
		],
	},
	"Account": {
		# Bei jedem neuen Blatt-Konto unter "Nicht Umlagefähig" automatisch
		# eine Kostenart-Eintrag mit Default-Artikel anlegen.
		"after_insert": "hausverwaltung.hausverwaltung.utils.kostenart_konto.auto_create_kostenart_on_account_insert",
	},
	"Journal Entry": {
		"on_submit": "hausverwaltung.hausverwaltung.doctype.versicherungsfall.versicherungsfall.sync_insurance_voucher",
		"validate": "hausverwaltung.hausverwaltung.overrides.journal_entry.default_wertstellungsdatum_from_posting_date",
		"before_save": [
			"hausverwaltung.hausverwaltung.overrides.journal_entry.default_wertstellungsdatum_from_posting_date",
			"hausverwaltung.hausverwaltung.utils.sales_invoice_writeoff.protect_hv_writeoff_draft_ownership",
		],
		"before_submit": [
			"hausverwaltung.hausverwaltung.doctype.versicherungsfall.versicherungsfall.validate_insurance_journal",
			"hausverwaltung.hausverwaltung.overrides.journal_entry.default_wertstellungsdatum_from_posting_date",
			"hausverwaltung.hausverwaltung.overrides.journal_entry.validate_mietvertrag_journal_entry_identity",
			"hausverwaltung.hausverwaltung.utils.sales_invoice_writeoff.validate_hv_writeoff_journal_entry_before_submit",
		],
		"before_cancel": [
			"hausverwaltung.hausverwaltung.utils.insurance_receivables.prevent_claim_cancel",
			"hausverwaltung.hausverwaltung.doctype.zahlungsplan.zahlungsplan.prevent_historical_journal_entry_cancel_with_active_invoice",
		],
		# Bei Storno eines Journal Entry, der zu einer Kreditrate gehört:
		# Rate zurücksetzen + Bank-Transaction-Reconciliation entkoppeln.
		"on_cancel": [
			"hausverwaltung.hausverwaltung.doctype.versicherungsfall.versicherungsfall.sync_insurance_voucher",
			"hausverwaltung.hausverwaltung.doctype.kreditvertrag.kreditvertrag.on_journal_entry_cancel",
			"hausverwaltung.proposals.receipt_action.on_settlement_cancel",
			"hausverwaltung.hausverwaltung.doctype.bankauszug_import.bankauszug_import.on_journal_entry_cancel",
			"hausverwaltung.hausverwaltung.doctype.zahlungsplan.zahlungsplan.on_historical_journal_entry_cancel",
		],
	},
}

# Titles are refreshed from structured fields without changing document IDs.
from hausverwaltung.hausverwaltung.utils.document_titles import TITLE_DOCTYPES as _TITLE_DOCTYPES

for _doctype in _TITLE_DOCTYPES:
	_events = doc_events.setdefault(_doctype, {})
	for _event in ("before_save", "before_update_after_submit"):
		_events[_event] = "hausverwaltung.hausverwaltung.utils.document_titles.set_document_title"

for _doctype in (
	"Wohnungszustand", "Zaehler Zuordnung", "Mietvertragsbuilder", "Betriebskosten rechnung",
	"Hausverwaltung Problem", "Einnahmen Ueberschuss Rechnung",
):
	doc_events.setdefault(_doctype, {})["autoname"] = (
		"hausverwaltung.hausverwaltung.utils.document_naming.set_document_name"
	)

# Preserve existing handlers; dependency refresh writes only display fields.
for _doctype in ("Address", "Immobilie", "Wohnung", "Zaehler", "Customer", "Contact", "Mietvertrag"):
	for _event in ("on_update", "on_update_after_submit"):
		_events = doc_events.setdefault(_doctype, {})
		_existing = _events.get(_event, [])
		_events[_event] = ([_existing] if isinstance(_existing, str) else list(_existing)) + [
			"hausverwaltung.hausverwaltung.utils.document_title_sync.refresh_dependent_titles"
		]

# Scheduled Tasks
# ---------------

scheduler_events = {
	"monthly_long": [
		"hausverwaltung.hausverwaltung.services.automatic_rent.schedule_monthly_rent",
	],
	"hourly": [
		"hausverwaltung.hausverwaltung.integrations.paperless.retry_failed_exports"
	],
	"cron": {
		"* * * * *": [
			"hausverwaltung.hausverwaltung.services.receipt_batch.deliver_jobs",
			"hausverwaltung.proposals.bank_dispatch.deliver_jobs",
		],
		"*/5 * * * *": [
			"hausverwaltung.hausverwaltung.agent_tools.email_api.sync_stalwart_email_drafts",
		],
		# Run shortly after midnight so reports are correct even without opening the list.
		"1 0 * * *": [
			"hausverwaltung.hausverwaltung.doctype.mietvertrag.mietvertrag.reconcile_statuses_scheduled",
			"hausverwaltung.hausverwaltung.doctype.wohnung.wohnung.update_statuses_for_list",
			"hausverwaltung.hausverwaltung.doctype.zahlungsplan.zahlungsplan.update_statuses_for_list",
			"hausverwaltung.hausverwaltung.doctype.zahlungsplan.zahlungsplan.create_due_purchase_invoices_global",
			"hausverwaltung.hausverwaltung.doctype.kreditvertrag.kreditvertrag.update_statuses_for_list",
			"hausverwaltung.hausverwaltung.doctype.wartungsplan.wartungsplan.update_faelligkeitsstatus",
			"hausverwaltung.hausverwaltung.doctype.anlagendokument.anlagendokument.update_gueltigkeitsstatus",
		],
		# Bundesbank BLZ-Datei wird quartalsweise veröffentlicht — wir prüfen am
		# 5. jedes Monats um 03:23 (Bundesbank veröffentlicht meist am 1.).
		"23 3 5 * *": [
			"hausverwaltung.hausverwaltung.services.blz_lookup.load_blz_data",
		],
		# Entfernte Mistral-Agent-Conversations datenschutzgerecht bereinigen;
		# der lokale Chatverlauf in ERPNext bleibt erhalten.
		"17 2 * * *": [
			"hausverwaltung.hausverwaltung.services.assistant_retention.delete_expired_mistral_conversations",
		],
	},
}

# Testing
# -------

# before_tests = "hausverwaltung.install.before_tests"

# Overriding Methods
# ------------------------------
#
# override_whitelisted_methods = {
# 	"frappe.desk.doctype.event.event.get_events": "hausverwaltung.event.get_events"
# }
#
override_whitelisted_methods = {
	"erpnext.support.doctype.issue.issue.set_status": "hausverwaltung.hausverwaltung.wohnungsschaden.issue.set_status",
	"erpnext.support.doctype.issue.issue.set_multiple_status": "hausverwaltung.hausverwaltung.wohnungsschaden.issue.set_multiple_status",
	"frappe.core.api.file.zip_files": "hausverwaltung.hausverwaltung.wohnungsschaden.permissions.zip_files",
	"frappe.core.doctype.file.file.zip_files": "hausverwaltung.hausverwaltung.wohnungsschaden.permissions.zip_files",
	"frappe.www.printview.get_html_and_style": "hausverwaltung.hausverwaltung.overrides.printview.get_html_and_style",
	"frappe.utils.print_format.download_pdf": "hausverwaltung.hausverwaltung.overrides.print_format.download_pdf",
	"erpnext.accounts.doctype.payment_entry.payment_entry.get_payment_entry": "hausverwaltung.hausverwaltung.doctype.dunning.get_payment_entry_guarded",
}

# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
override_doctype_dashboards = {
	"Customer": "hausverwaltung.hausverwaltung.overrides.customer_dashboard.get_data",
}

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

# ignore_links_on_delete = ["Communication", "ToDo"]

# Request Events
# ----------------
# before_request = ["hausverwaltung.utils.before_request"]
# after_request = ["hausverwaltung.utils.after_request"]

# Job Events
# ----------
# before_job = ["hausverwaltung.utils.before_job"]
# after_job = ["hausverwaltung.utils.after_job"]

# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
# 	"hausverwaltung.auth.validate"
# ]

# Automatically update python controller files with type annotations for this app.
# export_python_type_annotations = True

# default_log_clearing_doctypes = {
# 	"Logging DocType Name": 30  # days to retain logs
# }

fixtures = [
    {
        "doctype": "Role",
        "filters": [["name", "in", ["Hausverwalter", "Hausverwalter (Buchung)"]]]
    },
    {
        "doctype": "DocPerm",
        "filters": [["role", "in", ["Hausverwalter", "Hausverwalter (Buchung)"]]],
    },
    {
        "doctype": "Custom DocPerm",
        #"filters": [["role", "in", ["Hausverwalter", "Hausverwalter (Buchung)"]]]
    }
]

# Optional application presentation; mail_merge itself stays domain-neutral.
mail_merge_print_profile = "hausverwaltung.hausverwaltung.services.mail_merge_extensions.print_profile"
mail_merge_recipient_scope = "hausverwaltung.hausverwaltung.services.mail_merge_recipients.recipient_scope"
mail_merge_transform_html = "hausverwaltung.hausverwaltung.services.mail_merge_brand.apply_print_saving_brand_assets"

# Proposal JSON can expose bound dependencies: generic listing is disabled and
# document reads recheck target/dependency rights. Desk uses the scoped service.
permission_query_conditions = {
	name: "hausverwaltung.proposals.frappe_guards.no_generic_listing"
	for name in ("HV Action Proposal", "HV Proposal Revision", "HV Proposal Audit", "HV Proposal Package")
}
has_permission = {
	name: "hausverwaltung.proposals.frappe_guards.can_read"
	for name in ("HV Action Proposal", "HV Proposal Revision", "HV Proposal Audit", "HV Proposal Package")
}

permission_query_conditions.update({
	"Version": "hausverwaltung.hausverwaltung.wohnungsschaden.permissions.version_match",
	"Comment": "hausverwaltung.hausverwaltung.wohnungsschaden.permissions.comment_match",
	"Issue": "hausverwaltung.hausverwaltung.wohnungsschaden.permissions.issue_match",
	"Communication": "hausverwaltung.hausverwaltung.wohnungsschaden.permissions.communication_match",
	"File": "hausverwaltung.hausverwaltung.wohnungsschaden.permissions.file_match",
})
has_permission.update({
	"Version": "hausverwaltung.hausverwaltung.wohnungsschaden.permissions.has_timeline_permission",
	"Comment": "hausverwaltung.hausverwaltung.wohnungsschaden.permissions.has_timeline_permission",
	"Issue": "hausverwaltung.hausverwaltung.wohnungsschaden.permissions.has_issue_permission",
	"Communication": "hausverwaltung.hausverwaltung.wohnungsschaden.permissions.has_communication_permission",
})
has_website_permission = {
	"Issue": "hausverwaltung.hausverwaltung.wohnungsschaden.permissions.has_website_permission",
}

_abnahme_module = "hausverwaltung.hausverwaltung.doctype.wohnungsabnahme.wohnungsabnahme"
permission_query_conditions["Wohnungsabnahme"] = f"{_abnahme_module}.no_generic_listing"
has_permission["Wohnungsabnahme"] = f"{_abnahme_module}.has_permission"
has_permission["File"] = [
	"hausverwaltung.hausverwaltung.wohnungsschaden.permissions.has_file_permission",
	f"{_abnahme_module}.file_permission",
	"hausverwaltung.hausverwaltung.services.receipt_batch.file_permission",
]
doc_events.setdefault("File", {})["before_validate"] = f"{_abnahme_module}.guard_attachment"

before_migrate = ["hausverwaltung.proposals.install.refresh_module_map"]

process_engine_task_detail_extensions = [
	"hausverwaltung.hv_proposals.process_tasks.task_detail_extension",
]
