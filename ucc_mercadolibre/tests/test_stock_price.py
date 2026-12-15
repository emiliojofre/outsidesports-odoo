from unittest.mock import patch

from odoo.tests.common import TransactionCase

from .common import FakeMercadoLibreClient, item, mercadolibre_connection, variation


def storable(env, quantity=0, **vals):
    values = {'name': 'Mug', 'default_code': 'MUG-1', 'list_price': 1000.0, 'taxes_id': False}
    if 'is_storable' in env['product.product']._fields:
        values['is_storable'] = True
    else:
        values['type'] = 'product'
    values.update(vals)
    product = env['product.product'].create(values)
    if quantity:
        env['stock.quant']._update_available_quantity(product, env.ref('stock.stock_location_stock'), quantity)
    return product


class PushCase(TransactionCase):

    def setUp(self):
        super().setUp()
        self.env.company.currency_id = self.env.ref('base.ARS')
        self.fake = FakeMercadoLibreClient()
        self.conn = mercadolibre_connection(self.env)

    def _run(self, method, *args, conn=None):
        conn = conn or self.conn
        with patch.object(type(conn), '_mercadolibre_client', return_value=self.fake):
            return getattr(conn, method)(*args)


class TestStockPush(PushCase):
    """Odoo stock goes to the listing the way its model takes it (section B.5)."""

    def test_a_plain_item_gets_its_available_quantity(self):
        product = storable(self.env, 7)
        self.conn._bind(product, 'MLA1001')
        self.fake.add_item(item('MLA1001'))

        self.assertEqual(self._run('_export_stock', product), 'MLA1001')

        self.assertEqual(self.fake.item_updates, [('MLA1001', {'available_quantity': 7})])

    def test_a_legacy_variation_is_sent_with_every_other_variation_id_so_none_is_deleted(self):
        product = storable(self.env, 3)
        self.conn._bind(product, 'MLA2002:222')
        self.fake.add_item(item('MLA2002', sku=None, variations=[variation(111, 'A'), variation(222, 'B'), variation(333, 'C')]))

        self._run('_export_stock', product)

        self.assertEqual(self.fake.item_updates, [('MLA2002', {'variations': [
            {'id': 111}, {'id': 222, 'available_quantity': 3}, {'id': 333}]})])

    def test_a_negative_quantity_is_sent_as_zero(self):
        product = storable(self.env)
        self.env['stock.quant']._update_available_quantity(product, self.env.ref('stock.stock_location_stock'), -2)
        self.conn._bind(product, 'MLA1001')
        self.fake.add_item(item('MLA1001'))

        self._run('_export_stock', product)

        self.assertEqual(self.fake.item_updates[0][1], {'available_quantity': 0})

    def test_full_stock_is_never_pushed(self):
        product = storable(self.env, 7)
        self.conn._bind(product, 'MLA1001')
        self.fake.add_item(item('MLA1001', logistic_type='fulfillment', inventory_id='LCQI05831'))

        self.assertFalse(self._run('_export_stock', product))
        self.assertFalse(self.fake.item_updates or self.fake.up_stock_puts)

    def test_full_and_flex_stock_goes_to_the_selling_address_with_its_version(self):
        product = storable(self.env, 9)
        self.conn._bind(product, 'MLA1001')
        self.fake.add_item(item('MLA1001', logistic_type='fulfillment', inventory_id='LCQI05831',
                                shipping_tags=['self_service_in']))

        self._run('_export_stock', product)

        self.assertEqual(self.fake.up_stock_puts, [('MLAU1001', 'selling_address', {'quantity': 9}, '7')])
        self.assertFalse(self.fake.item_updates)

    def test_full_and_flex_elsewhere_than_argentina_and_chile_is_left_alone(self):
        # full-and-flex-coexistence: the selling_address stock exists on MLA and MLC only; elsewhere "sellers cannot
        # update Flex stock independently" and the call answers 400.
        conn = mercadolibre_connection(self.env, name='Mexico', mercadolibre_site_id='MLM')
        product = storable(self.env, 9)
        conn._bind(product, 'MLM1001')
        data = item('MLM1001', logistic_type='fulfillment', inventory_id='LCQI05831', shipping_tags=['self_service_in'])
        data['site_id'] = 'MLM'
        self.fake.add_item(data)

        self.assertFalse(self._run('_export_stock', product, conn=conn))
        self.assertFalse(self.fake.up_stock_puts or self.fake.item_updates)

    def test_full_and_flex_of_a_multi_origin_seller_goes_to_its_warehouse(self):
        conn = mercadolibre_connection(self.env, name='Multi MLB', mercadolibre_site_id='MLB',
                                       mercadolibre_multi_origin=True, mercadolibre_store_id='123456')
        product = storable(self.env, 4)
        conn._bind(product, 'MLB1001')
        data = item('MLB1001', logistic_type='fulfillment', inventory_id='LCQI05831', shipping_tags=['self_service_in'],
                    user_product_id='MLBU1001')
        data['site_id'] = 'MLB'
        self.fake.add_item(data)
        self.fake.up_stock['MLBU1001'] = {'locations': [{'type': 'meli_facility', 'quantity': 8}]}

        self._run('_export_stock', product, conn=conn)

        self.assertEqual(self.fake.up_stock_puts, [('MLBU1001', 'seller_warehouse',
                                                    {'locations': [{'store_id': '123456', 'quantity': 4}]}, '7')])

    def test_a_multi_origin_seller_writes_its_warehouse_and_keeps_the_others(self):
        conn = mercadolibre_connection(self.env, name='Multi', mercadolibre_multi_origin=True,
                                       mercadolibre_store_id='123456')
        product = storable(self.env, 10)
        conn._bind(product, 'MLA1001')
        self.fake.add_item(item('MLA1001', tags=['warehouse_management']))
        self.fake.up_stock['MLAU1001'] = {'locations': [
            {'type': 'seller_warehouse', 'store_id': '123456', 'network_node_id': 'MXP1', 'quantity': 1},
            {'type': 'seller_warehouse', 'store_id': '999', 'network_node_id': 'MXP2', 'quantity': 4},
            {'type': 'meli_facility', 'quantity': 8}]}

        self._run('_export_stock', product, conn=conn)

        self.assertEqual(self.fake.up_stock_puts, [('MLAU1001', 'seller_warehouse', {'locations': [
            {'store_id': '123456', 'network_node_id': 'MXP1', 'quantity': 10},
            {'store_id': '999', 'network_node_id': 'MXP2', 'quantity': 4}]}, '7')])
        self.assertFalse(self.fake.item_updates)

    def test_an_unbound_or_unstocked_product_is_skipped(self):
        consumable = self.env['product.product'].create({'name': 'Sticker', 'type': 'consu'})
        self.conn._bind(consumable, 'MLA5005')

        self.assertFalse(self._run('_export_stock', storable(self.env, 3)))
        self.assertFalse(self._run('_export_stock', consumable))
        self.assertFalse(self.fake.item_updates)

    def test_a_throttled_push_waits_in_the_queue_without_spending_an_attempt(self):
        product = storable(self.env, 1)
        self.conn._bind(product, 'MLA1001')
        self.fake.add_item(item('MLA1001'))
        self.fake.throttle = True

        self.assertFalse(self._run('_export_stock', product))

        job = self.env['ucc.job'].search([('connection_id', '=', self.conn.id), ('operation', '=', 'export_stock'),
                                          ('retry_after', '!=', False)])
        self.assertEqual(job.attempts, 0)


class TestPricePush(PushCase):
    """The price is written alone (PUT /items/{id} {"price"}): bundled with anything else, Mercado Libre ignores it
    on listings with price automation."""

    def test_the_price_is_sent_alone_in_the_item_currency(self):
        product = storable(self.env, list_price=1500.0)
        self.conn._bind(product, 'MLA1001')
        self.fake.add_item(item('MLA1001'))

        self._run('_mercadolibre_push_price', product)

        self.assertEqual(self.fake.item_updates, [('MLA1001', {'price': 1500.0})])

    def test_a_mapped_price_change_pushes_the_price(self):
        # The core queues export_product when a field mapped outbound changes: for a channel-owned listing, that is
        # the price push (never another adapter's product export).
        self.env['ucc.mapping'].create({'connection_id': self.conn.id, 'model': 'product.product',
                                        'odoo_field': 'lst_price', 'external_key': 'price', 'direction': 'out'})
        product = storable(self.env, list_price=1500.0)
        self.conn._bind(product, 'MLA1001')
        self.fake.add_item(item('MLA1001'))

        product.lst_price = 1600.0
        job = self.env['ucc.job'].search([('connection_id', '=', self.conn.id), ('operation', '=', 'export_product')])
        with patch.object(type(self.conn), '_mercadolibre_client', return_value=self.fake):
            job.run()

        self.assertEqual(job.state, 'done')
        self.assertEqual(self.fake.item_updates, [('MLA1001', {'price': 1600.0})])

    def test_no_price_push_when_prices_are_not_pushed(self):
        product = storable(self.env)
        self.conn._bind(product, 'MLA1001')
        self.conn.mercadolibre_push_prices = False
        self.fake.add_item(item('MLA1001'))

        self.assertFalse(self._run('_export_product', product))

        self.assertFalse(self.fake.item_updates)

    def test_a_zero_decimal_currency_gets_a_whole_price(self):
        self.env.ref('base.CLP').active = True
        self.env['res.currency.rate'].create({'currency_id': self.env.ref('base.CLP').id, 'rate': 1.0,
                                              'company_id': self.env.company.id})
        product = storable(self.env, list_price=1499.6)
        self.conn._bind(product, 'MLC1001')
        self.fake.add_item(item('MLC1001', currency='CLP'))

        self._run('_mercadolibre_push_price', product)

        self.assertEqual(self.fake.item_updates[0][1], {'price': 1500})

    def test_a_legacy_multi_variation_item_gets_one_price_on_every_variation(self):
        product = storable(self.env, list_price=900.0)
        self.conn._bind(product, 'MLA2002:222')
        self.fake.add_item(item('MLA2002', sku=None, variations=[variation(111, 'A'), variation(222, 'B')]))

        self._run('_mercadolibre_push_price', product)

        self.assertEqual(self.fake.item_updates, [('MLA2002', {'variations': [{'id': 111, 'price': 900.0},
                                                                               {'id': 222, 'price': 900.0}]})])

    def test_variants_of_one_legacy_item_with_different_prices_are_refused(self):
        red = storable(self.env, default_code='RED', list_price=900.0)
        blue = storable(self.env, default_code='BLUE', list_price=950.0)
        self.conn._bind(red, 'MLA2002:111')
        self.conn._bind(blue, 'MLA2002:222')
        self.fake.add_item(item('MLA2002', sku=None, variations=[variation(111, 'RED'), variation(222, 'BLUE')]))

        self.assertFalse(self._run('_mercadolibre_push_price', red))

        self.assertFalse(self.fake.item_updates)
        self.assertIn('same price', red.product_tmpl_id.message_ids[0].body)

    def test_a_listing_with_price_automation_is_reported_not_retried(self):
        product = storable(self.env)
        self.conn._bind(product, 'MLA1001')
        self.fake.add_item(item('MLA1001'))
        self.fake.price_automation = True

        self.assertFalse(self._run('_mercadolibre_push_price', product))

        self.assertIn('price automation', product.product_tmpl_id.message_ids[0].body)

    def test_the_price_source_pricelist_belongs_to_the_company(self):
        other = self.env['res.company'].create({'name': 'Other company'})
        foreign = self.env['product.pricelist'].create({'name': 'Other', 'company_id': other.id, 'item_ids': [(0, 0, {
            'compute_price': 'fixed', 'fixed_price': 1.0, 'applied_on': '3_global'})]})
        own = self.env['product.pricelist'].create({'name': 'Own', 'currency_id': self.env.ref('base.ARS').id,
                                                    'item_ids': [(0, 0, {'compute_price': 'fixed', 'fixed_price': 800.0,
                                                                         'applied_on': '3_global'})]})
        product = storable(self.env)
        self.fake.add_item(item('MLA1001'))
        for pricelist, expected in ((foreign, 1000.0), (own, 800.0)):
            conn = mercadolibre_connection(self.env, name=pricelist.name, mercadolibre_pricelist_id=pricelist.id)
            conn._bind(product, 'MLA1001')
            self.fake.item_updates.clear()
            self._run('_mercadolibre_push_price', product, conn=conn)
            self.assertEqual(self.fake.item_updates[0][1], {'price': expected})

    def test_the_button_queues_a_stock_and_a_price_push_per_listed_product(self):
        product = storable(self.env)
        self.conn._bind(product, 'MLA1001')

        self.conn.action_push_stock_prices()

        operations = self.env['ucc.job'].search([('connection_id', '=', self.conn.id)]).mapped('operation')
        self.assertEqual(sorted(operations), ['export_stock', 'mercadolibre_push_price'])
