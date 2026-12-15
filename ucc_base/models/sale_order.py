from odoo import fields, models


class SaleOrder(models.Model):
    _inherit = 'sale.order'

    # The store payment method code of an imported order, used to pick the payment journal.
    ucc_payment_method = fields.Char(string='Store payment method', copy=False)
