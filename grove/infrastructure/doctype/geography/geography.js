frappe.ui.form.on("Geography", {
	refresh(frm) {
		// Rows are written by a Geography Endpoint Move and taken away by each row's Remove.
		frm.fields_dict.endpoints.grid.cannot_add_rows = true;
		frm.fields_dict.endpoints.grid.cannot_delete_rows = true;
		if (frm.is_new()) return;
		if (frm.doc.fleet_zone) {
			frm.add_custom_button(__("Issue Fleet Certificate"), () => {
				frm.call("issue_fleet_certificate").then(() => frm.reload_doc());
			});
		}
		if (frm.doc.fleet_zone && frm.doc.endpoint) {
			frm.add_custom_button(__("Move Endpoint"), () => frm.events.move_endpoint(frm));
		}
	},

	// Asks for the new names, then opens the Geography Endpoint Move (a Grove Job) made for them,
	// where Start runs it.
	move_endpoint(frm) {
		frappe.prompt(
			[
				{
					fieldname: "fleet_zone",
					fieldtype: "Data",
					label: __("Fleet Zone"),
					reqd: 1,
					default: frm.doc.fleet_zone,
					description: __(
						"A public Route53 hosted zone in the DNS Provider's account, delegated before Start."
					),
				},
				{
					fieldname: "endpoint",
					fieldtype: "Data",
					label: __("Endpoint"),
					reqd: 1,
					description: __(
						"The zone itself or one label under it. {0} keeps answering until its row is removed.",
						[frm.doc.endpoint]
					),
				},
			],
			async (values) => {
				const { message } = await frm.call("move_endpoint", values);
				frappe.set_route("Form", "Grove Job", message);
			},
			__("Move {0}", [frm.doc.name]),
			__("Create")
		);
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
