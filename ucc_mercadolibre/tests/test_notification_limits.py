import json
from unittest.mock import patch

from odoo.tests.common import TransactionCase

from ..models.mercadolibre_client import MercadoLibreError
from .common import APP, SELLER, FakeMercadoLibreClient, mercadolibre_connection


def body(topic='orders_v2', resource='/orders/2195160686'):
    return {'resource': resource, 'user_id': SELLER, 'topic': topic, 'application_id': APP}


class TestNotificationLimits(TransactionCase):
    """Notifications are not signed: queueing one must stay cheap and bounded. A job holds a topic and an id only,
    one per resource while it waits, and a connection takes a bounded number of them; the scheduled pull and the
    re-reads catch up on what is dropped."""

    def setUp(self):
        super().setUp()
        self.conn = mercadolibre_connection(self.env)
        self.model = self.env['ucc.connection'].sudo()

    def _jobs(self):
        return self.env['ucc.job'].search([('connection_id', '=', self.conn.id),
                                           ('operation', '=', 'mercadolibre_notification')])

    def test_a_job_holds_the_topic_and_the_id_only(self):
        self.model._mercadolibre_receive_notification(body())
        self.model._mercadolibre_receive_notification(body('shipments', '/shipments/44028792542'))
        self.model._mercadolibre_receive_notification(body('items', '/items/MLA820048955'))

        self.assertEqual(sorted(json.loads(j.payload)['id'] for j in self._jobs()),
                         ['2195160686', '44028792542', 'MLA820048955'])
        self.assertEqual({tuple(sorted(json.loads(j.payload))) for j in self._jobs()}, {('id', 'topic')})

    def test_the_legacy_orders_topic_is_the_same_resource(self):
        self.model._mercadolibre_receive_notification(body('orders'))
        self.model._mercadolibre_receive_notification(body('orders_v2'))

        self.assertEqual([json.loads(j.payload) for j in self._jobs()], [{'topic': 'orders_v2', 'id': '2195160686'}])

    def test_a_connection_takes_a_bounded_number_of_waiting_notifications(self):
        with patch.object(type(self.conn), '_MERCADOLIBRE_MAX_WAITING_NOTIFICATIONS', 3):
            for index in range(5):
                self.model._mercadolibre_receive_notification(body(resource='/orders/%d' % (index + 1)))

        self.assertEqual(len(self._jobs()), 3)

    def test_a_job_queued_before_the_change_still_runs(self):
        fake = FakeMercadoLibreClient()
        with patch.object(type(self.conn), '_mercadolibre_client', return_value=fake), \
             patch.object(type(self.conn), '_import_order', return_value=True) as imported:
            self.conn._job_mercadolibre_notification({'topic': 'orders_v2', 'resource': '/orders/7'})

        self.assertEqual(imported.call_args.args[0], {'order_id': 7})

    def test_a_resource_the_seller_cannot_read_is_dropped_without_retries(self):
        # A forged notification may name another seller's order: Mercado Libre answers 403/404, nothing to retry.
        fake = FakeMercadoLibreClient()
        job = self.conn._enqueue('mercadolibre_notification', payload={'topic': 'orders_v2', 'id': '1'})
        with patch.object(type(self.conn), '_mercadolibre_client', return_value=fake):
            job.run()

        self.assertEqual(job.state, 'done')

    def test_another_error_still_fails_the_job(self):
        fake = FakeMercadoLibreClient()
        job = self.conn._enqueue('mercadolibre_notification', payload={'topic': 'orders_v2', 'id': '1'})
        with patch.object(type(self.conn), '_mercadolibre_client', return_value=fake), \
             patch.object(type(fake), 'get_order', side_effect=MercadoLibreError('boom', status_code=500)):
            job.run()

        self.assertNotEqual(job.state, 'done')
