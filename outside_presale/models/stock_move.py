from odoo import models


class StockMove(models.Model):
    _inherit = 'stock.move'

    def _action_assign(self, force_qty=False):
        # Un pedido en verde no reserva stock existente (es del carrito normal):
        # espera a que llegue la compra en preventa.
        waiting = self.filtered(
            lambda m: m.sale_line_id.presale_purchase_line_id
            and not m.sale_line_id.presale_purchase_line_id._presale_arrived())
        return super(StockMove, self - waiting)._action_assign(force_qty=force_qty)
