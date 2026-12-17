from datetime import datetime, time

from odoo import api, fields, models


class SaleOrder(models.Model):
    _inherit = 'sale.order'

    presale_brand_id = fields.Many2one(
        'wk.product.brand', string='Venta en verde (marca)', index='btree_not_null',
        copy=False, readonly=True,
        help='Carrito/pedido de venta en verde: solo productos de esta marca en preventa.')
    presale_date = fields.Date(
        string='Entrega estimada (venta en verde)', compute='_compute_presale_date')

    @api.depends('order_line.presale_purchase_id.presale_date')
    def _compute_presale_date(self):
        for order in self:
            dates = [d for d in order.order_line.presale_purchase_id.mapped('presale_date') if d]
            order.presale_date = max(dates) if dates else False

    def _get_free_qty(self, product):
        # En el carrito verde el "stock" es lo que queda de la compra en preventa.
        if self.presale_brand_id:
            return self.env['website']._presale_remaining_qty(product)
        return super()._get_free_qty(product)

    def action_confirm(self):
        for order in self.filtered(lambda o: o.presale_brand_id and not o.commitment_date):
            if order.presale_date:
                order.commitment_date = datetime.combine(order.presale_date, time(12, 0))
        return super().action_confirm()

    def _filter_can_send_abandoned_cart_mail(self):
        return super()._filter_can_send_abandoned_cart_mail().filtered(lambda so: not so.presale_brand_id)


class SaleOrderLine(models.Model):
    _inherit = 'sale.order.line'

    presale_purchase_line_id = fields.Many2one(
        'purchase.order.line', string='Línea de compra (venta en verde)',
        compute='_compute_presale_purchase_line_id', store=True, readonly=False,
        index='btree_not_null', copy=False)
    presale_purchase_id = fields.Many2one(
        related='presale_purchase_line_id.order_id', store=True, index='btree_not_null',
        string='Compra (venta en verde)')

    @api.depends('product_id', 'order_id.presale_brand_id')
    def _compute_presale_purchase_line_id(self):
        PurchaseLine = self.env['purchase.order.line'].sudo()
        for line in self:
            if not line.order_id.presale_brand_id or not line.product_id:
                line.presale_purchase_line_id = False
                continue
            if line.presale_purchase_line_id.product_id == line.product_id:
                continue
            po_lines = PurchaseLine.search(
                PurchaseLine._presale_active_domain() + [('product_id', '=', line.product_id.id)])
            po_lines = po_lines.sorted(lambda l: (l.order_id.presale_date or fields.Date.today(), l.id))
            line.presale_purchase_line_id = (
                po_lines.filtered(lambda l: l.presale_remaining_qty > 0)[:1] or po_lines[:1])
