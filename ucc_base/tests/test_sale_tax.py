from odoo.tests.common import TransactionCase


class TestSaleTax(TransactionCase):
    """The shared tax lookup gives imported order lines a tax added on top of the price unless asked
    for a price-included one, whatever taxes the company already has."""

    def setUp(self):
        super().setUp()
        self.conn = self.env['ucc.connection'].create({'name': 'Tax test'})
        self.tax_model = self.env['account.tax']
        self.included_flag = ({'price_include_override': 'tax_included'}
                              if 'price_include_override' in self.tax_model._fields else {'price_include': True})
        company = self.env.company
        if not (company.account_fiscal_country_id or company.country_id):
            company.country_id = self.env.ref('base.be')
        self.group = self.env['account.tax.group'].search([('company_id', '=', company.id)], limit=1) or \
            self.env['account.tax.group'].create({'name': 'Test', 'company_id': company.id})

    def _tax(self, percent, **vals):
        return self.tax_model.create(dict({
            'name': 'Existing %s' % percent, 'type_tax_use': 'sale', 'amount_type': 'percent', 'amount': percent,
            'company_id': self.env.company.id, 'tax_group_id': self.group.id,
            'country_id': (self.env.company.account_fiscal_country_id or self.env.company.country_id).id,
        }, **vals))

    def test_an_existing_price_included_tax_is_not_reused_for_net_prices(self):
        included = self._tax(17.25, **self.included_flag)

        tax = self.conn._find_or_create_sale_tax(17.25)

        self.assertNotEqual(tax, included)
        self.assertFalse(tax.price_include)
        self.assertEqual(tax.amount, 17.25)

    def test_a_created_tax_is_excluded_even_when_the_company_default_includes_it(self):
        if 'account_price_include' not in self.env.company._fields:
            self.skipTest('Odoo 17 has no company default for included taxes')
        self.env.company.account_price_include = 'tax_included'

        tax = self.conn._find_or_create_sale_tax(17.75)

        self.assertFalse(tax.price_include)

    def test_a_price_included_tax_can_be_asked_for(self):
        excluded = self._tax(18.25)

        tax = self.conn._find_or_create_sale_tax(18.25, included=True)

        self.assertNotEqual(tax, excluded)
        self.assertTrue(tax.price_include)
        self.assertEqual(self.conn._find_or_create_sale_tax(18.25, included=True), tax)
        self.assertEqual(self.conn._find_or_create_sale_tax(18.25), excluded)

    # --- the books: a created tax posts its amount to the company's tax account ------------------

    def _vat_account(self, code):
        return self.env['account.account'].create({
            'name': 'VAT collected %s' % code, 'code': code, 'account_type': 'liability_current'})

    def _with_tax_account(self, tax, account):
        tax.invoice_repartition_line_ids.filtered(lambda l: l.repartition_type == 'tax').account_id = account
        tax.refund_repartition_line_ids.filtered(lambda l: l.repartition_type == 'tax').account_id = account
        return tax

    @staticmethod
    def _tax_accounts(tax):
        return (tax.invoice_repartition_line_ids | tax.refund_repartition_line_ids).filtered(
            lambda l: l.repartition_type == 'tax').account_id

    def test_a_price_included_twin_posts_to_the_accounts_of_its_rate(self):
        account = self._vat_account('445711')
        excluded = self._with_tax_account(self._tax(19.25), account)

        included = self.conn._find_or_create_sale_tax(19.25, included=True)

        self.assertTrue(included.price_include)
        self.assertEqual(self._tax_accounts(included), account)
        self.assertEqual(included.tax_group_id, excluded.tax_group_id)

    def test_a_new_rate_posts_to_the_accounts_of_the_company_sale_tax(self):
        account = self._vat_account('445712')
        default = self._with_tax_account(self._tax(21.0), account)
        self.env.company.account_sale_tax_id = default

        tax = self.conn._find_or_create_sale_tax(7.5)

        self.assertEqual(tax.amount, 7.5)
        self.assertFalse(tax.price_include)
        self.assertEqual(self._tax_accounts(tax), account)
        self.assertNotEqual(tax, default)
