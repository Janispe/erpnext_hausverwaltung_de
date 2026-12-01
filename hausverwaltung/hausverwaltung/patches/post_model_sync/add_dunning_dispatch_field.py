from frappe.custom.doctype.custom_field.custom_field import create_custom_fields


def execute():
    create_custom_fields({
        "Dunning": [{
            "fieldname": "hv_dispatch",
            "label": "Mahnversand",
            "fieldtype": "Long Text",
            "insert_after": "dunning_type",
            "hidden": 1,
            "read_only": 1,
            "no_copy": 1,
        }],
        "Email Queue": [{
            "fieldname": "hv_dunning_dispatch",
            "label": "Offenen Mahnversand für Wiederholung aufbewahren",
            "fieldtype": "Check",
            "insert_after": "status",
            "hidden": 1,
            "read_only": 1,
            "no_copy": 1,
            "default": "0",
        }],
    })
