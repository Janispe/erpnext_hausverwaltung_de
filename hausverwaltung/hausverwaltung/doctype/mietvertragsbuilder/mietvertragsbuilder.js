frappe.ui.form.on("Mietvertragsbuilder", {
	refresh(frm) {
		frm.add_custom_button(__("Mietvertrag als PDF"), () => {
			if (frm.is_new() || frm.is_dirty()) {
				frappe.msgprint(__("Bitte den Mietvertragsbuilder zuerst speichern."));
				return;
			}
			frm.call({
				doc: frm.doc,
				method: "generiere_mietvertrag_pdf",
				freeze: true,
				callback: (r) => {
					if (r.message) {
						frm.reload_doc();
						window.open(r.message, "_blank");
					}
				},
			});
		});
	},
});
