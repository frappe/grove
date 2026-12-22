# Copyright (c) 2026, developers@frappe.io and Contributors
# See license.txt

from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from grove.infrastructure.cloud_provider.atlas import AtlasClient


class IntegrationTestCloudProvider(IntegrationTestCase):
	def test_resource_type_follows_the_provider(self):
		for provider_type, resource_type in (("runpod", "Pod"), ("aws", "Machine"), ("atlas", "Machine")):
			with self.subTest(provider_type):
				provider = frappe.get_doc({"doctype": "Cloud Provider", "provider_type": provider_type})
				provider.validate()
				self.assertEqual(provider.resource_type, resource_type)

	def test_an_atlas_provider_builds_its_client_from_the_url_token_and_tenant(self):
		provider = frappe.get_doc(
			{
				"doctype": "Cloud Provider",
				"provider_type": "atlas",
				"atlas_url": "https://atlas.test",
				"atlas_tenant_id": 42,
			}
		)
		with patch.object(provider, "get_password", return_value="token"):
			client = provider.client("blr-1")
		self.assertIsInstance(client, AtlasClient)
		self.assertEqual(
			(client.url, client.token, client.tenant_id), ("https://atlas.test/api/atlas", "token", 42)
		)

	def test_an_atlas_provider_with_no_url_has_no_credentials(self):
		provider = frappe.get_doc({"doctype": "Cloud Provider", "provider_type": "atlas"})
		with (
			patch.object(provider, "get_password", return_value="token"),
			self.assertRaises(frappe.ValidationError),
		):
			provider.client()
