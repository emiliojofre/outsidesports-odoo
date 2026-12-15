from odoo.tests.common import TransactionCase


class TestTriggers(TransactionCase):
    """Changes to a bound product auto-enqueue the matching export job; unbound products do nothing."""

    def _bound_product(self):
        conn = self.env['ucc.connection'].create({'name': 'S'})
        self.env['ucc.mapping'].create(
            {'connection_id': conn.id, 'odoo_field': 'name', 'external_key': 'title', 'direction': 'out'})
        # Odoo 18+ uses is_storable; Odoo 17 uses type='product'.
        vals = {'name': 'Mug'}
        if 'is_storable' in self.env['product.product']._fields:
            vals['is_storable'] = True
        else:
            vals['type'] = 'product'
        product = self.env['product.product'].create(vals)
        conn._bind(product, '55')
        return conn, product

    def _jobs(self, conn, operation, product):
        return self.env['ucc.job'].search([
            ('connection_id', '=', conn.id), ('operation', '=', operation),
            ('model', '=', 'product.product'), ('res_id', '=', product.id), ('state', '=', 'new')])

    def test_changing_a_mapped_field_enqueues_a_product_export(self):
        conn, product = self._bound_product()

        product.write({'name': 'New name'})

        self.assertEqual(len(self._jobs(conn, 'export_product', product)), 1)

    def test_changing_an_unmapped_field_enqueues_nothing(self):
        conn, product = self._bound_product()

        product.write({'description_sale': 'Some sales note'})

        self.assertFalse(self._jobs(conn, 'export_product', product))

    def test_repeated_changes_do_not_pile_up_duplicate_pending_jobs(self):
        conn, product = self._bound_product()

        product.write({'name': 'A'})
        product.write({'name': 'B'})

        self.assertEqual(len(self._jobs(conn, 'export_product', product)), 1)

    def test_a_stock_change_enqueues_a_stock_export(self):
        conn, product = self._bound_product()
        location = self.env.ref('stock.stock_location_stock')

        self.env['stock.quant']._update_available_quantity(product, location, 10)

        self.assertEqual(len(self._jobs(conn, 'export_stock', product)), 1)

    def test_stock_imported_from_a_connection_is_not_echoed_back_to_it(self):
        conn, product = self._bound_product()
        other = self.env['ucc.connection'].create({'name': 'Other store'})
        other._bind(product, '77')
        location = self.env.ref('stock.stock_location_stock')

        self.env['stock.quant'].with_context(ucc_stock_from_connection=conn.id)._update_available_quantity(
            product, location, 10)

        self.assertFalse(self._jobs(conn, 'export_stock', product))
        # The other stores still receive the new quantity.
        self.assertEqual(len(self._jobs(other, 'export_stock', product)), 1)

    def test_unbound_products_trigger_nothing(self):
        conn = self.env['ucc.connection'].create({'name': 'S'})
        self.env['ucc.mapping'].create(
            {'connection_id': conn.id, 'odoo_field': 'name', 'external_key': 'title', 'direction': 'out'})
        product = self.env['product.product'].create({'name': 'Mug'})

        product.write({'name': 'Changed'})

        self.assertFalse(self.env['ucc.job'].search([('connection_id', '=', conn.id)]))
