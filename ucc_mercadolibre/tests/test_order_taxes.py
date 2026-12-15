from .common import mercadolibre_connection, order, order_item, shipment
from .test_order_import import OrderCase


class TestOrderTotals(OrderCase):
    """The Odoo total equals Mercado Libre's documented total: total_amount + taxes.amount + the shipment's
    lead_time.cost. The marketplace fee (sale_fee) is the seller's cost, kept out of the sales order."""

    def setUp(self):
        super().setUp()
        self.shipping = self.env['product.product'].create({'name': 'Shipping', 'type': 'service', 'taxes_id': False})
        self.conn = mercadolibre_connection(self.env, name='Totals', mercadolibre_shipping_product_id=self.shipping.id)

    def _vat(self, percent):
        group = self.env['account.tax.group'].create({'name': 'IVA', 'company_id': self.env.company.id})
        return self.env['account.tax'].create({
            'name': 'IVA %s' % percent, 'type_tax_use': 'sale', 'amount_type': 'percent', 'amount': percent,
            'tax_group_id': group.id, 'country_id': self.env.company.account_fiscal_country_id.id})

    def test_taxes_on_top_are_booked_at_the_rate_they_add_up_to(self):
        sale = self._import(order(items=[order_item(quantity=2, unit_price=1000.0)], taxes=420.0))

        self.assertEqual(self._line_taxes(sale.order_line).amount, 21.0)
        self.assertAlmostEqual(sale.amount_total, 2420.0, places=2)

    def test_prices_with_tax_are_brought_back_to_net_at_the_product_rate(self):
        self.mug.taxes_id = [(6, 0, self._vat(21.0).ids)]

        sale = self._import(order(items=[order_item(quantity=2, unit_price=1210.0)]))

        self.assertEqual(self._line_taxes(sale.order_line).amount, 21.0)
        self.assertAlmostEqual(sale.amount_untaxed, 2000.0, places=2)
        self.assertAlmostEqual(sale.amount_total, 2420.0, places=2)

    def test_a_multi_rate_order_with_prices_including_tax_totals_to_the_cent(self):
        # Argentina's 21% and 10.5% IVA on prices with tax, and a shipping cost: a net unit price rounded to the
        # cent would lose a cent here and there (62.96 / 1.21 = 52.033...).
        self.mug.taxes_id = [(6, 0, self._vat(21.0).ids)]
        self.env['product.product'].create({'name': 'Book', 'default_code': 'BOOK-1',
                                            'taxes_id': [(6, 0, self._vat(10.5).ids)]})
        data = order(items=[order_item(quantity=2, unit_price=62.96),
                            order_item('MLA2002', sku='BOOK-1', quantity=3, unit_price=33.33)])

        sale = self._import(data, shipment(cost=15.99))

        self.assertEqual(sorted(self._line_taxes(sale.order_line).mapped('amount')), [10.5, 21.0])
        self.assertAlmostEqual(sale.amount_total, 241.90, places=2)
        self.assertFalse(any('Mercado Libre total' in (m.body or '') for m in sale.message_ids))

    def test_taxes_on_top_never_reuse_a_tax_included_in_the_price(self):
        # Both kinds of 21% tax exist once prices with tax were imported: each line must get the right one.
        self.mug.taxes_id = [(6, 0, self._vat(21.0).ids)]
        self._import(order(order_id=1, items=[order_item(quantity=1, unit_price=1210.0)]))

        sale = self._import(order(order_id=2, items=[order_item(quantity=2, unit_price=1000.0)], taxes=420.0))

        self.assertAlmostEqual(sale.amount_total, 2420.0, places=2)

    def test_the_buyer_shipping_cost_comes_from_the_shipment(self):
        sale = self._import(order(), shipment(cost=350.0))

        line = sale.order_line.filtered(lambda l: l.product_id == self.shipping)
        self.assertAlmostEqual(line.price_unit, 350.0, places=2)
        self.assertAlmostEqual(sale.amount_total, 2350.0, places=2)
        self.assertFalse(any('Mercado Libre total' in (m.body or '') for m in sale.message_ids))

    def _shipping_line(self, sale):
        return sale.order_line.filtered(lambda l: l.product_id == self.shipping)

    def test_shipping_on_prices_with_tax_takes_the_shipping_product_rate_included(self):
        self.mug.taxes_id = [(6, 0, self._vat(21.0).ids)]
        self.shipping.taxes_id = [(6, 0, self._vat(10.5).ids)]

        sale = self._import(order(items=[order_item(quantity=2, unit_price=1210.0)]), shipment(cost=221.0))

        tax = self._line_taxes(self._shipping_line(sale))
        self.assertEqual((tax.amount, bool(tax.price_include)), (10.5, True))
        self.assertAlmostEqual(self._shipping_line(sale).price_total, 221.0, places=2)
        self.assertAlmostEqual(sale.amount_total, 2641.0, places=2)

    def test_an_untaxed_shipping_product_books_the_shipping_without_tax(self):
        # Not the first item's rate: the merchant says on the shipping product how shipping is taxed.
        self.mug.taxes_id = [(6, 0, self._vat(21.0).ids)]

        sale = self._import(order(items=[order_item(quantity=2, unit_price=1210.0)]), shipment(cost=350.0))

        self.assertFalse(self._line_taxes(self._shipping_line(sale)))
        self.assertAlmostEqual(sale.amount_total, 2770.0, places=2)

    def test_shipping_on_net_prices_stays_untaxed(self):
        # The documented total adds lead_time.cost as is: taxes.amount covers the items only.
        self.shipping.taxes_id = [(6, 0, self._vat(21.0).ids)]

        sale = self._import(order(items=[order_item(quantity=2, unit_price=1000.0)], taxes=420.0), shipment(cost=350.0))

        self.assertFalse(self._line_taxes(self._shipping_line(sale)))
        self.assertAlmostEqual(sale.amount_total, 2770.0, places=2)
        self.assertFalse(any('Mercado Libre total' in (m.body or '') for m in sale.message_ids))

    def test_the_marketplace_fee_stays_out_of_the_order(self):
        sale = self._import(order(items=[order_item(sale_fee=260.0)]))

        self.assertAlmostEqual(sale.amount_total, 2000.0, places=2)

    def test_a_total_that_differs_is_flagged(self):
        conn = mercadolibre_connection(self.env, name='No shipping product')

        sale = self._import(order(), shipment(cost=350.0), conn=conn)

        self.assertTrue(any('Mercado Libre total is 2350.00' in (m.body or '') for m in sale.message_ids))

    def test_the_pricelist_is_in_the_order_currency_and_belongs_to_the_company(self):
        other = self.env['res.company'].create({'name': 'Other company'})
        foreign = self.env['product.pricelist'].create({'name': 'Other ARS', 'currency_id': self.env.ref('base.ARS').id,
                                                        'company_id': other.id})

        sale = self._import(order())

        self.assertNotEqual(sale.pricelist_id, foreign)
        self.assertEqual(sale.pricelist_id.currency_id.name, 'ARS')
