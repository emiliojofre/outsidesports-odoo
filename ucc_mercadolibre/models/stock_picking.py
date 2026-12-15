from odoo import models
from odoo.exceptions import UserError


class StockPicking(models.Model):
    _inherit = 'stock.picking'

    def action_mercadolibre_label(self):
        """Button: attach Mercado Libre's shipping label (ME2) of the delivery's order."""
        self.ensure_one()
        link = self.env['ucc.record.link'].sudo().search([('model', '=', 'sale.order'), ('res_id', '=', self.sale_id.id)])
        connection = link.connection_id.filtered(lambda c: c.channel == 'mercadolibre')[:1]
        if not connection:
            raise UserError('This delivery is not for a Mercado Libre order.')
        return connection._mercadolibre_label(self)
