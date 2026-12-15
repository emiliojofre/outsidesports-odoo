import json
from datetime import datetime, timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests.common import TransactionCase

from ..models import ucc_connection as module
from .common import SELLER, FakeMercadoLibreClient, mercadolibre_connection, order, shipment


class PullCase(TransactionCase):

    def setUp(self):
        super().setUp()
        self.env.ref('base.ARS').active = True
        self.env['product.product'].create({'name': 'Mug', 'default_code': 'MUG-1', 'taxes_id': False})
        self.fake = FakeMercadoLibreClient()

    def _pull(self, conn, method='_mercadolibre_pull'):
        with patch.object(type(conn), '_mercadolibre_client', return_value=self.fake):
            return getattr(conn, method)()

    def _jobs(self, conn, operation='import_order'):
        return self.env['ucc.job'].search([('connection_id', '=', conn.id), ('operation', '=', operation)])


class TestScheduledPull(PullCase):
    """The fallback to notifications (Mercado Libre drops them after an hour): a scheduled pull of the orders updated
    since the last run, the missed notifications, and a re-read of open orders (the seller search hides cancelled ones)."""

    def test_pull_queues_an_import_per_updated_order_with_its_id_only(self):
        conn = mercadolibre_connection(self.env, mercadolibre_orders_pulled_until=datetime(2026, 11, 1, 9, 30))
        self.fake.add_order(order(order_id=1))
        self.fake.add_order(order(order_id=2))

        self._pull(conn)

        self.assertEqual(sorted(json.loads(j.payload)['order_id'] for j in self._jobs(conn)), [1, 2])
        self.assertEqual(json.loads(self._jobs(conn)[0].payload).keys(), {'order_id'})

    def test_pull_reads_back_an_hour_since_the_search_has_hour_granularity(self):
        conn = mercadolibre_connection(self.env, mercadolibre_orders_pulled_until=datetime(2026, 11, 1, 9, 30))
        before = fields.Datetime.now() - timedelta(seconds=1)

        self._pull(conn)

        self.assertEqual(self.fake.order_searches[0], ('2026-11-01T08:00:00.000-00:00', 0))
        self.assertGreaterEqual(conn.mercadolibre_orders_pulled_until, before)

    def test_pull_walks_every_page(self):
        conn = mercadolibre_connection(self.env, mercadolibre_orders_pulled_until=datetime(2026, 11, 1))
        for index in range(5):
            self.fake.add_order(order(order_id=index + 1))
        self.fake.page_size = 2

        self._pull(conn)

        self.assertEqual(len(self._jobs(conn)), 5)
        self.assertEqual([offset for _since, offset in self.fake.order_searches], [0, 2, 4])

    def test_orders_the_import_would_skip_are_not_queued(self):
        conn = mercadolibre_connection(self.env, mercadolibre_orders_pulled_until=datetime(2026, 11, 1))
        self.fake.add_order(order(order_id=1, status='payment_in_process'))

        self._pull(conn)

        self.assertFalse(self._jobs(conn))

    def test_enabling_the_pull_starts_it_from_now(self):
        before = fields.Datetime.now() - timedelta(seconds=1)

        created = mercadolibre_connection(self.env, mercadolibre_auto_pull_orders=True)
        stale = mercadolibre_connection(self.env, name='Stale', mercadolibre_orders_pulled_until=datetime(2026, 1, 1))
        stale.mercadolibre_auto_pull_orders = True

        self.assertGreaterEqual(created.mercadolibre_orders_pulled_until, before)
        self.assertGreaterEqual(stale.mercadolibre_orders_pulled_until, before)

    def test_a_throttled_pull_keeps_its_watermark(self):
        conn = mercadolibre_connection(self.env, mercadolibre_orders_pulled_until=datetime(2026, 11, 1, 9))
        self.fake.throttle = True

        self._pull(conn)

        self.assertEqual(conn.mercadolibre_orders_pulled_until, datetime(2026, 11, 1, 9))

    def test_missed_notifications_of_the_seller_are_queued_once(self):
        conn = mercadolibre_connection(self.env, mercadolibre_orders_pulled_until=datetime(2026, 11, 1))
        self.fake.missed = [
            {'_id': 'a', 'topic': 'orders_v2', 'resource': '/orders/7', 'user_id': SELLER, 'sent': '2026-11-01T10:00:00.000Z'},
            {'_id': 'b', 'topic': 'items', 'resource': '/items/MLA1', 'user_id': 1, 'sent': '2026-11-01T10:01:00.000Z'},
            {'_id': 'c', 'topic': 'questions', 'resource': '/questions/1', 'user_id': SELLER, 'sent': '2026-11-01T10:02:00.000Z'}]

        self._pull(conn)
        self._pull(conn)

        jobs = self._jobs(conn, 'mercadolibre_notification')
        self.assertEqual([json.loads(j.payload) for j in jobs], [{'topic': 'orders_v2', 'id': '7'}])

    def test_open_imported_orders_are_read_again_to_catch_cancellations(self):
        conn = mercadolibre_connection(self.env, mercadolibre_orders_pulled_until=datetime(2026, 11, 1))
        self.fake.add_order(order(order_id=5), shipment())
        with patch.object(type(conn), '_mercadolibre_client', return_value=self.fake):
            sale = conn._import_order({'order_id': 5})
        self.fake.orders.clear()  # the seller search no longer returns it (cancelled orders are hidden)
        sale.mercadolibre_checked_at = fields.Datetime.now() - timedelta(hours=7)

        self._pull(conn)

        self.assertEqual([json.loads(j.payload) for j in self._jobs(conn)], [{'order_id': 5}])

    def test_cron_pulls_enabled_connections_each_isolated(self):
        broken = mercadolibre_connection(self.env, name='Broken', mercadolibre_auto_pull_orders=True)
        working = mercadolibre_connection(self.env, name='Working', mercadolibre_auto_pull_orders=True)
        disabled = mercadolibre_connection(self.env, name='Off')
        self.fake.add_order(order(order_id=1))

        def client(conn):
            if conn == broken:
                raise OSError('Mercado Libre unreachable')
            return self.fake

        with patch.object(self.env.registry['ucc.connection'], '_mercadolibre_client', client), \
             self.assertLogs('odoo.addons.ucc_mercadolibre.models.ucc_connection', level='ERROR') as logs:
            self.env['ucc.connection']._mercadolibre_cron_pull()

        self.assertIn('Broken', logs.output[0])
        self.assertTrue(self._jobs(working))
        self.assertFalse(self._jobs(disabled))

    def test_cron_skips_a_disconnected_connection_quietly_with_one_note(self):
        conn = mercadolibre_connection(self.env, name='Disconnected', mercadolibre_auto_pull_orders=True,
                                       mercadolibre_access_token=False, mercadolibre_refresh_token=False,
                                       mercadolibre_token_expires_at=False)

        with patch.object(self.env.registry['ucc.connection'], '_mercadolibre_client',
                          side_effect=AssertionError('no call expected')), \
             self.assertNoLogs('odoo.addons.ucc_mercadolibre.models.ucc_connection', level='WARNING'):
            self.env['ucc.connection']._mercadolibre_cron_pull()
            self.env['ucc.connection']._mercadolibre_cron_pull()

        self.assertEqual(conn.mercadolibre_setup_notes.lower().count('authorize'), 1)

    def test_cron_skips_a_connection_whose_grant_was_refused(self):
        module.TOKEN_MEMO.clear()
        conn = mercadolibre_connection(self.env, name='Revoked', mercadolibre_auto_pull_orders=True,
                                       mercadolibre_token_expires_at=fields.Datetime.now())
        refused = module.MercadoLibreAuthError('refused', 400, 'invalid_grant')

        with patch.object(module, 'request_token', side_effect=refused), \
             self.assertNoLogs('odoo.addons.ucc_mercadolibre.models.ucc_connection', level='WARNING'):
            self.env['ucc.connection']._mercadolibre_cron_pull()

        self.assertFalse(conn.mercadolibre_refresh_token)
        self.assertIn('authorize', conn.mercadolibre_setup_notes.lower())

    def test_cron_renews_an_expiring_token_before_the_pull_writes_the_connection(self):
        # The renewal commits the connection in a transaction of its own: in production the cron then starts a new
        # transaction, or writing the watermark on the same row would fail on a serialization error.
        module.TOKEN_MEMO.clear()
        conn = mercadolibre_connection(self.env, name='Expiring', mercadolibre_auto_pull_orders=True,
                                       mercadolibre_token_expires_at=fields.Datetime.now())
        renewed = {'access_token': 'APP_USR-2', 'refresh_token': 'TG-2', 'expires_in': 10800, 'user_id': SELLER}
        calls = []

        def client(connection):
            calls.append('pull')
            return self.fake

        def renew(*args):
            calls.append('renew')
            return renewed

        with patch.object(self.env.registry['ucc.connection'], '_mercadolibre_client', client), \
             patch.object(module, 'request_token', side_effect=renew):
            self.env['ucc.connection']._mercadolibre_cron_pull()

        self.assertEqual(calls, ['renew', 'pull'])
        self.assertEqual(conn.mercadolibre_refresh_token, 'TG-2')

    def test_the_dashboard_reads_the_mercadolibre_settings(self):
        conn = mercadolibre_connection(self.env, mercadolibre_auto_pull_orders=True)

        health = conn._dashboard_health()

        self.assertTrue(health['scheduled_pull'] and health['last_pull'])


class TestHistoricalImport(PullCase):

    def test_the_button_queues_history_without_the_workflow_and_leaves_the_watermark_alone(self):
        conn = mercadolibre_connection(self.env, auto_confirm_order=True, mercadolibre_import_days=30)
        self.fake.add_order(order(order_id=9), shipment())

        result = self._pull(conn, 'action_import_orders')
        jobs = self._jobs(conn)
        with patch.object(type(conn), '_mercadolibre_client', return_value=self.fake):
            jobs.run()

        self.assertEqual(result['params']['type'], 'success')
        self.assertEqual(json.loads(jobs.payload), {'order_id': 9, '_ucc_historical': True})
        self.assertEqual(conn._record_for('sale.order', '9').state, 'draft')
        self.assertFalse(conn.mercadolibre_orders_pulled_until)
