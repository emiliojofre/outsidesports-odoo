import json
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase

from .common import FakeMercadoLibreClient, mercadolibre_connection, order, order_item, shipment
from .test_stock_price import storable

ORDER = 2000009713473608


class OrderCase(TransactionCase):

    def setUp(self):
        super().setUp()
        self.env.ref('base.ARS').active = True
        self.mug = self.env['product.product'].create({'name': 'Mug', 'default_code': 'MUG-1', 'taxes_id': False})
        self.fake = FakeMercadoLibreClient()
        self.conn = mercadolibre_connection(self.env)

    def _import(self, data, ship=None, conn=None, **payload):
        conn = conn or self.conn
        self.fake.add_order(data, ship if ship is not None else shipment())
        with patch.object(type(conn), '_mercadolibre_client', return_value=self.fake):
            return conn._import_order(dict({'order_id': data['id']}, **payload))

    def _line_taxes(self, line):
        # tax_id on Odoo < 20, renamed tax_ids on Odoo 20+.
        return line.tax_ids if 'tax_ids' in line._fields else line.tax_id


class TestOrderImport(OrderCase):
    """A Mercado Libre order (read by its id, with its shipment) becomes a sales order."""

    def test_imports_the_order_with_its_lines_read_by_id(self):
        sale = self._import(order())

        self.assertEqual(self.conn._external_id_for(sale), str(ORDER))
        line = sale.order_line
        self.assertEqual((line.product_id, line.product_uom_qty, line.price_unit), (self.mug, 2, 1000.0))
        self.assertEqual((sale.client_order_ref, sale.ucc_payment_method), (str(ORDER), 'mercadolibre'))
        self.assertEqual(str(sale.date_order), '2024-11-01 13:34:59')
        self.assertEqual(sale.currency_id.name, 'ARS')
        self.assertEqual((sale.mercadolibre_shipment_id, sale.mercadolibre_logistic_type), ('44028792542', 'drop_off'))

    def test_the_listing_binding_wins_and_a_sku_match_is_bound(self):
        self._import(order())
        self.assertEqual(self.conn._record_for('product.product', 'MLA1001'), self.mug)

        red = self.env['product.product'].create({'name': 'Tee red', 'default_code': 'X'})
        self.conn._bind(red, 'MLA2002:111')
        sale = self._import(order(order_id=2, items=[order_item('MLA2002', variation_id=111, sku='OTHER')]))
        self.assertEqual(sale.order_line.product_id, red)

    def test_an_unknown_product_raises(self):
        with self.assertRaises(UserError):
            self._import(order(items=[order_item('MLA9', sku='NOPE')]))

    def test_the_orders_of_a_pack_become_one_sales_order(self):
        cup = self.env['product.product'].create({'name': 'Cup', 'default_code': 'CUP-1', 'taxes_id': False})
        first = order(order_id=11, pack_id=900)
        second = order(order_id=12, pack_id=900, items=[order_item('MLA3003', sku='CUP-1', quantity=1, unit_price=500.0)])
        self.fake.add_order(second)
        self.fake.packs[900] = {'id': 900, 'status': 'released', 'shipment': {'id': 44028792542},
                                'orders': [{'id': 11}, {'id': 12}]}

        sale = self._import(first)

        self.assertEqual(sale.order_line.mapped('product_id'), self.mug | cup)
        self.assertEqual(self.conn._external_id_for(sale), '900')
        self.assertEqual(sale.mercadolibre_order_ids, '11,12')
        # The second order's notification finds the same sales order.
        self.assertEqual(self._import(second), sale)

    def _pack(self, grouping):
        self.env['product.product'].create({'name': 'Cup', 'default_code': 'CUP-1', 'taxes_id': False})
        shipping = self.env['product.product'].create({'name': 'Shipping', 'type': 'service', 'taxes_id': False})
        conn = mercadolibre_connection(self.env, name='Grouping', mercadolibre_order_grouping=grouping,
                                       mercadolibre_shipping_product_id=shipping.id)
        first = order(order_id=11, pack_id=900)
        second = order(order_id=12, pack_id=900, items=[order_item('MLA3003', sku='CUP-1', quantity=1, unit_price=500.0)])
        self.fake.add_order(first, shipment(cost=300.0))
        self.fake.add_order(second)
        self.fake.packs[900] = {'id': 900, 'status': 'released', 'shipment': {'id': 44028792542},
                                'orders': [{'id': 11}, {'id': 12}]}
        return conn, first, second

    def test_one_sales_order_per_mercado_libre_order_can_be_chosen(self):
        conn, first, second = self._pack('order')

        one = self._import(first, shipment(cost=300.0), conn=conn)
        two = self._import(second, shipment(cost=300.0), conn=conn)

        self.assertNotEqual(one, two)
        self.assertEqual((conn._external_id_for(one), conn._external_id_for(two)), ('11', '12'))
        self.assertEqual((one.mercadolibre_order_ids, two.mercadolibre_order_ids), ('11', '12'))
        # The pack's shipment is paid once: its cost goes on the pack's first order only.
        self.assertAlmostEqual(one.amount_total, 2300.0, places=2)
        self.assertAlmostEqual(two.amount_total, 500.0, places=2)
        self.assertEqual(one.mercadolibre_shipment_id, two.mercadolibre_shipment_id)
        self.assertFalse(any('Mercado Libre total' in (m.body or '') for m in (one | two).message_ids))

    def test_switching_the_grouping_never_imports_an_order_twice(self):
        conn, first, second = self._pack('pack')
        sale = self._import(first, shipment(cost=300.0), conn=conn)

        conn.mercadolibre_order_grouping = 'order'

        self.assertEqual(self._import(second, shipment(cost=300.0), conn=conn), sale)
        self.assertEqual(self.env['sale.order'].search_count([('mercadolibre_order_ids', 'in', ('11,12', '11', '12'))]), 1)

    def test_reimporting_does_not_duplicate(self):
        first = self._import(order())

        self.assertEqual(self._import(order()), first)
        self.assertEqual(self.env['sale.order'].search_count([('client_order_ref', '=', str(ORDER))]), 1)

    def test_only_the_configured_statuses_are_imported(self):
        self.assertFalse(self._import(order(status='payment_in_process')))
        conn = mercadolibre_connection(self.env, name='All', mercadolibre_order_statuses='')
        self.assertTrue(self._import(order(order_id=3, status='payment_in_process'), conn=conn))

    def test_a_cancellation_cancels_the_imported_order_without_echo(self):
        sale = self._import(order())

        self._import(order(status='cancelled'))

        self.assertEqual(sale.state, 'cancel')

    def test_a_fraud_alert_is_imported_but_held(self):
        conn = mercadolibre_connection(self.env, name='Auto', auto_confirm_order=True)

        sale = self._import(order(tags=['paid', 'fraud_risk_detected']), conn=conn)

        self.assertEqual(sale.state, 'draft')
        self.assertTrue(any('fraud' in (m.body or '') for m in sale.message_ids))

    def test_a_queued_job_holds_the_order_id_only_and_imports_it(self):
        self.fake.add_order(order(), shipment())
        job = self.conn._enqueue('import_order', payload={'order_id': ORDER})

        with patch.object(type(self.conn), '_mercadolibre_client', return_value=self.fake):
            job.run()

        self.assertEqual((job.state, json.loads(job.payload)), ('done', {'order_id': ORDER}))
        self.assertTrue(self.conn._record_for('sale.order', str(ORDER)))

    def test_a_throttled_import_is_retried_later_without_spending_an_attempt(self):
        self.fake.add_order(order(), shipment())
        self.fake.throttle = True
        job = self.conn._enqueue('import_order', payload={'order_id': ORDER, '_ucc_historical': True})

        with patch.object(type(self.conn), '_mercadolibre_client', return_value=self.fake):
            job.run()

        later = self.env['ucc.job'].search([('connection_id', '=', self.conn.id), ('state', '=', 'new')])
        self.assertEqual((job.attempts, json.loads(later.payload)), (0, {'order_id': ORDER, '_ucc_historical': True}))

    def test_an_orders_notification_imports_the_order(self):
        self.fake.add_order(order(), shipment())

        with patch.object(type(self.conn), '_mercadolibre_client', return_value=self.fake):
            self.conn._job_mercadolibre_notification({'topic': 'orders_v2', 'resource': '/orders/%d' % ORDER})

        self.assertTrue(self.conn._record_for('sale.order', str(ORDER)))

    def test_an_inbound_mapping_fills_the_order(self):
        self.env['ucc.mapping'].create({'connection_id': self.conn.id, 'model': 'sale.order', 'odoo_field': 'origin',
                                        'external_key': 'status', 'direction': 'in'})

        self.assertEqual(self._import(order()).origin, 'paid')


class TestFullOrders(OrderCase):
    """Orders Mercado Libre ships from its own warehouses (Full) create no Odoo delivery and reserve no stock."""

    def test_they_are_left_out_by_default(self):
        self.assertFalse(self._import(order(), shipment(logistic_type='fulfillment')))

    def test_an_imported_one_has_no_delivery_and_counts_as_delivered(self):
        self.mug.unlink()
        mug = storable(self.env, 10, list_price=1000.0)
        conn = mercadolibre_connection(self.env, name='Full', mercadolibre_import_full=True, auto_confirm_order=True)

        sale = self._import(order(), shipment(logistic_type='fulfillment'), conn=conn)

        self.assertEqual(sale.state, 'sale')
        self.assertFalse(sale.picking_ids)
        self.assertEqual(sale.order_line.qty_delivered, 2)
        self.assertEqual(mug.free_qty, 10)

    def test_a_seller_shipped_order_gets_its_delivery(self):
        self.mug.unlink()
        storable(self.env, 10)
        conn = mercadolibre_connection(self.env, name='Ship', auto_confirm_order=True)

        self.assertTrue(self._import(order(), conn=conn).picking_ids)
