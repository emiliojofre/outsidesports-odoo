from unittest.mock import patch

from odoo.tests.common import TransactionCase


class TestConnectorCatalog(TransactionCase):
    """The core detects whether a channel connector is installed and, when none is, points the
    user to the GeekoDev connectors it plugs into instead of letting them do anything."""

    def test_catalog_lists_woocommerce_with_its_store_url(self):
        catalog = self.env['ucc.connection'].get_connector_catalog()

        woo = next(c for c in catalog['connectors'] if c['key'] == 'woocommerce')
        self.assertEqual(woo['name'], 'WooCommerce')
        self.assertIn('/ucc_woocommerce', woo['url'])            # links to its Apps Store page
        self.assertTrue(catalog['marketplace_url'])

    def test_catalog_lists_shopify_with_its_store_url(self):
        catalog = self.env['ucc.connection'].get_connector_catalog()

        shopify = next(c for c in catalog['connectors'] if c['key'] == 'shopify')
        self.assertEqual(shopify['name'], 'Shopify')
        self.assertIn('/ucc_shopify', shopify['url'])

    def test_catalog_lists_prestashop_with_its_store_url(self):
        catalog = self.env['ucc.connection'].get_connector_catalog()

        prestashop = next(c for c in catalog['connectors'] if c['key'] == 'prestashop')
        self.assertEqual(prestashop['name'], 'PrestaShop')
        self.assertIn('/ucc_prestashop', prestashop['url'])

    def test_catalog_lists_magento_with_its_store_url(self):
        catalog = self.env['ucc.connection'].get_connector_catalog()

        magento = next(c for c in catalog['connectors'] if c['key'] == 'magento')
        self.assertEqual(magento['name'], 'Magento')
        self.assertIn('/ucc_magento', magento['url'])

    def test_catalog_lists_amazon_with_its_store_url(self):
        catalog = self.env['ucc.connection'].get_connector_catalog()

        amazon = next(c for c in catalog['connectors'] if c['key'] == 'amazon')
        self.assertEqual(amazon['name'], 'Amazon')
        self.assertIn('/ucc_amazon', amazon['url'])

    def test_has_connector_mirrors_the_installed_channels(self):
        catalog = self.env['ucc.connection'].get_connector_catalog()

        channels = self.env['ucc.connection'].fields_get(['channel'])['channel']['selection']
        self.assertEqual(catalog['has_connector'], bool(channels))
        woo = next(c for c in catalog['connectors'] if c['key'] == 'woocommerce')
        self.assertEqual(woo['installed'], any(v == 'woocommerce' for v, _label in channels))

    def test_dashboard_data_carries_the_connector_catalog(self):
        data = self.env['ucc.connection'].get_dashboard_data()

        self.assertIn('connector_catalog', data)

    def test_connections_menu_invites_when_no_connector(self):
        conn = self.env['ucc.connection']
        catalog = {'has_connector': False, 'connectors': [], 'marketplace_url': 'x'}
        with patch.object(type(conn), 'get_connector_catalog', return_value=catalog):
            action = conn.action_open_connections()

        self.assertEqual(action['type'], 'ir.actions.client')
        self.assertEqual(action['tag'], 'ucc_dashboard')

    def test_connections_menu_opens_the_list_when_a_connector_is_installed(self):
        conn = self.env['ucc.connection']
        catalog = {'has_connector': True, 'connectors': [], 'marketplace_url': 'x'}
        with patch.object(type(conn), 'get_connector_catalog', return_value=catalog):
            action = conn.action_open_connections()

        self.assertEqual(action['res_model'], 'ucc.connection')
