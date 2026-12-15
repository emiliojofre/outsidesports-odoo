import json
import logging
import re
import secrets
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import psycopg2

from odoo import api, fields, models
from odoo.modules import module as odoo_module
from odoo.exceptions import UserError

from .mercadolibre_client import (MercadoLibreAuthError, MercadoLibreClient, MercadoLibreError, MercadoLibreThrottled,
                                  consent_url,
                                  new_code_verifier, pkce_challenge, request_token)

_logger = logging.getLogger(__name__)

# {(database, connection id): (access token, expiry)}: a token renewed in its own transaction is visible at once to
# this worker, whose transaction may still read the previous one. Keyed by database too: one Odoo process serves
# several databases, whose connection ids repeat.
TOKEN_MEMO = {}

# The Odoo route Mercado Libre sends the seller back to (fixed: the redirect URI may not vary).
OAUTH_ROUTE = '/ucc/mercadolibre/oauth'
# Where Mercado Libre posts the notifications (the application's callback URL).
NOTIFICATION_ROUTE = '/ucc/mercadolibre/notifications'

# The topics the connector acts on, each with the only resource path it accepts and the id it keeps from it
# (notifications are not signed: a resource that does not fit its topic is never read, and a job holds the id only).
NOTIFICATION_RESOURCES = {
    'orders_v2': re.compile(r'/orders/(\d+)'),
    'orders': re.compile(r'/orders/(\d+)'),
    'items': re.compile(r'/items/([A-Z]{3}\d+)'),
    # products-receive-notifications names the topic ("creation and shipping changes to your confirmed sales") with
    # no payload example; the shipment is read by its id through GET /shipments/{id} (a Global Selling page shows
    # /marketplace/shipments/{id}).
    'shipments': re.compile(r'(?:/marketplace)?/shipments/(\d+)'),
}
# The id of each topic's resource, as a job holds it.
NOTIFICATION_IDS = {'orders_v2': re.compile(r'\d+'), 'items': re.compile(r'[A-Z]{3}\d+'),
                    'shipments': re.compile(r'\d+')}
# The legacy orders topic names the same resource as orders_v2: one job for both.
NOTIFICATION_TOPICS = {'orders': 'orders_v2'}

# The documented addresses Mercado Libre sends notifications from.
NOTIFICATION_SOURCE_IPS = ('54.88.218.97', '18.215.140.160', '18.213.114.129', '18.206.34.84', '35.236.253.169',
                           '35.245.91.34', '35.245.20.104', '35.186.182.146')


class UccConnection(models.Model):
    _inherit = 'ucc.connection'

    channel = fields.Selection(
        selection_add=[('mercadolibre', 'Mercado Libre')],
        ondelete={'mercadolibre': 'set null'},
    )
    # The seller's own application (Mercado Libre "My Applications"): app ID, secret key, the redirect URI below,
    # and the notification callback URL with its topics.
    mercadolibre_client_id = fields.Char(string='Mercado Libre app ID')
    mercadolibre_client_secret = fields.Char(string='Mercado Libre secret key')
    mercadolibre_auth_url = fields.Char(
        string='Mercado Libre authorization page', default='https://auth.mercadolibre.com.ar/authorization',
        help="The seller's country page: replace .com.ar by the country's domain (e.g. .com.mx, .com.br).")
    mercadolibre_use_pkce = fields.Boolean(
        string='Mercado Libre PKCE', default=True,
        help='Send a PKCE code challenge (mandatory when the application has the PKCE flow enabled).')
    mercadolibre_redirect_uri = fields.Char(
        string='Mercado Libre redirect URI', compute='_compute_mercadolibre_redirect_uri',
        help='Enter it as the redirect URI of the application, exactly.')
    mercadolibre_notification_url = fields.Char(
        string='Mercado Libre notifications callback URL', compute='_compute_mercadolibre_redirect_uri',
        help='Enter it as the notifications callback URL of the application (topics orders_v2, items and shipments).')
    mercadolibre_access_token = fields.Char(string='Mercado Libre access token', copy=False)
    mercadolibre_refresh_token = fields.Char(string='Mercado Libre refresh token', copy=False)
    mercadolibre_token_expires_at = fields.Datetime(string='Mercado Libre token expiry', copy=False, readonly=True)
    mercadolibre_oauth_state = fields.Char(string='Mercado Libre authorization state', copy=False, readonly=True)
    mercadolibre_code_verifier = fields.Char(string='Mercado Libre PKCE verifier', copy=False, readonly=True)
    mercadolibre_user_id = fields.Char(string='Mercado Libre seller ID', readonly=True, copy=False)
    mercadolibre_site_id = fields.Char(string='Mercado Libre site', readonly=True, copy=False)
    mercadolibre_nickname = fields.Char(string='Mercado Libre seller nickname', readonly=True, copy=False)
    mercadolibre_multi_origin = fields.Boolean(
        string='Mercado Libre multi-origin stock', readonly=True, copy=False,
        help='The seller has the warehouse_management tag: stock is written per warehouse.')
    mercadolibre_setup_notes = fields.Text(string='Mercado Libre setup notes', readonly=True, copy=False)
    mercadolibre_link_on_authorization = fields.Boolean(
        string='Mercado Libre link listings after authorization', default=False, copy=False,
        help='Set by the setup assistant: once the seller consents, link the listings in the background.')

    # Stock and price of the linked listings.
    mercadolibre_push_stock = fields.Boolean(string='Mercado Libre push stock', default=True)
    mercadolibre_stock_quantity_field = fields.Selection(
        [('free_qty', 'Free to use'), ('qty_available', 'On hand'), ('virtual_available', 'Forecast')],
        string='Mercado Libre stock quantity', default='free_qty', required=True)
    # Outside Sports: stock of one location (and its children) only, not of every internal location
    # (the CONSIGNACIÓN warehouse must not be sold on Mercado Libre).
    mercadolibre_stock_location_id = fields.Many2one(
        'stock.location', string='Ubicación de stock',
        default=lambda self: self.env['stock.warehouse'].search(
            [('company_id', '=', self.env.company.id)], order='sequence, id', limit=1).lot_stock_id,
        domain="[('usage', '=', 'internal')]",
        help='Solo se envía a Mercado Libre el stock de esta ubicación y sus sububicaciones. '
             'Vacía: todas las ubicaciones internas (incluye CONSIGNACIÓN).')
    mercadolibre_store_id = fields.Char(
        string='Mercado Libre warehouse',
        help='Multi-origin sellers: the store id of the Mercado Libre warehouse whose stock Odoo sets '
             '(GET /users/{id}/stores/search?tags=stock_location lists them).')
    mercadolibre_push_prices = fields.Boolean(string='Mercado Libre push prices', default=True)
    mercadolibre_pricelist_id = fields.Many2one(
        'product.pricelist', string='Mercado Libre price source', help='Price sent to the listings (else the sales price).')
    mercadolibre_prices_include_tax = fields.Boolean(
        string='Mercado Libre prices include tax', default=True,
        help='Buyers see prices with tax: prices sent to Mercado Libre include the Odoo product taxes, and order prices '
             'are taken as tax included.')

    # Orders.
    mercadolibre_order_statuses = fields.Char(
        string='Mercado Libre order statuses to import', default='paid',
        help='Comma-separated order statuses imported (paid, partially_paid, payment_in_process, confirmed...). '
             'Empty: every order.')
    mercadolibre_order_grouping = fields.Selection(
        [('pack', 'One per pack (cart)'), ('order', 'One per Mercado Libre order')],
        string='Mercado Libre sales orders', default='pack', required=True,
        help='A cart (pack) holds one Mercado Libre order per item, all sharing one shipment. One sales order per '
             'pack ships them together; one per order matches invoicing per Mercado Libre order (the shared '
             'shipping cost then goes on the pack\'s first order).')
    mercadolibre_cancel_feedback = fields.Boolean(
        string='Mercado Libre report Odoo cancellations', default=False,
        help='Mercado Libre has no seller cancel call. When an order not shipped yet is cancelled in Odoo, post the '
             '"sale not completed" feedback, which cancels the sale on Mercado Libre and returns the buyer\'s payment. '
             'It cannot be undone.')
    mercadolibre_cancel_reason = fields.Selection(
        [('OUT_OF_STOCK', 'Out of stock'), ('UNAVAILABLE_PRODUCT', 'Product is not available'),
         ('DUBIOUS_BUYER', 'Buyer is not reliable'), ('WRONG_RECEIVER_ADDRESS', 'Wrong delivery address'),
         ('OTHER_MY_RESPONSIBILITY', 'Other reason (mine)'),
         ('OTHER_THEIR_RESPONSIBILITY', "Other reason (the buyer's)")],
        string='Mercado Libre cancellation reason', default='OUT_OF_STOCK', required=True,
        help='The reason sent with the "sale not completed" feedback (feedback-on-sale).')
    mercadolibre_validate_shipped = fields.Boolean(
        string='Mercado Libre validate shipped deliveries', default=False,
        help='Where Mercado Libre carries the parcel (ME2, Flex), validate the reserved Odoo delivery once Mercado '
             'Libre reports it shipped or delivered.')
    mercadolibre_import_full = fields.Boolean(
        string='Mercado Libre import Full orders', default=False,
        help='Also import the orders Mercado Libre ships from its own warehouses (Full). They create no Odoo delivery '
             'and reserve no Odoo stock.')
    mercadolibre_shipping_product_id = fields.Many2one(
        'product.product', string='Mercado Libre shipping product',
        help='Product of the line holding the shipping cost the buyer paid.')
    mercadolibre_auto_pull_orders = fields.Boolean(
        string='Mercado Libre scheduled order import', default=False,
        help='Every 15 minutes, queue the orders updated since the last pull and the notifications Mercado Libre '
             'could not deliver (it drops them after an hour), and re-read recent open orders for cancellations.')
    mercadolibre_orders_pulled_until = fields.Datetime(
        string='Mercado Libre orders pulled until', readonly=True, copy=False,
        help='When the last pull started (UTC); the next one reads back from an hour before it.')
    mercadolibre_missed_until = fields.Char(
        string='Mercado Libre missed notifications read until', readonly=True, copy=False)
    mercadolibre_import_days = fields.Integer(
        string='Mercado Libre history to import (days)', default=30,
        help='How far back the Import orders button reaches (historical orders: no workflow).')
    mercadolibre_check_source_ip = fields.Boolean(
        string='Mercado Libre notification addresses only', default=False,
        help="Ignore notifications that do not come from Mercado Libre's documented addresses. Behind a reverse proxy, "
             "Odoo must run with proxy_mode so it sees the caller's address.")

    @api.model_create_multi
    def create(self, vals_list):
        # The scheduled pull starts from now: the history is the "Import orders" button's job.
        for vals in vals_list:
            if vals.get('mercadolibre_auto_pull_orders') and not vals.get('mercadolibre_orders_pulled_until'):
                vals['mercadolibre_orders_pulled_until'] = fields.Datetime.now()
        return super().create(vals_list)

    def write(self, vals):
        # Switching the pull on (again) restarts it from now, never from an old watermark.
        starting = self.browse()
        if vals.get('mercadolibre_auto_pull_orders') and 'mercadolibre_orders_pulled_until' not in vals:
            starting = self.filtered(lambda c: not c.mercadolibre_auto_pull_orders)
        result = super().write(vals)
        if starting:
            starting.write({'mercadolibre_orders_pulled_until': fields.Datetime.now()})
        return result

    # --- channel dispatch ------------------------------------------------------------------------

    def _mercadolibre_mine(self):
        """Whether this connection is a Mercado Libre one. Every adapter inherits ucc.connection and implements the
        same job handlers and form buttons; each handles its own channel and hands the others down the chain with
        super() (ucc_base ends it with a clear refusal)."""
        self.ensure_one()
        return self.channel == 'mercadolibre'

    def _mercadolibre_base_url(self):
        self.ensure_one()
        return (self.get_base_url() or '').rstrip('/')

    @api.depends('channel')
    def _compute_mercadolibre_redirect_uri(self):
        for connection in self:
            mine = connection.channel == 'mercadolibre'
            base = connection._mercadolibre_base_url() if mine else ''
            connection.mercadolibre_redirect_uri = base + OAUTH_ROUTE if mine else False
            connection.mercadolibre_notification_url = base + NOTIFICATION_ROUTE if mine else False

    def _mercadolibre_notify(self, message, kind='success'):
        return {'type': 'ir.actions.client', 'tag': 'display_notification',
                'params': {'title': 'Mercado Libre', 'message': message, 'type': kind, 'sticky': kind != 'success'}}

    # --- authorization & tokens --------------------------------------------------------------------

    def action_mercadolibre_authorize(self):
        """Form button: open Mercado Libre's consent page, with a fresh state (and PKCE challenge) the callback checks."""
        self.ensure_one()
        if not (self.mercadolibre_client_id and self.mercadolibre_client_secret):
            raise UserError('Enter the app ID and secret key of your Mercado Libre application first.')
        verifier = new_code_verifier() if self.mercadolibre_use_pkce else False
        self.write({'mercadolibre_oauth_state': secrets.token_urlsafe(32), 'mercadolibre_code_verifier': verifier})
        url = consent_url(self.mercadolibre_auth_url or 'https://auth.mercadolibre.com.ar/authorization',
                          self.mercadolibre_client_id, self._mercadolibre_base_url() + OAUTH_ROUTE,
                          self.mercadolibre_oauth_state, pkce_challenge(verifier) if verifier else None)
        return {'type': 'ir.actions.act_url', 'url': url, 'target': 'self'}

    def _mercadolibre_store_tokens(self, answer):
        """Keep a token answer: the access token, the new (rotated) refresh token and the real expiry, together."""
        self.ensure_one()
        expires = fields.Datetime.now() + timedelta(seconds=int(answer.get('expires_in') or 0))
        vals = {'mercadolibre_access_token': answer['access_token'], 'mercadolibre_token_expires_at': expires}
        if answer.get('refresh_token'):
            vals['mercadolibre_refresh_token'] = answer['refresh_token']
        self.sudo().write(vals)
        TOKEN_MEMO[self._mercadolibre_memo_key()] = (answer['access_token'], expires)

    def _mercadolibre_complete_authorization(self, code):
        """Exchange the authorization code (with the PKCE verifier) for the seller's tokens, then test the connection."""
        self.ensure_one()
        answer = request_token(self.mercadolibre_client_id, self.mercadolibre_client_secret, {
            'grant_type': 'authorization_code', 'code': code, 'redirect_uri': self._mercadolibre_base_url() + OAUTH_ROUTE,
            **({'code_verifier': self.mercadolibre_code_verifier} if self.mercadolibre_code_verifier else {})})
        seller = str(answer.get('user_id') or '')
        if self.mercadolibre_user_id and seller and seller != self.mercadolibre_user_id:
            # The listings, orders and buyers bound here are the first seller's: never mix two accounts.
            self.sudo().write({'mercadolibre_oauth_state': False, 'mercadolibre_code_verifier': False})
            raise UserError('This connection belongs to the Mercado Libre seller %s, and the authorization was given by '
                            'another seller (%s). Sign in to Mercado Libre as %s, or create another connection for the '
                            'other account.' % (self.mercadolibre_user_id, seller,
                                                self.mercadolibre_nickname or self.mercadolibre_user_id))
        self._mercadolibre_store_tokens(answer)
        self.sudo().write({'mercadolibre_oauth_state': False, 'mercadolibre_code_verifier': False,
                           'mercadolibre_user_id': str(answer.get('user_id') or self.mercadolibre_user_id or ''),
                           'mercadolibre_setup_notes': False})
        self._mercadolibre_after_authorization()
        return True

    def _mercadolibre_after_authorization(self):
        """What follows the seller's consent; each step in its own savepoint, a failure noted, never undoing it."""
        self.ensure_one()
        problems = []
        for label, step in self._mercadolibre_setup_steps():
            try:
                with self.env.cr.savepoint():
                    step()
            except Exception as error:  # noted on the connection; the authorization itself stands
                problems.append('%s: %s' % (label, error))
        if problems:
            self.sudo().mercadolibre_setup_notes = '\n'.join(problems)

    def _mercadolibre_setup_steps(self):
        steps = [('Connection test', self._mercadolibre_test_connection)]
        if self.mercadolibre_link_on_authorization:
            # Walking the seller's listings takes a while on a large catalog: a background job.
            steps.append(('Listing link', self._mercadolibre_queue_first_link))
        return steps

    def _mercadolibre_queue_first_link(self):
        self.ensure_one()
        self.mercadolibre_link_on_authorization = False
        return self._mercadolibre_enqueue_once('mercadolibre_link_listings', {})

    @staticmethod
    def _mercadolibre_testing():
        """Whether Odoo runs tests (a single test cursor: no transaction of its own can be opened). Odoo 17-20 flag it
        differently and Registry.in_test_mode() is gone in 19: read the module flag every version sets."""
        return bool(getattr(odoo_module, 'current_test', None)
                    or getattr(threading.current_thread(), 'testing', False))

    @contextmanager
    def _mercadolibre_locked(self):
        """The connection, its row locked for a token renewal, in a transaction of its own committed at once (the
        refresh token is single-use: losing the new one means a new authorization). While testing, this very
        transaction (a test cursor sees no other).

        NO KEY UPDATE, not UPDATE: renewals still exclude each other, but the lock does not collide with the key-share
        locks this worker's own transaction holds once it has inserted a row referencing the connection (a job, a
        record link); FOR UPDATE NOWAIT would then fail every renewal until that transaction ends."""
        if self._mercadolibre_testing():
            self.env.cr.execute('SELECT id FROM ucc_connection WHERE id = %s FOR NO KEY UPDATE', (self.id,))
            yield self
            return
        with self.env.registry.cursor() as cr:
            try:
                cr.execute('SELECT id FROM ucc_connection WHERE id = %s FOR NO KEY UPDATE NOWAIT', (self.id,))
            except psycopg2.errors.LockNotAvailable:
                raise MercadoLibreThrottled('Another worker is renewing the Mercado Libre token.', retry_after=15)
            yield self.with_env(self.env(cr=cr, su=True))

    def _mercadolibre_memo_key(self):
        return (self.env.cr.dbname, self.id)

    # Renew a token this long before it expires.
    _MERCADOLIBRE_TOKEN_MARGIN = timedelta(minutes=10)

    def _mercadolibre_token(self, force=False):
        """A valid access token: the current one, else a renewed one (under a row lock, so two workers never spend the
        same single-use refresh token)."""
        self.ensure_one()
        margin = fields.Datetime.now() + self._MERCADOLIBRE_TOKEN_MARGIN
        memo = TOKEN_MEMO.get(self._mercadolibre_memo_key())
        if not force and memo and memo[1] > margin:
            return memo[0]
        if not force and self.mercadolibre_access_token and (self.mercadolibre_token_expires_at or margin) > margin:
            return self.mercadolibre_access_token
        return self._mercadolibre_renew_token(force=force)

    def _mercadolibre_renew_token(self, force=False):
        self.ensure_one()
        refused = None
        with self._mercadolibre_locked() as locked:
            locked.invalidate_recordset()
            margin = fields.Datetime.now() + self._MERCADOLIBRE_TOKEN_MARGIN
            if not force and locked.mercadolibre_access_token and (locked.mercadolibre_token_expires_at or margin) > margin:
                # Another worker renewed it while this one waited.
                TOKEN_MEMO[self._mercadolibre_memo_key()] = (locked.mercadolibre_access_token,
                                                             locked.mercadolibre_token_expires_at)
                return locked.mercadolibre_access_token
            if not locked.mercadolibre_refresh_token:
                refused = 'no refresh token'
                TOKEN_MEMO.pop(self._mercadolibre_memo_key(), None)
            else:
                try:
                    answer = request_token(locked.mercadolibre_client_id, locked.mercadolibre_client_secret, {
                        'grant_type': 'refresh_token', 'refresh_token': locked.mercadolibre_refresh_token})
                except MercadoLibreAuthError as error:
                    refused = error.error or str(error)
                    if refused == 'invalid_grant':
                        # Expired, revoked or already used: only a new authorization brings a grant back.
                        locked.write({'mercadolibre_access_token': False, 'mercadolibre_refresh_token': False,
                                      'mercadolibre_token_expires_at': False,
                                      'mercadolibre_setup_notes': 'The seller must authorize the application again '
                                                                  '(%s).' % refused})
                    else:
                        # The application's side (e.g. invalid_client after a new app secret): the seller's grant
                        # still stands, so the refresh token is kept for when the settings are fixed.
                        locked.write({'mercadolibre_setup_notes': 'Mercado Libre refused to renew the access token '
                                                                  '(%s): check the app ID and secret key.' % refused})
                    TOKEN_MEMO.pop(self._mercadolibre_memo_key(), None)
                else:
                    locked._mercadolibre_store_tokens(answer)
                    return answer['access_token']
        if refused in ('invalid_grant', 'no refresh token'):
            raise UserError('Mercado Libre refused to renew the access token (%s): authorize the application again '
                            'from the connection.' % refused)
        raise UserError('Mercado Libre refused to renew the access token (%s): check the app ID and secret key of the '
                        'connection.' % refused)

    def _mercadolibre_client(self):
        """Return the API client for this seller (the seam unit tests replace with a fake)."""
        self.ensure_one()
        return MercadoLibreClient(self._mercadolibre_token(), renew=lambda: self._mercadolibre_token(force=True))

    # --- connection test & disconnection ----------------------------------------------------------

    def _mercadolibre_test_connection(self):
        """Read the authorized seller: its id, site and nickname, and whether it writes stock per warehouse."""
        self.ensure_one()
        try:
            client = self._mercadolibre_client()
            me = client.get_me()
            user = client.get_user(me['id']) if me.get('id') else {}
        except UserError:
            raise
        except Exception as error:  # surface any transport/auth failure as a user-facing message
            raise UserError('Could not connect to Mercado Libre: %s' % error)
        tags = user.get('tags') or []
        self.sudo().write({
            'mercadolibre_user_id': str(me.get('id') or self.mercadolibre_user_id or ''),
            'mercadolibre_site_id': me.get('site_id') or user.get('site_id') or self.mercadolibre_site_id,
            'mercadolibre_nickname': me.get('nickname') or user.get('nickname'),
            'mercadolibre_multi_origin': 'warehouse_management' in tags,
        })
        return True

    def action_test_connection(self):
        """Form button: read the seller with the token, then confirm on screen."""
        self.ensure_one()
        if not self._mercadolibre_mine():
            return super().action_test_connection()
        self._mercadolibre_test_connection()
        return self._mercadolibre_notify('Connected to Mercado Libre as %s (%s).' % (
            self.mercadolibre_nickname or self.mercadolibre_user_id, self.mercadolibre_site_id or '?'))

    def action_mercadolibre_disconnect(self):
        """Form button: revoke the application's grant for the seller and forget the tokens."""
        self.ensure_one()
        if self.mercadolibre_user_id and self.mercadolibre_access_token:
            try:
                self._mercadolibre_client().revoke(self.mercadolibre_user_id, self.mercadolibre_client_id)
            except Exception as error:  # the tokens are forgotten anyway
                _logger.info('Mercado Libre revocation failed for connection %s: %s', self.name, error)
        self.write({'mercadolibre_access_token': False, 'mercadolibre_refresh_token': False,
                    'mercadolibre_token_expires_at': False})
        TOKEN_MEMO.pop(self._mercadolibre_memo_key(), None)
        return self._mercadolibre_notify('Disconnected from Mercado Libre.')

    # --- listings: link by SKU (the listings stay Mercado Libre's) -----------------------------------

    @staticmethod
    def _mercadolibre_attribute(attributes, attribute_id):
        for attribute in attributes or []:
            if attribute.get('id') == attribute_id and attribute.get('value_name'):
                return attribute['value_name']
        return None

    def _mercadolibre_item_skus(self, data):
        """[(external id, SKU)] of an item: one per legacy variation ('ITEM:VARIATION'), else the item itself. The
        SKU is the SELLER_SKU attribute, the seller_custom_field being the fallback of older listings."""
        item_sku = self._mercadolibre_attribute(data.get('attributes'), 'SELLER_SKU') or data.get('seller_custom_field')
        variations = data.get('variations') or []
        if not variations:
            return [(data['id'], item_sku)] if item_sku else []
        pairs = []
        for variation in variations:
            sku = (self._mercadolibre_attribute(variation.get('attributes'), 'SELLER_SKU')
                   or variation.get('seller_custom_field') or (item_sku if len(variations) == 1 else None))
            if sku:
                pairs.append(('%s:%s' % (data['id'], variation['id']), sku))
        return pairs

    def _mercadolibre_link_listings(self):
        """Bind the Odoo products whose internal reference is the SKU of one of the seller's listings (walking every
        page in scan mode). A product already bound keeps its listing; closed listings and products excluded from the
        store sync (ucc_sync_excluded) are left out."""
        self.ensure_one()
        client = self._mercadolibre_client()
        linked = self.env['product.product']
        scroll = None
        while True:
            ids, scroll = client.scan_item_ids(self.mercadolibre_user_id, scroll)
            for item_id in ids:
                data = client.get_item(item_id)
                if data.get('status') == 'closed':
                    continue
                for external_id, sku in self._mercadolibre_item_skus(data):
                    product = self._match_product(sku=sku)
                    if product and product.ucc_sync_excluded:
                        continue  # Outside Sports: un producto excluido no se vuelve a vincular solo
                    if product and not self._external_id_for(product) and not self._record_for('product.product', external_id):
                        self._bind(product, external_id)
                        linked |= product
            if not scroll:
                return linked

    def _job_mercadolibre_link_listings(self, _payload=None):
        """Job handler (queued by the setup): link the listings in the background (throttling queues it again; the
        listings already linked keep their binding)."""
        self.ensure_one()
        return self._mercadolibre_unless_throttled('mercadolibre_link_listings', {}, self._mercadolibre_link_listings)

    def action_link_listings(self):
        """Form button: bind the Odoo products to the seller's Mercado Libre listings by SKU."""
        self.ensure_one()
        if not self._mercadolibre_mine():
            return super().action_link_listings()
        linked = self._mercadolibre_link_listings()
        return self._mercadolibre_notify('Linked %s products to their Mercado Libre listing.' % len(linked))

    def _mercadolibre_follow_migration(self, item_id):
        """After a User Products migration (one new item per old variation), bind each Odoo product of an old
        variation to its new item, once created."""
        self.ensure_one()
        migration = self._mercadolibre_client().get_migration(item_id)
        moved = self.env['product.product']
        for new in migration.get('new_items') or []:
            if new.get('migration_status') != 'created' or not new.get('new_item_id'):
                continue
            product = self._record_for('product.product', '%s:%s' % (item_id, new.get('variation_id')))
            if product:
                self._bind(product, new['new_item_id'])
                moved |= product
        return moved

    # --- notifications (jobs: the payload names a resource, read with the seller's token) --------------

    @staticmethod
    def _mercadolibre_notification_id(topic, resource):
        """(topic, id) of a notification's resource when it fits its topic, else (None, None)."""
        pattern = NOTIFICATION_RESOURCES.get(topic)
        match = pattern.fullmatch(resource) if pattern and isinstance(resource, str) else None
        if not match:
            return None, None
        return NOTIFICATION_TOPICS.get(topic, topic), match.group(1)

    @classmethod
    def _mercadolibre_valid_resource(cls, topic, resource):
        return cls._mercadolibre_notification_id(topic, resource)[0] is not None

    def _mercadolibre_enqueue_once(self, operation, payload):
        """Queue `operation` with `payload` unless the same job already waits (Mercado Libre repeats notifications)."""
        self.ensure_one()
        return self._mercadolibre_waiting(operation, payload) or self._enqueue(operation, payload=payload)

    def _mercadolibre_waiting(self, operation, payload):
        """The job of `operation` with `payload` still waiting in the queue, if any."""
        self.ensure_one()
        return self.env['ucc.job'].search([('connection_id', '=', self.id), ('operation', '=', operation),
                                           ('state', '=', 'new'), ('payload', '=', json.dumps(payload))], limit=1)

    # Notifications waiting in the queue a connection takes at most: an unsigned endpoint must not let anyone fill
    # the queue. Beyond it they are dropped; the scheduled pull and the order re-reads catch up.
    _MERCADOLIBRE_MAX_WAITING_NOTIFICATIONS = 500

    def _mercadolibre_notification_room(self):
        self.ensure_one()
        waiting = self.env['ucc.job'].search_count([('connection_id', '=', self.id),
                                                    ('operation', '=', 'mercadolibre_notification'),
                                                    ('state', '=', 'new')])
        return waiting < self._MERCADOLIBRE_MAX_WAITING_NOTIFICATIONS

    @api.model
    def _mercadolibre_receive_notification(self, body, source_ip=None):
        """Queue a notification posted to the callback URL, for the connections whose application and seller it
        names; anything else is dropped. Only the topic and the resource id are kept, one job per resource while it
        waits, a bounded number per connection: the job reads the resource with the seller's token, so nothing else
        in the (unsigned) body is trusted. Returns the queued jobs."""
        jobs = self.env['ucc.job']
        if not isinstance(body, dict):
            return jobs
        topic, resource_id = self._mercadolibre_notification_id(body.get('topic'), body.get('resource'))
        application, user = str(body.get('application_id') or ''), str(body.get('user_id') or '')
        if not (application and user and topic):
            return jobs
        connections = self.search([('channel', '=', 'mercadolibre'), ('mercadolibre_client_id', '=', application),
                                   ('mercadolibre_user_id', '=', user)])
        payload = {'topic': topic, 'id': resource_id}
        for connection in connections:
            if connection.mercadolibre_check_source_ip and source_ip not in NOTIFICATION_SOURCE_IPS:
                _logger.info('Mercado Libre notification from %s ignored for connection %s (not a documented address)',
                             source_ip, connection.name)
                continue
            pending = connection._mercadolibre_waiting('mercadolibre_notification', payload)
            if pending:
                jobs |= pending
            elif connection._mercadolibre_notification_room():
                jobs |= connection._enqueue('mercadolibre_notification', payload=payload)
            else:
                _logger.info('Mercado Libre notification dropped for connection %s: too many waiting', connection.name)
        return jobs

    @classmethod
    def _mercadolibre_job_target(cls, payload):
        """(topic, id) of a notification job: {topic, id}, or {topic, resource} for jobs queued by earlier versions."""
        if payload.get('resource'):
            return cls._mercadolibre_notification_id(payload.get('topic'), payload['resource'])
        topic = NOTIFICATION_TOPICS.get(payload.get('topic'), payload.get('topic'))
        resource_id = str(payload.get('id') or '')
        pattern = NOTIFICATION_IDS.get(topic)
        if not (pattern and pattern.fullmatch(resource_id)):
            return None, None
        return topic, resource_id

    def _job_mercadolibre_notification(self, payload):
        """Job handler: act on a notification's resource (it was checked against its topic when queued); throttling
        queues it again. A resource the seller may not read (403/404: a forged or foreign notification) is dropped,
        never retried."""
        self.ensure_one()
        topic, resource_id = self._mercadolibre_job_target(payload)
        if not topic:
            return False
        try:
            return self._mercadolibre_unless_throttled('mercadolibre_notification', {'topic': topic, 'id': resource_id},
                                                       lambda: self._mercadolibre_notification(topic, resource_id))
        except MercadoLibreError as error:
            if error.status_code not in (403, 404):
                raise
            _logger.info('Mercado Libre %s %s not readable by connection %s: ignored (HTTP %s)', topic, resource_id,
                         self.name, error.status_code)
            return False

    def _mercadolibre_notification(self, topic, resource_id):
        self.ensure_one()
        if topic == 'items':
            data = self._mercadolibre_client().get_item(resource_id)
            if {'variations_migration_source', 'variations_migration_uptin'} & set(data.get('tags') or []):
                return self._mercadolibre_follow_migration(resource_id)
            return False
        if topic == 'shipments':
            return self._mercadolibre_follow_shipment(resource_id)
        if topic == 'orders_v2':
            return self._import_order({'order_id': int(resource_id)})
        return False

    # --- throttling ----------------------------------------------------------------------------

    # A throttled operation waits at least this long before it is tried again.
    _MERCADOLIBRE_MIN_DEFER = timedelta(minutes=1)

    def _mercadolibre_unless_throttled(self, operation, target, run):
        """Run `run()`; when Mercado Libre keeps answering 429, queue `operation` on `target` (a record, or the job
        payload) again for later and return False, without spending one of the job's attempts."""
        self.ensure_one()
        try:
            with self.env.cr.savepoint():
                return run()
        except MercadoLibreThrottled as error:
            if isinstance(target, models.BaseModel):
                job = self._enqueue(operation, target)
            else:
                job = self._enqueue(operation, payload=target)
            wait = max(timedelta(seconds=error.retry_after or 0), self._MERCADOLIBRE_MIN_DEFER)
            job.retry_after = fields.Datetime.now() + wait
            _logger.info('Mercado Libre throttled %s on connection %s: queued again for %s', operation, self.name,
                         job.retry_after)
            return False

    # --- stock (section B.5) -------------------------------------------------------------------------

    @staticmethod
    def _mercadolibre_is_storable(product):
        """Whether Odoo tracks the product's stock: is_storable on Odoo 18+, type='product' before."""
        if 'is_storable' in product._fields:
            return bool(product.is_storable)
        return product.type == 'product'

    @staticmethod
    def _mercadolibre_split(external_id):
        """(item id, variation id or None) of a binding ('MLA1' or 'MLA1:111')."""
        item_id, _sep, variation_id = (external_id or '').partition(':')
        return item_id, (int(variation_id) if variation_id else None)

    def _mercadolibre_stock_quantity(self, product):
        self.ensure_one()
        if self.mercadolibre_stock_location_id:
            product = product.with_context(location=self.mercadolibre_stock_location_id.id)
        return max(int(product[self.mercadolibre_stock_quantity_field]), 0)

    @staticmethod
    def _mercadolibre_listing_part(data, variation_id):
        """The variation a binding names in an item (or the item itself)."""
        if variation_id is None:
            return data
        return next((v for v in data.get('variations') or [] if v.get('id') == variation_id), None)

    # The sites where a Full + Flex listing has its own Flex stock (selling_address): full-and-flex-coexistence.
    _MERCADOLIBRE_FLEX_STOCK_SITES = ('MLA', 'MLC')

    def _export_stock(self, product):
        """Send a bound, stocked product's quantity to its listing, by the path its stock model takes."""
        self.ensure_one()
        if not self._mercadolibre_mine():
            return super()._export_stock(product)
        if not self.mercadolibre_push_stock:
            return False
        return self._mercadolibre_unless_throttled('export_stock', product,
                                                   lambda: self._mercadolibre_export_stock(product))

    def _mercadolibre_export_stock(self, product):
        self.ensure_one()
        external_id = self._external_id_for(product)
        if not external_id or not self._mercadolibre_is_storable(product):
            return False
        item_id, variation_id = self._mercadolibre_split(external_id)
        client = self._mercadolibre_client()
        data = client.get_item(item_id)
        part = self._mercadolibre_listing_part(data, variation_id)
        if part is None:
            raise UserError('The Mercado Libre listing %s has no variation %s any more: link the listings again.'
                            % (item_id, variation_id))
        quantity = self._mercadolibre_stock_quantity(product)
        shipping = data.get('shipping') or {}
        tags = set(data.get('tags') or []) | set(shipping.get('tags') or [])
        user_product = part.get('user_product_id') or data.get('user_product_id')
        if shipping.get('logistic_type') == 'fulfillment' or part.get('inventory_id') or data.get('inventory_id'):
            if 'self_service_in' not in tags:
                return False  # Full: Mercado Libre's stock, never written through the API
            # Full + Flex: only the seller's stock is Odoo's. A multi-origin seller keeps it in its warehouse
            # (seller_warehouse next to meli_facility, distributed-stock); otherwise it is the selling_address stock,
            # which exists in Argentina and Chile only (full-and-flex-coexistence: elsewhere the call answers 400).
            if 'warehouse_management' in tags or self.mercadolibre_multi_origin:
                self._mercadolibre_push_warehouse_stock(client, user_product, quantity)
                return external_id
            site = data.get('site_id') or self.mercadolibre_site_id
            if site not in self._MERCADOLIBRE_FLEX_STOCK_SITES:
                _logger.info('Mercado Libre listing %s (Full + Flex on %s): its Flex stock cannot be set apart, '
                             'not pushed', item_id, site)
                return False
            stock, version = client.get_user_product_stock(user_product)
            client.put_user_product_stock(user_product, 'selling_address', {'quantity': quantity}, version)
            return external_id
        if 'warehouse_management' in tags or self.mercadolibre_multi_origin:
            self._mercadolibre_push_warehouse_stock(client, user_product, quantity)
            return external_id
        if variation_id is None:
            client.update_item(item_id, {'available_quantity': quantity})
        else:
            # Every variation id must be sent, or Mercado Libre deletes the ones left out.
            client.update_item(item_id, {'variations': [
                dict({'id': v['id']}, **({'available_quantity': quantity} if v['id'] == variation_id else {}))
                for v in data.get('variations') or []]})
        return external_id

    def _mercadolibre_push_warehouse_stock(self, client, user_product, quantity):
        """Multi-origin: set the connection's warehouse, sending the other warehouses' quantities unchanged; a stale
        stock version (409) is read again once."""
        self.ensure_one()
        if not self.mercadolibre_store_id:
            raise UserError('This Mercado Libre seller manages stock per warehouse: choose the warehouse (store id) '
                            'Odoo sets on the connection.')
        for attempt in (1, 2):
            stock, version = client.get_user_product_stock(user_product)
            locations = [{'store_id': str(loc.get('store_id')), 'network_node_id': loc.get('network_node_id'),
                          'quantity': loc.get('quantity')}
                         for loc in stock.get('locations') or [] if loc.get('type') == 'seller_warehouse']
            mine = next((loc for loc in locations if loc['store_id'] == str(self.mercadolibre_store_id)), None)
            if mine:
                mine['quantity'] = quantity
            else:
                locations.append({'store_id': str(self.mercadolibre_store_id), 'quantity': quantity})
            try:
                return client.put_user_product_stock(user_product, 'seller_warehouse', {'locations': locations}, version)
            except MercadoLibreError as error:
                if error.status_code != 409 or attempt == 2:
                    raise

    # --- price (section B.6: PUT /items/{id} with the price alone) --------------------------------------

    _MERCADOLIBRE_ZERO_DECIMALS = ('CLP', 'COP', 'HNL', 'NIO', 'PYG')

    def _mercadolibre_pricelist(self):
        """The price-source pricelist, when it is shared or this company's."""
        self.ensure_one()
        pricelist = self.mercadolibre_pricelist_id
        if pricelist and pricelist.company_id and pricelist.company_id != self.env.company:
            return self.env['product.pricelist']
        return pricelist

    def _mercadolibre_has_rate(self, currency):
        company = self.env.company
        return currency == company.currency_id or bool(self.env['res.currency.rate'].search_count(
            [('currency_id', '=', currency.id), ('company_id', 'in', [False, company.id])]))

    def _mercadolibre_price(self, product, currency_code):
        """The price for a listing in its currency: the price source's (else the sales price), with the product taxes
        where buyers see prices with tax, converted, rounded to the currency's documented decimals."""
        self.ensure_one()
        pricelist = self._mercadolibre_pricelist()
        if pricelist:
            price, currency = pricelist._get_product_price(product, 1.0), pricelist.currency_id
        else:
            price, currency = product.lst_price or 0.0, self.env.company.currency_id
        if self.mercadolibre_prices_include_tax:
            taxes = product.taxes_id.filtered(lambda t: t.company_id == self.env.company)
            if taxes:
                price = taxes.compute_all(price, currency=currency, quantity=1.0, product=product)['total_included']
        target = self.env['res.currency'].with_context(active_test=False).search([('name', '=', currency_code)], limit=1)
        if not target:
            raise UserError('Odoo has no %s currency, the currency of the Mercado Libre listing.' % currency_code)
        if target != currency:
            if not (self._mercadolibre_has_rate(target) and self._mercadolibre_has_rate(currency)):
                raise UserError('Prices are in %s but the listing sells in %s, and Odoo has no exchange rate for it: '
                                'add one.' % (currency.name, target.name))
            price = currency._convert(price, target, self.env.company, fields.Date.context_today(self))
        if currency_code in self._MERCADOLIBRE_ZERO_DECIMALS:
            return int(round(price))
        return round(price, 2)

    def _mercadolibre_report(self, product, message):
        """A price push that must not be retried (Mercado Libre refused it for a reason only the seller can change):
        noted on the product."""
        self.ensure_one()
        product.product_tmpl_id.message_post(body='Mercado Libre (%s): %s' % (self.name, message))
        _logger.info('Mercado Libre price push of %s on %s not done: %s', product.display_name, self.name, message)
        return False

    def _mercadolibre_push_price(self, product):
        """Send a bound product's price to its listing, in a PUT of its own."""
        self.ensure_one()
        external_id = self._external_id_for(product)
        if not external_id:
            return False
        item_id, variation_id = self._mercadolibre_split(external_id)
        client = self._mercadolibre_client()
        data = client.get_item(item_id)
        price = self._mercadolibre_price(product, data.get('currency_id'))
        if variation_id is None:
            payload = {'price': price}
        else:
            # A legacy multi-variation listing has one price for all its variations.
            for other in self.env['ucc.record.link'].search([('connection_id', '=', self.id),
                                                             ('model', '=', 'product.product'),
                                                             ('external_id', '=like', item_id + ':%')]):
                sibling = self.env['product.product'].browse(other.res_id)
                if sibling != product and self._mercadolibre_price(sibling, data.get('currency_id')) != price:
                    return self._mercadolibre_report(product, 'the variations of listing %s must all have the same price '
                                                              '(a legacy multi-variation listing): not sent.' % item_id)
            payload = {'variations': [{'id': v['id'], 'price': price} for v in data.get('variations') or []]}
        try:
            client.update_item(item_id, payload)
        except MercadoLibreError as error:
            if error.status_code == 400:
                return self._mercadolibre_report(product, 'listing %s refused the price (price automation may be '
                                                          'active on it): %s' % (item_id, error))
            raise
        return external_id

    def _export_product(self, product):
        """The core queues this when a field mapped outbound changes. Mercado Libre owns the listing: its only
        product field Odoo writes is the price, so this is the price push (never another adapter's export)."""
        self.ensure_one()
        if not self._mercadolibre_mine():
            return super()._export_product(product)
        if not self.mercadolibre_push_prices:
            return False
        return self._mercadolibre_unless_throttled('export_product', product,
                                                   lambda: self._mercadolibre_push_price(product))

    def _job_mercadolibre_push_price(self, product):
        """Job handler: push a product's price (throttling puts it back in the queue)."""
        self.ensure_one()
        return self._mercadolibre_unless_throttled('mercadolibre_push_price', product,
                                                   lambda: self._mercadolibre_push_price(product))

    def action_push_stock_prices(self):
        """Form button: queue a stock push and a price push for every product linked to a listing."""
        self.ensure_one()
        if not self._mercadolibre_mine():
            return super().action_push_stock_prices()
        links = self.env['ucc.record.link'].search([('connection_id', '=', self.id), ('model', '=', 'product.product')])
        products = self.env['product.product'].browse(links.mapped('res_id')).exists().filtered(
            lambda p: not p.ucc_sync_excluded)
        for product in products:
            if self.mercadolibre_push_stock:
                self._enqueue_unique('export_stock', product)
            if self.mercadolibre_push_prices:
                self._enqueue_unique('mercadolibre_push_price', product)
        return self._mercadolibre_notify('Queued the stock and price of %s listed products.' % len(products))

    # --- order import (sections C and D) -------------------------------------------------------------

    def _mercadolibre_status_allowed(self, status):
        self.ensure_one()
        allowed = [s.strip() for s in (self.mercadolibre_order_statuses or '').split(',') if s.strip()]
        return not allowed or status in allowed

    @staticmethod
    def _mercadolibre_parse_time(value):
        """A naive UTC datetime from a Mercado Libre time ('2024-11-01T09:34:59.000-04:00'), or None."""
        value = (value or '').strip()
        if not value:
            return None
        value = value.replace('Z', '+00:00')
        if len(value) > 5 and value[-5] in '+-' and value[-3] != ':':
            value = value[:-2] + ':' + value[-2:]  # packs write -0400
        try:
            moment = datetime.fromisoformat(value)
        except ValueError:
            return None
        if moment.tzinfo:
            moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
        return moment

    @staticmethod
    def _mercadolibre_tax_rate(net, tax):
        """The tax percent read back from a net amount and its rounded tax (the simplest rate that gives the tax to
        the cent)."""
        if not net or not tax:
            return 0.0
        raw = tax / net * 100.0
        for digits in (0, 1, 2):
            rate = round(raw, digits)
            if abs(net * rate / 100.0 - tax) <= 0.005 + 1e-9:
                return rate
        return round(raw, 2)

    def _mercadolibre_product_rate(self, product):
        taxes = product.taxes_id.filtered(lambda t: t.company_id == self.env.company and t.amount_type == 'percent')
        return sum(taxes.mapped('amount'))

    def _mercadolibre_resolve_product(self, entry):
        """The Odoo product of an order item: by its listing (variation, then item) binding, then its SKU (bound)."""
        self.ensure_one()
        listing = entry.get('item') or {}
        variation_id = listing.get('variation_id')
        external_id = '%s:%s' % (listing.get('id'), variation_id) if variation_id else listing.get('id')
        product = self._record_for('product.product', external_id)
        if product:
            return product
        if variation_id:
            product = self._record_for('product.product', listing.get('id'))
            if product:
                return product
        sku = listing.get('seller_sku') or listing.get('seller_custom_field')
        product = self._match_product(sku=sku or False)
        if not product:
            raise UserError('No Odoo product matches the Mercado Libre listing %s (SKU %s)' % (listing.get('id'), sku or '-'))
        if not self._external_id_for(product):
            self._bind(product, external_id)
        return product

    def _mercadolibre_per_order(self):
        self.ensure_one()
        return self.mercadolibre_order_grouping == 'order'

    def _mercadolibre_sale_key(self, data):
        """The external id binding the sales order of a Mercado Libre order: its pack, or the order itself."""
        self.ensure_one()
        if self._mercadolibre_per_order():
            return str(data['id'])
        return str(data.get('pack_id') or data['id'])

    def _mercadolibre_existing_sale(self, orders, key):
        """The sales order already holding these orders: under its key, else under the key of the other grouping (the
        setting may have changed since they were imported), so no order is ever imported twice."""
        self.ensure_one()
        keys = [key] + [str(o.get('pack_id') or '') for o in orders] + [str(o['id']) for o in orders]
        for candidate in dict.fromkeys(k for k in keys if k):
            sale = self._record_for('sale.order', candidate)
            if sale:
                return sale
        return self.env['sale.order']

    def _mercadolibre_read_orders(self, client, payload):
        """(orders of the sales order, key, books the shipping cost): the order, or every order of its pack (they share
        the shipment). The key binding the sales order is the pack id, else the order id. With one sales order per
        Mercado Libre order, the pack's shared shipping cost is booked once, on the pack's first order."""
        self.ensure_one()
        data = payload if isinstance(payload.get('order_items'), list) else client.get_order(payload['order_id'])
        pack_id = data.get('pack_id')
        if not pack_id:
            return [data], str(data['id']), True
        pack = client.get_pack(pack_id)
        ids = [o['id'] for o in pack.get('orders') or []] or [data['id']]
        if self._mercadolibre_per_order():
            return [data], str(data['id']), ids[0] == data['id']
        orders = [data if order_id == data['id'] else client.get_order(order_id) for order_id in ids]
        return orders, str(pack_id), True

    def _mercadolibre_order_line_specs(self, orders, shipment):
        """(product, qty, unit price, tax percent, label, price includes the tax) tuples: the items of every order,
        then the shipping cost the buyer paid. Taxes Mercado Libre adds on top (taxes.amount) give their rate on net
        prices; otherwise, where buyers see prices with tax, the prices stay as Mercado Libre shows them, with the
        product's own rate as a tax included in the price, so that every line totals to the cent."""
        self.ensure_one()
        entries = [(entry, self._mercadolibre_resolve_product(entry)) for o in orders for entry in o.get('order_items') or []
                   if float(entry.get('quantity') or 0)]
        items_total = sum(float(e.get('unit_price') or 0) * float(e.get('quantity') or 0) for e, _p in entries)
        taxes = sum(float((o.get('taxes') or {}).get('amount') or 0) for o in orders)
        on_top = self._mercadolibre_tax_rate(items_total, taxes) if taxes else None
        included = on_top is None and self.mercadolibre_prices_include_tax
        specs = []
        for entry, product in entries:
            quantity = float(entry['quantity'])
            price = float(entry.get('unit_price') or 0)
            if on_top is not None:
                rate = on_top
            elif included:
                rate = self._mercadolibre_product_rate(product)
            else:
                rate = 0.0
            specs.append((product, quantity, price, rate, None, included))
        cost = float(((shipment or {}).get('lead_time') or {}).get('cost') or 0)
        if cost and self.mercadolibre_shipping_product_id:
            # The docs leave the shipping tax open (manage-sales: total_amount + taxes.amount + lead_time.cost). Net
            # prices: taxes.amount is the items' tax, so the shipping cost is booked as is. Prices with tax: the
            # shipping product's own rate, included in the cost (the total stays the buyer's); none when it has none.
            shipping = self.mercadolibre_shipping_product_id
            rate = self._mercadolibre_product_rate(shipping) if included else 0.0
            specs.append((shipping, 1, cost, rate, None, included))
        return specs

    def _mercadolibre_check_total(self, sale, orders, shipment):
        """Flag a total that differs from Mercado Libre's documented one (total_amount + taxes.amount + the
        shipment's lead_time.cost), e.g. shipping without a shipping product to book it."""
        self.ensure_one()
        expected = sum(float(o.get('total_amount') or 0) + float((o.get('taxes') or {}).get('amount') or 0) for o in orders)
        expected += float(((shipment or {}).get('lead_time') or {}).get('cost') or 0)
        if abs(sale.amount_total - expected) > 0.01 * max(len(sale.order_line), 1):
            sale.message_post(body='The Mercado Libre total is %.2f %s but this order totals %.2f: check the shipping '
                                   'product of the connection.' % (expected, orders[0].get('currency_id') or '',
                                                                   sale.amount_total))

    def _mercadolibre_line_tax_field(self):
        """Sale order line tax field name: 'tax_ids' on Odoo 20+, 'tax_id' on earlier versions."""
        return 'tax_ids' if 'tax_ids' in self.env['sale.order.line']._fields else 'tax_id'

    def _mercadolibre_order_pricelist(self, currency_code):
        """A pricelist in the order's currency (shared or this company's), created on first use."""
        self.ensure_one()
        if not currency_code:
            return self.env['product.pricelist']
        currency = self.env['res.currency'].with_context(active_test=False).search([('name', '=', currency_code)], limit=1)
        if not currency:
            return self.env['product.pricelist']
        if not currency.active:
            currency.active = True
        pricelist = self.env['product.pricelist'].search(
            [('currency_id', '=', currency.id), ('company_id', 'in', [False, self.env.company.id])], limit=1)
        return pricelist or self.env['product.pricelist'].create(
            {'name': 'Mercado Libre %s' % currency_code, 'currency_id': currency.id})

    _MERCADOLIBRE_CANCELLED = ('cancelled', 'invalid', 'manually_cancelled')

    def _import_order(self, payload, apply_workflow=True):
        """Create the Odoo sales order of a Mercado Libre order (or of its whole pack), or return the one already
        imported. Jobs carry the order id only: the order, its pack, shipment and billing info are read when the job
        runs, so no buyer data waits in the queue. A historical import never runs the workflow."""
        self.ensure_one()
        if not self._mercadolibre_mine():
            return super()._import_order(payload, apply_workflow=apply_workflow)
        deferred = dict({'order_id': payload.get('order_id') or payload.get('id')},
                        **{k: v for k, v in payload.items() if k.startswith('_ucc')})
        return self._mercadolibre_unless_throttled('import_order', deferred,
                                                   lambda: self._mercadolibre_import_order(payload, apply_workflow))

    def _mercadolibre_import_order(self, payload, apply_workflow=True):
        self.ensure_one()
        client = self._mercadolibre_client()
        orders, key, books_shipping = self._mercadolibre_read_orders(client, payload)
        existing = self._mercadolibre_existing_sale(orders, key)
        if existing:
            existing.mercadolibre_checked_at = fields.Datetime.now()
            # The sales order may hold other orders than the ones just read (imported under the other grouping).
            read = {str(o['id']) for o in orders}
            held = [i for i in (existing.mercadolibre_order_ids or '').split(',') if i and i not in read]
            orders = [o for o in orders if str(o['id']) in (existing.mercadolibre_order_ids or '').split(',')] or orders
            orders += [client.get_order(int(i)) for i in held]
            self._mercadolibre_sync_existing(existing, orders)
            self._mercadolibre_refresh_shipment(client, existing)
            return existing
        orders = [o for o in orders if o.get('status') not in self._MERCADOLIBRE_CANCELLED
                  and self._mercadolibre_status_allowed(o.get('status'))]
        if not orders:
            return self.env['sale.order']
        shipment_id = next((str((o.get('shipping') or {}).get('id')) for o in orders if (o.get('shipping') or {}).get('id')), None)
        shipment = client.get_shipment(shipment_id) if shipment_id else {}
        logistic = shipment.get('logistic') or {}
        if logistic.get('type') == 'fulfillment' and not self.mercadolibre_import_full:
            return self.env['sale.order']
        # The shipment as far as this sales order pays for it: another order of the pack may carry its cost.
        costed = shipment if books_shipping else dict(shipment, lead_time={})
        specs = self._mercadolibre_order_line_specs(orders, costed)
        if not specs:
            return self.env['sale.order']
        partner = self._mercadolibre_order_partner(client, orders[0], shipment)
        sale_vals = {
            'partner_id': partner.id,
            'client_order_ref': key,
            'ucc_payment_method': 'mercadolibre',
            'mercadolibre_order_ids': ','.join(str(o['id']) for o in orders),
            'mercadolibre_shipment_id': shipment_id or False,
            'mercadolibre_shipping_mode': logistic.get('mode') or False,
            'mercadolibre_logistic_type': logistic.get('type') or False,
            'mercadolibre_shipment_status': shipment.get('status') or False,
            'mercadolibre_checked_at': fields.Datetime.now(),
            'order_line': [(0, 0, {'product_id': product.id, 'product_uom_qty': qty})
                           for product, qty, _price, _rate, _label, _included in specs],
        }
        created = self._mercadolibre_parse_time(orders[0].get('date_created'))
        if created:
            sale_vals['date_order'] = created
        pricelist = self._mercadolibre_order_pricelist(orders[0].get('currency_id'))
        if pricelist:
            sale_vals['pricelist_id'] = pricelist.id
        sale_vals.update(self._mappings_for('sale.order').to_odoo(orders[0]))
        sale = self.env['sale.order'].create(sale_vals)
        tax_field = self._mercadolibre_line_tax_field()
        for line, (_product, _qty, price, rate, label, included) in zip(sale.order_line, specs):
            # Gross prices get a price-included tax, net ones a tax added on top (never mixed: core helper).
            line[tax_field] = [(6, 0, self._find_or_create_sale_tax(rate, included=included).ids)]
            line.price_unit = price
            if label:
                line.name = label
        self._mercadolibre_set_delivery(sale, partner, shipment)
        self._bind(sale, key)
        self._mercadolibre_check_total(sale, orders, costed)
        if any('fraud_risk_detected' in (o.get('tags') or []) for o in orders):
            # Mercado Libre: do not send the merchandise; the order must be cancelled.
            sale.message_post(body='Mercado Libre flagged a fraud risk on this order: do not ship it. It was not '
                                   'confirmed automatically.')
        elif apply_workflow and not payload.get('_ucc_historical'):
            self._apply_order_workflow(sale)
        return sale

    def _mercadolibre_refresh_shipment(self, client, sale):
        """A re-read order also reads its shipment while not final: the fallback of the shipments notifications."""
        self.ensure_one()
        if not sale.mercadolibre_shipment_id or sale.state == 'cancel' \
                or sale.mercadolibre_shipment_status in self._MERCADOLIBRE_SHIPMENT_FINAL:
            return
        try:
            data = client.get_shipment(sale.mercadolibre_shipment_id)
        except MercadoLibreError as error:
            if error.status_code not in (403, 404):
                raise
            return
        self._mercadolibre_follow_shipment(sale.mercadolibre_shipment_id, data)

    def _mercadolibre_sync_existing(self, sale, orders):
        """Mirror what changed on Mercado Libre since the import: a refund (a credit note when in full, a note when
        partial), the cancellation of every order (never echoed back)."""
        self.ensure_one()
        self._mercadolibre_sync_refund(sale, orders)
        if sale.state != 'cancel' and all(o.get('status') in self._MERCADOLIBRE_CANCELLED for o in orders):
            sale.sudo().with_context(ucc_no_status_push=True, disable_cancel_warning=True).action_cancel()

    @staticmethod
    def _mercadolibre_refunds(orders):
        """(paid, refunded) over the orders' payments: approved or refunded payments count, each refunded by its
        transaction_amount_refunded, or wholly when its status is refunded without an amount (manage-sales C.6:
        "Orders in paid status will be canceled if the payment is refunded")."""
        paid = refunded = 0.0
        for data in orders:
            for payment in data.get('payments') or []:
                status = payment.get('status')
                if status not in ('approved', 'refunded'):
                    continue
                amount = float(payment.get('transaction_amount') or 0)
                back = float(payment.get('transaction_amount_refunded') or 0)
                if status == 'refunded' and not back:
                    back = amount
                paid += amount
                refunded += min(back, amount)
        return round(paid, 2), round(refunded, 2)

    def _mercadolibre_sync_refund(self, sale, orders):
        self.ensure_one()
        paid, refunded = self._mercadolibre_refunds(orders)
        if not refunded or abs(refunded - (sale.mercadolibre_refunded_amount or 0.0)) < 0.005:
            return
        sale.sudo().mercadolibre_refunded_amount = refunded
        if refunded >= paid - 0.005:
            self._mercadolibre_refund_order(sale)
            return
        sale.message_post(body='Mercado Libre refunded %.2f of %.2f %s on this order: issue a partial credit note if '
                               'needed.' % (refunded, paid, orders[0].get('currency_id') or ''))

    def _mercadolibre_refund_order(self, sale):
        """Reverse each posted customer invoice of the order into a credit note, once (as ucc_woocommerce does)."""
        self.ensure_one()
        move = self.env['account.move']
        invoices = sale.invoice_ids.filtered(lambda m: m.move_type == 'out_invoice' and m.state == 'posted')
        for invoice in invoices:
            if move.search_count([('reversed_entry_id', '=', invoice.id)]):
                continue
            reversal = self.env['account.move.reversal'].with_context(
                active_model='account.move', active_ids=invoice.ids).create({
                    'journal_id': invoice.journal_id.id, 'reason': 'Mercado Libre refund'})
            reversal.reverse_moves()
        sale.message_post(body='Mercado Libre refunded the order in full%s.'
                               % (': credit note issued' if invoices else ''))

    # --- scheduled pull & history (section E) --------------------------------------------------------

    # Imported orders still open are read again this often, for this long after their import, a few per run: the
    # seller order search hides cancelled orders, and Mercado Libre drops the notifications it could not deliver.
    _MERCADOLIBRE_RECHECK_EVERY = timedelta(hours=6)
    _MERCADOLIBRE_RECHECK_DAYS = 30
    _MERCADOLIBRE_RECHECK_BATCH = 20
    _MERCADOLIBRE_MISSED_PAGE = 10

    @staticmethod
    def _mercadolibre_search_from(moment):
        """The order search date filter: the hour only counts (minutes are dropped), so read back from the start
        of the hour before `moment` to miss no update."""
        start = moment.replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
        return start.strftime('%Y-%m-%dT%H:%M:%S.000-00:00')

    def _mercadolibre_queue_updated(self, client, since, historical=False):
        """Queue the import of every order updated since `since` that the import would take (its status is
        imported) or that changes an order already imported (a cancellation). Jobs carry the order id only."""
        self.ensure_one()
        jobs = self.env['ucc.job']
        offset, keys = 0, set()
        while True:
            results, total = client.search_orders(self.mercadolibre_user_id, since, offset)
            for data in results:
                key = self._mercadolibre_sale_key(data)
                if key in keys:
                    continue
                known = self._mercadolibre_existing_sale([data], key)
                status = data.get('status')
                if not known and (status in self._MERCADOLIBRE_CANCELLED or not self._mercadolibre_status_allowed(status)):
                    continue
                keys.add(key)
                payload = {'order_id': data['id']}
                if historical:
                    payload['_ucc_historical'] = True
                jobs |= self._mercadolibre_enqueue_once('import_order', payload)
            offset += len(results)
            if not results or offset >= total:
                return jobs

    def _mercadolibre_queue_missed(self, client):
        """Queue the notifications Mercado Libre gave up delivering (missed_feeds) for this seller, once: the
        newest one read is remembered."""
        self.ensure_one()
        jobs = self.env['ucc.job']
        seen = self.mercadolibre_missed_until or ''
        latest, offset = seen, 0
        while True:
            messages = client.missed_feeds(self.mercadolibre_client_id, offset, self._MERCADOLIBRE_MISSED_PAGE)
            for message in messages:
                sent = str(message.get('sent') or '')
                topic, resource = message.get('topic'), message.get('resource')
                topic, resource_id = self._mercadolibre_notification_id(topic, resource)
                if (sent and sent <= seen) or str(message.get('user_id') or '') != self.mercadolibre_user_id \
                        or not topic:
                    continue
                latest = max(latest, sent)
                jobs |= self._mercadolibre_enqueue_once('mercadolibre_notification', {'topic': topic, 'id': resource_id})
            if len(messages) < self._MERCADOLIBRE_MISSED_PAGE:
                break
            offset += len(messages)
        self.mercadolibre_missed_until = latest or False
        return jobs

    def _mercadolibre_queue_rechecks(self):
        """Queue a re-read of a few recent imported orders not cancelled and not read for a while."""
        self.ensure_one()
        now = fields.Datetime.now()
        links = self.env['ucc.record.link'].search([('connection_id', '=', self.id), ('model', '=', 'sale.order')])
        sales = self.env['sale.order'].search([
            ('id', 'in', links.mapped('res_id')), ('state', '!=', 'cancel'), ('mercadolibre_order_ids', '!=', False),
            ('create_date', '>=', now - timedelta(days=self._MERCADOLIBRE_RECHECK_DAYS)),
            '|', ('mercadolibre_checked_at', '=', False),
            ('mercadolibre_checked_at', '<', now - self._MERCADOLIBRE_RECHECK_EVERY),
        ], order='mercadolibre_checked_at asc, id', limit=self._MERCADOLIBRE_RECHECK_BATCH)
        jobs = self.env['ucc.job']
        for sale in sales:
            jobs |= self._mercadolibre_enqueue_once(
                'import_order', {'order_id': int(sale.mercadolibre_order_ids.split(',')[0])})
            sale.mercadolibre_checked_at = now
        return jobs

    def _mercadolibre_pull(self):
        """Queue what changed since the last pull: updated orders (read back an hour: the search has hour
        granularity), missed notifications, and re-reads of open orders. Throttled, it stops and keeps its watermark,
        so the next run reads the same window again."""
        self.ensure_one()
        started = fields.Datetime.now()
        since = self.mercadolibre_orders_pulled_until
        if not since:
            self.mercadolibre_orders_pulled_until = started
            return self.env['ucc.job']
        client = self._mercadolibre_client()
        try:
            with self.env.cr.savepoint():
                jobs = self._mercadolibre_queue_updated(client, self._mercadolibre_search_from(since))
                jobs |= self._mercadolibre_queue_missed(client)
        except MercadoLibreThrottled:
            _logger.info('Mercado Libre throttled the order pull of connection %s: it reads the same window next run',
                         self.name)
            return self.env['ucc.job']
        jobs |= self._mercadolibre_queue_rechecks()
        self.mercadolibre_orders_pulled_until = started
        return jobs

    @api.model
    def _mercadolibre_cron_pull(self):
        """Scheduler entry point: pull every Mercado Libre connection with the pull enabled, each in its own
        savepoint so one failing (authorization, network) neither stops the others nor loses their jobs."""
        committing = not self._mercadolibre_testing()
        for connection in self.search([('channel', '=', 'mercadolibre'), ('mercadolibre_auto_pull_orders', '=', True)]):
            if not connection.mercadolibre_refresh_token:
                # Disconnected (or its grant refused): nothing to pull until the seller authorizes again. Said once
                # on the connection, not logged every run.
                connection._mercadolibre_note_paused()
                continue
            try:
                # A token renewal commits the connection row in a transaction of its own. This transaction's
                # snapshot predates it, so writing the watermark on that row would then fail on a serialization
                # error: renew first, then go on in a new transaction that sees the renewed row.
                connection._mercadolibre_token()
                if committing:
                    self.env.cr.commit()
                with self.env.cr.savepoint():
                    connection._mercadolibre_pull()
            except UserError as error:
                # A refused renewal: the reason is already on the connection (setup notes), no traceback each run.
                _logger.info('Mercado Libre order pull skipped for connection %s: %s', connection.name, error)
            except Exception:  # log it and go on: the next run retries from the same watermark
                _logger.exception('Mercado Libre order pull failed for connection %s', connection.name)

    _MERCADOLIBRE_PAUSED = 'Scheduled order import paused: authorize the application again from the connection.'

    def _mercadolibre_note_paused(self):
        """Say once on the connection why its scheduled pull does nothing."""
        self.ensure_one()
        notes = self.mercadolibre_setup_notes or ''
        if self._MERCADOLIBRE_PAUSED not in notes:
            self.sudo().mercadolibre_setup_notes = (notes + '\n' if notes else '') + self._MERCADOLIBRE_PAUSED

    def action_import_orders(self):
        """Form button: queue the orders of the last `mercadolibre_import_days` days as historical imports (never
        the workflow). The scheduled pull's watermark is left alone."""
        self.ensure_one()
        if not self._mercadolibre_mine():
            return super().action_import_orders()
        since = fields.Datetime.now() - timedelta(days=self.mercadolibre_import_days or 30)
        try:
            jobs = self._mercadolibre_queue_updated(self._mercadolibre_client(), self._mercadolibre_search_from(since),
                                                    historical=True)
        except MercadoLibreThrottled:
            raise UserError('Mercado Libre is limiting the calls of this application for now: try again in a few '
                            'minutes.')
        return self._mercadolibre_notify('Queued %s Mercado Libre orders for import.' % len(jobs))

    def _dashboard_health(self, prefix='wc'):
        """Dashboard sync health from the mercadolibre_* settings."""
        self.ensure_one()
        if not self._mercadolibre_mine():
            return super()._dashboard_health(prefix=prefix)
        health = super()._dashboard_health(prefix='mercadolibre')
        pulled = self.mercadolibre_orders_pulled_until
        health['last_pull'] = fields.Datetime.to_string(pulled) if pulled else ''
        return health

    # --- partners & addresses ----------------------------------------------------------------

    def _mercadolibre_address_vals(self, shipment):
        """The res.partner address of a shipment's destination (street name and number, comment, zip, city, state,
        country) and the receiver's phone."""
        self.ensure_one()
        destination = (shipment or {}).get('destination') or {}
        address = destination.get('shipping_address') or {}
        street = ' '.join(p for p in (address.get('street_name'), address.get('street_number')) if p) or address.get('address_line')
        vals = {'street': street, 'street2': address.get('comment'), 'zip': address.get('zip_code'),
                'city': (address.get('city') or {}).get('name'), 'phone': destination.get('receiver_phone')}
        code = (address.get('country') or {}).get('id')
        country = self.env['res.country'].search([('code', '=', code)], limit=1) if code else self.env['res.country']
        if country:
            vals['country_id'] = country.id
            state = (address.get('state') or {})
            state_code = (state.get('id') or '').split('-')[-1]
            found = self.env['res.country.state'].search([('country_id', '=', country.id), '|',
                                                          ('code', '=', state_code), ('name', '=ilike', state.get('name') or '-')],
                                                         limit=1) if (state_code or state.get('name')) else None
            if found:
                vals['state_id'] = found.id
        return {key: value for key, value in vals.items() if value}

    def _mercadolibre_order_partner(self, client, data, shipment):
        """The buyer, bound by its Mercado Libre id (orders carry no e-mail or name): created from the shipment's
        receiver and address, with the billing document as reference."""
        self.ensure_one()
        buyer = data.get('buyer') or {}
        buyer_id = str(buyer['id']) if buyer.get('id') else None
        partner = self._record_for('res.partner', buyer_id) if buyer_id else self.env['res.partner']
        if partner:
            return partner
        vals = self._mercadolibre_address_vals(shipment)
        vals['name'] = (((shipment or {}).get('destination') or {}).get('receiver_name')
                        or 'Mercado Libre buyer %s' % (buyer_id or data.get('id')))
        billing_id = (buyer.get('billing_info') or {}).get('id')
        if billing_id:
            billing = client.get_billing_info(self.mercadolibre_site_id or (data.get('context') or {}).get('site'), billing_id)
            document = ' '.join(str(p) for p in (billing.get('doc_type'), billing.get('doc_number')) if p)
            if document:
                vals['ref'] = document
        partner = self.env['res.partner'].create(vals)
        if buyer_id:
            self._bind(partner, buyer_id)
        return partner

    def _mercadolibre_set_delivery(self, sale, partner, shipment):
        """Point the delivery to a child contact (reused) when the shipment goes elsewhere than the buyer's address."""
        self.ensure_one()
        vals = self._mercadolibre_address_vals(shipment)
        if not vals.get('street') or (partner.street, partner.zip or False) == (vals.get('street'), vals.get('zip') or False):
            return
        existing = partner.child_ids.filtered(
            lambda c: c.type == 'delivery' and c.street == vals.get('street') and (c.zip or False) == (vals.get('zip') or False))
        if not existing:
            vals.update(name=((shipment.get('destination') or {}).get('receiver_name') or partner.name),
                        type='delivery', parent_id=partner.id)
            existing = self.env['res.partner'].create(vals)
        sale.partner_shipping_id = existing[0].id

    # --- shipment push and labels (section D) -------------------------------------------------------

    # ME1 seller notifications: the documented payload.service_id of each site.
    _MERCADOLIBRE_ME1_SERVICE = {'MLB': 11, 'MLA': 154, 'MLM': 231876, 'MLC': 282578, 'MCO': 282579, 'MLU': 282604,
                                 'MPE': 361180}

    # Shipment statuses after which the parcel has left the seller (shipment-handling, D.2.4).
    _MERCADOLIBRE_SHIPPED = ('shipped', 'delivered', 'not_delivered')
    _MERCADOLIBRE_CANCEL_MESSAGE = 'Sale not completed: cancelled by the seller.'

    def _export_order_status(self, order):
        """An Odoo cancellation, where the connection asks for it: Mercado Libre documents no seller cancel endpoint,
        so the "sale not completed" feedback is posted on each order (feedback-on-sale: fulfilled false + reason;
        it cancels the sale and returns the payment, manage-sales C.3)."""
        self.ensure_one()
        if not self._mercadolibre_mine():
            return super()._export_order_status(order)
        if not self.mercadolibre_cancel_feedback or order.state != 'cancel' or not self._external_id_for(order):
            return False
        return self._mercadolibre_unless_throttled('export_order_status', order,
                                                   lambda: self._mercadolibre_report_cancel(order))

    def _mercadolibre_report_cancel(self, order):
        self.ensure_one()
        if order.mercadolibre_logistic_type == 'fulfillment':
            return False  # Mercado Libre ships Full orders: cancelling them is its own flow
        client = self._mercadolibre_client()
        if order.mercadolibre_shipment_id:
            status = client.get_shipment(order.mercadolibre_shipment_id).get('status')
            if status in self._MERCADOLIBRE_SHIPPED:
                order.message_post(body='Mercado Libre: the shipment was already shipped (%s), so the sale was not '
                                        'reported as not completed. Handle it on Mercado Libre.' % status)
                return False
        payload = {'fulfilled': False, 'rating': 'neutral', 'message': self._MERCADOLIBRE_CANCEL_MESSAGE,
                   'reason': self.mercadolibre_cancel_reason or 'OUT_OF_STOCK',
                   # Odoo pushes the stock itself: a restock by Mercado Libre would count the units twice.
                   'restock_item': not self.mercadolibre_push_stock}
        reported = []
        for order_id in [int(i) for i in (order.mercadolibre_order_ids or '').split(',') if i]:
            try:
                client.post_feedback(order_id, payload)
            except MercadoLibreError as error:
                if error.status_code not in (400, 403, 404):
                    raise
                # Expired order, feedback already given...: only the seller can settle it (not retried).
                order.message_post(body='Mercado Libre refused the "sale not completed" feedback on order %s (%s): '
                                        'cancel it on Mercado Libre.' % (order_id, error))
                continue
            reported.append(str(order_id))
        if not reported:
            return False
        order.message_post(body='Mercado Libre: order %s reported as not completed (%s).'
                                % (', '.join(reported), payload['reason']))
        return ','.join(reported) if len(reported) > 1 else reported[0]

    def _export_tracking(self, picking):
        """Report the shipment where the seller ships itself (ME1, custom); Mercado Libre owns the rest."""
        self.ensure_one()
        if not self._mercadolibre_mine():
            return super()._export_tracking(picking)
        return self._mercadolibre_unless_throttled('export_tracking', picking,
                                                   lambda: self._mercadolibre_export_tracking(picking))

    def _mercadolibre_export_tracking(self, picking):
        self.ensure_one()
        sale = picking.sale_id
        external_id = self._external_id_for(sale) if sale else False
        if not external_id or not sale.mercadolibre_shipment_id or picking.picking_type_code != 'outgoing':
            return False  # a return (or an internal step) never reports the buyer's shipment
        mode = sale.mercadolibre_shipping_mode
        if mode not in ('me1', 'custom'):
            return False  # ME2, Flex, Full: Mercado Libre owns tracking and status
        # A Mercado Libre shipment is shipped whole: report it with the last Odoo delivery of the order, or of every
        # sales order sharing it (one sales order per Mercado Libre order of a pack).
        pending = self._mercadolibre_shipment_sales(sale.mercadolibre_shipment_id).picking_ids.filtered(
            lambda p: p != picking and p.state not in ('done', 'cancel') and p.picking_type_code == 'outgoing')
        if pending:
            return False
        tracking = (picking.carrier_tracking_ref or '').strip()
        client = self._mercadolibre_client()
        if mode == 'custom':
            client.update_shipment(sale.mercadolibre_shipment_id, {'tracking_number': tracking, 'status': 'shipped'})
            return external_id
        service = self._MERCADOLIBRE_ME1_SERVICE.get(self.mercadolibre_site_id)
        if not service:
            raise UserError('No documented ME1 service id for the Mercado Libre site %s.' % self.mercadolibre_site_id)
        now = fields.Datetime.now()
        payload = {
            'payload': {'service_id': service, 'comment': 'Shipped',
                        'date': now.strftime('%Y-%m-%dT%H:%M:%S.') + '%03d+00:00' % (now.microsecond // 1000)},
            'tracking_number': tracking, 'status': 'shipped', 'substatus': 'null',
        }
        url = picking.carrier_tracking_url if 'carrier_tracking_url' in picking._fields else False
        if url:
            payload['tracking_url'] = url
        client.notify_shipped(sale.mercadolibre_shipment_id, payload)
        return external_id

    def _mercadolibre_shipment_sales(self, shipment_id):
        """The sales orders of this connection that a Mercado Libre shipment delivers."""
        self.ensure_one()
        if not shipment_id:
            return self.env['sale.order']
        sales = self.env['sale.order'].search([('mercadolibre_shipment_id', '=', str(shipment_id))])
        links = self.env['ucc.record.link'].search([('connection_id', '=', self.id), ('model', '=', 'sale.order'),
                                                    ('res_id', 'in', sales.ids)])
        return sales.filtered(lambda s: s.id in links.mapped('res_id'))

    # Final shipment statuses (shipment-handling: "Final and irreversible"): a re-read order no longer reads them.
    _MERCADOLIBRE_SHIPMENT_FINAL = ('delivered', 'not_delivered', 'cancelled')

    def _mercadolibre_follow_shipment(self, shipment_id, data=None):
        """A shipment changed (shipments topic, or a re-read order): keep its status on the sales orders it delivers,
        note the change and, where Mercado Libre carries the parcel, let the delivery follow it once shipped."""
        self.ensure_one()
        sales = self._mercadolibre_shipment_sales(shipment_id)
        if not sales:
            return False  # not an order imported here (or not yet: the orders_v2 notification imports it)
        data = data or self._mercadolibre_client().get_shipment(shipment_id)
        status, substatus = data.get('status'), data.get('substatus')
        for sale in sales.filtered(lambda s: status and s.mercadolibre_shipment_status != status):
            sale.sudo().mercadolibre_shipment_status = status
            sale.message_post(body='Mercado Libre shipment %s: %s%s.' % (
                shipment_id, status, ' (%s)' % substatus if substatus and substatus != 'null' else ''))
            if (status in ('shipped', 'delivered') and self.mercadolibre_validate_shipped and sale.state == 'sale'
                    and sale.mercadolibre_shipping_mode == 'me2' and sale.mercadolibre_logistic_type != 'fulfillment'):
                self._mercadolibre_validate_delivery(sale)
        return sales

    def _mercadolibre_validate_delivery(self, sale):
        """Validate the reserved deliveries of an order Mercado Libre reports shipped (ME2/Flex: it carries the
        parcel the seller handed over). A delivery not ready (not reserved, or a step before it pending) is left to
        the warehouse, with a note."""
        self.ensure_one()
        open_pickings = sale.picking_ids.filtered(
            lambda p: p.picking_type_code == 'outgoing' and p.state not in ('done', 'cancel'))
        ready = open_pickings.filtered(lambda p: p.state == 'assigned' and p.location_dest_id.usage == 'customer')
        for picking in ready:
            for move in picking.move_ids.filtered(lambda m: m.state not in ('done', 'cancel')):
                move.quantity = move.product_uom_qty
                if 'picked' in move._fields:
                    move.picked = True
            picking.with_context(skip_backorder=True, skip_sms=True, skip_immediate=True,
                                 ucc_no_status_push=True).button_validate()
        if open_pickings - ready:
            sale.message_post(body='Mercado Libre shipped this order but its Odoo delivery is not ready: validate it by '
                                   'hand.')
        return ready

    def _mercadolibre_label(self, picking):
        """Attach the PDF label Mercado Libre issues for an ME2 shipment (drop off, cross docking, Places) to the
        delivery."""
        self.ensure_one()
        sale = picking.sale_id
        if sale.mercadolibre_shipping_mode != 'me2' or sale.mercadolibre_logistic_type in ('fulfillment', False):
            raise UserError('Mercado Libre issues labels for its ME2 shipments only: this order ships %s / %s.'
                            % (sale.mercadolibre_shipping_mode or '-', sale.mercadolibre_logistic_type or '-'))
        content = self._mercadolibre_client().get_labels([int(sale.mercadolibre_shipment_id)])
        # raw takes the bytes on every version (Odoo 20 removed datas).
        self.env['ir.attachment'].create({
            'name': 'mercadolibre-label-%s.pdf' % sale.mercadolibre_shipment_id, 'type': 'binary',
            'raw': content, 'mimetype': 'application/pdf',
            'res_model': 'stock.picking', 'res_id': picking.id})
        return self._mercadolibre_notify('Mercado Libre label attached to %s.' % picking.name)
