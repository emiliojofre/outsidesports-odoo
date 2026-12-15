from odoo.exceptions import AccessError
from odoo.tests.common import TransactionCase


class TestSecurity(TransactionCase):
    """Connection config is manager-only, but sync triggers still work for any internal user."""

    def _groups_field(self):
        # res.users.groups_id was renamed group_ids in Odoo 19.
        return 'group_ids' if 'group_ids' in self.env['res.users']._fields else 'groups_id'

    def _user(self, login, group_xmlids):
        groups = [self.env.ref(x).id for x in group_xmlids]
        return self.env['res.users'].create({
            'name': login, 'login': login, self._groups_field(): [(6, 0, groups)]})

    def _plain_user(self):
        return self._user('clerk-ucc', ['base.group_user'])

    def test_a_plain_user_cannot_read_connections(self):
        self.env['ucc.connection'].create({'name': 'Shop'})
        user = self._plain_user()

        with self.assertRaises(AccessError):
            self.env['ucc.connection'].with_user(user).search([])

    def test_a_manager_can_create_connections(self):
        user = self._user('mgr-ucc', ['ucc_base.group_ucc_manager'])

        conn = self.env['ucc.connection'].with_user(user).create({'name': 'Shop'})

        self.assertTrue(conn.exists())

    def test_a_plain_users_product_edit_still_enqueues_through_sudo(self):
        conn = self.env['ucc.connection'].create({'name': 'Shop'})
        self.env['ucc.mapping'].create({
            'connection_id': conn.id, 'model': 'product.product',
            'odoo_field': 'name', 'external_key': 'name', 'direction': 'out'})
        product = self.env['product.product'].create({'name': 'Mug'})
        conn._bind(product, '55')
        user = self._plain_user()

        # The trigger reads the manager-only connection and creates a job; sudo must carry it.
        product.with_user(user)._ucc_trigger_product_export({'name'})

        jobs = self.env['ucc.job'].search(
            [('connection_id', '=', conn.id), ('operation', '=', 'export_product')])
        self.assertEqual(jobs.mapped('res_id'), [product.id])
