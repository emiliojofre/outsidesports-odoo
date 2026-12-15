from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase

from .common import FakeMercadoLibreClient, mercadolibre_connection, shipment

SHIPMENT = 44028792542


class ShippingCase(TransactionCase):

    def setUp(self):
        super().setUp()
        self.fake = FakeMercadoLibreClient()
        self.conn = mercadolibre_connection(self.env)

    def _order(self, mode='me1', logistic_type='default', site=None):
        if site:
            self.conn.mercadolibre_site_id = site
        partner = self.env['res.partner'].create({'name': 'Juan'})
        sale = self.env['sale.order'].create({'partner_id': partner.id, 'mercadolibre_shipment_id': str(SHIPMENT),
                                              'mercadolibre_shipping_mode': mode,
                                              'mercadolibre_logistic_type': logistic_type})
        self.conn._bind(sale, '2000009713473608' if not self.conn._record_for('sale.order', '2000009713473608')
                        else str(sale.id))
        self.fake.shipments[SHIPMENT] = shipment(mode=mode, logistic_type=logistic_type)
        return sale

    def _picking(self, sale, tracking='OP123456789AR', incoming=False):
        warehouse = self.env['stock.warehouse'].search([], limit=1)
        stock, customers = warehouse.lot_stock_id, self.env.ref('stock.stock_location_customers')
        picking = self.env['stock.picking'].create({
            'picking_type_id': (warehouse.in_type_id if incoming else warehouse.out_type_id).id,
            'location_id': (customers if incoming else stock).id,
            'location_dest_id': (stock if incoming else customers).id,
            'partner_id': sale.partner_id.id, 'carrier_tracking_ref': tracking})
        picking.sale_id = sale.id
        picking.state = 'done'
        return picking

    def _export(self, picking):
        with patch.object(type(self.conn), '_mercadolibre_client', return_value=self.fake):
            return self.conn._export_tracking(picking)


class TestShipmentPush(ShippingCase):
    """The seller reports shipping only where it ships itself: ME1 (seller notification with the site's service id)
    and custom shipping (shipment PUT). Mercado Libre owns the tracking of ME2, Flex and Full."""

    def test_an_me1_shipment_is_notified_shipped_with_the_site_service_and_tracking(self):
        picking = self._picking(self._order('me1', 'default', site='MLB'))

        self.assertEqual(self._export(picking), '2000009713473608')

        shipment_id, payload = self.fake.shipment_notifications[0]
        self.assertEqual((shipment_id, payload['status'], payload['substatus']), (SHIPMENT, 'shipped', 'null'))
        self.assertEqual((payload['tracking_number'], payload['payload']['service_id']), ('OP123456789AR', 11))
        self.assertRegex(payload['payload']['date'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}\+00:00$')

    def test_a_custom_shipment_gets_its_tracking_and_the_shipped_status(self):
        picking = self._picking(self._order('custom', 'custom'))

        self._export(picking)

        self.assertEqual(self.fake.shipment_updates, [(SHIPMENT, {'tracking_number': 'OP123456789AR', 'status': 'shipped'})])

    def test_mercado_libre_owns_the_tracking_of_me2_flex_and_full(self):
        for logistic_type in ('drop_off', 'cross_docking', 'self_service', 'fulfillment'):
            picking = self._picking(self._order('me2', logistic_type))
            self.assertFalse(self._export(picking))
        self.assertFalse(self.fake.shipment_notifications or self.fake.shipment_updates)

    def test_a_partial_delivery_waits_for_the_last_one(self):
        sale = self._order('me1', 'default')
        first = self._picking(sale)
        backorder = self._picking(sale, tracking='OP2')
        backorder.state = 'assigned'

        self.assertFalse(self._export(first))
        backorder.state = 'done'
        self._export(backorder)

        self.assertEqual([p['tracking_number'] for _s, p in self.fake.shipment_notifications], ['OP2'])

    def test_a_shipment_shared_by_several_sales_orders_waits_for_all_their_deliveries(self):
        # One sales order per Mercado Libre order: the orders of a pack still share one shipment.
        first, second = self._order('me1', 'default'), self._order('me1', 'default')
        done = self._picking(first)
        waiting = self._picking(second, tracking='OP2')
        waiting.state = 'assigned'

        self.assertFalse(self._export(done))
        waiting.state = 'done'
        self._export(waiting)

        self.assertEqual([p['tracking_number'] for _s, p in self.fake.shipment_notifications], ['OP2'])

    def test_a_return_never_reports_the_shipment(self):
        sale = self._order('me1', 'default')
        self._picking(sale)
        back = self._picking(sale, tracking='RET1', incoming=True)

        self.assertFalse(self._export(back))

        self.assertFalse(self.fake.shipment_notifications)

    def test_a_validated_delivery_enqueues_the_push(self):
        conn = mercadolibre_connection(self.env, name='Push', push_tracking=True)
        sale = self.env['sale.order'].create({'partner_id': self.env['res.partner'].create({'name': 'J'}).id})
        conn._bind(sale, '1')
        picking = self._picking(sale)

        picking._ucc_notify_tracking()

        job = self.env['ucc.job'].search([('connection_id', '=', conn.id), ('operation', '=', 'export_tracking')])
        self.assertEqual(job.res_id, picking.id)

    def test_a_throttled_push_is_queued_again(self):
        picking = self._picking(self._order('custom', 'custom'))
        self.fake.throttle = True

        self.assertFalse(self._export(picking))

        job = self.env['ucc.job'].search([('connection_id', '=', self.conn.id), ('operation', '=', 'export_tracking')])
        self.assertEqual((job.attempts, bool(job.retry_after)), (0, True))

    def test_cancellations_are_not_pushed(self):
        # No seller cancel endpoint in the documentation: an Odoo cancellation stays in Odoo.
        sale = self._order()

        self.assertFalse(self.conn._export_order_status(sale))


class TestLabels(ShippingCase):
    """For ME2 shipments the seller prints Mercado Libre's label (GET /shipment_labels, PDF) from the delivery."""

    def test_the_label_is_attached_to_the_delivery(self):
        picking = self._picking(self._order('me2', 'drop_off'))

        with patch.object(type(self.conn), '_mercadolibre_client', return_value=self.fake):
            picking.action_mercadolibre_label()

        attachment = self.env['ir.attachment'].search([('res_model', '=', 'stock.picking'), ('res_id', '=', picking.id)])
        self.assertEqual((attachment.name, attachment.mimetype), ('mercadolibre-label-%d.pdf' % SHIPMENT, 'application/pdf'))
        self.assertEqual(self.fake.labels, [[SHIPMENT]])
        raw = attachment.raw
        self.assertEqual(getattr(raw, 'content', raw), b'%PDF-1.4 label')  # a BinaryValue on Odoo 20

    def test_no_label_where_the_seller_or_mercado_libre_ships_without_one(self):
        for mode, logistic_type in (('me1', 'default'), ('me2', 'fulfillment')):
            picking = self._picking(self._order(mode, logistic_type))
            with patch.object(type(self.conn), '_mercadolibre_client', return_value=self.fake), self.assertRaises(UserError):
                picking.action_mercadolibre_label()
