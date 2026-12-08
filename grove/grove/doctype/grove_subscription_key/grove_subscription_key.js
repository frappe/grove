// Copyright (c) 2026, developers@frappe.io and contributors
// For license information, please see license.txt

frappe.ui.form.on("Grove Subscription Key", {
	refresh(frm) {
		if (frm.is_new()) return;
		frm.add_custom_button(__("Usage page"), () =>
			frappe.set_route("usage", { api_key: frm.doc.name })
		);
		if (frm.doc.status !== "active") return;

		frm.add_custom_button(__("Revoke"), () =>
			grove.confirm_call(
				frm,
				__(
					"Revoke this key? It is kept here as a record and dropped from every gateway on the next sync. What it spent stays in its team's pool. It cannot be un-revoked."
				),
				"revoke"
			)
		);
		frm.change_custom_button_type(__("Revoke"), null, "danger");
	},
});
