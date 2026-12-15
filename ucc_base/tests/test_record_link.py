from odoo.tests.common import TransactionCase


class TestRecordLink(TransactionCase):
    """Record links bind an Odoo record to its external id, and match records on initial import."""

    def test_binds_a_record_to_an_external_id_both_ways(self):
        conn = self.env['ucc.connection'].create({'name': 'S'})
        product = self.env['product.product'].create({'name': 'Mug'})

        conn._bind(product, '4321')

        self.assertEqual(conn._record_for('product.product', '4321'), product)
        self.assertEqual(conn._external_id_for(product), '4321')

    def test_bind_is_idempotent_and_updates_the_external_id(self):
        conn = self.env['ucc.connection'].create({'name': 'S'})
        product = self.env['product.product'].create({'name': 'Mug'})

        conn._bind(product, '1')
        conn._bind(product, '2')

        links = self.env['ucc.record.link'].search([('connection_id', '=', conn.id)])
        self.assertEqual(len(links), 1)
        self.assertEqual(conn._external_id_for(product), '2')

    def test_matches_product_by_internal_reference(self):
        conn = self.env['ucc.connection'].create({'name': 'S'})
        product = self.env['product.product'].create({'name': 'Mug', 'default_code': 'MUG-1'})

        self.assertEqual(conn._match_product(sku='MUG-1'), product)

    def test_matches_product_by_barcode_when_sku_is_absent(self):
        conn = self.env['ucc.connection'].create({'name': 'S'})
        product = self.env['product.product'].create({'name': 'Mug', 'barcode': '0012345678905'})

        self.assertEqual(conn._match_product(barcode='0012345678905'), product)

    def test_match_product_returns_empty_when_nothing_matches(self):
        conn = self.env['ucc.connection'].create({'name': 'S'})

        self.assertFalse(conn._match_product(sku='NOPE'))
