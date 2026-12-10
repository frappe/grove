frappe.ui.form.on("Geography Endpoint Move", {
	refresh(frm) {
		if (frm.is_new() || frm.is_dirty()) return;
		if (frm.doc.status === "Pending") {
			frm.set_intro(
				__(
					"Start gets the certificate for the new names, switches the Geography, moves each gateway and store, then updates Vector on the ones it renamed. Pathway is not restarted, and {0} keeps answering until its row on the Geography is removed.",
					[frm.doc.from_endpoint]
				),
				"orange"
			);
			frm.add_custom_button(__("Start"), () =>
				grove.confirm_call(
					frm,
					__("Move {0} from {1} to {2}?", [
						frm.doc.geography,
						frm.doc.from_endpoint,
						frm.doc.endpoint,
					]),
					"start"
				)
			).addClass("btn-primary");
		}
		if (frm.doc.status === "Failure") {
			frm.add_custom_button(__("Continue"), () =>
				grove.confirm_call(
					frm,
					__("Run the failed step again and carry on?"),
					"resume"
				)
			).addClass("btn-primary");
		}
	},
});
