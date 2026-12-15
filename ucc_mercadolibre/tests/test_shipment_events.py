from unittest.mock import patch

from odoo.tests.common import TransactionCase

from .common import FakeMercadoLibreClient, mercadolibre_connection, order, shipment
from .test_stock_price import storable

ORDER = 2000009713473608
SHIPMENT = 44028792542


class TestShipmentEvents(TransactionCase):
    """The shipments topic: the sales order shows the state of its Mercado Libre shipment, and where Mercado Libre
    carries the parcel the seller handed over (ME2, Flex), the Odoo delivery can follow it once shipped."""

    def setUp(self):
        super().setUp()
        self.env.ref('base.ARS').active = True
        self.mug = storable(self.env, 10)
        self.fake = FakeMercadoLibreClient()

    def _connection(self, **vals):
        return mercadolibre_connection(self.env, auto_confirm_order=True, **vals)

    def _import(self, conn, logistic_type='drop_off', mode='me2'):
        self.fake.add_order(order(), shipment(mode=mode, logistic_type=logistic_type))
        with patch.object(type(conn), '_mercadolibre_client', return_value=self.fake):
            return conn._import_order({'order_id': ORDER})

    def _notify(self, conn, status, substatus=None, resource='/shipments/%d' % SHIPMENT):
        self.fake.shipments[SHIPMENT].update(status=status, substatus=substatus)
        with patch.object(type(conn), '_mercadolibre_client', return_value=self.fake):
            jobs = conn._mercadolibre_receive_notification({
                'topic': 'shipments', 'resource': resource, 'user_id': conn.mercadolibre_user_id,
                'application_id': conn.mercadolibre_client_id})
            jobs.run()
        return jobs

    def _delivery(self, sale):
        return sale.picking_ids.filtered(lambda p: p.picking_type_code == 'outgoing')

    def test_the_import_keeps_the_shipment_status(self):
        sale = self._import(self._connection())

        self.assertEqual(sale.mercadolibre_shipment_status, 'ready_to_ship')

    def test_a_shipment_notification_updates_the_status_and_notes_it(self):
        conn = self._connection()
        sale = self._import(conn)

        jobs = self._notify(conn, 'shipped')

        self.assertEqual(jobs.mapped('state'), ['done'])
        self.assertEqual(sale.mercadolibre_shipment_status, 'shipped')
        self.assertTrue(any('shipped' in (m.body or '') for m in sale.message_ids))
        # Not asked to: the delivery stays for the warehouse to validate.
        self.assertNotEqual(self._delivery(sale).state, 'done')

    def test_the_delivery_can_follow_a_shipped_me2_parcel(self):
        conn = self._connection(mercadolibre_validate_shipped=True)
        sale = self._import(conn)
        self.assertEqual(self._delivery(sale).state, 'assigned')

        self._notify(conn, 'delivered')

        self.assertEqual(self._delivery(sale).state, 'done')
        self.assertEqual(sale.order_line.qty_delivered, 2)
        # Mercado Libre owns ME2 tracking: nothing goes back to it.
        self.assertFalse(self.fake.shipment_notifications or self.fake.shipment_updates)

    def test_a_delivery_that_is_not_reserved_is_left_to_the_warehouse(self):
        conn = self._connection(mercadolibre_validate_shipped=True)
        self.env['stock.quant']._update_available_quantity(self.mug, self.env.ref('stock.stock_location_stock'), -10)
        sale = self._import(conn)

        self._notify(conn, 'shipped')

        self.assertNotEqual(self._delivery(sale).state, 'done')
        self.assertTrue(any('validate' in (m.body or '') for m in sale.message_ids))

    def test_a_seller_shipped_order_is_never_validated_from_mercado_libre(self):
        # ME1: the seller ships and reports it; Odoo validating the delivery is what tells Mercado Libre.
        conn = self._connection(mercadolibre_validate_shipped=True)
        sale = self._import(conn, logistic_type='default', mode='me1')

        self._notify(conn, 'shipped')

        self.assertNotEqual(self._delivery(sale).state, 'done')

    def test_an_unknown_shipment_is_ignored(self):
        conn = self._connection()
        self._import(conn)
        self.fake.shipments[1] = shipment(shipment_id=1)

        jobs = self._notify(conn, 'shipped', resource='/shipments/1')

        self.assertEqual(jobs.mapped('state'), ['done'])

    def test_a_re_read_order_refreshes_its_shipment_status(self):
        conn = self._connection()
        sale = self._import(conn)
        self.fake.shipments[SHIPMENT]['status'] = 'delivered'

        with patch.object(type(conn), '_mercadolibre_client', return_value=self.fake):
            conn._import_order({'order_id': ORDER})

        self.assertEqual(sale.mercadolibre_shipment_status, 'delivered')
