frappe.ui.form.on("Geography", {
	refresh(frm) {
		// Typed only while no gateway is live. After that a Geography Endpoint Move writes the rows,
		// and a row is only ever taken away by its Remove.
		const grid = frm.fields_dict.endpoints.grid;
		const has_gateways = Boolean(frm.doc.__onload?.has_gateways);
		grid.cannot_add_rows = has_gateways;
		// The grid reads its delete lock off the docfield.
		grid.df.cannot_delete_rows = true;
		grid.toggle_enable("endpoint", !has_gateways);
		grid.toggle_enable("hosted_zone", !has_gateways);
		if (frm.is_new()) return;
		const primary = (frm.doc.endpoints || []).find((row) => row.is_primary);
		if (primary?.hosted_zone) {
			frm.add_custom_button(__("Issue Fleet Certificate"), () => {
				frm.call("issue_fleet_certificate").then(() => frm.reload_doc());
			});
			frm.add_custom_button(__("Move Endpoint"), () =>
				frappe.new_doc("Geography Endpoint Move", { geography: frm.doc.name })
			);
		}
	},
});

frappe.ui.form.on("Geography Endpoint", {
	remove_endpoint(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		frappe.confirm(
			__(
				"Remove {0}? Its DNS records are deleted and the certificate is reissued without it.",
				[row.endpoint]
			),
			() =>
				frm
					.call("remove_endpoint", { endpoint: row.endpoint })
					.then(() => frm.reload_doc())
		);
	},
});
