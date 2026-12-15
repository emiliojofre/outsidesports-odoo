from odoo import fields, models


class UccPaymentMethodMap(models.Model):
    _name = 'ucc.payment.method.map'
    _description = 'Commerce connector payment method to journal mapping'

    connection_id = fields.Many2one('ucc.connection', required=True, ondelete='cascade', index=True)
    # The store payment method code (e.g. 'stripe', 'cod', 'bacs').
    payment_method = fields.Char(required=True)
    journal_id = fields.Many2one(
        'account.journal', required=True, string='Payment journal',
        domain="[('type', 'in', ('bank', 'cash'))]")
