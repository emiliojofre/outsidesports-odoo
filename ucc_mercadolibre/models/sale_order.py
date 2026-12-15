from odoo import fields, models


class SaleOrder(models.Model):
    _inherit = 'sale.order'

    # The Mercado Libre orders this sales order holds (one, or every order of a pack: they share the shipment).
    mercadolibre_order_ids = fields.Char(string='Mercado Libre orders', copy=False, readonly=True)
    mercadolibre_shipment_id = fields.Char(string='Mercado Libre shipment', copy=False, readonly=True)
    # The shipment's logistic: mode me1 / me2 / custom / not_specified, type drop_off, cross_docking, xd_drop_off,
    # self_service (Flex), fulfillment (Full)...
    mercadolibre_shipping_mode = fields.Char(string='Mercado Libre shipping mode', copy=False, readonly=True)
    mercadolibre_logistic_type = fields.Char(string='Mercado Libre logistic type', copy=False, readonly=True)
    # When the connector last read the order from Mercado Libre (open orders are read again for cancellations).
    mercadolibre_checked_at = fields.Datetime(string='Mercado Libre last read', copy=False, readonly=True)
    # The shipment's status as Mercado Libre last reported it (pending, handling, ready_to_ship, shipped, delivered,
    # not_delivered, cancelled: GET /shipment_statuses, shipment-handling).
    mercadolibre_shipment_status = fields.Char(string='Mercado Libre shipment status', copy=False, readonly=True)
    # What Mercado Libre has refunded on the order's payments, as last read (a partial refund is noted once).
    mercadolibre_refunded_amount = fields.Float(string='Mercado Libre refunded amount', copy=False, readonly=True)

    def write(self, vals):
        result = super().write(vals)
        # An Odoo cancellation is reported where the connection asks for it; one that came from Mercado Libre
        # carries ucc_no_status_push (no echo).
        if vals.get('state') == 'cancel' and not self.env.context.get('ucc_no_status_push'):
            # sudo: a sales user cancelling an order need not access the connector configuration.
            links = self.env['ucc.record.link'].sudo().search([('model', '=', 'sale.order'), ('res_id', 'in', self.ids)])
            for link in links.filtered(lambda l: l.connection_id.channel == 'mercadolibre'
                                       and l.connection_id.mercadolibre_cancel_feedback):
                link.connection_id._enqueue_unique('export_order_status', self.browse(link.res_id))
        return result


class SaleOrderLine(models.Model):
    _inherit = 'sale.order.line'

    def _action_launch_stock_rule(self, *args, **kwargs):
        """Orders Mercado Libre ships from its own warehouses (Full) take no Odoo stock: confirming them creates no
        delivery (so reserves nothing and triggers no stock push), and their lines count as delivered, so they
        invoice like any shipped order."""
        full = self.filtered(lambda line: line.order_id.mercadolibre_logistic_type == 'fulfillment')
        for line in full.filtered(lambda line: line.product_id.type != 'service' and not line.display_type):
            line.qty_delivered = line.product_uom_qty
        return super(SaleOrderLine, self - full)._action_launch_stock_rule(*args, **kwargs)
