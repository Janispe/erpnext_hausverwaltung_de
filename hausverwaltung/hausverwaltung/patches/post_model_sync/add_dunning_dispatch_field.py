from frappe.custom.doctype.custom_field.custom_field import create_custom_fields


def execute():
    create_custom_fields({
        "Dunning": [{
            "fieldname": "hv_dispatch",
            "label": "Mahnversand",
            "fieldtype": "Long Text",
            "insert_after": "hv_serienbrief_werte",
            "hidden": 1,
            "read_only": 1,
            "no_copy": 1,
        }],
    })
