from odoo import api, models


class StockQuant(models.Model):
    _inherit = 'stock.quant'

    @api.model_create_multi
    def create(self, vals_list):
        quants = super().create(vals_list)
        quants._ucc_trigger_stock_export()
        return quants

    def write(self, vals):
        result = super().write(vals)
        self._ucc_trigger_stock_export()
        return result

    def _ucc_trigger_stock_export(self):
        """Queue a stock export on every connection that binds a product whose quant changed.

        Stock an adapter imports carries `ucc_stock_from_connection`: that store already has the
        quantity, so it is not echoed back to it (the other connections still get it)."""
        products = self.mapped('product_id').filtered(lambda p: not p.ucc_sync_excluded)
        if not products:
            return
        # sudo: an inventory user adjusting stock need not have access to the connector config.
        domain = [('model', '=', 'product.product'), ('res_id', 'in', products.ids)]
        source = self.env.context.get('ucc_stock_from_connection')
        if source:
            domain.append(('connection_id', '!=', source))
        links = self.env['ucc.record.link'].sudo().search(domain)
        for link in links:
            link.connection_id._enqueue_unique('export_stock', self.env['product.product'].browse(link.res_id))
