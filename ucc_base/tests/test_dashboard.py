from odoo.tests.common import TransactionCase


class TestDashboardCounts(TransactionCase):
    """The connection exposes the counts the dashboard tiles read: products, orders, job states."""

    def _connection(self):
        return self.env['ucc.connection'].create({'name': 'Shop'})

    def test_counts_bound_products_orders_and_job_states(self):
        conn = self._connection()
        product = self.env['product.product'].create({'name': 'Mug'})
        conn._bind(product, 'p1')
        partner = self.env['res.partner'].create({'name': 'Jane'})
        order = self.env['sale.order'].create({'partner_id': partner.id})
        conn._bind(order, 'o1')
        conn._enqueue('export_product', product)                       # a 'new' (pending) job
        self.env['ucc.job'].create(
            {'connection_id': conn.id, 'operation': 'export_product', 'state': 'failed'})
        self.env['ucc.job'].create(
            {'connection_id': conn.id, 'operation': 'export_product', 'state': 'done'})

        self.assertEqual(conn.product_count, 1)
        self.assertEqual(conn.order_count, 1)
        self.assertEqual(conn.job_pending_count, 1)
        self.assertEqual(conn.job_failed_count, 1)
        self.assertEqual(conn.job_done_count, 1)

    def test_view_jobs_action_is_scoped_to_the_connection(self):
        conn = self._connection()

        action = conn.action_view_jobs()

        self.assertEqual(action['res_model'], 'ucc.job')
        self.assertIn(('connection_id', '=', conn.id), action['domain'])

    def test_dashboard_data_aggregates_kpis_series_and_recent_jobs(self):
        conn = self._connection()
        product = self.env['product.product'].create({'name': 'Mug', 'list_price': 10.0})
        conn._bind(product, 'p1')
        partner = self.env['res.partner'].create({'name': 'Jane'})
        order = self.env['sale.order'].create({
            'partner_id': partner.id,
            'order_line': [(0, 0, {'product_id': product.id, 'product_uom_qty': 2, 'price_unit': 50.0})]})
        conn._bind(order, 'o1')
        conn._enqueue('export_product', product)                      # pending
        self.env['ucc.job'].create(
            {'connection_id': conn.id, 'operation': 'export_product', 'state': 'failed'})
        self.env['ucc.job'].create(
            {'connection_id': conn.id, 'operation': 'export_product', 'state': 'done'})

        data = self.env['ucc.connection'].get_dashboard_data()

        self.assertEqual(data['kpis']['products'], 1)
        self.assertEqual(data['kpis']['orders'], 1)
        self.assertEqual(data['kpis']['revenue'], order.amount_total)
        self.assertEqual(data['kpis']['jobs_failed'], 1)
        self.assertEqual(data['kpis']['jobs_done'], 1)
        self.assertEqual(data['kpis']['jobs_pending'], 1)
        self.assertEqual(len(data['orders_series']), 14)
        self.assertEqual(data['orders_series'][-1]['value'], 1)       # today's imported order
        self.assertEqual(data['job_states']['failed'], 1)
        self.assertTrue(data['recent_jobs'])
        self.assertEqual(data['connections'][0]['name'], 'Shop')
