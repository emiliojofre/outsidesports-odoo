from unittest.mock import patch

from odoo.addons.account.tests.common import AccountTestInvoicingCommon
from odoo.tests import tagged

from .common import FakeMercadoLibreClient, mercadolibre_connection, order, order_item, shipment

ORDER = 2000009713473608


@tagged('post_install', '-at_install')
class TestRefunds(AccountTestInvoicingCommon):
    """A payment Mercado Libre refunds in full reverses the posted invoices into a credit note, once; a partial
    refund is noted on the order (partial credit notes stay a manual step, as on the other connectors)."""

    def setUp(self):
        super().setUp()
        self.product_a.sudo().write({'default_code': 'MUG-1', 'invoice_policy': 'order'})
        self.fake = FakeMercadoLibreClient()
        self.conn = mercadolibre_connection(self.env(su=True), mercadolibre_prices_include_tax=False, auto_invoice=True)
        self.currency = self.env.company.currency_id.name

    def _order(self, refunded=0.0, status='paid', payment_status='approved'):
        data = order(currency=self.currency, items=[order_item(quantity=2, unit_price=1000.0)], status=status)
        data['payments'][0].update(status=payment_status, transaction_amount_refunded=refunded)
        return data

    def _import(self, data):
        self.fake.add_order(data, shipment())
        with patch.object(type(self.conn), '_mercadolibre_client', return_value=self.fake):
            return self.conn._import_order({'order_id': ORDER})

    def _credit_notes(self, sale):
        return self.env['account.move'].search([('reversed_entry_id', 'in', sale.invoice_ids.ids)])

    def test_a_full_refund_reverses_the_posted_invoice_once(self):
        sale = self._import(self._order())
        self.assertEqual(sale.invoice_ids.state, 'posted')

        refunded = self._order(refunded=2000.0, status='cancelled', payment_status='refunded')
        self._import(refunded)
        self._import(refunded)

        credit_note = self._credit_notes(sale)
        self.assertEqual((len(credit_note), credit_note.move_type), (1, 'out_refund'))
        self.assertIn('Mercado Libre refund', credit_note.ref or '')
        self.assertEqual(sale.state, 'cancel')

    def test_a_refunded_payment_without_an_amount_counts_as_a_full_refund(self):
        sale = self._import(self._order())

        self._import(self._order(payment_status='refunded'))

        self.assertEqual(len(self._credit_notes(sale)), 1)

    def test_a_partial_refund_is_noted_once_and_issues_no_credit_note(self):
        sale = self._import(self._order())

        self._import(self._order(refunded=500.0))
        self._import(self._order(refunded=500.0))

        self.assertFalse(self._credit_notes(sale))
        notes = [m for m in sale.message_ids if 'refunded 500.00' in (m.body or '')]
        self.assertEqual(len(notes), 1)
        self.assertEqual(sale.state, 'sale')

    def test_a_refund_before_any_invoice_only_cancels(self):
        conn = mercadolibre_connection(self.env(su=True), name='No invoice', mercadolibre_prices_include_tax=False)
        self.fake.add_order(self._order(), shipment())
        with patch.object(type(conn), '_mercadolibre_client', return_value=self.fake):
            sale = conn._import_order({'order_id': ORDER})
            self.fake.add_order(self._order(refunded=2000.0, status='cancelled', payment_status='refunded'), shipment())
            conn._import_order({'order_id': ORDER})

        self.assertEqual((sale.state, sale.invoice_ids), ('cancel', self.env['account.move']))
