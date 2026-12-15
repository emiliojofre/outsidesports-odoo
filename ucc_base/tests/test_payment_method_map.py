from odoo.tests.common import TransactionCase


class TestPaymentMethodMap(TransactionCase):
    """A connection picks the payment journal that matches an order's payment method."""

    def _connection(self, **vals):
        return self.env['ucc.connection'].create({'name': 'Shop', **vals})

    def _journal(self, code):
        return self.env['account.journal'].create({'name': code, 'type': 'bank', 'code': code})

    def test_returns_the_journal_mapped_to_the_payment_method(self):
        conn = self._connection()
        stripe = self._journal('WCSTR')
        self.env['ucc.payment.method.map'].create({
            'connection_id': conn.id, 'payment_method': 'stripe', 'journal_id': stripe.id})

        self.assertEqual(conn._payment_journal_for('stripe'), stripe)

    def test_falls_back_to_the_default_payment_journal(self):
        conn = self._connection()
        default = self._journal('WCDEF')
        conn.payment_journal_id = default.id

        self.assertEqual(conn._payment_journal_for('cod'), default)

    def test_returns_empty_when_nothing_matches(self):
        conn = self._connection()

        self.assertFalse(conn._payment_journal_for('cod'))
