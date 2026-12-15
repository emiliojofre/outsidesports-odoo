from odoo import models


class ProductTemplate(models.Model):
    _inherit = 'product.template'

    def action_open_ml_publish(self):
        """Botón 'Publicar en Mercado Libre' del producto: abre el asistente (con o sin variantes)."""
        self.ensure_one()
        wizard = self.env['outside.ml.publish'].create({'product_tmpl_id': self.id})
        wizard._prepare()
        return wizard._reopen()
