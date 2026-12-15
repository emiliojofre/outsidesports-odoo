from odoo.tests.common import TransactionCase


class TestSyncExclusion(TransactionCase):
    """The product form offers "Exclude from store sync": on a template it applies to all its variants."""

    def _template(self, variants=1):
        vals = {'name': 'Mug'}
        if variants > 1:
            attribute = self.env['product.attribute'].create({
                'name': 'Colour', 'value_ids': [(0, 0, {'name': 'Red'}), (0, 0, {'name': 'Blue'})]})
            vals['attribute_line_ids'] = [(0, 0, {'attribute_id': attribute.id,
                                                  'value_ids': [(6, 0, attribute.value_ids.ids)]})]
        return self.env['product.template'].create(vals)

    def test_excluding_a_template_excludes_its_variants(self):
        template = self._template(variants=2)

        template.ucc_sync_excluded = True

        self.assertEqual(template.product_variant_ids.mapped('ucc_sync_excluded'), [True, True])

    def test_a_template_reads_as_excluded_when_all_its_variants_are(self):
        template = self._template(variants=2)

        template.product_variant_ids[0].ucc_sync_excluded = True
        self.assertFalse(template.ucc_sync_excluded)
        template.product_variant_ids[1].ucc_sync_excluded = True
        self.assertTrue(template.ucc_sync_excluded)

    def test_the_option_is_on_the_product_form(self):
        arch = self.env['product.template'].get_view(
            self.env.ref('product.product_template_form_view').id, 'form')['arch']

        self.assertIn('name="ucc_sync_excluded"', arch)
