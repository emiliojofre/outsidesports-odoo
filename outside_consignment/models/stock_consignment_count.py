from dateutil.relativedelta import relativedelta
from markupsafe import Markup

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.fields import Command
from odoo.tools import float_compare


class StockConsignmentCount(models.Model):
    """Conteo que el cliente ingresa desde el portal para su ubicación de
    consignación. Guarda, por producto, el stock que Odoo tenía en ese
    momento y la cantidad que el cliente contó."""

    _name = 'stock.consignment.count'
    _description = 'Conteo de consignación'
    _inherit = ['mail.thread']
    _order = 'date desc, id desc'

    name = fields.Char(
        string='Referencia', required=True, readonly=True, copy=False,
        default=lambda self: self.env._('Nuevo'))
    location_id = fields.Many2one(
        'stock.location', string='Ubicación', required=True, index=True,
        ondelete='cascade', tracking=True)
    partner_id = fields.Many2one(
        'res.partner', string='Cliente', index=True,
        help='Contacto responsable de la ubicación cuando se ingresó el conteo.')
    user_id = fields.Many2one(
        'res.users', string='Ingresado por', readonly=True,
        default=lambda self: self.env.user)
    date = fields.Datetime(
        string='Fecha del conteo', required=True, readonly=True,
        default=fields.Datetime.now)
    note = fields.Text(string='Comentario del cliente')
    line_ids = fields.One2many(
        'stock.consignment.count.line', 'count_id', string='Líneas')
    company_id = fields.Many2one(
        'res.company', related='location_id.company_id', store=True)
    total_qty_system = fields.Float(
        string='Stock en Odoo', compute='_compute_totals', store=True,
        digits='Product Unit')
    total_qty_counted = fields.Float(
        string='Unidades contadas', compute='_compute_totals', store=True,
        digits='Product Unit')
    total_qty_difference = fields.Float(
        string='Diferencia', compute='_compute_totals', store=True,
        digits='Product Unit')
    source = fields.Selection(
        [('form', 'Formulario'), ('csv', 'Archivo CSV')], string='Origen',
        default='form', readonly=True)
    state = fields.Selection(
        [('submitted', 'Recibido'), ('done', 'Movimientos generados')],
        string='Estado', default='submitted', required=True, readonly=True,
        tracking=True, copy=False)
    sale_order_id = fields.Many2one(
        'sale.order', string='Presupuesto', readonly=True, copy=False,
        help='Presupuesto con lo vendido (diferencias positivas del conteo).')
    return_picking_ids = fields.Many2many(
        'stock.picking', 'stock_consignment_count_return_rel', 'count_id', 'picking_id',
        string='Devoluciones', readonly=True, copy=False,
        help='Devoluciones sin validar de las diferencias negativas del conteo.')
    return_picking_count = fields.Integer(compute='_compute_return_picking_count')
    review_pending_count = fields.Integer(
        string='Pendientes de revisión', compute='_compute_review_pending_count',
        store=True)

    @api.depends('line_ids.qty_system', 'line_ids.qty_counted')
    def _compute_totals(self):
        for count in self:
            count.total_qty_system = sum(count.line_ids.mapped('qty_system'))
            count.total_qty_counted = sum(count.line_ids.mapped('qty_counted'))
            count.total_qty_difference = count.total_qty_system - count.total_qty_counted

    @api.depends('line_ids.review_pending')
    def _compute_review_pending_count(self):
        for count in self:
            count.review_pending_count = len(count.line_ids.filtered('review_pending'))

    @api.depends('return_picking_ids')
    def _compute_return_picking_count(self):
        for count in self:
            count.return_picking_count = len(count.return_picking_ids)

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if not vals.get('name') or vals['name'] == self.env._('Nuevo'):
                vals['name'] = self.env['ir.sequence'].next_by_code(
                    'stock.consignment.count') or self.env._('Nuevo')
        return super().create(vals_list)

    # ------------------------------------------------------------------
    # Generar movimientos
    # ------------------------------------------------------------------

    def _consignment_lines_to_process(self):
        """Líneas con diferencia distinta de cero, separadas en vendidas
        (diferencia positiva) y a devolver (diferencia negativa)."""
        self.ensure_one()
        to_sell, to_return = [], []
        for line in self.line_ids:
            rounding = line.product_id.uom_id.rounding
            cmp = float_compare(line.qty_difference, 0, precision_rounding=rounding)
            if cmp > 0:
                to_sell.append(line)
            elif cmp < 0:
                to_return.append(line)
        return to_sell, to_return

    # Antigüedad máxima de la factura de una venta desde otra bodega para
    # usarla como base de una devolución a la consignación.
    _CONSIGNMENT_RETURN_INVOICE_MONTHS = 6

    def _consignment_returnable_moves(self, product):
        """Movimientos de la última venta de `product` que se puede devolver a
        la ubicación del conteo, con la cantidad que aún se puede devolver.

        1. La última venta de consignación desde la ubicación del cliente.
        2. Si no hay ninguna: la última venta al cliente desde otra bodega
           (p. ej. WH/Stock) con factura publicada de menos de 6 meses. La
           devolución igual entra a la ubicación de consignación.

        Devuelve (sale.order, [(stock.move, cantidad devolvible), ...])."""
        self.ensure_one()
        Move = self.env['stock.move']
        base = [
            ('product_id', '=', product.id),
            ('location_dest_usage', '=', 'customer'),
            ('state', '=', 'done'),
            ('sale_line_id', '!=', False),
        ]
        last_move = Move.search(
            base + [('location_id', '=', self.location_id.id)],
            order='date desc, id desc', limit=1)
        if last_move:
            order = last_move.sale_line_id.order_id
            moves = Move.search(base + [
                ('location_id', '=', self.location_id.id),
                ('sale_line_id.order_id', '=', order.id),
            ], order='date desc, id desc')
        else:
            order, moves = self._consignment_warehouse_sale_moves(product, base)
            if not order:
                return self.env['sale.order'], []
        result = []
        for move in moves:
            returned = sum(
                m.product_uom._compute_quantity(m.product_uom_qty, move.product_uom)
                for m in move.returned_move_ids if m.state != 'cancel')
            available = move.quantity - returned
            if float_compare(available, 0, precision_rounding=move.product_uom.rounding) > 0:
                result.append((move, move.product_uom._compute_quantity(
                    available, product.uom_id)))
        return order, result

    def _consignment_warehouse_sale_moves(self, product, base_domain):
        """Última venta de `product` al cliente de la ubicación hecha desde
        otra bodega (no la de consignación) y facturada hace menos de
        _CONSIGNMENT_RETURN_INVOICE_MONTHS meses. Devuelve (sale.order, moves)."""
        Move = self.env['stock.move']
        location = self.location_id
        commercial = location.consignment_partner_id.commercial_partner_id
        if not commercial:
            return self.env['sale.order'], Move
        cutoff = fields.Date.context_today(self) - relativedelta(
            months=self._CONSIGNMENT_RETURN_INVOICE_MONTHS)
        candidates = Move.search(base_domain + [
            ('location_id', '!=', location.id),
            ('sale_line_id.order_id.partner_id', 'child_of', commercial.id),
            ('sale_line_id.order_id.warehouse_id', '!=', location.warehouse_id.id),
        ], order='date desc, id desc')
        for move in candidates:
            invoices = move.sale_line_id.invoice_lines.move_id.filtered(
                lambda inv: inv.state == 'posted' and inv.move_type == 'out_invoice'
                and inv.invoice_date and inv.invoice_date >= cutoff)
            if invoices:
                order = move.sale_line_id.order_id
                return order, candidates.filtered(
                    lambda m: m.sale_line_id.order_id == order)
        return self.env['sale.order'], Move

    @staticmethod
    def _fmt_qty(qty):
        return f'{qty:g}'

    def _consignment_check(self):
        """Valida el conteo antes de generar movimientos. Devuelve
        (to_sell, return_plan, pending) o lanza UserError con todos los
        problemas que impiden generar movimientos.

        return_plan = {stock.picking: [(stock.move, cantidad), ...]}
        pending = [(línea, motivo), ...]: sobrantes sin venta que respalde una
        devolución; no bloquean, quedan pendientes de revisión."""
        self.ensure_one()
        errors = []
        location = self.location_id
        if self.state == 'done':
            errors.append(self.env._('Los movimientos de este conteo ya fueron generados.'))
        last = location.consignment_last_count_id
        if last and last != self:
            errors.append(self.env._(
                'Este no es el último conteo de %(location)s (el último es %(last)s): '
                'genera los movimientos desde el último conteo.',
                location=location.display_name, last=last.name))
        if not location.consignment_partner_id:
            errors.append(self.env._(
                'La ubicación %s no tiene Contacto responsable.', location.display_name))
        if not location.warehouse_id:
            errors.append(self.env._(
                'La ubicación %s no pertenece a ningún almacén.', location.display_name))

        to_sell, to_return = self._consignment_lines_to_process()
        if not to_sell and not to_return:
            errors.append(self.env._(
                'El conteo no tiene diferencias: no hay movimientos que generar.'))

        for line in to_sell:
            product = line.product_id
            if not product.sale_ok:
                errors.append(self.env._(
                    '%s no se puede vender (no tiene marcado "Se puede vender").',
                    product.display_name))
            if not product.active:
                errors.append(self.env._('%s está archivado.', product.display_name))

        return_plan = {}
        pending = []
        for line in to_return:
            product = line.product_id
            qty_needed = -line.qty_difference
            order, moves = self._consignment_returnable_moves(product)
            if not order:
                pending.append((line, self.env._(
                    'Sobran %(qty)s: sin venta desde %(location)s ni venta desde otra bodega '
                    'con factura de menos de %(months)s meses.',
                    qty=self._fmt_qty(qty_needed), location=location.display_name,
                    months=self._CONSIGNMENT_RETURN_INVOICE_MONTHS)))
                continue
            available = sum(qty for _move, qty in moves)
            if float_compare(available, qty_needed,
                             precision_rounding=product.uom_id.rounding) < 0:
                pending.append((line, self.env._(
                    'Sobran %(needed)s, pero la última venta que se puede devolver '
                    '(%(order)s) solo tiene %(available)s por devolver.',
                    needed=self._fmt_qty(qty_needed), order=order.name,
                    available=self._fmt_qty(available))))
                continue
            for move, qty in moves:
                if float_compare(qty_needed, 0, precision_rounding=product.uom_id.rounding) <= 0:
                    break
                take = min(qty, qty_needed)
                return_plan.setdefault(move.picking_id, []).append((move, take))
                qty_needed -= take

        if errors:
            raise UserError(self.env._(
                'No se generaron movimientos para %(count)s:\n\n%(errors)s',
                count=self.name, errors='\n'.join(f'• {e}' for e in errors)))
        return to_sell, return_plan, pending

    def _consignment_create_quotation(self, lines):
        self.ensure_one()
        location = self.location_id
        return self.env['sale.order'].create({
            'partner_id': location.consignment_partner_id.id,
            'warehouse_id': location.warehouse_id.id,
            'consignment_location_id': location.id,
            'origin': self.name,
            'order_line': [Command.create({
                'product_id': line.product_id.id,
                'product_uom_qty': line.qty_difference,
            }) for line in lines],
        })

    def _consignment_create_returns(self, return_plan):
        self.ensure_one()
        location = self.location_id
        pickings = self.env['stock.picking']
        for picking, moves in return_plan.items():
            wizard = self.env['stock.return.picking'].with_context(
                active_id=picking.id, active_ids=picking.ids,
                active_model='stock.picking',
                consignment_return_location_id=location.id).create({'picking_id': picking.id})
            qty_by_move = {}
            for move, qty in moves:
                qty_by_move[move.id] = qty_by_move.get(move.id, 0) + qty
            for return_line in wizard.product_return_moves:
                qty = qty_by_move.get(return_line.move_id.id, 0)
                return_line.quantity = return_line.product_id.uom_id._compute_quantity(
                    qty, return_line.move_id.product_uom) if qty else 0
            new_picking = wizard._create_return()
            # Igual que las devoluciones manuales: vuelven a la ubicación del
            # cliente (no a CON/Stock, el destino por defecto del tipo).
            if new_picking.location_dest_id != location:
                new_picking.do_unreserve()
                new_picking.write({'location_dest_id': location.id})
                new_picking.action_assign()
            new_picking.origin = self.env._(
                '%(origin)s (%(count)s)', origin=new_picking.origin, count=self.name)
            pickings |= new_picking
        return pickings

    def action_generate_moves(self):
        self.ensure_one()
        to_sell, return_plan, pending = self._consignment_check()
        for line, reason in pending:
            line.write({'review_pending': True, 'review_reason': reason})
        order = self.env['sale.order']
        if to_sell:
            order = self._consignment_create_quotation(to_sell)
        returns = self._consignment_create_returns(return_plan) if return_plan else self.env['stock.picking']
        self.write({
            'state': 'done',
            'sale_order_id': order.id,
            'return_picking_ids': [Command.set(returns.ids)],
        })
        parts = []
        if order:
            parts.append(Markup('%s %s') % (self.env._('presupuesto'), order._get_html_link()))
        if returns:
            parts.append(Markup('%s %s') % (
                self.env._('devoluciones'),
                Markup(', ').join(p._get_html_link() for p in returns)))
        if pending:
            parts.append(Markup('%s:<ul>%s</ul>') % (
                self.env._('pendientes de revisión (sin devolución)'),
                Markup('').join(
                    Markup('<li>%s: %s</li>') % (line.product_id.display_name, reason)
                    for line, reason in pending)))
        self.message_post(body=Markup('%s: %s') % (
            self.env._('Movimientos generados'),
            Markup('; ').join(parts) if parts else self.env._('ninguno')))
        if order:
            order.message_post(body=Markup('%s %s') % (
                self.env._('Presupuesto generado desde el conteo de consignación'),
                self._get_html_link()))
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'type': 'warning' if pending else 'success',
                'title': self.env._('Movimientos generados'),
                'message': self.env._(
                    '%(order)s%(returns)s%(pending)s',
                    order=self.env._('Presupuesto %s. ', order.name) if order else '',
                    returns=self.env._('Devoluciones: %s. ', ', '.join(returns.mapped('name'))) if returns else '',
                    pending=self.env._('%s producto(s) quedaron pendientes de revisión.', len(pending)) if pending else ''),
                'sticky': bool(pending),
                'next': {'type': 'ir.actions.client', 'tag': 'soft_reload'},
            },
        }

    def action_view_sale_order(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'sale.order',
            'res_id': self.sale_order_id.id,
            'view_mode': 'form',
        }

    def action_view_returns(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id('stock.action_picking_tree_all')
        action['domain'] = [('id', 'in', self.return_picking_ids.ids)]
        action['context'] = {'create': False}
        if len(self.return_picking_ids) == 1:
            action['views'] = [(False, 'form')]
            action['res_id'] = self.return_picking_ids.id
        return action


class StockConsignmentCountLine(models.Model):
    _name = 'stock.consignment.count.line'
    _description = 'Línea de conteo de consignación'
    _order = 'count_id, product_id'

    count_id = fields.Many2one(
        'stock.consignment.count', string='Conteo', required=True,
        ondelete='cascade', index=True)
    location_id = fields.Many2one(
        related='count_id.location_id', store=True, index=True)
    date = fields.Datetime(related='count_id.date', store=True)
    product_id = fields.Many2one(
        'product.product', string='Producto', required=True, index=True)
    product_uom_id = fields.Many2one(related='product_id.uom_id')
    qty_system = fields.Float(
        string='Stock en Odoo', digits='Product Unit',
        help='Stock de la ubicación en Odoo al momento del conteo.')
    qty_counted = fields.Float(
        string='Conteo del cliente', digits='Product Unit')
    qty_difference = fields.Float(
        string='Diferencia', compute='_compute_qty_difference', store=True,
        digits='Product Unit',
        help='Stock en Odoo menos el conteo del cliente '
             '(positivo = unidades vendidas o faltantes).')

    review_pending = fields.Boolean(
        string='Pendiente de revisión', readonly=True, copy=False,
        help='El cliente contó más unidades que el stock en Odoo y no hay una venta '
             'que respalde la devolución: no se generó movimiento para esta línea.')
    review_reason = fields.Char(string='Motivo de revisión', readonly=True, copy=False)

    @api.depends('qty_system', 'qty_counted')
    def _compute_qty_difference(self):
        for line in self:
            line.qty_difference = line.qty_system - line.qty_counted
