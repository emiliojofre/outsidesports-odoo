from odoo import fields, models


class UccRecordLink(models.Model):
    _name = 'ucc.record.link'
    _description = 'Binding between an Odoo record and an external store id'

    connection_id = fields.Many2one('ucc.connection', required=True, ondelete='cascade', index=True)
    model = fields.Char(required=True, index=True)
    res_id = fields.Integer(required=True, index=True)
    external_id = fields.Char(required=True, index=True)

    # Odoo 19 ignores _sql_constraints: models.Constraint.
    _unique_external = models.Constraint(
        'unique(connection_id, model, external_id)',
        'An external id is bound only once per model and connection.')
    _unique_record = models.Constraint(
        'unique(connection_id, model, res_id)',
        'An Odoo record is bound only once per connection.')
