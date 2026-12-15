from odoo.tests.common import TransactionCase


class TestTrackingTrigger(TransactionCase):
    """Only a transfer that reaches the customer offers its tracking number to the bound stores:
    a return or an internal pick/pack step carrying a reference must not report a shipment."""

    def setUp(self):
        super().setUp()
        if 'carrier_tracking_ref' not in self.env['stock.picking']._fields:
            self.skipTest('The tracking reference comes with the delivery module')
        self.conn = self.env['ucc.connection'].create({'name': 'Store', 'push_tracking': True})
        partner = self.env['res.partner'].create({'name': 'Jane'})
        self.order = self.env['sale.order'].create({'partner_id': partner.id})
        self.conn._bind(self.order, '123')
        self.warehouse = self.env['stock.warehouse'].search([], limit=1)
        self.customers = self.env.ref('stock.stock_location_customers')

    def _picking(self, picking_type, source, destination):
        picking = self.env['stock.picking'].create({
            'picking_type_id': picking_type.id,
            'location_id': source.id,
            'location_dest_id': destination.id,
            'partner_id': self.order.partner_id.id,
            'carrier_tracking_ref': 'TRACK1',
        })
        picking.sale_id = self.order.id
        return picking

    def _tracking_jobs(self):
        return self.env['ucc.job'].search(
            [('connection_id', '=', self.conn.id), ('operation', '=', 'export_tracking')])

    def test_a_delivery_to_the_customer_queues_the_tracking(self):
        self._picking(self.warehouse.out_type_id, self.warehouse.lot_stock_id, self.customers)._ucc_notify_tracking()

        self.assertEqual(len(self._tracking_jobs()), 1)

    def test_a_return_from_the_customer_queues_nothing(self):
        self._picking(self.warehouse.in_type_id, self.customers, self.warehouse.lot_stock_id)._ucc_notify_tracking()

        self.assertFalse(self._tracking_jobs())

    def test_an_internal_step_queues_nothing(self):
        output = self.warehouse.wh_output_stock_loc_id or self.warehouse.lot_stock_id
        self._picking(self.warehouse.int_type_id, self.warehouse.lot_stock_id, output)._ucc_notify_tracking()

        self.assertFalse(self._tracking_jobs())
