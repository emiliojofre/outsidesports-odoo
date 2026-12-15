from odoo import api, fields, models


class UccMercadoLibreSetup(models.TransientModel):
    _name = 'ucc.mercadolibre.setup'
    _description = 'Mercado Libre connection setup assistant'

    name = fields.Char(required=True, default='Mercado Libre')
    mercadolibre_client_id = fields.Char(string='App ID', required=True)
    mercadolibre_client_secret = fields.Char(string='Secret key', required=True)
    mercadolibre_auth_url = fields.Char(
        string='Authorization page', required=True, default='https://auth.mercadolibre.com.ar/authorization',
        help="The seller's country page: replace .com.ar by the country's domain (e.g. .com.mx, .com.br).")
    mercadolibre_use_pkce = fields.Boolean(
        string='PKCE', default=True, help='Send a PKCE code challenge (mandatory when the application has PKCE enabled).')
    mercadolibre_redirect_uri = fields.Char(string='Redirect URI', compute='_compute_mercadolibre_redirect_uri',
                                            help='Enter it as the redirect URI of your application, exactly.')
    mercadolibre_notification_url = fields.Char(string='Notifications callback URL',
                                                compute='_compute_mercadolibre_redirect_uri',
                                                help='Enter it as the notifications callback URL of your application.')
    auto_confirm_order = fields.Boolean(string='Confirm imported orders')
    auto_invoice = fields.Boolean(string='Create and post the invoice')
    auto_register_payment = fields.Boolean(string='Register the payment')
    enable_scheduled_pull = fields.Boolean(
        string='Import new orders automatically', default=True,
        help='Pull the Mercado Libre orders updated from now on every 15 minutes (on top of the notifications).')
    link_listings = fields.Boolean(
        string='Link existing listings', default=True,
        help='Once you authorize the application, bind the Odoo products whose internal reference is the SKU of one '
             'of your listings (in the background).')

    # A dependency makes the form compute it on the new record, before anything is saved.
    @api.depends('name')
    def _compute_mercadolibre_redirect_uri(self):
        from ..models.ucc_connection import NOTIFICATION_ROUTE, OAUTH_ROUTE
        base = (self.get_base_url() or '').rstrip('/')
        for wizard in self:
            wizard.mercadolibre_redirect_uri = base + OAUTH_ROUTE
            wizard.mercadolibre_notification_url = base + NOTIFICATION_ROUTE

    def _connection_vals(self):
        """The ucc.connection values this assistant creates."""
        self.ensure_one()
        return {
            'name': self.name,
            'channel': 'mercadolibre',
            'mercadolibre_client_id': self.mercadolibre_client_id.strip(),
            'mercadolibre_client_secret': self.mercadolibre_client_secret.strip(),
            'mercadolibre_auth_url': self.mercadolibre_auth_url.strip(),
            'mercadolibre_use_pkce': self.mercadolibre_use_pkce,
            'mercadolibre_auto_pull_orders': self.enable_scheduled_pull,
            'mercadolibre_link_on_authorization': self.link_listings,
            'auto_confirm_order': self.auto_confirm_order,
            'auto_invoice': self.auto_invoice,
            'auto_register_payment': self.auto_register_payment,
        }

    def action_apply(self):
        """Create the connection, then send the seller to Mercado Libre's consent page. Mercado Libre brings them
        back to the connection, which then tests itself and (when asked) links the listings; a failing step is
        written in its setup notes."""
        self.ensure_one()
        connection = self.env['ucc.connection'].create(self._connection_vals())
        return connection.action_mercadolibre_authorize()
