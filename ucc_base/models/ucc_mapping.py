from odoo import _, api, fields, models
from odoo.exceptions import ValidationError


class UccMapping(models.Model):
    _name = 'ucc.mapping'
    _description = 'Commerce connector field mapping'

    connection_id = fields.Many2one('ucc.connection', required=True, ondelete='cascade')
    # The Odoo model this mapping applies to (product.product, res.partner, sale.order, ...).
    model = fields.Char(required=True, default='product.product')
    odoo_field = fields.Char(required=True)
    # UI helper: a dropdown of the model's fields that fills odoo_field (the stored technical name).
    odoo_field_id = fields.Many2one(
        'ir.model.fields', string='Field', domain="[('model', '=', model)]",
        help='Pick the Odoo field; it fills in the technical name used by the sync.')
    external_key = fields.Char(required=True)

    @api.onchange('odoo_field_id')
    def _onchange_odoo_field_id(self):
        """Picking a field from the dropdown fills the stored technical name."""
        if self.odoo_field_id:
            self.odoo_field = self.odoo_field_id.name

    @api.onchange('model')
    def _onchange_model_clears_field(self):
        """Changing the model drops a field picked for the previous model."""
        if self.odoo_field_id and self.odoo_field_id.model != self.model:
            self.odoo_field_id = False
    direction = fields.Selection(
        [('out', 'Odoo -> Store'), ('in', 'Store -> Odoo'), ('both', 'Both')],
        default='both', required=True,
    )

    @api.constrains('model', 'odoo_field')
    def _check_odoo_field(self):
        """Reject a mapping that points at an unknown model or a field that model does not have."""
        for mapping in self:
            if self.env.registry.get(mapping.model) is None:
                raise ValidationError(_("Unknown Odoo model '%s' in the field mapping.") % mapping.model)
            if mapping.odoo_field not in self.env[mapping.model]._fields:
                raise ValidationError(
                    _("'%s' is not a field of %s.") % (mapping.odoo_field, mapping.model))

    def to_external(self, record):
        """Build the outbound payload for `record` from the outbound mappings in this recordset."""
        values = {}
        for mapping in self.filtered(lambda m: m.direction in ('out', 'both')):
            value = record[mapping.odoo_field]
            field = record._fields.get(mapping.odoo_field)
            # Odoo returns False for an empty Char/Text/Html/Date/... ; a store field wants a string, not a bool.
            if value is False and field is not None and field.type != 'boolean':
                value = ''
            values[mapping.external_key] = value
        return values

    def to_odoo(self, data):
        """Build inbound Odoo values from `data` using the inbound mappings in this recordset.

        Only keys actually present in `data` are set, so a missing field never clears an Odoo value."""
        values = {}
        for mapping in self.filtered(lambda m: m.direction in ('in', 'both')):
            if mapping.external_key in data:
                values[mapping.odoo_field] = data[mapping.external_key]
        return values
