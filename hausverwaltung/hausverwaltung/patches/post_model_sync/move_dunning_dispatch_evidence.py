import frappe

from hausverwaltung.hausverwaltung.doctype.hv_dunning_dispatch.hv_dunning_dispatch import store_dispatch
from hausverwaltung.hausverwaltung.patches.post_model_sync.add_dunning_dispatch_field import (
    execute as ensure_dispatch_fields,
)


def execute():
    ensure_dispatch_fields()
    for row in frappe.get_all("Dunning", filters={"hv_dispatch": ["is", "set"]}, fields=["name", "hv_dispatch"]):
        try:
            dispatch = frappe.parse_json(row.hv_dispatch)
        except ValueError:
            dispatch = {}
        if isinstance(dispatch, dict) and dispatch:
            _protect_communication(row.name, dispatch)
            if not frappe.db.exists("HV Dunning Dispatch", row.name):
                store_dispatch(row.name, dispatch)
        frappe.db.set_value("Dunning", row.name, "hv_dispatch", None, update_modified=False)


def _protect_communication(dunning, dispatch):
    if not dispatch.get("communication"):
        return
    communication = frappe.db.get_value("Communication", {
        "name": dispatch["communication"], "reference_doctype": "Dunning", "reference_name": dunning,
    }, ["name", "message_id", "recipients"], as_dict=True)
    if not communication:
        return

    if "communication_message_id" not in dispatch and communication.recipients:
        actual = {address.strip() for address in communication.recipients.split(",")}
        if actual == set(dispatch.get("recipients") or []):
            dispatch["communication_message_id"] = communication.message_id

    frappe.db.delete("Communication Link", {
        "parent": communication.name, "parenttype": "Communication", "parentfield": "timeline_links",
    })
    frappe.db.set_value("Communication", communication.name, {
        "sender": None, "sender_full_name": None, "recipients": None, "cc": None, "bcc": None,
    }, update_modified=False)
