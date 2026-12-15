from odoo import models


class StockPicking(models.Model):
    _inherit = 'stock.picking'

    def _action_done(self):
        """When a delivery is validated, offer its tracking number to every bound store."""
        result = super()._action_done()
        self._ucc_notify_tracking()
        return result

    def _ucc_notify_tracking(self):
        """Queue a tracking export for each connection that binds this delivery's sales order.

        Channel-neutral: it only enqueues; the adapter's `_export_tracking` does the push. The
        carrier reference lives in the optional `delivery` module, so read it defensively."""
        if 'carrier_tracking_ref' not in self._fields or 'sale_id' not in self._fields:
            return
        for picking in self:
            if not picking.carrier_tracking_ref or not picking.sale_id:
                continue
            # Only the transfer reaching the customer ships: a return, or a pick/pack step of a
            # multi-step delivery, may carry a reference too.
            if picking.location_dest_id.usage != 'customer':
                continue
            # sudo: a warehouse user validating a delivery need not access the connector config.
            links = self.env['ucc.record.link'].sudo().search(
                [('model', '=', 'sale.order'), ('res_id', '=', picking.sale_id.id)])
            for link in links:
                if link.connection_id.push_tracking:
                    link.connection_id._enqueue_unique('export_tracking', picking)
