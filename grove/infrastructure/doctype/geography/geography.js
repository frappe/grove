frappe.ui.form.on("Geography", {
	refresh(frm) {
		if (frm.doc.fleet_zone && !frm.is_new()) {
			frm.add_custom_button(__("Issue Fleet Certificate"), () => {
				frm.call("issue_fleet_certificate").then(() => frm.reload_doc());
			});
		}
		if (!frm.is_new()) {
			frm.add_custom_button(__("Sync Blocked IPs"), () =>
				grove.confirm_call(
					frm,
					__(
						"Push the Blocked IP list to every Active gateway and ingress server of {0}? Each one's firewall is replaced with the list as it stands now.",
						[frm.doc.name]
					),
					"sync_blocked_ips"
				)
			);
		}
	},
});
