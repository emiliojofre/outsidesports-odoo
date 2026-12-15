import base64
import hashlib
import json
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from odoo.tests.common import TransactionCase

from ..models import mercadolibre_client
from ..models.mercadolibre_client import (
    API, MercadoLibreAuthError, MercadoLibreClient, MercadoLibreError, MercadoLibreThrottled, backoff_delay,
    consent_url, new_code_verifier, pkce_challenge, request_token,
)


class FakeResponse:
    def __init__(self, status_code=200, body=None, headers=None, content=None):
        self.status_code = status_code
        self._body = body
        self.headers = headers or {}
        self.text = json.dumps(body) if body is not None else ''
        self.content = content if content is not None else self.text.encode()

    def json(self):
        if self._body is None:
            raise ValueError('no JSON body')
        return self._body


class Recorder:
    """Stands in for requests.request: answers the queued responses and records each call."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, **kwargs):
        self.calls.append(dict(kwargs, method=method, url=url))
        return self.responses.pop(0)


class TestAuthorization(TransactionCase):
    """OAuth 2.0 authorization code grant, as Mercado Libre documents it (section A1)."""

    def test_the_consent_url_carries_the_app_the_fixed_redirect_uri_and_the_state(self):
        url = consent_url('https://auth.mercadolibre.com.ar/authorization', '123', 'https://odoo.example/ucc/mercadolibre/oauth',
                          'st4te', code_challenge='abc')

        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        self.assertEqual((parsed.netloc, parsed.path), ('auth.mercadolibre.com.ar', '/authorization'))
        self.assertEqual(query, {'response_type': ['code'], 'client_id': ['123'], 'state': ['st4te'],
                                 'redirect_uri': ['https://odoo.example/ucc/mercadolibre/oauth'],
                                 'code_challenge': ['abc'], 'code_challenge_method': ['S256']})

    def test_without_pkce_no_challenge_is_sent(self):
        query = parse_qs(urlparse(consent_url('https://auth.mercadolibre.com.ar/authorization', '1', 'https://x/cb', 's')).query)

        self.assertNotIn('code_challenge', query)

    def test_the_s256_challenge_is_the_unpadded_base64url_sha256_of_the_verifier(self):
        # The Mercado Libre pages name S256 without spelling out the encoding: RFC 7636's is used.
        verifier = new_code_verifier()
        expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')

        self.assertEqual(pkce_challenge(verifier), expected)
        self.assertEqual(len(pkce_challenge(verifier)), 43)
        self.assertTrue(43 <= len(verifier) <= 128)
        self.assertRegex(verifier, r'^[A-Za-z0-9_\-]+$')

    def test_the_code_is_exchanged_in_a_form_body_never_the_query_string(self):
        recorder = Recorder(FakeResponse(200, {'access_token': 'APP_USR-1', 'token_type': 'bearer', 'expires_in': 10800,
                                               'scope': 'offline_access read write', 'user_id': 1234567,
                                               'refresh_token': 'TG-1'}))

        with patch.object(mercadolibre_client.requests, 'request', recorder):
            token = request_token('123', 'secret', {'grant_type': 'authorization_code', 'code': 'TG-code',
                                                    'redirect_uri': 'https://x/cb', 'code_verifier': 'v'})

        call = recorder.calls[0]
        self.assertEqual((call['method'], call['url']), ('POST', API + '/oauth/token'))
        self.assertEqual(call['data'], {'grant_type': 'authorization_code', 'client_id': '123', 'client_secret': 'secret',
                                        'code': 'TG-code', 'redirect_uri': 'https://x/cb', 'code_verifier': 'v'})
        self.assertNotIn('params', call)
        self.assertEqual(call['headers']['content-type'], 'application/x-www-form-urlencoded')
        self.assertEqual((token['refresh_token'], token['expires_in'], token['user_id']), ('TG-1', 10800, 1234567))

    def test_a_refused_grant_names_the_error_but_never_the_secret(self):
        recorder = Recorder(FakeResponse(400, {'error': 'invalid_grant', 'status': 400, 'cause': [],
                                               'error_description': 'Error validating grant.'}))

        with patch.object(mercadolibre_client.requests, 'request', recorder), self.assertRaises(MercadoLibreAuthError) as ctx:
            request_token('123', 'top-secret', {'grant_type': 'refresh_token', 'refresh_token': 'TG-old'})

        self.assertEqual(ctx.exception.error, 'invalid_grant')
        self.assertNotIn('top-secret', str(ctx.exception))
        self.assertNotIn('TG-old', str(ctx.exception))

    def test_a_token_endpoint_outage_is_not_a_refused_grant(self):
        # A 5xx says nothing about the grant: the refresh token must not be thrown away for it.
        recorder = Recorder(FakeResponse(503, None))

        with patch.object(mercadolibre_client.requests, 'request', recorder), self.assertRaises(MercadoLibreError) as ctx:
            request_token('123', 'top-secret', {'grant_type': 'refresh_token', 'refresh_token': 'TG-old'})

        self.assertNotIsInstance(ctx.exception, MercadoLibreAuthError)
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertNotIn('TG-old', str(ctx.exception))


class TestClient(TransactionCase):
    """Calls on api.mercadolibre.com: Bearer header, renewal once on 401, back-off on 429, 206 accepted."""

    def _client(self, renew=None):
        return MercadoLibreClient('APP_USR-1', renew=renew, sleep=lambda s: None)

    def test_every_call_sends_the_token_in_the_header_only(self):
        recorder = Recorder(FakeResponse(200, {'id': 1, 'site_id': 'MLA'}))

        with patch.object(mercadolibre_client.requests, 'request', recorder):
            self._client().get_me()

        call = recorder.calls[0]
        self.assertEqual(call['url'], API + '/users/me')
        self.assertEqual(call['headers']['Authorization'], 'Bearer APP_USR-1')
        self.assertNotIn('access_token', json.dumps(call.get('params') or {}))
        self.assertTrue(call['timeout'])

    def test_orders_and_shipments_are_read_in_the_new_format(self):
        recorder = Recorder(FakeResponse(200, {'id': 1}), FakeResponse(200, {'id': 2}))

        with patch.object(mercadolibre_client.requests, 'request', recorder):
            self._client().get_order(1)
            self._client().get_shipment(2)

        self.assertEqual([c['headers'].get('x-format-new') for c in recorder.calls], ['true', 'true'])

    def test_the_sale_feedback_is_posted_as_json_on_the_order(self):
        recorder = Recorder(FakeResponse(200, {}))
        payload = {'fulfilled': False, 'rating': 'neutral', 'message': 'Not completed', 'reason': 'OUT_OF_STOCK',
                   'restock_item': False}

        with patch.object(mercadolibre_client.requests, 'request', recorder):
            self._client().post_feedback(2000009713473608, payload)

        call = recorder.calls[0]
        self.assertEqual((call['method'], call['url'], call['json']),
                         ('POST', API + '/orders/2000009713473608/feedback', payload))

    def test_a_refused_token_is_renewed_once(self):
        renewed = []
        recorder = Recorder(FakeResponse(401, {'message': 'invalid access token'}), FakeResponse(200, {'id': 1}))

        def renew():
            renewed.append(1)
            return 'APP_USR-2'

        with patch.object(mercadolibre_client.requests, 'request', recorder):
            self._client(renew).get_me()

        self.assertEqual((len(renewed), recorder.calls[1]['headers']['Authorization']), (1, 'Bearer APP_USR-2'))

    def test_a_429_backs_off_then_raises_for_the_job_queue(self):
        sleeps = []
        recorder = Recorder(*[FakeResponse(429, {'message': 'too many requests'})] * 3)
        client = MercadoLibreClient('APP_USR-1', sleep=sleeps.append)

        with patch.object(mercadolibre_client.requests, 'request', recorder), self.assertRaises(MercadoLibreThrottled):
            client.get_me()

        self.assertEqual(len(sleeps), 2)
        self.assertTrue(sleeps[0] < sleeps[1])

    def test_the_backoff_grows_with_jitter_and_is_capped(self):
        self.assertTrue(1.0 <= backoff_delay(0) < 2.0)
        self.assertTrue(2.0 <= backoff_delay(1) < 3.0)
        self.assertLessEqual(backoff_delay(10), 30.0)

    def test_a_partial_answer_is_a_success(self):
        recorder = Recorder(FakeResponse(206, {'id': 1, 'buyer': {}}, headers={'X-Content-Missing': 'buyer'}))

        with patch.object(mercadolibre_client.requests, 'request', recorder):
            self.assertEqual(self._client().get_order(1)['id'], 1)

    def test_an_error_keeps_mercado_libre_message(self):
        recorder = Recorder(FakeResponse(400, {'message': 'Validation error', 'error': 'validation_error', 'status': 400,
                                               'cause': [{'message': 'price is invalid'}]}))

        with patch.object(mercadolibre_client.requests, 'request', recorder), self.assertRaises(MercadoLibreError) as ctx:
            self._client().update_item('MLA1', {'price': 10})

        self.assertIn('price is invalid', str(ctx.exception))
        self.assertEqual(ctx.exception.status_code, 400)

    def test_a_resource_path_from_a_notification_is_checked_before_any_call(self):
        for bad in ('https://evil.example/x', '//evil.example/x', '/orders/../users/1', 'orders/1'):
            with self.assertRaises(ValueError):
                self._client().get_resource(bad)

    def test_the_stock_version_header_is_read_and_sent_back(self):
        recorder = Recorder(FakeResponse(200, {'locations': [{'type': 'seller_warehouse', 'store_id': '9', 'quantity': 1}]},
                                         headers={'x-version': '7'}), FakeResponse(200, {}))
        client = self._client()

        with patch.object(mercadolibre_client.requests, 'request', recorder):
            stock, version = client.get_user_product_stock('MLAU1')
            client.put_user_product_stock('MLAU1', 'seller_warehouse', {'locations': stock['locations']}, version)

        self.assertEqual(version, '7')
        put = recorder.calls[1]
        self.assertEqual((put['method'], put['url']), ('PUT', API + '/user-products/MLAU1/stock/type/seller_warehouse'))
        self.assertEqual(put['headers']['x-version'], '7')
