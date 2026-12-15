from unittest.mock import patch

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.tests import tagged

from .common import FakeMercadoLibreClient, mercadolibre_connection, order, order_item, shipment


@tagged('post_install', '-at_install')
class TestOrderWorkflow(AccountTestInvoicingCommon):
    """After import, the neutral workflow carries a Mercado Libre order through confirm, invoice and payment."""

    def _connection(self, **vals):
        # In production the import runs from a job (cron/root), so grant it full rights here too.
        return mercadolibre_connection(self.env(su=True), mercadolibre_prices_include_tax=False, **vals)

    def _import(self, conn, **payload):
        self.product_a.sudo().write({'default_code': 'MUG-1', 'invoice_policy': 'order'})
        currency = self.env.company.currency_id.name
        fake = FakeMercadoLibreClient().add_order(order(currency=currency, items=[order_item()]), shipment())
        with patch.object(type(conn), '_mercadolibre_client', return_value=fake):
            return conn._import_order(dict({'order_id': 2000009713473608}, **payload))

    def test_default_import_leaves_the_order_as_a_draft_quotation(self):
        self.assertEqual(self._import(self._connection()).state, 'draft')

    def test_auto_confirm_confirms_the_sale_order(self):
        self.assertEqual(self._import(self._connection(auto_confirm_order=True)).state, 'sale')

    def test_auto_invoice_creates_and_posts_an_invoice(self):
        order_ = self._import(self._connection(auto_invoice=True))

        self.assertEqual((len(order_.invoice_ids), order_.invoice_ids.state), (1, 'posted'))

    def test_auto_register_payment_pays_in_the_mercado_libre_journal(self):
        journal = self.env['account.journal'].sudo().create({'name': 'Mercado Pago', 'type': 'bank', 'code': 'MPG'})
        conn = self._connection(auto_register_payment=True)
        self.env['ucc.payment.method.map'].sudo().create(
            {'connection_id': conn.id, 'payment_method': 'mercadolibre', 'journal_id': journal.id})

        self.assertIn(self._import(conn).invoice_ids.payment_state, ('in_payment', 'paid'))

    def test_a_historical_order_never_runs_the_workflow(self):
        order_ = self._import(self._connection(auto_invoice=True), _ucc_historical=True)

        self.assertEqual(order_.state, 'draft')
        self.assertFalse(order_.invoice_ids)
