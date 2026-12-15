from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from odoo import fields
from odoo.tests import Form
from odoo.tests.common import TransactionCase

from ..models import ucc_connection as module
from .common import APP, SELLER, FakeMercadoLibreClient, item


def token():
    return {'access_token': 'APP_USR-2', 'token_type': 'bearer', 'expires_in': 21600, 'user_id': SELLER,
            'refresh_token': 'TG-2', 'scope': 'offline_access read write'}


class TestSetupWizard(TransactionCase):
    """The setup assistant creates the connection and sends the seller to Mercado Libre's consent page; once the
    seller consents, the connection is tested and the listings linked in the background."""

    def _wizard(self, **vals):
        values = {'name': 'Mercado Libre AR', 'mercadolibre_client_id': str(APP), 'mercadolibre_client_secret': 'secret',
                  'enable_scheduled_pull': False, 'link_listings': False}
        values.update(vals)
        return self.env['ucc.mercadolibre.setup'].create(values)

    def _consent(self, conn, fake):
        with patch.object(module, 'request_token', return_value=token()), \
             patch.object(type(conn), '_mercadolibre_client', return_value=fake):
            conn._mercadolibre_complete_authorization('TG-code')

    def test_apply_creates_the_connection_and_opens_the_consent_page(self):
        wizard = self._wizard(mercadolibre_auth_url='https://auth.mercadolibre.com.mx/authorization',
                              auto_confirm_order=True)

        action = wizard.action_apply()

        conn = self.env['ucc.connection'].search([('name', '=', 'Mercado Libre AR')])
        self.assertEqual((conn.channel, conn.mercadolibre_client_id, conn.mercadolibre_client_secret),
                         ('mercadolibre', str(APP), 'secret'))
        self.assertTrue(conn.auto_confirm_order)
        self.assertEqual(action['type'], 'ir.actions.act_url')
        self.assertTrue(action['url'].startswith('https://auth.mercadolibre.com.mx/authorization?'))
        self.assertEqual(parse_qs(urlparse(action['url']).query)['state'], [conn.mercadolibre_oauth_state])

    def test_apply_starts_the_scheduled_pull_from_now(self):
        before = fields.Datetime.now() - timedelta(seconds=1)

        self._wizard(enable_scheduled_pull=True).action_apply()

        conn = self.env['ucc.connection'].search([('name', '=', 'Mercado Libre AR')])
        self.assertTrue(conn.mercadolibre_auto_pull_orders)
        self.assertGreaterEqual(conn.mercadolibre_orders_pulled_until, before)

    def test_consent_queues_the_listing_link_when_asked(self):
        self._wizard(link_listings=True).action_apply()
        conn = self.env['ucc.connection'].search([('name', '=', 'Mercado Libre AR')])
        fake = FakeMercadoLibreClient().add_item(item())

        self._consent(conn, fake)

        self.assertEqual(conn.mercadolibre_nickname, 'TESTSELLER')
        self.assertTrue(self.env['ucc.job'].search([('connection_id', '=', conn.id),
                                                    ('operation', '=', 'mercadolibre_link_listings')]))

    def test_consent_without_the_listing_link_queues_nothing(self):
        self._wizard(link_listings=False).action_apply()
        conn = self.env['ucc.connection'].search([('name', '=', 'Mercado Libre AR')])

        self._consent(conn, FakeMercadoLibreClient())

        self.assertFalse(self.env['ucc.job'].search([('connection_id', '=', conn.id)]))

    def test_a_failing_step_keeps_the_authorization_and_says_so(self):
        self._wizard(link_listings=True).action_apply()
        conn = self.env['ucc.connection'].search([('name', '=', 'Mercado Libre AR')])
        fake = FakeMercadoLibreClient()
        fake.throttle = True

        self._consent(conn, fake)

        self.assertEqual(conn.mercadolibre_refresh_token, 'TG-2')
        self.assertIn('Connection test', conn.mercadolibre_setup_notes)
        self.assertTrue(self.env['ucc.job'].search([('connection_id', '=', conn.id),
                                                    ('operation', '=', 'mercadolibre_link_listings')]))


class TestSetupWizardForm(TransactionCase):
    """The assistant shows the addresses to register as soon as it opens, before anything is saved."""

    def test_the_new_form_shows_the_redirect_and_notification_urls(self):
        form = Form(self.env['ucc.mercadolibre.setup'])

        self.assertTrue(form.mercadolibre_redirect_uri.endswith(module.OAUTH_ROUTE))
        self.assertTrue(form.mercadolibre_notification_url.endswith(module.NOTIFICATION_ROUTE))
