from odoo import api, fields, models
from odoo.exceptions import UserError


class PurchaseOrder(models.Model):
    _inherit = 'purchase.order'

    presale_active = fields.Boolean(
        string='Venta en verde', copy=False, tracking=True,
        help='Los productos de esta compra se ofrecen en preventa en el B2B '
             '(cuando se agota su stock) hasta la cantidad comprada.')
    presale_date = fields.Date(
        string='Entrega estimada (venta en verde)', copy=False, tracking=True,
        help='Fecha que se muestra al cliente y queda como fecha comprometida del pedido.')
    presale_sale_line_ids = fields.One2many(
        'sale.order.line', 'presale_purchase_id', string='Líneas vendidas en verde')
    presale_sale_order_count = fields.Integer(compute='_compute_presale_sale_order_count')

    @api.depends('presale_sale_line_ids.order_id')
    def _compute_presale_sale_order_count(self):
        for order in self:
            order.presale_sale_order_count = len(order.presale_sale_line_ids.order_id)

    def action_presale_start(self):
        for order in self:
            if order.state != 'purchase':
                raise UserError(self.env._('Solo una compra confirmada puede ir a venta en verde.'))
            missing = order.order_line.filtered(
                lambda l: l.product_id and not l.product_id.product_brand_id)
            if missing:
                raise UserError(self.env._(
                    'Estos productos no tienen marca (el carrito verde se arma por marca): %s',
                    ', '.join(missing.product_id.mapped('display_name'))))
            order.write({
                'presale_active': True,
                'presale_date': order.presale_date or fields.Date.to_date(order.date_planned),
            })

    def action_presale_stop(self):
        self.presale_active = False

    def action_view_presale_sales(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': self.env._('Ventas en verde'),
            'res_model': 'sale.order',
            'view_mode': 'list,form',
            'domain': [('id', 'in', self.presale_sale_line_ids.order_id.ids)],
        }


class PurchaseOrderLine(models.Model):
    _inherit = 'purchase.order.line'

    presale_sale_line_ids = fields.One2many(
        'sale.order.line', 'presale_purchase_line_id', string='Vendido en verde')
    presale_sold_qty = fields.Float(
        string='Vendido en verde', compute='_compute_presale_qty',
        digits='Product Unit')
    presale_remaining_qty = fields.Float(
        string='Disponible en verde', compute='_compute_presale_qty',
        digits='Product Unit')

    @api.model
    def _presale_active_domain(self):
        return [
            ('order_id.presale_active', '=', True),
            ('order_id.state', '=', 'purchase'),
            ('product_id', '!=', False),
            ('display_type', '=', False),
        ]

    @api.depends('product_qty', 'qty_received',
                 'presale_sale_line_ids.product_uom_qty', 'presale_sale_line_ids.state')
    def _compute_presale_qty(self):
        for line in self:
            sold = sum(line.presale_sale_line_ids.filtered(
                lambda sol: sol.state == 'sale').mapped('product_uom_qty'))
            line.presale_sold_qty = sold
            # Al llegar la mercadería deja de venderse en verde: pasa a ser stock normal
            # (menos lo reservado por los pedidos en verde).
            line.presale_remaining_qty = (
                0.0 if line.qty_received > 0 else max(line.product_qty - sold, 0.0))

    def _presale_arrived(self):
        """La mercadería de esta línea ya llegó (puede reservarse para los pedidos en verde)."""
        return any(line.qty_received > 0 for line in self)
