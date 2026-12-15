from odoo.exceptions import ValidationError
from odoo.tests.common import TransactionCase


class TestMapping(TransactionCase):
    """Field mapping is channel-neutral: it turns an Odoo record into an external payload."""

    def test_builds_outbound_payload_from_field_mappings(self):
        conn = self.env['ucc.connection'].create({'name': 'Test store'})
        product = self.env['product.template'].create({'name': 'Mug', 'list_price': 12.0})
        self.env['ucc.mapping'].create([
            {'connection_id': conn.id, 'odoo_field': 'name', 'external_key': 'title', 'direction': 'out'},
            {'connection_id': conn.id, 'odoo_field': 'list_price', 'external_key': 'price', 'direction': 'out'},
        ])

        payload = conn.mapping_ids.to_external(product)

        self.assertEqual(payload, {'title': 'Mug', 'price': 12.0})

    def test_empty_text_field_serializes_to_empty_string_not_false(self):
        # Odoo returns False for an empty Char/Text/Html field; a store rejects a bool where it wants a string.
        conn = self.env['ucc.connection'].create({'name': 'Test store'})
        product = self.env['product.template'].create({'name': 'Mug', 'list_price': 12.0})
        self.env['ucc.mapping'].create([
            {'connection_id': conn.id, 'odoo_field': 'description_sale',
             'external_key': 'description', 'direction': 'out'},
        ])

        payload = conn.mapping_ids.to_external(product)

        self.assertEqual(payload['description'], '')

    def test_boolean_field_keeps_its_false_value(self):
        conn = self.env['ucc.connection'].create({'name': 'Test store'})
        product = self.env['product.template'].create(
            {'name': 'Mug', 'list_price': 12.0, 'sale_ok': False})
        self.env['ucc.mapping'].create([
            {'connection_id': conn.id, 'odoo_field': 'sale_ok',
             'external_key': 'purchasable', 'direction': 'out'},
        ])

        payload = conn.mapping_ids.to_external(product)

        self.assertIs(payload['purchasable'], False)

    def test_inbound_only_mappings_are_excluded_from_outbound_payload(self):
        conn = self.env['ucc.connection'].create({'name': 'Test store'})
        product = self.env['product.template'].create({'name': 'Mug', 'list_price': 12.0})
        self.env['ucc.mapping'].create([
            {'connection_id': conn.id, 'odoo_field': 'name', 'external_key': 'title', 'direction': 'out'},
            {'connection_id': conn.id, 'odoo_field': 'list_price', 'external_key': 'price', 'direction': 'in'},
        ])

        payload = conn.mapping_ids.to_external(product)

        self.assertEqual(payload, {'title': 'Mug'})

    def test_a_mapping_on_a_nonexistent_field_is_rejected(self):
        conn = self.env['ucc.connection'].create({'name': 'Test store'})
        with self.assertRaises(ValidationError):
            self.env['ucc.mapping'].create([
                {'connection_id': conn.id, 'model': 'product.product',
                 'odoo_field': 'not_a_field', 'external_key': 'x', 'direction': 'out'},
            ])

    def test_a_mapping_on_an_unknown_model_is_rejected(self):
        conn = self.env['ucc.connection'].create({'name': 'Test store'})
        with self.assertRaises(ValidationError):
            self.env['ucc.mapping'].create([
                {'connection_id': conn.id, 'model': 'no.such.model',
                 'odoo_field': 'name', 'external_key': 'x', 'direction': 'out'},
            ])

    def _field(self, model, name):
        return self.env['ir.model.fields'].search(
            [('model', '=', model), ('name', '=', name)], limit=1)

    def test_picking_a_field_fills_the_technical_name(self):
        conn = self.env['ucc.connection'].create({'name': 'Test store'})
        mapping = self.env['ucc.mapping'].new({
            'connection_id': conn.id, 'model': 'product.product',
            'odoo_field_id': self._field('product.product', 'default_code').id})

        mapping._onchange_odoo_field_id()

        self.assertEqual(mapping.odoo_field, 'default_code')

    def test_changing_the_model_clears_a_field_from_another_model(self):
        conn = self.env['ucc.connection'].create({'name': 'Test store'})
        mapping = self.env['ucc.mapping'].new({
            'connection_id': conn.id, 'model': 'product.product',
            'odoo_field_id': self._field('product.product', 'default_code').id})

        mapping.model = 'res.partner'
        mapping._onchange_model_clears_field()

        self.assertFalse(mapping.odoo_field_id)
