from odoo import models


class StockReturnPicking(models.TransientModel):
    _inherit = 'stock.return.picking'

    def _prepare_picking_default_values(self):
        """Devoluciones generadas desde un conteo de consignación: entran a la
        ubicación del cliente con el tipo de devolución del almacén de
        consignación (CON/IN), aunque la venta haya salido de otra bodega."""
        vals = super()._prepare_picking_default_values()
        location_id = self.env.context.get('consignment_return_location_id')
        if location_id:
            location = self.env['stock.location'].browse(location_id)
            warehouse = location.warehouse_id
            return_type = warehouse.out_type_id.return_picking_type_id or warehouse.in_type_id
            if return_type:
                vals['picking_type_id'] = return_type.id
            vals['location_dest_id'] = location.id
        return vals
