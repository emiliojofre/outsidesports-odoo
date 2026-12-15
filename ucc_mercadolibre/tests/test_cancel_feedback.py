from unittest.mock import patch

from odoo.tests.common import TransactionCase

from .common import FakeMercadoLibreClient, mercadolibre_connection, order, order_item, shipment

ORDER = 2000009713473608


class TestCancelFeedback(TransactionCase):
    """Mercado Libre documents no seller cancel endpoint. Behind an option, an Odoo cancellation posts the "sale not
    completed" feedback (POST /orders/{id}/feedback, fulfilled false), which cancels the sale on Mercado Libre and
    returns the buyer's payment (feedback-on-sale, manage-sales)."""

    def setUp(self):
        super().setUp()
        self.env.ref('base.ARS').active = True
        self.env['product.product'].create({'name': 'Mug', 'default_code': 'MUG-1', 'taxes_id': False})
        self.fake = FakeMercadoLibreClient()

    def _sale(self, conn, data=None, ship=None):
        self.fake.add_order(data or order(), ship or shipment())
        with patch.object(type(conn), '_mercadolibre_client', return_value=self.fake):
            return conn._import_order({'order_id': (data or order())['id']})

    def _push(self, conn, sale):
        with patch.object(type(conn), '_mercadolibre_client', return_value=self.fake):
            return conn._export_order_status(sale)

    def _jobs(self, conn):
        return self.env['ucc.job'].search([('connection_id', '=', conn.id), ('operation', '=', 'export_order_status')])

    def test_off_by_default_an_odoo_cancellation_stays_in_odoo(self):
        conn = mercadolibre_connection(self.env)
        sale = self._sale(conn)

        sale.action_cancel()

        self.assertFalse(self._jobs(conn))
        self.assertFalse(self._push(conn, sale))
        self.assertFalse(self.fake.feedbacks)

    def test_an_odoo_cancellation_queues_the_feedback_when_asked(self):
        conn = mercadolibre_connection(self.env, mercadolibre_cancel_feedback=True)
        sale = self._sale(conn)

        sale.action_cancel()

        self.assertEqual(self._jobs(conn).res_id, sale.id)

    def test_the_not_completed_feedback_carries_the_reason_and_restocks_only_without_stock_push(self):
        conn = mercadolibre_connection(self.env, mercadolibre_cancel_feedback=True, mercadolibre_push_stock=False,
                                       mercadolibre_cancel_reason='UNAVAILABLE_PRODUCT')
        sale = self._sale(conn)
        sale.with_context(ucc_no_status_push=True).action_cancel()

        self.assertEqual(self._push(conn, sale), str(ORDER))

        order_id, payload = self.fake.feedbacks[0]
        self.assertEqual(order_id, ORDER)
        self.assertEqual((payload['fulfilled'], payload['rating'], payload['reason'], payload['restock_item']),
                         (False, 'neutral', 'UNAVAILABLE_PRODUCT', True))
        self.assertLessEqual(len(payload['message']), 160)

    def test_every_order_of_a_pack_gets_its_feedback(self):
        conn = mercadolibre_connection(self.env, mercadolibre_cancel_feedback=True)
        first, second = order(order_id=11, pack_id=900), order(order_id=12, pack_id=900, items=[order_item()])
        self.fake.add_order(second)
        self.fake.packs[900] = {'id': 900, 'orders': [{'id': 11}, {'id': 12}]}
        sale = self._sale(conn, first)
        sale.with_context(ucc_no_status_push=True).action_cancel()

        self._push(conn, sale)

        self.assertEqual([o for o, _p in self.fake.feedbacks], [11, 12])
        # Stock is Odoo's to push: Mercado Libre must not add the units back on top.
        self.assertFalse(self.fake.feedbacks[0][1]['restock_item'])

    def test_a_cancellation_that_came_from_mercado_libre_is_not_echoed(self):
        conn = mercadolibre_connection(self.env, mercadolibre_cancel_feedback=True)
        sale = self._sale(conn)

        self._sale(conn, order(status='cancelled'))

        self.assertEqual(sale.state, 'cancel')
        self.assertFalse(self._jobs(conn))

    def test_a_shipped_order_is_never_reported_as_not_completed(self):
        conn = mercadolibre_connection(self.env, mercadolibre_cancel_feedback=True)
        sale = self._sale(conn)
        sale.with_context(ucc_no_status_push=True).action_cancel()
        self.fake.shipments[44028792542]['status'] = 'shipped'

        self.assertFalse(self._push(conn, sale))

        self.assertFalse(self.fake.feedbacks)
        self.assertTrue(any('already shipped' in (m.body or '') for m in sale.message_ids))

    def test_a_refused_feedback_is_noted_and_not_retried(self):
        conn = mercadolibre_connection(self.env, mercadolibre_cancel_feedback=True)
        sale = self._sale(conn)
        sale.with_context(ucc_no_status_push=True).action_cancel()
        self.fake.feedback_refused = True

        self.assertFalse(self._push(conn, sale))

        self.assertTrue(any('cancel it on Mercado Libre' in (m.body or '') for m in sale.message_ids))

    def test_a_sales_order_back_in_progress_is_not_reported(self):
        conn = mercadolibre_connection(self.env, mercadolibre_cancel_feedback=True)
        sale = self._sale(conn)

        self.assertFalse(self._push(conn, sale))
        self.assertFalse(self.fake.feedbacks)
