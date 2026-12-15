"""Thin Mercado Libre API client: the network boundary of the adapter, patched out in unit tests.

Pinned from the offline copy of Mercado Libre's developer documentation in docs/api/mercadolibre (retrieved
2026-11-02; each section names its source page and that page's last update):
- OAuth 2.0 authorization code grant (optional PKCE), tokens from POST /oauth/token with a form body; the
  refresh token is single-use and rotates; expiry from the returned expires_in (section A1);
- every call on https://api.mercadolibre.com with `Authorization: Bearer` (A2); 429 = back off with jitter,
  no Retry-After is documented (A5);
- orders and shipments read with `x-format-new: true` (C, D); User Products stock with `x-version` (B.5).
"""
import base64
import hashlib
import random
import re
import secrets
import time
from urllib.parse import urlencode

import requests

API = 'https://api.mercadolibre.com'
# In-call retries on HTTP 429 before the operation goes back to the job queue.
MAX_THROTTLE_RETRIES = 2
MAX_BACKOFF = 30.0
# A throttled operation is queued again this many seconds later.
THROTTLE_DEFER = 60.0
PAGE_SIZE = 50
# Item multiget takes at most 20 ids (section B.1).
MULTIGET_SIZE = 20
# Resource paths a notification may name (checked before any call: notifications are not signed).
_SAFE_PATH = re.compile(r'^/[A-Za-z0-9_\-./]+$')


class MercadoLibreError(Exception):
    """Mercado Libre answered with an error (its message and causes are carried along)."""

    def __init__(self, message, status_code=None, error=None):
        super().__init__(message)
        self.status_code = status_code
        self.error = error


class MercadoLibreAuthError(MercadoLibreError):
    """The token endpoint refused a grant (invalid_grant: the seller must authorize the app again)."""


class MercadoLibreThrottled(MercadoLibreError):
    """Mercado Libre keeps answering 429: the operation should be retried later."""

    def __init__(self, message, retry_after=THROTTLE_DEFER):
        super().__init__(message, status_code=429, error='local_rate_limited')
        self.retry_after = retry_after


# --- Pure helpers (unit-tested without a client) ------------------------------------------------

def new_code_verifier():
    """A PKCE code verifier (43 to 128 URL-safe characters)."""
    return secrets.token_urlsafe(64)[:96]


def pkce_challenge(verifier):
    """The S256 code challenge of a verifier: base64url (no padding) of its SHA-256 (RFC 7636)."""
    digest = hashlib.sha256(verifier.encode('ascii')).digest()
    return base64.urlsafe_b64encode(digest).decode('ascii').rstrip('=')


def consent_url(authorization_url, client_id, redirect_uri, state, code_challenge=None):
    """The page where the seller grants the application access to their account."""
    params = {'response_type': 'code', 'client_id': client_id, 'redirect_uri': redirect_uri, 'state': state}
    if code_challenge:
        params.update(code_challenge=code_challenge, code_challenge_method='S256')
    return '%s?%s' % (authorization_url, urlencode(params))


def backoff_delay(attempt):
    """Exponential back-off with jitter (the documented 429 advice), capped."""
    return min(2.0 ** attempt + random.random(), MAX_BACKOFF)


def _body(response):
    try:
        return response.json()
    except ValueError:
        return None


def error_message(response):
    """Mercado Libre's error text: its message (or error) and the messages of its causes."""
    body = _body(response)
    if not isinstance(body, dict):
        return 'HTTP %s' % response.status_code
    text = body.get('message') or body.get('error_description') or body.get('error') or 'HTTP %s' % response.status_code
    causes = [c.get('message') or c.get('code') for c in body.get('cause') or [] if isinstance(c, dict)]
    causes = [str(c) for c in causes if c]
    return '%s: %s' % (text, '; '.join(causes)) if causes else str(text)


def request_token(client_id, client_secret, data, timeout=30):
    """POST /oauth/token with the grant in a form body (never the query string); the token answer, or
    MercadoLibreAuthError naming the documented error code (never the secret or a token)."""
    body = dict(data)
    body = {'grant_type': body.pop('grant_type'), 'client_id': client_id, 'client_secret': client_secret, **body}
    response = requests.request('POST', API + '/oauth/token', data=body, timeout=timeout, headers={
        'accept': 'application/json', 'content-type': 'application/x-www-form-urlencoded'})
    payload = _body(response) or {}
    if not isinstance(payload, dict):
        payload = {}
    if response.status_code == 429:
        raise MercadoLibreThrottled('Mercado Libre rate limited the token request: retry later.')
    if response.status_code >= 500 or (response.status_code < 400 and not payload.get('access_token')):
        # An outage (or an answer without a token) says nothing about the grant: never a refusal, so the caller
        # keeps the refresh token and tries again later.
        raise MercadoLibreError('Mercado Libre could not answer the token request (HTTP %s): retry later.'
                                % response.status_code, status_code=response.status_code)
    if response.status_code >= 400:
        error = payload.get('error') or 'http_%s' % response.status_code
        raise MercadoLibreAuthError('Mercado Libre refused the authorization (%s): %s' % (
            error, payload.get('error_description') or payload.get('message') or ''), status_code=response.status_code,
            error=error)
    return payload


class MercadoLibreClient:
    """Mercado Libre API client for one seller (its access token; `renew` returns a fresh one)."""

    def __init__(self, access_token, renew=None, sleep=time.sleep, timeout=30):
        self.access_token = access_token or ''
        self.renew = renew
        self.sleep = sleep
        self.timeout = timeout

    # --- transport ---------------------------------------------------------------------------

    def _request(self, method, path, params=None, json=None, headers=None):
        """One call (the response): the token renewed once on a 401, a 429 retried with back-off then raised as
        MercadoLibreThrottled, an error raised as MercadoLibreError. 206 (partial content) is a success."""
        if not _SAFE_PATH.match(path or '') or '..' in path or path.startswith('//'):
            raise ValueError('Not a Mercado Libre API path: %r' % path)
        attempt, renewed = 0, False
        while True:
            sent = {'Authorization': 'Bearer %s' % self.access_token, 'Accept': 'application/json'}
            sent.update(headers or {})
            response = requests.request(method, API + path, params=params, json=json, headers=sent, timeout=self.timeout)
            if response.status_code == 401 and self.renew and not renewed:
                renewed = True
                self.access_token = self.renew()
                continue
            if response.status_code == 429:
                if attempt >= MAX_THROTTLE_RETRIES:
                    raise MercadoLibreThrottled('Mercado Libre rate limited the call: retry later.')
                self.sleep(backoff_delay(attempt))
                attempt += 1
                continue
            break
        if response.status_code >= 400:
            body = _body(response) or {}
            raise MercadoLibreError('Mercado Libre answered %s on %s %s: %s' % (
                response.status_code, method, path, error_message(response)), status_code=response.status_code,
                error=body.get('error') if isinstance(body, dict) else None)
        return response

    def _call(self, method, path, params=None, json=None, headers=None):
        return _body(self._request(method, path, params=params, json=json, headers=headers))

    # --- users ---------------------------------------------------------------------------------

    def get_me(self):
        return self._call('GET', '/users/me') or {}

    def get_user(self, user_id):
        return self._call('GET', '/users/%s' % int(user_id)) or {}

    def revoke(self, user_id, app_id):
        """Revoke the application's grant for the seller (DELETE /users/{id}/applications/{app})."""
        return self._call('DELETE', '/users/%s/applications/%s' % (int(user_id), int(app_id)))

    def get_resource(self, path):
        """The resource a notification names (a checked path of the API)."""
        return self._call('GET', path)

    def missed_feeds(self, app_id, offset=0, limit=10):
        body = self._call('GET', '/missed_feeds', params={'app_id': app_id, 'offset': offset, 'limit': limit}) or {}
        return body.get('messages') or []

    # --- items -----------------------------------------------------------------------------------

    def scan_item_ids(self, user_id, scroll_id=None):
        """One page of the seller's item ids in scan mode: (ids, next scroll id or None at the end)."""
        params = {'search_type': 'scan', 'limit': PAGE_SIZE}
        if scroll_id:
            params['scroll_id'] = scroll_id
        body = self._call('GET', '/users/%s/items/search' % int(user_id), params=params) or {}
        results = body.get('results')
        return (results or []), (body.get('scroll_id') if results else None)

    def get_item(self, item_id, attributes=None):
        """An item with its variations' attributes (SELLER_SKU lives there: include_attributes=all)."""
        params = {'include_attributes': 'all'}
        if attributes:
            params['attributes'] = attributes
        return self._call('GET', '/items/%s' % item_id, params=params) or {}

    def update_item(self, item_id, payload):
        return self._call('PUT', '/items/%s' % item_id, json=payload) or {}

    def get_migration(self, item_id):
        return self._call('GET', '/items/%s/migration_live_listing' % item_id) or {}

    def get_user_product_stock(self, user_product_id):
        """(stock, x-version) of a User Product: its locations and the version a stock PUT must send back."""
        response = self._request('GET', '/user-products/%s/stock' % user_product_id)
        version = next((v for k, v in (response.headers or {}).items() if k.lower() == 'x-version'), None)
        return _body(response) or {}, version

    def put_user_product_stock(self, user_product_id, location_type, payload, version):
        return self._call('PUT', '/user-products/%s/stock/type/%s' % (user_product_id, location_type), json=payload,
                          headers={'x-version': str(version), 'Content-Type': 'application/json'})

    # --- orders, packs, shipments ------------------------------------------------------------------

    _NEW_FORMAT = {'x-format-new': 'true'}

    def search_orders(self, seller_id, updated_from, offset=0):
        """(orders, total) of the seller's orders updated since `updated_from`, oldest first."""
        body = self._call('GET', '/orders/search', params={
            'seller': int(seller_id), 'order.date_last_updated.from': updated_from, 'sort': 'date_asc',
            'offset': offset, 'limit': PAGE_SIZE}, headers=self._NEW_FORMAT) or {}
        return body.get('results') or [], int((body.get('paging') or {}).get('total') or 0)

    def get_order(self, order_id):
        return self._call('GET', '/orders/%s' % int(order_id), headers=self._NEW_FORMAT) or {}

    def get_pack(self, pack_id):
        return self._call('GET', '/packs/%s' % int(pack_id)) or {}

    def get_shipment(self, shipment_id):
        return self._call('GET', '/shipments/%s' % int(shipment_id), headers=self._NEW_FORMAT) or {}

    def get_billing_info(self, site_id, billing_info_id):
        return self._call('GET', '/orders/billing-info/%s/%s' % (site_id, billing_info_id)) or {}

    def notify_shipped(self, shipment_id, payload):
        """ME1: tell Mercado Libre the seller shipped (POST /shipments/{id}/seller_notifications)."""
        return self._call('POST', '/shipments/%s/seller_notifications' % int(shipment_id), json=payload,
                          headers={'Content-Type': 'application/json'})

    def update_shipment(self, shipment_id, payload):
        """Custom shipping: PUT /shipments/{id} with the tracking number and the shipped status."""
        return self._call('PUT', '/shipments/%s' % int(shipment_id), json=payload,
                          headers={'Content-Type': 'application/json'})

    def post_feedback(self, order_id, payload):
        """The seller's feedback on a sale (POST /orders/{id}/feedback, feedback-on-sale); fulfilled false cancels it."""
        return self._call('POST', '/orders/%s/feedback' % int(order_id), json=payload,
                          headers={'Content-Type': 'application/json'})

    def get_labels(self, shipment_ids):
        """The PDF label of ME2 shipments (at most 50 ids per call)."""
        response = self._request('GET', '/shipment_labels', params={
            'shipment_ids': ','.join(str(int(s)) for s in shipment_ids), 'response_type': 'pdf'})
        return response.content
