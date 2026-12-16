"""Exportación masiva: revisa los productos elegidos en el listado y deja en cola los que se pueden publicar.

La publicación la hace la tarea programada 'Mercado Libre: exportar productos en cola' (product.template.
_cron_ml_export) con el mismo asistente del botón del producto.
"""
import json

from odoo import _, api, fields, models
from odoo.exceptions import UserError


class OutsideMlPublishBatch(models.TransientModel):
    _name = 'outside.ml.publish.batch'
    _description = 'Publicar varios productos en Mercado Libre'

    connection_id = fields.Many2one(
        'ucc.connection', string='Conexión', required=True, domain=[('channel', '=', 'mercadolibre')],
        default=lambda self: self.env['product.template']._ml_default_connection())
    listing_type_id = fields.Selection(
        [('gold_special', 'Clásica'), ('gold_pro', 'Premium')], string='Tipo de publicación',
        default='gold_special', required=True)
    condition = fields.Selection([('new', 'Nuevo'), ('used', 'Usado')], string='Condición', default='new',
                                 required=True)
    free_shipping = fields.Boolean(string='Envío gratis', default=True)
    line_ids = fields.One2many('outside.ml.publish.batch.line', 'batch_id', string='Productos')
    ready_count = fields.Integer(string='Listos', compute='_compute_counts')
    blocked_count = fields.Integer(string='No se publicarán', compute='_compute_counts')

    @api.depends('line_ids.blocked')
    def _compute_counts(self):
        for batch in self:
            batch.blocked_count = len(batch.line_ids.filtered('blocked'))
            batch.ready_count = len(batch.line_ids) - batch.blocked_count

    def _load_products(self, templates):
        self.ensure_one()
        connection = self.connection_id
        if not connection:
            raise UserError(_('No hay ninguna conexión de Mercado Libre.'))
        lines = []
        for template in templates:
            problems, notes, pending_count = self._review(connection, template)
            lines.append({'batch_id': self.id, 'product_tmpl_id': template.id, 'to_publish': pending_count,
                          'blocked': bool(problems), 'warning': '; '.join(problems + notes)})
        self.env['outside.ml.publish.batch.line'].create(lines)

    @api.model
    def _review(self, connection, template):
        """Revisión local, sin llamar a ML: (impedimentos, avisos, variantes a publicar)."""
        problems, notes = [], []
        variants = template.product_variant_ids
        pending = variants.filtered(lambda v: not connection._external_id_for(v))
        with_stock = pending.filtered(lambda v: connection._mercadolibre_stock_quantity(v) >= 1)
        if template.ml_export_state == 'queued':
            problems.append(_('Ya está en cola'))
        if template.ucc_sync_excluded:
            problems.append(_('Excluido de la sincronización'))
        if variants.filtered(lambda v: not v.default_code):
            problems.append(_('Variantes sin referencia interna'))
        if not pending:
            problems.append(_('Ya publicado'))
        elif not with_stock:
            problems.append(_('Sin stock en %s', connection.mercadolibre_stock_location_id.display_name or 'stock'))
        elif len(with_stock) < len(pending):
            notes.append(_('%s variantes sin stock no se publican', len(pending) - len(with_stock)))
        if template.list_price <= 0:
            problems.append(_('Sin precio'))
        if not template.with_context(bin_size=True).image_1920:
            problems.append(_('Sin imagen'))
        missing = template._ml_missing_package()
        if missing:
            problems.append(_('Faltan medidas del paquete: %s', ', '.join(missing)))
        if variants.filtered(lambda v: not v.barcode):
            notes.append(_('Sin código de barras: algunas categorías y marcas lo exigen'))
        if not template.ml_category_id:
            notes.append(_('Categoría: la que sugiera ML'))
        if len(' '.join((template.name or '').split())) > 60:
            notes.append(_('Nombre de más de 60 caracteres: se acorta'))
        return problems, notes, len(with_stock)

    def action_queue(self):
        self.ensure_one()
        ready = self.line_ids.filtered(lambda line: not line.blocked).product_tmpl_id
        if not ready:
            raise UserError(_('Ningún producto se puede publicar: revise la columna "Revisión".'))
        options = json.dumps({'connection_id': self.connection_id.id, 'listing_type_id': self.listing_type_id,
                              'condition': self.condition, 'free_shipping': self.free_shipping})
        ready.write({'ml_export_state': 'queued', 'ml_export_message': False, 'ml_export_options': options,
                     'ml_export_date': fields.Datetime.now()})
        self.env.ref('outside_mercadolibre_publish.ir_cron_ml_export')._trigger()
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Mercado Libre'),
                'message': _('%s productos en cola. Se publican en segundo plano (unos segundos por producto); el '
                             'resultado queda en la columna "Exportación ML" del listado.', len(ready)),
                'type': 'success',
                'next': {'type': 'ir.actions.act_window_close'},
            },
        }


class OutsideMlPublishBatchLine(models.TransientModel):
    _name = 'outside.ml.publish.batch.line'
    _description = 'Producto de una publicación masiva en Mercado Libre'

    batch_id = fields.Many2one('outside.ml.publish.batch', required=True, ondelete='cascade')
    product_tmpl_id = fields.Many2one('product.template', string='Producto', required=True, readonly=True)
    default_code = fields.Char(related='product_tmpl_id.default_code', string='Referencia')
    to_publish = fields.Integer(string='Variantes a publicar', readonly=True)
    blocked = fields.Boolean(string='No se publica', readonly=True)
    warning = fields.Char(string='Revisión', readonly=True)
