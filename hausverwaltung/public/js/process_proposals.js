(() => {
	const api = "hausverwaltung.hv_proposals.process_tasks.";
	const labels = {
		Pending: "Offen", Rejected: "Abgelehnt", Stale: "Veraltet", Succeeded: "Ausgeführt",
	};
	const sources = {
		manual: "Vorschlag", fixed: "Fester Prozesswert", payload: "Prozess-Input", system: "Systemvorgabe",
	};
	const append = (parent, tag, text) => {
		const node = document.createElement(tag);
		if (text != null) node.textContent = text;
		parent.append(node);
		return node;
	};

	const mount = (container, { docname, rowName, reload }) => {
		let active = true;
		const context = { instance: docname, row: rowName };
		const call = async (method, args = {}) => {
			const response = await frappe.call({ method: api + method, args: { ...context, ...args } });
			return response.message;
		};

		const draw = async () => {
			const proposals = await call("cards");
			if (!active || !container.isConnected) return;
			container.replaceChildren();
			if (!proposals.length) return;
			const section = append(container, "section");
			section.className = "mt-3";
			append(section, "h4", __("KI-Vorschläge"));
			for (const proposal of proposals) {
				const card = append(section, "article");
				card.className = "border rounded p-3 mb-2";
				append(card, "h5", `${proposal.target} · ${__(labels[proposal.status] || proposal.status)}`);
				const list = append(card, "dl");
				for (const field of proposal.fields) {
					append(list, "dt", `${field.label} · ${__(sources[field.source])}`);
					append(list, "dd", field.value ?? "–");
				}
				if (proposal.reason) append(card, "p", proposal.reason);
				if (proposal.result) {
					const link = append(card, "a", __("Erstellten Beleg öffnen"));
					link.href = frappe.utils.get_form_link(proposal.result.doctype, proposal.result.id);
				}
				if (!proposal.can_review) continue;
				const accept = append(card, "button", __("Annehmen und ausführen"));
				accept.type = "button";
				accept.className = "btn btn-primary btn-sm";
				const reject = append(card, "button", __("Ablehnen"));
				reject.type = "button";
				reject.className = "btn btn-default btn-sm ml-2";
				const binding = { id: proposal.id, revision: proposal.revision, hash: proposal.hash };
				const decide = async (method, args) => {
					accept.disabled = reject.disabled = true;
					try {
						await call(method, { binding, ...args });
					} finally {
						if (active) await reload();
					}
				};
				accept.addEventListener("click", () => decide("accept").catch(() => {}));
				reject.addEventListener("click", () => frappe.prompt(
					[{ fieldtype: "Small Text", fieldname: "reason", label: __("Ablehnungsgrund"), reqd: 1 }],
					({ reason }) => decide("reject", { reason }).catch(() => {}),
					__("Vorschlag ablehnen"), __("Ablehnen"),
				));
			}
		};
		draw().catch(() => {});
		return () => { active = false; };
	};
	const engine = window.process_engine ||= {};
	(engine.task_detail_extensions ||= {}).hvProcessProposals = mount;
})();
