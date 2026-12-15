from unittest.mock import patch

from odoo.tests.common import TransactionCase

from .common import FakeMercadoLibreClient, item, mercadolibre_connection, variation


class ListingCase(TransactionCase):

    def setUp(self):
        super().setUp()
        self.fake = FakeMercadoLibreClient()
        self.conn = mercadolibre_connection(self.env)

    def _run(self, method, *args, conn=None):
        conn = conn or self.conn
        with patch.object(type(conn), '_mercadolibre_client', return_value=self.fake):
            return getattr(conn, method)(*args)

    def _product(self, code, **vals):
        return self.env['product.product'].create(dict({'name': code, 'default_code': code}, **vals))


class TestLinkListings(ListingCase):
    """Listings stay Mercado Libre's: Odoo products are linked to them by the SELLER_SKU attribute (item, or each
    legacy variation), the seller_custom_field being the fallback of older listings."""

    def test_an_item_is_bound_by_its_seller_sku(self):
        mug = self._product('MUG-1')
        self.fake.add_item(item('MLA1001', sku='MUG-1'))

        linked = self._run('_mercadolibre_link_listings')

        self.assertEqual(linked, mug)
        self.assertEqual(self.conn._external_id_for(mug), 'MLA1001')

    def test_each_legacy_variation_is_bound_by_its_own_sku(self):
        red, blue = self._product('TEE-RED'), self._product('TEE-BLUE')
        self.fake.add_item(item('MLA2002', sku=None, variations=[variation(111, 'TEE-RED'), variation(222, 'TEE-BLUE')]))

        self._run('_mercadolibre_link_listings')

        self.assertEqual(self.conn._external_id_for(red), 'MLA2002:111')
        self.assertEqual(self.conn._external_id_for(blue), 'MLA2002:222')

    def test_the_seller_custom_field_is_the_fallback(self):
        cup = self._product('CUP-1')
        legacy = item('MLA3003', sku=None)
        legacy['seller_custom_field'] = 'CUP-1'
        self.fake.add_item(legacy)

        self._run('_mercadolibre_link_listings')

        self.assertEqual(self.conn._external_id_for(cup), 'MLA3003')

    def test_closed_listings_are_left_out_and_a_bound_product_keeps_its_listing(self):
        mug = self._product('MUG-1')
        self.conn._bind(mug, 'MLA0001')
        self._product('CUP-1')
        self.fake.add_item(item('MLA1001', sku='MUG-1'))
        self.fake.add_item(item('MLA3003', sku='CUP-1', status='closed'))

        self.assertFalse(self._run('_mercadolibre_link_listings'))
        self.assertEqual(self.conn._external_id_for(mug), 'MLA0001')

    def test_link_listings_walks_every_scan_page(self):
        for index in range(5):
            self._product('SKU-%d' % index)
            self.fake.add_item(item('MLA10%d' % index, sku='SKU-%d' % index))
        self.fake.page_size = 2

        self.assertEqual(len(self._run('_mercadolibre_link_listings')), 5)

    def test_the_button_and_its_job_link_the_listings(self):
        mug = self._product('MUG-1')
        self.fake.add_item(item('MLA1001', sku='MUG-1'))

        result = self._run('action_link_listings')

        self.assertEqual(result['params']['type'], 'success')
        self.assertEqual(self.conn._external_id_for(mug), 'MLA1001')


class TestMigratedListings(ListingCase):
    """User Products migration (UPtin) closes a multi-variation item and lists each variation as its own item:
    the Odoo products bound to the old variations follow their new items."""

    def test_the_products_of_a_migrated_item_are_bound_to_the_new_items(self):
        red, blue = self._product('TEE-RED'), self._product('TEE-BLUE')
        self.conn._bind(red, 'MLA2002:111')
        self.conn._bind(blue, 'MLA2002:222')
        self.fake.add_item(item('MLA2002', sku=None, status='closed', tags=['variations_migration_source']))
        self.fake.migrations['MLA2002'] = {'item_id': 'MLA2002', 'new_items': [
            {'new_item_id': 'MLA9001', 'variation_id': 111, 'migration_status': 'created'},
            {'new_item_id': 'MLA9002', 'variation_id': 222, 'migration_status': 'pending'}]}

        self._run('_mercadolibre_follow_migration', 'MLA2002')

        self.assertEqual(self.conn._external_id_for(red), 'MLA9001')
        # Not created yet: kept on the old variation until a later notification.
        self.assertEqual(self.conn._external_id_for(blue), 'MLA2002:222')

    def test_an_item_notification_follows_a_migration(self):
        red = self._product('TEE-RED')
        self.conn._bind(red, 'MLA2002:111')
        self.fake.add_item(item('MLA2002', sku=None, tags=['variations_migration_source']))
        self.fake.migrations['MLA2002'] = {'new_items': [{'new_item_id': 'MLA9001', 'variation_id': 111,
                                                          'migration_status': 'created'}]}

        self._run('_job_mercadolibre_notification', {'topic': 'items', 'resource': '/items/MLA2002'})

        self.assertEqual(self.conn._external_id_for(red), 'MLA9001')


class TestThrottledListingJobs(ListingCase):
    """Throttling puts a listing job back in the queue, without spending one of its attempts."""

    def _run_throttled(self, operation, payload):
        self.fake.add_item(item('MLA2002', sku=None))
        self.fake.throttle = True
        job = self.conn._enqueue(operation, payload=payload)
        with patch.object(type(self.conn), '_mercadolibre_client', return_value=self.fake):
            job.run()
        later = self.env['ucc.job'].search([('connection_id', '=', self.conn.id), ('state', '=', 'new'),
                                            ('operation', '=', operation)])
        return job, later

    def test_a_throttled_item_notification_is_queued_again(self):
        payload = {'topic': 'items', 'resource': '/items/MLA2002'}

        job, later = self._run_throttled('mercadolibre_notification', payload)

        self.assertEqual((job.state, job.attempts), ('done', 0))
        self.assertEqual(len(later), 1)
        self.assertTrue(later.retry_after)

    def test_a_throttled_listing_link_is_queued_again(self):
        job, later = self._run_throttled('mercadolibre_link_listings', {})

        self.assertEqual((job.state, job.attempts), ('done', 0))
        self.assertEqual(len(later), 1)
        self.assertTrue(later.retry_after)
