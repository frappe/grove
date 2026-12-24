frappe.ui.form.on("Gateway Store", {
	refresh(frm) {
		if (frm.is_new()) return;

		if (["Pending", "Broken"].includes(frm.doc.status)) {
			frm.add_custom_button(__("Setup"), () =>
				grove.confirm_call(
					frm,
					__(
						"Run the store play on {0}? It installs Redis behind its password on the private address.",
						[frm.doc.name]
					),
					"setup"
				)
			);
		}
		if (frm.doc.status === "Active") {
			frm.add_custom_button(__("Sync DNS Records"), () =>
				grove.confirm_call(
					frm,
					__("Rewrite {0}'s DNS record to its current address?", [frm.doc.name]),
					"sync_dns_records"
				)
			);
			frm.add_custom_button(
				frm.doc.is_vector_setup ? __("Update Vector") : __("Install Vector"),
				() =>
					grove.confirm_call(
						frm,
						__(
							"Install Vector on {0}? It pushes logs — and host metrics when Ship Host Metrics is ticked — to Region {1}'s datum.",
							[frm.doc.name, frm.doc.region]
						),
						"install_vector"
					)
			);
		}
		if (frm.doc.status === "Active" && !frm.doc.replica_of && frm.doc.redis_version) {
			const rotating = frm.doc.former_redis_password;
			frm.add_custom_button(
				__("Rotate Redis Password"),
				() =>
					grove.confirm_call(
						frm,
						rotating
							? __(
									"{0} still accepts its old Redis password. Take the new one to the store, its replicas and each gateway again? Nothing new is minted.",
									[frm.doc.name]
							  )
							: __(
									"Mint a new Redis password for {0}? Redis accepts it beside the old one, then each gateway on it restarts onto the new one.",
									[frm.doc.name]
							  ),
						"rotate_redis_password"
					),
				__("Danger")
			);
			if (rotating) {
				frm.add_custom_button(
					__("Remove Old Redis Password"),
					() =>
						grove.confirm_call(
							frm,
							__(
								"Stop {0} accepting its old Redis password? A gateway that has not taken the new one is locked out of Redis.",
								[frm.doc.name]
							),
							"remove_old_redis_password"
						),
					__("Danger")
				);
			}
		}
		if (frm.doc.status !== "Terminated") {
			frm.add_custom_button(
				__("Resize Server"),
				() => grove.prompt_resize(frm),
				__("Danger")
			);
			grove.add_archive_button(
				frm,
				__(
					"Archive {0}? Its Machine is terminated — the box and everything on its disk are gone. Refused while any gateway still runs on it.",
					[frm.doc.name]
				)
			);
		}
	},
});
