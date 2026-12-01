import frappe
from frappe.model.document import Document


class HVDunningDispatch(Document):
    pass


def load_dispatch(dunning, *, for_update=False):
    payload = frappe.db.get_value("HV Dunning Dispatch", dunning, "payload", for_update=for_update)
    return frappe.parse_json(payload or "{}")


def store_dispatch(dunning, dispatch):
    frappe.get_doc({
        "doctype": "HV Dunning Dispatch",
        "dunning": dunning,
        "payload": frappe.as_json(dispatch),
    }).insert(ignore_permissions=True)


def delete_dispatch(doc, method=None):
    frappe.db.delete("HV Dunning Dispatch", {"name": doc.name})
