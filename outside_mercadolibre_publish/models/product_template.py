"""Datos de Mercado Libre en el producto (paquete, categoría, estado de la exportación) y exportación masiva.

La exportación masiva usa el mismo asistente que el botón del producto (outside.ml.publish): una tarea programada
toma los productos "En cola", uno a uno, y guarda el resultado en el producto.
"""
import json
import logging
import time

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from odoo.addons.ucc_mercadolibre.models.mercadolibre_client import MercadoLibreError

_logger = logging.getLogger(__name__)

# Segundos de trabajo por ejecución de la tarea programada; lo que falta sigue en la siguiente.
EXPORT_TIME_BUDGET = 240
LINK_STATES = [('none', 'Sin publicar'), ('partial', 'Parcial'), ('linked', 'Publicado')]


class ProductTemplate(models.Model):
    _inherit = 'product.template'

    ml_package_length = fields.Float(string='Largo paquete (cm)', digits=(16, 1),
                                     help='Mercado Libre: medidas del paquete para Mercado Envíos.')
    ml_package_width = fields.Float(string='Ancho paquete (cm)', digits=(16, 1))
    ml_package_height = fields.Float(string='Alto paquete (cm)', digits=(16, 1))
    ml_package_weight = fields.Float(string='Peso paquete (kg)', digits=(16, 3),
                                     help='Si está vacío se usa el peso del producto (el mayor de sus variantes).')
    ml_category_id = fields.Char(string='Categoría ML', help='ID de categoría de Mercado Libre (p. ej. MLC1234). '
                                                             'Vacía: se usa la que sugiere Mercado Libre.')
    ml_category_name = fields.Char(string='Nombre categoría ML')
    ml_link_state = fields.Selection(LINK_STATES, string='En Mercado Libre', compute='_compute_ml_link',
                                     search='_search_ml_link_state')
    ml_linked_text = fields.Char(string='Variantes vinculadas', compute='_compute_ml_link')
    ml_stock = fields.Integer(string='Stock ML', compute='_compute_ml_stock',
                              help='Stock que se enviaría a Mercado Libre (ubicación de la conexión, p. ej. WH/Stock).')
    ml_export_state = fields.Selection(
        [('queued', 'En cola'), ('done', 'Publicado'), ('partial', 'Con errores'), ('error', 'Error')],
        string='Exportación ML', copy=False, index=True)
    ml_export_message = fields.Text(string='Resultado exportación', copy=False)
    ml_export_date = fields.Datetime(string='Fecha exportación', copy=False)
    ml_export_options = fields.Char(copy=False, help='Opciones de la exportación en cola (JSON).')

    def write(self, vals):
        # Categoría ML escrita a mano: en mayúsculas y sin el nombre de la anterior.
        if 'ml_category_id' in vals and 'ml_category_name' not in vals:
            vals = dict(vals, ml_category_id=(vals['ml_category_id'] or '').strip().upper() or False,
                        ml_category_name=False)
        return super().write(vals)

    # --- vínculos y stock ----------------------------------------------------------------------------------

    @api.model
    def _ml_linked_variant_ids(self):
        links = self.env['ucc.record.link'].sudo().search(
            [('model', '=', 'product.product'), ('connection_id.channel', '=', 'mercadolibre')])
        return set(links.mapped('res_id'))

    def _compute_ml_link(self):
        linked = self._ml_linked_variant_ids()
        for template in self:
            variants = template.product_variant_ids
            count = len([v for v in variants.ids if v in linked])
            template.ml_linked_text = '%s / %s' % (count, len(variants)) if variants else ''
            template.ml_link_state = 'none' if not count else ('linked' if count == len(variants) else 'partial')

    def _search_ml_link_state(self, operator, value):
        if operator not in ('=', '!=', 'in', 'not in'):
            raise UserError(_('Operación no soportada en "En Mercado Libre".'))
        values = set([value] if isinstance(value, str) or not value else value)
        linked = self._ml_linked_variant_ids()
        touched = self.env['product.product'].with_context(active_test=False).browse(linked).exists().product_tmpl_id
        full = touched.filtered(lambda t: set(t.product_variant_ids.ids) <= linked)
        ids = {'linked': set(full.ids), 'partial': set((touched - full).ids)}
        positive = operator in ('=', 'in')
        if 'none' in values:
            # "Sin publicar" = ningún vínculo; se combina con los demás valores pedidos.
            other = set().union(*(ids.get(v, set()) for v in values if v != 'none'))
            excluded = set(touched.ids) - other
            return [('id', 'not in' if positive else 'in', list(excluded))]
        chosen = set().union(*(ids.get(v, set()) for v in values))
        return [('id', 'in' if positive else 'not in', list(chosen))]

    @api.model
    def _ml_default_connection(self):
        connections = self.env['ucc.connection'].sudo().search([('channel', '=', 'mercadolibre')])
        return (connections.filtered('mercadolibre_refresh_token') or connections)[:1]

    def _compute_ml_stock(self):
        connection = self._ml_default_connection()
        for template in self:
            template.ml_stock = sum(connection._mercadolibre_stock_quantity(v) for v in template.product_variant_ids) \
                if connection else 0

    def _ml_package_weight_grams(self):
        self.ensure_one()
        weight = self.ml_package_weight or max(self.product_variant_ids.mapped('weight') or [0])
        return round(weight * 1000)

    def _ml_missing_package(self):
        """Medidas del paquete que faltan (Mercado Envíos las necesita)."""
        self.ensure_one()
        missing = [label for label, value in ((_('largo'), self.ml_package_length), (_('ancho'), self.ml_package_width),
                                              (_('alto'), self.ml_package_height)) if value <= 0]
        if not self._ml_package_weight_grams():
            missing.append(_('peso'))
        return missing

    # --- botones -------------------------------------------------------------------------------------------

    def action_open_ml_publish(self):
        """Botón 'Publicar en Mercado Libre' del producto: abre el asistente (con o sin variantes)."""
        self.ensure_one()
        wizard = self.env['outside.ml.publish'].create({'product_tmpl_id': self.id})
        wizard._prepare()
        return wizard._reopen()

    def action_ml_export_batch(self):
        """Listado de exportación: revisa los productos elegidos y abre la confirmación para dejarlos en cola."""
        if not self:
            raise UserError(_('Seleccione los productos que quiere publicar.'))
        batch = self.env['outside.ml.publish.batch'].create({})
        batch._load_products(self)
        return {
            'type': 'ir.actions.act_window',
            'name': _('Publicar en Mercado Libre'),
            'res_model': batch._name,
            'res_id': batch.id,
            'view_mode': 'form',
            'target': 'new',
        }

    def action_ml_suggest_category(self):
        """Pone en cada producto sin categoría ML la primera que sugiere Mercado Libre para su nombre."""
        connection = self._ml_default_connection()
        if not connection:
            raise UserError(_('No hay ninguna conexión de Mercado Libre.'))
        todo = self.filtered(lambda t: not t.ml_category_id)
        if len(todo) > 200:
            raise UserError(_('Elija como máximo 200 productos sin categoría a la vez (eligió %s).', len(todo)))
        client = connection._mercadolibre_client()
        site = connection.mercadolibre_site_id or 'MLC'
        done = 0
        for template in todo:
            try:
                found = client._call('GET', '/sites/%s/domain_discovery/search' % site,
                                     params={'q': (template.name or '')[:60], 'limit': 1}) or []
            except MercadoLibreError as error:
                _logger.info('Sin categoría sugerida para %s: %s', template.display_name, error)
                continue
            if found and found[0].get('category_id'):
                template.write({'ml_category_id': found[0]['category_id'],
                                'ml_category_name': found[0].get('category_name') or ''})
                done += 1
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Categoría ML'),
                'message': _('Categoría sugerida en %(done)s de %(total)s productos sin categoría. Revísela en la '
                             'columna "Categoría ML".', done=done, total=len(todo)),
                'type': 'success' if done == len(todo) else 'warning',
                'next': {'type': 'ir.actions.client', 'tag': 'soft_reload'},
            },
        }

    def action_ml_export_unqueue(self):
        self.filtered(lambda t: t.ml_export_state == 'queued').write(
            {'ml_export_state': False, 'ml_export_message': _('Quitado de la cola.'), 'ml_export_options': False})
        return {'type': 'ir.actions.client', 'tag': 'soft_reload'}

    # --- tarea programada ----------------------------------------------------------------------------------

    @api.model
    def _cron_ml_export(self):
        """Publica los productos 'En cola', uno a uno, guardando cada resultado (commit) antes de seguir."""
        start = time.monotonic()
        queued = self.search([('ml_export_state', '=', 'queued')], order='ml_export_date, id')
        for template in queued:
            if time.monotonic() - start > EXPORT_TIME_BUDGET:
                self.env.ref('outside_mercadolibre_publish.ir_cron_ml_export')._trigger()
                break
            template._ml_export_one()
            self.env.cr.commit()

    def _ml_export_one(self):
        self.ensure_one()
        options = json.loads(self.ml_export_options or '{}')
        try:
            state, message = self._ml_export_publish(options)
        except Exception as error:  # cualquier falla queda en el producto; la cola sigue con los demás
            self.env.cr.rollback()
            _logger.info('Exportación a Mercado Libre de %s falló: %s', self.display_name, error)
            state, message = 'error', str(error)
        self.write({'ml_export_state': state, 'ml_export_message': message,
                    'ml_export_date': fields.Datetime.now(), 'ml_export_options': False})

    def _ml_export_publish(self, options):
        """Publica con el asistente; devuelve (estado, mensaje)."""
        connection = self.env['ucc.connection'].browse(options.get('connection_id')).exists()
        if not connection:
            raise UserError(_('La conexión de Mercado Libre ya no existe.'))
        missing = self._ml_missing_package()
        if missing:
            raise UserError(_('Faltan medidas del paquete: %s.', ', '.join(missing)))
        wizard = self.env['outside.ml.publish'].with_context(ml_batch=True).create({
            'product_tmpl_id': self.id,
            'connection_id': connection.id,
            'listing_type_id': options.get('listing_type_id') or 'gold_special',
            'condition': options.get('condition') or 'new',
            'free_shipping': options.get('free_shipping', True),
        })
        wizard._prepare()
        if not wizard.category_id:
            raise UserError(wizard.result or _('Mercado Libre no sugirió ninguna categoría: escríbala en '
                                               '"Categoría ML".'))
        wizard._fill_batch_defaults()
        before = set(wizard.variant_ids.filtered('item_id').ids)
        wizard.action_publish()
        lines = wizard.variant_ids
        done = lines.filtered(lambda line: line.item_id and line.id not in before)
        failed = lines.filtered(lambda line: line.error and not line.item_id)
        skipped = lines.filtered(lambda line: not line.item_id and not line.error)
        parts = []
        if done:
            parts.append(_('Publicadas %s: %s', len(done), ', '.join(
                '%s %s' % (line.default_code, line.item_id) for line in done)))
        parts += ['%s: %s' % (line.default_code, line.error) for line in failed]
        parts += ['%s: %s' % (line.default_code, line.error) for line in done if line.error]
        if skipped:
            parts.append(_('Sin publicar (sin stock): %s', ', '.join(skipped.mapped('default_code'))))
        state = 'error' if not done else ('partial' if failed else 'done')
        return state, '\n'.join(parts)
