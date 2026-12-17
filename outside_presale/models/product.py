from odoo import models
from odoo.addons.website.models import ir_http


class ProductTemplate(models.Model):
    _inherit = 'product.template'

    def _get_ribbon(self, price_vals=None, auto_assign_ribbons=None, variant=None):
        website = ir_http.get_request_website()
        if website and website.presale_enabled:
            product = variant or self.product_variant_id
            if product and website._presale_is_green(product):
                ribbon = self.env.ref('outside_presale.ribbon_presale', raise_if_not_found=False)
                if ribbon:
                    return ribbon.sudo()
        return super()._get_ribbon(
            price_vals=price_vals, auto_assign_ribbons=auto_assign_ribbons, variant=variant)

    def _get_additionnal_combination_info(self, product_or_template, quantity, uom, date, website):
        res = super()._get_additionnal_combination_info(product_or_template, quantity, uom, date, website)
        # La disponibilidad incluye el cupo en verde: no mostrar "N unidades en existencia".
        if (website and website.presale_enabled and product_or_template.is_product_variant
                and website._presale_info(product_or_template)):
            res['show_availability'] = False
        return res


class ProductRibbon(models.Model):
    _inherit = 'product.ribbon'

    def _get_css_classes(self):
        classes = super()._get_css_classes()
        ribbon = self.env.ref('outside_presale.ribbon_presale', raise_if_not_found=False)
        if ribbon and self.id == ribbon.id:
            classes += ' o_presale_ribbon'
        return classes
