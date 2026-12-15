from odoo import _, models
from odoo.exceptions import UserError


class ProductTemplate(models.Model):
    _inherit = 'product.template'

    def action_open_ml_publish(self):
        """Botón 'Publicar en Mercado Libre' del producto: abre el asistente."""
        self.ensure_one()
        if self.product_variant_count != 1:
            raise UserError(_('Por ahora solo se publican en Mercado Libre productos sin variantes '
                              '(este tiene %s).', self.product_variant_count))
        wizard = self.env['outside.ml.publish'].create({'product_tmpl_id': self.id})
        wizard._prepare()
        return wizard._reopen()
