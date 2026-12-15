import json
from unittest.mock import patch

from odoo.tests import HttpCase, tagged

from .common import APP, SELLER, mercadolibre_connection


def notification(topic='orders_v2', resource='/orders/2195160686', user_id=SELLER, application_id=APP):
    return json.dumps({'_id': 'f9f08571', 'resource': resource, 'user_id': user_id, 'topic': topic,
                       'application_id': application_id, 'attempts': 1, 'sent': '2019-10-30T16:19:20.129Z',
                       'received': '2019-10-30T16:19:20.106Z'}).encode()


@tagged('post_install', '-at_install')
class TestNotificationEndpoint(HttpCase):
    """Notifications are not signed: the endpoint answers 200 at once (Mercado Libre wants it within 500 ms), trusts
    nothing in the body but the resource it names, and only queues a job when the application and the seller are a
    connection's and the resource fits its topic. The job reads the resource with the seller's token."""

    URL = '/ucc/mercadolibre/notifications'

    def setUp(self):
        super().setUp()
        self.conn = mercadolibre_connection(self.env)

    def _post(self, body):
        return self.url_open(self.URL, data=body, headers={'Content-Type': 'application/json'})

    def _jobs(self):
        return self.env['ucc.job'].search([('connection_id', '=', self.conn.id), ('operation', '=', 'mercadolibre_notification')])

    def test_an_order_notification_queues_its_resource_only(self):
        response = self._post(notification())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(self._jobs().payload), {'topic': 'orders_v2', 'id': '2195160686'})

    def test_the_seller_id_may_come_as_a_string(self):
        self._post(notification(user_id=str(SELLER), topic='items', resource='/items/MLA820048955'))

        self.assertEqual(json.loads(self._jobs().payload), {'topic': 'items', 'id': 'MLA820048955'})

    def test_a_duplicate_waiting_in_the_queue_is_not_queued_twice(self):
        self._post(notification())
        self._post(notification())

        self.assertEqual(len(self._jobs()), 1)

    def test_another_application_or_seller_is_acknowledged_but_ignored(self):
        for body in (notification(application_id=1), notification(user_id=1)):
            self.assertEqual(self._post(body).status_code, 200)
        self.assertFalse(self._jobs())

    def test_a_resource_that_does_not_fit_its_topic_is_ignored(self):
        for resource in ('/users/1', '/orders/1/../../users/me', 'https://evil.example/orders/1', '/orders/abc'):
            self._post(notification(resource=resource))
        self._post(notification(topic='questions', resource='/questions/1'))
        self.assertFalse(self._jobs())

    def test_a_shipment_notification_is_queued(self):
        self._post(notification(topic='shipments', resource='/shipments/44028792542'))

        self.assertEqual(json.loads(self._jobs().payload), {'topic': 'shipments', 'id': '44028792542'})

    def test_an_oversized_body_is_acknowledged_but_never_read(self):
        body = json.loads(notification())
        body['padding'] = 'x' * 20000

        self.assertEqual(self._post(json.dumps(body).encode()).status_code, 200)
        self.assertFalse(self._jobs())

    def test_a_malformed_body_is_acknowledged(self):
        self.assertEqual(self._post(b'not json').status_code, 200)
        self.assertFalse(self._jobs())

    def test_the_documented_source_addresses_can_be_required(self):
        self.conn.mercadolibre_check_source_ip = True

        self._post(notification())

        # The test client calls from 127.0.0.1, not one of Mercado Libre's documented addresses.
        self.assertFalse(self._jobs())
