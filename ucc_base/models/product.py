from odoo import api, fields, models


class ProductProduct(models.Model):
    _inherit = 'product.product'

    # Opt a product out of every store sync (export triggers and bulk catalog export skip it).
    ucc_sync_excluded = fields.Boolean(string='Exclude from store sync', default=False)

    def write(self, vals):
        result = super().write(vals)
        self._ucc_trigger_product_export(set(vals))
        return result

    def _ucc_trigger_product_export(self, changed_fields):
        """Queue a product export on every connection that binds this product and maps a changed field."""
        if not changed_fields:
            return
        eligible = self.filtered(lambda p: not p.ucc_sync_excluded)
        if not eligible:
            return
        # sudo: the acting user (e.g. a sales user) need not have access to the connector config.
        links = self.env['ucc.record.link'].sudo().search(
            [('model', '=', 'product.product'), ('res_id', 'in', eligible.ids)])
        for link in links:
            connection = link.connection_id
            outbound = set(connection._mappings_for('product.product')
                           .filtered(lambda m: m.direction in ('out', 'both'))
                           .mapped('odoo_field'))
            if changed_fields & outbound:
                connection._enqueue_unique('export_product', self.browse(link.res_id))


class ProductTemplate(models.Model):
    _inherit = 'product.template'

    # The variants carry the flag; the template shows it set when all its variants are excluded and
    # sets or clears it on all of them.
    ucc_sync_excluded = fields.Boolean(
        string='Exclude from store sync', compute='_compute_ucc_sync_excluded',
        inverse='_inverse_ucc_sync_excluded',
        help='Never export this product to the connected stores (export triggers and catalog exports skip it).')

    @api.depends('product_variant_ids.ucc_sync_excluded')
    def _compute_ucc_sync_excluded(self):
        for template in self:
            variants = template.with_context(active_test=False).product_variant_ids
            template.ucc_sync_excluded = bool(variants) and all(variants.mapped('ucc_sync_excluded'))

    def _inverse_ucc_sync_excluded(self):
        for template in self:
            template.with_context(active_test=False).product_variant_ids.write(
                {'ucc_sync_excluded': template.ucc_sync_excluded})
