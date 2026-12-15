from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase

from odoo.addons.ucc_base.models.ucc_connection import UccConnection

# Form buttons the channel adapters share: each adapter handles its own channel and hands the
# others down with super(), so the core must end the chain.
SHARED_BUTTONS = (
    'action_test_connection',
    'action_import_orders',
    'action_import_all',
    'action_export_catalog',
    'action_export_customers',
    'action_register_webhooks',
    'action_link_listings',
    'action_push_stock_prices',
)


class TestButtonDefaults(TransactionCase):
    """A shared form button no adapter claims refuses with a clear message instead of failing
    with an AttributeError at the bottom of the super() chain."""

    def test_core_defines_every_shared_button(self):
        for name in SHARED_BUTTONS:
            self.assertTrue(callable(getattr(UccConnection, name, None)), name)

    def test_core_buttons_refuse_with_a_user_error(self):
        conn = self.env['ucc.connection'].create({'name': 'No channel'})
        for name in SHARED_BUTTONS:
            with self.assertRaises(UserError, msg=name):
                getattr(UccConnection, name)(conn)
