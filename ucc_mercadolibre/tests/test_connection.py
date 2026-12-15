from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import HttpCase, tagged
from odoo.tests.common import TransactionCase

from ..models import ucc_connection as module
from ..models.mercadolibre_client import MercadoLibreAuthError, MercadoLibreError, pkce_challenge
from .common import APP, SELLER, FakeMercadoLibreClient, Unreachable, mercadolibre_connection


def token(access='APP_USR-2', refresh='TG-2', expires=10800, user_id=SELLER):
    return {'access_token': access, 'token_type': 'bearer', 'expires_in': expires,
            'scope': 'offline_access read write', 'user_id': user_id, 'refresh_token': refresh}


class TestTokens(TransactionCase):
    """The access token is renewed from the single-use refresh token, which rotates: both are kept together."""

    def setUp(self):
        super().setUp()
        module.TOKEN_MEMO.clear()

    def test_a_valid_token_is_used_without_any_call(self):
        conn = mercadolibre_connection(self.env)

        with patch.object(module, 'request_token', side_effect=AssertionError('no renewal expected')):
            self.assertEqual(conn._mercadolibre_token(), 'APP_USR-1')

    def test_an_expiring_token_is_renewed_and_the_new_refresh_token_kept_with_its_real_lifetime(self):
        conn = mercadolibre_connection(self.env, mercadolibre_token_expires_at=fields.Datetime.now() + timedelta(minutes=2))
        before = fields.Datetime.now()

        with patch.object(module, 'request_token', return_value=token(expires=21600)) as call:
            self.assertEqual(conn._mercadolibre_token(), 'APP_USR-2')

        self.assertEqual(call.call_args.args[2], {'grant_type': 'refresh_token', 'refresh_token': 'TG-1'})
        self.assertEqual((conn.mercadolibre_access_token, conn.mercadolibre_refresh_token), ('APP_USR-2', 'TG-2'))
        self.assertGreaterEqual(conn.mercadolibre_token_expires_at, before + timedelta(seconds=21590))

    def test_a_token_kept_in_memory_for_another_database_is_never_used(self):
        # One Odoo process serves several databases: connection ids repeat from one to the next.
        conn = mercadolibre_connection(self.env)
        later = fields.Datetime.now() + timedelta(hours=5)
        module.TOKEN_MEMO[conn.id] = ('APP_USR-of-another-db', later)
        module.TOKEN_MEMO[('another_db', conn.id)] = ('APP_USR-of-another-db', later)

        with patch.object(module, 'request_token', side_effect=AssertionError('no renewal expected')):
            self.assertEqual(conn._mercadolibre_token(), 'APP_USR-1')

    def test_a_renewed_token_is_reused_by_the_next_call(self):
        conn = mercadolibre_connection(self.env, mercadolibre_token_expires_at=fields.Datetime.now())

        with patch.object(module, 'request_token', return_value=token()) as call:
            conn._mercadolibre_token()
            conn._mercadolibre_token()

        self.assertEqual(call.call_count, 1)

    def test_a_refused_refresh_asks_for_a_new_authorization(self):
        conn = mercadolibre_connection(self.env, mercadolibre_token_expires_at=fields.Datetime.now())

        # Not assertRaises: it rolls back to a savepoint, and the cleared tokens must stay (in production they are
        # written in a transaction of their own, committed before the error goes up).
        with patch.object(module, 'request_token', side_effect=MercadoLibreAuthError('refused', 400, 'invalid_grant')):
            try:
                conn._mercadolibre_token()
            except UserError as error:
                message = str(error)
            else:
                self.fail('UserError expected')

        self.assertIn('authorize', message.lower())
        self.assertFalse(conn.mercadolibre_refresh_token)
        self.assertIn('invalid_grant', conn.mercadolibre_setup_notes)

    def _renew_failing(self, conn, error):
        try:
            with patch.object(module, 'request_token', side_effect=error):
                conn._mercadolibre_token()
        except Exception as raised:  # noqa: BLE001 - checked by the caller
            return raised
        self.fail('an error was expected')

    def test_a_token_endpoint_outage_keeps_the_refresh_token(self):
        conn = mercadolibre_connection(self.env, mercadolibre_token_expires_at=fields.Datetime.now())

        raised = self._renew_failing(conn, MercadoLibreError('Mercado Libre answered 503 on the token', 503))

        self.assertNotIsInstance(raised, UserError)  # a job error: retried later
        self.assertEqual((conn.mercadolibre_access_token, conn.mercadolibre_refresh_token), ('APP_USR-1', 'TG-1'))
        self.assertFalse(conn.mercadolibre_setup_notes)

    def test_only_a_refused_grant_throws_the_refresh_token_away(self):
        # invalid_client (a changed app secret) is the application's problem: the seller's grant still stands.
        conn = mercadolibre_connection(self.env, mercadolibre_token_expires_at=fields.Datetime.now())

        raised = self._renew_failing(conn, MercadoLibreAuthError('refused', 400, 'invalid_client'))

        self.assertIsInstance(raised, UserError)
        self.assertIn('invalid_client', str(raised))
        self.assertEqual(conn.mercadolibre_refresh_token, 'TG-1')

    def test_the_client_renews_through_the_connection(self):
        conn = mercadolibre_connection(self.env)

        client = conn._mercadolibre_client()

        self.assertEqual(client.access_token, 'APP_USR-1')
        with patch.object(module, 'request_token', return_value=token()):
            self.assertEqual(client.renew(), 'APP_USR-2')


class TestConnection(TransactionCase):
    """Authorization (consent page with state and PKCE), connection test, disconnection."""

    def _run(self, conn, client, method, *args):
        with patch.object(type(conn), '_mercadolibre_client', return_value=client):
            return getattr(conn, method)(*args)

    def test_the_consent_page_carries_a_fresh_state_and_the_pkce_challenge(self):
        conn = mercadolibre_connection(self.env, mercadolibre_access_token=False)

        with patch.object(type(conn), '_mercadolibre_base_url', return_value='https://odoo.example'):
            action = conn.action_mercadolibre_authorize()

        query = parse_qs(urlparse(action['url']).query)
        self.assertEqual(action['type'], 'ir.actions.act_url')
        self.assertEqual(query['redirect_uri'], ['https://odoo.example/ucc/mercadolibre/oauth'])
        self.assertEqual(query['state'], [conn.mercadolibre_oauth_state])
        self.assertGreaterEqual(len(conn.mercadolibre_oauth_state), 32)
        self.assertEqual(query['code_challenge'], [pkce_challenge(conn.mercadolibre_code_verifier)])

    def test_authorizing_another_seller_is_refused_and_keeps_the_connection(self):
        # Its listings, orders and buyers are bound to the first seller: another account needs its own connection.
        conn = mercadolibre_connection(self.env, mercadolibre_oauth_state='S' * 40, mercadolibre_code_verifier='v' * 50)

        # Not assertRaises: its savepoint would hide tokens written before the refusal.
        with patch.object(module, 'request_token', return_value=token(user_id=123)), \
             patch.object(type(conn), '_mercadolibre_client', side_effect=AssertionError('no call expected')):
            try:
                conn._mercadolibre_complete_authorization('TG-code')
            except UserError as error:
                message = str(error)
            else:
                self.fail('UserError expected')

        self.assertIn('another', message)
        self.assertFalse(conn.mercadolibre_oauth_state)
        self.assertEqual((conn.mercadolibre_access_token, conn.mercadolibre_refresh_token, conn.mercadolibre_user_id),
                         ('APP_USR-1', 'TG-1', str(SELLER)))

    def test_authorizing_the_same_seller_again_renews_the_tokens(self):
        conn = mercadolibre_connection(self.env)

        with patch.object(module, 'request_token', return_value=token()), \
             patch.object(type(conn), '_mercadolibre_client', return_value=FakeMercadoLibreClient()):
            conn._mercadolibre_complete_authorization('TG-code')

        self.assertEqual((conn.mercadolibre_access_token, conn.mercadolibre_refresh_token), ('APP_USR-2', 'TG-2'))

    def test_the_test_reads_the_seller_its_site_and_its_model_tags(self):
        conn = mercadolibre_connection(self.env, mercadolibre_user_id=False, mercadolibre_site_id=False)
        fake = FakeMercadoLibreClient()
        fake.users[SELLER]['tags'] = ['normal', 'user_product_seller', 'warehouse_management']

        result = self._run(conn, fake, 'action_test_connection')

        self.assertEqual(result['params']['type'], 'success')
        self.assertEqual((conn.mercadolibre_user_id, conn.mercadolibre_site_id, conn.mercadolibre_nickname),
                         (str(SELLER), 'MLA', 'TESTSELLER'))
        self.assertTrue(conn.mercadolibre_multi_origin)

    def test_a_refused_token_is_reported(self):
        conn = mercadolibre_connection(self.env)

        with self.assertRaises(UserError):
            self._run(conn, Unreachable(), 'action_test_connection')

    def test_disconnecting_revokes_the_grant_and_forgets_the_tokens(self):
        conn = mercadolibre_connection(self.env)
        fake = FakeMercadoLibreClient()

        self._run(conn, fake, 'action_mercadolibre_disconnect')

        self.assertEqual(fake.revoked, [(str(SELLER), str(APP))])
        self.assertFalse(conn.mercadolibre_access_token or conn.mercadolibre_refresh_token)

    def test_a_connection_of_another_channel_never_reaches_mercado_libre(self):
        other = self.env['ucc.connection'].create({'name': 'Other'})
        for button in ('action_test_connection', 'action_import_orders', 'action_link_listings',
                       'action_push_stock_prices'):
            with patch.object(type(other), '_mercadolibre_client', side_effect=AssertionError('Mercado Libre called')):
                # Handed down with super(): another adapter below may take it (and fail without its settings), else
                # ucc_base refuses it. Mercado Libre is never reached.
                try:
                    getattr(other, button)()
                except AssertionError:
                    raise
                except Exception:  # noqa: BLE001 - refused or failed below this adapter: what this test expects
                    pass

    def test_the_core_refuses_a_shared_button_no_adapter_takes(self):
        other = self.env['ucc.connection'].create({'name': 'Other'})

        with self.assertRaises(UserError):
            other.action_push_stock_prices()


@tagged('post_install', '-at_install')
class TestAuthorizationCallback(HttpCase):
    """The fixed redirect URI: the code comes back with the state; the state finds the connection."""

    def setUp(self):
        super().setUp()
        self.conn = mercadolibre_connection(self.env, mercadolibre_access_token=False, mercadolibre_refresh_token=False,
                                            mercadolibre_user_id=False, mercadolibre_oauth_state='S' * 40,
                                            mercadolibre_code_verifier='v' * 50)
        self.authenticate('admin', 'admin')
        patcher = patch.object(self.env.registry['ucc.connection'], '_mercadolibre_client',
                               return_value=FakeMercadoLibreClient())
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_code_is_exchanged_with_the_verifier_and_the_seller_kept(self):
        with patch.object(module, 'request_token', return_value=token()) as call:
            response = self.url_open('/ucc/mercadolibre/oauth?code=TG-code&state=' + 'S' * 40, allow_redirects=False)

        self.assertIn(response.status_code, (302, 303))
        grant = call.call_args.args[2]
        self.assertEqual((grant['grant_type'], grant['code'], grant['code_verifier']),
                         ('authorization_code', 'TG-code', 'v' * 50))
        self.assertTrue(grant['redirect_uri'].endswith('/ucc/mercadolibre/oauth'))
        self.conn.invalidate_recordset()
        self.assertEqual((self.conn.mercadolibre_access_token, self.conn.mercadolibre_refresh_token,
                          self.conn.mercadolibre_user_id), ('APP_USR-2', 'TG-2', str(SELLER)))
        self.assertFalse(self.conn.mercadolibre_oauth_state)

    def test_an_unknown_state_is_refused(self):
        with patch.object(module, 'request_token', side_effect=AssertionError('no exchange expected')):
            response = self.url_open('/ucc/mercadolibre/oauth?code=TG-code&state=forged')

        self.assertEqual(response.status_code, 400)

    def test_a_refusal_on_the_consent_page_is_shown(self):
        response = self.url_open('/ucc/mercadolibre/oauth?error=access_denied&state=' + 'S' * 40)

        self.assertEqual(response.status_code, 400)
        self.assertIn('access_denied', response.text)


@tagged('post_install', '-at_install')
class TestFieldLabels(TransactionCase):
    """Several connectors install side by side: two fields with one label make Odoo warn."""

    def test_no_mercadolibre_field_shares_its_label_with_another_field(self):
        for model in ('ucc.connection', 'sale.order', 'stock.picking'):
            labels = {}
            for name, field in self.env[model]._fields.items():
                labels.setdefault(field.string, []).append(name)
            clashes = {label: names for label, names in labels.items()
                       if len(names) > 1 and any(n.startswith('mercadolibre_') for n in names)}
            self.assertEqual(clashes, {}, model)

    def test_every_mercadolibre_field_label_names_the_channel(self):
        for name, field in self.env['ucc.connection']._fields.items():
            if name.startswith('mercadolibre_'):
                self.assertTrue(field.string.startswith('Mercado Libre'), name)
