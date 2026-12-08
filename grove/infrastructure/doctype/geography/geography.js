frappe.ui.form.on("Geography", {
	refresh(frm) {
		// Rows are written by Move Names and taken away by each row's Remove.
		frm.fields_dict.endpoints.grid.cannot_add_rows = true;
		frm.fields_dict.endpoints.grid.cannot_delete_rows = true;
		if (frm.is_new()) return;
		if (frm.doc.fleet_zone) {
			frm.add_custom_button(__("Issue Fleet Certificate"), () => {
				frm.call("issue_fleet_certificate").then(() => frm.reload_doc());
			});
		}
		if (frm.doc.fleet_zone && frm.doc.endpoint) {
			frm.add_custom_button(__("Move Names"), () => frm.events.move_names(frm));
		}
	},

	move_names(frm) {
		frappe.prompt(
			[
				{
					fieldname: "fleet_zone",
					fieldtype: "Data",
					label: __("Fleet Zone"),
					reqd: 1,
					default: frm.doc.fleet_zone,
				},
				{
					fieldname: "endpoint",
					fieldtype: "Data",
					label: __("Endpoint"),
					reqd: 1,
					default: frm.doc.endpoint,
					description: __(
						"The zone itself or one label under it. The endpoint it has now keeps answering until its row is removed."
					),
				},
			],
			(values) => frm.call("move_names", values).then(() => frm.reload_doc()),
			__("Move Names"),
			__("Move")
		);
	},
});

frappe.ui.form.on("Geography Endpoint", {
	remove_endpoint(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		frappe.confirm(
			__("Remove {0}? Its DNS records are deleted and the certificate is reissued without it.", [
				row.endpoint,
			]),
			() =>
				frm
					.call("remove_endpoint", { endpoint: row.endpoint })
					.then(() => frm.reload_doc())
		);
	},
});
