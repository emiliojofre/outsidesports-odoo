from odoo import api, fields, models


class UccRecordLink(models.Model):
    _name = 'ucc.record.link'
    _description = 'Binding between an Odoo record and an external store id'
    _order = 'connection_id, id desc'

    connection_id = fields.Many2one('ucc.connection', string='Conexión', required=True, ondelete='cascade', index=True)
    model = fields.Char(required=True, index=True)
    res_id = fields.Integer(required=True, index=True)
    external_id = fields.Char(
        string='ID externo', required=True, index=True,
        help='Mercado Libre: ID de la publicación (MLC123456789) o, si la publicación tiene variantes, '
             'publicación:variación (MLC123456789:180123456789).')

    # Outside Sports: product of a product.product link, to list, create and delete links by hand.
    product_id = fields.Many2one(
        'product.product', string='Producto', compute='_compute_product_id', inverse='_inverse_product_id',
        store=True, index=True, ondelete='cascade')
    default_code = fields.Char(related='product_id.default_code', string='Referencia interna')
    ucc_sync_excluded = fields.Boolean(related='product_id.ucc_sync_excluded', string='Excluido de la sincronización',
                                       readonly=False)

    # Odoo 19 ignores _sql_constraints: models.Constraint.
    _unique_external = models.Constraint(
        'unique(connection_id, model, external_id)',
        'An external id is bound only once per model and connection.')
    _unique_record = models.Constraint(
        'unique(connection_id, model, res_id)',
        'An Odoo record is bound only once per connection.')

    @api.depends('model', 'res_id')
    def _compute_product_id(self):
        for link in self:
            link.product_id = link.res_id if link.model == 'product.product' and link.res_id else False

    def _inverse_product_id(self):
        for link in self.filtered('product_id'):
            link.model = 'product.product'
            link.res_id = link.product_id.id

    @api.model
    def _product_vals(self, vals):
        """A link created or changed through its product gets model and res_id (required) from it."""
        if vals.get('product_id'):
            vals = dict(vals, model='product.product', res_id=vals['product_id'])
        if vals.get('external_id'):
            vals['external_id'] = vals['external_id'].strip()
        return vals

    @api.model_create_multi
    def create(self, vals_list):
        return super().create([self._product_vals(vals) for vals in vals_list])

    def write(self, vals):
        return super().write(self._product_vals(vals))
