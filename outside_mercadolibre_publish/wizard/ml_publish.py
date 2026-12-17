"""Asistente 'Publicar en Mercado Libre': crea las publicaciones (POST /items) de un producto, una por variante, con
nombre, SKU, descripción, imágenes, precio y stock, y deja cada variante vinculada en el conector (ucc.record.link).

Vendedores "User Products" (Outside Sports): cada variante es un ítem propio; los ítems con el mismo family_name y
la misma categoría forman una familia que ML muestra en una sola ficha, distinguidos por sus atributos de variación
(COLOR, SIZE...). Un atributo de Odoo sin equivalente en ML se agrega al family_name: esa variante queda aparte.

Flujo: categoría sugerida por el predictor de ML (domain_discovery) -> atributos de la categoría
(/categories/{id}/attributes) -> correspondencia de atributos de variación -> Publicar (sube imágenes, crea los
ítems, agrega la descripción, vincula). Sin /items/validate: con vendedores User Products responde
'User has not mode me1' aunque el envío sea me2.
"""
import base64
import io
import logging
import time
import unicodedata

import requests
from PIL import Image

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import html2plaintext
from odoo.tools.mimetypes import guess_mimetype

from odoo.addons.ucc_mercadolibre.models.mercadolibre_client import API, MercadoLibreError, error_message

_logger = logging.getLogger(__name__)

SITE_CURRENCY = {'MLC': 'CLP', 'MLA': 'ARS', 'MLM': 'MXN', 'MLB': 'BRL', 'MCO': 'COP', 'MLU': 'UYU', 'MPE': 'PEN'}
TITLE_MAX = 60
MAX_PICTURES = 10
# ML exige 500 px en algún lado tras quitar los bordes blancos; recomienda 1200 x 1200 (zoom).
MIN_PICTURE_SIDE = 500
PICTURE_CANVAS = 1200
# Atributos que se rellenan desde Odoo y se agregan aunque la categoría no los exija.
USUAL_ATTRIBUTES = ('BRAND', 'MODEL', 'SELLER_SKU', 'GTIN')
# Atributos propios de cada variante (en productos con variantes se toman de la variante, no de la lista común).
PER_VARIANT_ATTRIBUTES = ('SELLER_SKU', 'GTIN', 'PART_NUMBER')
# Medidas del paquete (Mercado Envíos las necesita para calcular el envío).
PACKAGE_ATTRIBUTES = {'SELLER_PACKAGE_LENGTH': ('package_length', 'cm'),
                      'SELLER_PACKAGE_WIDTH': ('package_width', 'cm'),
                      'SELLER_PACKAGE_HEIGHT': ('package_height', 'cm'),
                      'SELLER_PACKAGE_WEIGHT': ('package_weight', 'g')}
# Atributo de Odoo (nombre normalizado) -> atributo de ML, cuando el nombre no basta.
VARIATION_SYNONYMS = {'color': 'COLOR', 'talla': 'SIZE', 'tamano': 'SIZE', 'largo': 'LENGTH', 'dientes': 'TEETH_NUMBER',
                      'diametro tubo': 'DIAMETER', 'material': 'MATERIAL', 'modelo': 'MODEL'}


def _short_title(name):
    """El nombre en una línea, cortado en una palabra completa si pasa del máximo de ML."""
    name = ' '.join((name or '').split())
    if len(name) <= TITLE_MAX:
        return name
    cut = name[:TITLE_MAX + 1].rsplit(' ', 1)[0]
    return cut if len(cut) >= TITLE_MAX // 2 else name[:TITLE_MAX]


def _norm(text):
    text = unicodedata.normalize('NFKD', text or '').encode('ascii', 'ignore').decode('ascii')
    return ' '.join(text.lower().split())


class OutsideMlPublish(models.TransientModel):
    _name = 'outside.ml.publish'
    _description = 'Publicar producto en Mercado Libre'

    product_tmpl_id = fields.Many2one('product.template', string='Producto', required=True, readonly=True)
    connection_id = fields.Many2one(
        'ucc.connection', string='Conexión', domain="[('channel', '=', 'mercadolibre')]",
        default=lambda self: self._default_connection())
    currency_code = fields.Char(string='Moneda', readonly=True)
    is_multi = fields.Boolean(string='Con variantes', readonly=True)

    title = fields.Char(string='Título', help='Máximo 60 caracteres. En productos con variantes es el nombre común '
                                              '(family_name) de todas; ML muestra cada una con su color, talla...')
    title_length = fields.Integer(compute='_compute_title_length', string='Caracteres')
    category_id = fields.Char(string='Categoría ML', help='ID de categoría de Mercado Libre (p. ej. MLC1234).')
    category_name = fields.Char(string='Nombre de la categoría', readonly=True)
    category_suggestion_ids = fields.One2many('outside.ml.publish.category', 'wizard_id', string='Sugerencias')
    listing_type_id = fields.Selection(
        [('gold_special', 'Clásica'), ('gold_pro', 'Premium')], string='Tipo de publicación',
        default='gold_special', required=True)
    shipping_mode = fields.Selection(
        [('me2', 'Mercado Envíos'), ('not_specified', 'A convenir con el comprador')], string='Envío',
        default='me2', required=True,
        help='Mercado Envíos (me2) es el habitual. Sobre cierto precio ML exige envío gratis y lo agrega solo.')
    free_shipping = fields.Boolean(string='Envío gratis', default=True,
                                   help='Si no lo marca, ML lo agrega igual cuando el precio lo hace obligatorio.')
    package_length = fields.Float(string='Largo del paquete (cm)', digits=(16, 1))
    package_width = fields.Float(string='Ancho del paquete (cm)', digits=(16, 1))
    package_height = fields.Float(string='Alto del paquete (cm)', digits=(16, 1))
    package_weight = fields.Float(string='Peso del paquete (g)', digits=(16, 0),
                                  help='Por defecto, el peso del producto en Odoo.')
    condition = fields.Selection([('new', 'Nuevo'), ('used', 'Usado')], string='Condición', default='new',
                                 required=True)
    description = fields.Text(string='Descripción', help='Texto plano: Mercado Libre no acepta HTML, enlaces, '
                                                         'correos ni teléfonos.')
    attribute_ids = fields.One2many('outside.ml.publish.attribute', 'wizard_id', string='Atributos')
    variant_ids = fields.One2many('outside.ml.publish.variant', 'wizard_id', string='Variantes')
    mapping_ids = fields.One2many('outside.ml.publish.mapping', 'wizard_id', string='Atributos de variación')
    option_ids = fields.One2many('outside.ml.publish.mapping.option', 'wizard_id')
    use_family_name = fields.Boolean(
        string='Usar family_name', help='Vendedores con "User Products": ML pide family_name en vez de title.')
    result = fields.Text(string='Resultado', readonly=True)
    result_ok = fields.Boolean(readonly=True)
    result_success = fields.Text(compute='_compute_result_parts')
    result_error = fields.Text(compute='_compute_result_parts')

    # --- valores por defecto ---------------------------------------------------------------------------------

    @api.model
    def _default_connection(self):
        connections = self.env['ucc.connection'].search([('channel', '=', 'mercadolibre')])
        authorized = connections.filtered('mercadolibre_refresh_token')
        return (authorized or connections)[:1]

    @api.depends('result', 'result_ok')
    def _compute_result_parts(self):
        for wizard in self:
            wizard.result_success = wizard.result if wizard.result_ok else False
            wizard.result_error = wizard.result if not wizard.result_ok else False

    @api.depends('title')
    def _compute_title_length(self):
        for wizard in self:
            wizard.title_length = len(wizard.title or '')

    def _brand_name(self):
        template = self.product_tmpl_id
        brand = template['product_brand_id'] if 'product_brand_id' in template._fields else False
        return brand.name if brand else ''

    def _part_number(self, variant):
        """Número de pieza: referencia del fabricante, si no la referencia interna (en Galfer, Schwalbe... es la del
        fabricante)."""
        template = self.product_tmpl_id
        if 'manufacturer_pref' in template._fields and template.manufacturer_pref and not self.is_multi:
            return template.manufacturer_pref
        return variant.default_code or ''

    def _model_name(self):
        """Modelo: código del fabricante, si no el nombre sin la marca."""
        template = self.product_tmpl_id
        if 'manufacturer_pref' in template._fields and template.manufacturer_pref:
            return template.manufacturer_pref
        name, brand = template.name or '', self._brand_name()
        if brand and name.lower().startswith(brand.lower()):
            name = name[len(brand):].strip()
        return name[:60]

    def _plain_description(self):
        template = self.product_tmpl_id
        text = template.description_sale or ''
        if not text.strip() and 'description_ecommerce' in template._fields:
            text = html2plaintext(template.description_ecommerce or '')
        return text.strip()

    def _prepare(self):
        """Rellena el asistente desde el producto y la conexión y sugiere la categoría."""
        self.ensure_one()
        connection, template = self.connection_id, self.product_tmpl_id
        if not connection:
            raise UserError(_('No hay ninguna conexión de Mercado Libre.'))
        variants = template.product_variant_ids
        missing_code = variants.filtered(lambda v: not v.default_code)
        if missing_code:
            raise UserError(_('Sin referencia interna (es el SKU con el que se vincula a ML): %s',
                              ', '.join(missing_code.mapped('display_name'))))
        pending = variants.filtered(lambda v: not connection._external_id_for(v))
        if not pending:
            raise UserError(_('Todas las variantes de este producto ya están vinculadas a Mercado Libre.'))
        currency = SITE_CURRENCY.get(connection.mercadolibre_site_id or 'MLC', 'CLP')
        is_multi = len(variants) > 1
        vals = {
            'currency_code': currency,
            'is_multi': is_multi,
            # Con variantes, User Products: family_name obligatorio.
            'use_family_name': is_multi,
            'title': _short_title(template.name),
            'description': self._plain_description(),
            'shipping_mode': self._preferred_shipping_mode(connection),
        }
        # Paquete: lo guardado en el producto (listado "Exportación de productos" o la última publicación).
        vals.update(package_length=template.ml_package_length, package_width=template.ml_package_width,
                    package_height=template.ml_package_height, package_weight=template._ml_package_weight_grams())
        self.write(vals)
        errors = []
        lines = []
        for variant in variants:
            linked = connection._external_id_for(variant)
            quantity = connection._mercadolibre_stock_quantity(variant)
            price = 0.0
            try:
                price = connection._mercadolibre_price(variant, currency)
            except UserError as error:
                errors.append(str(error))
            lines.append({
                'wizard_id': self.id,
                'product_id': variant.id,
                'price': price,
                'available_quantity': quantity,
                'publish': not linked and quantity >= 1,
                'item_id': linked or False,
                'item_status': _('Ya vinculada') if linked else False,
            })
        self.env['outside.ml.publish.variant'].create(lines)
        stored = (template.ml_category_id or '').strip().upper()
        if stored:
            try:
                self._set_category(stored)
            except MercadoLibreError as error:
                errors.append(_('La categoría guardada en el producto (%s) no sirve: %s', stored, error))
                self.category_id = False
        if not self.env.context.get('ml_batch') or not self.category_id:
            self._suggest_categories()
        if errors:
            self.result = '\n'.join(sorted(set(errors)))

    @api.model
    def _preferred_shipping_mode(self, connection):
        """me2 si la cuenta lo tiene (GET /users/{id}/shipping_preferences), si no 'a convenir'."""
        try:
            prefs = connection._mercadolibre_client()._call(
                'GET', '/users/%s/shipping_preferences' % int(connection.mercadolibre_user_id)) or {}
        except (MercadoLibreError, ValueError, TypeError) as error:
            _logger.info('Preferencias de envío de ML no disponibles: %s', error)
            return 'me2'
        modes = prefs.get('modes') or []
        return 'me2' if 'me2' in modes or not modes else 'not_specified'

    # --- API ----------------------------------------------------------------------------------------------

    def _client(self):
        self.ensure_one()
        if not self.connection_id:
            raise UserError(_('Elija la conexión de Mercado Libre.'))
        return self.connection_id._mercadolibre_client()

    def _reopen(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Publicar en Mercado Libre'),
            'res_model': self._name,
            'res_id': self.id,
            'view_mode': 'form',
            'target': 'new',
        }

    def _suggest_categories(self):
        self.ensure_one()
        self.category_suggestion_ids.unlink()
        if not self.title:
            return
        site = self.connection_id.mercadolibre_site_id or 'MLC'
        try:
            found = self._client()._call('GET', '/sites/%s/domain_discovery/search' % site,
                                         params={'q': self.title, 'limit': 5}) or []
        except MercadoLibreError as error:
            self.result = _('No se pudo sugerir la categoría: %s', error)
            return
        lines = []
        for entry in found:
            if entry.get('category_id'):
                lines.append({'wizard_id': self.id, 'category_id': entry['category_id'],
                              'name': entry.get('category_name') or '',
                              'domain_name': entry.get('domain_name') or ''})
        self.env['outside.ml.publish.category'].create(lines)
        if lines and not self.category_id:
            self._set_category(lines[0]['category_id'])

    def _set_category(self, category_id):
        """Elige la categoría y carga sus atributos."""
        self.ensure_one()
        category = self._client()._call('GET', '/categories/%s' % category_id) or {}
        path = ' > '.join(p.get('name', '') for p in category.get('path_from_root') or [])
        self.write({'category_id': category_id, 'category_name': path or category.get('name') or category_id,
                    'result': False, 'result_ok': False})
        self._load_attributes()

    def _attribute_default(self, attr_id):
        product = self.variant_ids[:1].product_id
        return {
            'BRAND': self._brand_name(),
            'MODEL': self._model_name(),
            'SELLER_SKU': product.default_code or '',
            'GTIN': product.barcode or '',
            'PART_NUMBER': self._part_number(product),
        }.get(attr_id, '')

    def _load_attributes(self):
        self.ensure_one()
        previous = {line.attr_id: line for line in self.attribute_ids}
        kept = {a: (line.value_name, line.value_id.ml_id) for a, line in previous.items()}
        self.attribute_ids.unlink()
        attributes = self._client()._call('GET', '/categories/%s/attributes' % self.category_id) or []
        by_id = {a.get('id'): a for a in attributes}
        if self.is_multi:
            self._load_mappings(attributes)
        mapped = set(self.mapping_ids.mapped('option_id.ml_id'))
        wanted = []
        for attribute in attributes:
            tags = attribute.get('tags') or {}
            if tags.get('read_only') or tags.get('hidden') or tags.get('fixed') or attribute.get('id') in mapped:
                continue
            required = bool(tags.get('required') or tags.get('catalog_required'))
            if required or tags.get('conditional_required') or attribute.get('id') in USUAL_ATTRIBUTES:
                wanted.append((attribute, required, bool(tags.get('conditional_required'))))
        # Sin código de barras: ML pide el motivo (EMPTY_GTIN_REASON) cuando exige GTIN.
        without_barcode = any(not v.barcode for v in self.variant_ids.product_id)
        if without_barcode and 'GTIN' in by_id and 'EMPTY_GTIN_REASON' in by_id \
                and not any(a.get('id') == 'EMPTY_GTIN_REASON' for a, _r, _c in wanted):
            wanted.append((by_id['EMPTY_GTIN_REASON'], False, True))
        Line = self.env['outside.ml.publish.attribute']
        for sequence, (attribute, required, conditional) in enumerate(wanted):
            attr_id = attribute.get('id')
            per_variant = self.is_multi and attr_id in PER_VARIANT_ATTRIBUTES
            units = ', '.join(u.get('name') or u.get('id') for u in attribute.get('allowed_units') or [])
            hint = _('Unidades: %s (p. ej. "675 g")', units) if units else (attribute.get('hint') or '')
            if per_variant:
                hint = _('Se toma de cada variante')
            line = Line.create({
                'wizard_id': self.id,
                'sequence': (0 if required else 100) + sequence,
                'attr_id': attr_id,
                'name': attribute.get('name') or attr_id,
                'required': required and not per_variant,
                'conditional': conditional,
                'per_variant': per_variant,
                'value_type': attribute.get('value_type') or '',
                'hint': hint,
                'value_ids': [(0, 0, {'ml_id': str(v.get('id')), 'name': v.get('name') or str(v.get('id'))})
                              for v in attribute.get('values') or [] if v.get('id')],
            })
            if per_variant:
                continue
            name, value_ml_id = kept.get(attr_id, ('', ''))
            value = line.value_ids.filtered(lambda v: v.ml_id == value_ml_id)[:1] if value_ml_id else False
            if value:
                line.value_id = value
            else:
                line.value_name = name or self._attribute_default(attr_id)
                line._match_value()

    def _fill_batch_defaults(self):
        """Exportación masiva: lo que en el asistente se elige a mano y tiene un valor seguro."""
        self.ensure_one()
        for line in self.attribute_ids.filtered(
                lambda a: a.attr_id == 'EMPTY_GTIN_REASON' and not a.value_id and not a.value_name):
            preferred = line.value_ids.filtered(lambda v: 'no tiene' in _norm(v.name) or 'codigo' in _norm(v.name))
            value = (preferred or line.value_ids)[:1]
            if value:
                line.write({'value_id': value.id, 'value_name': value.name})

    def _load_mappings(self, attributes):
        """Atributos de Odoo que generan variantes -> atributo de ML de la categoría (sugerido por nombre)."""
        self.ensure_one()
        kept = {m.odoo_attribute_id.id: m.option_id.ml_id for m in self.mapping_ids}
        self.mapping_ids.unlink()
        self.option_ids.unlink()
        options = []
        for attribute in attributes:
            tags = attribute.get('tags') or {}
            if tags.get('read_only') or tags.get('hidden') or tags.get('fixed') or not attribute.get('id'):
                continue
            variation = bool(tags.get('allow_variations') or tags.get('variation_attribute'))
            options.append({'wizard_id': self.id, 'ml_id': attribute['id'],
                            'name': '%s%s' % (attribute.get('name') or attribute['id'],
                                              _(' (variación)') if variation else ''),
                            'variation': variation, 'plain_name': attribute.get('name') or ''})
        Option = self.env['outside.ml.publish.mapping.option']
        created = Option.create(options)
        by_ml_id = {o.ml_id: o for o in created}
        by_name = {_norm(o.plain_name): o for o in created}
        lines = self.product_tmpl_id.attribute_line_ids.filtered(
            lambda l: l.attribute_id.create_variant != 'no_variant' and len(l.value_ids) > 1)
        for line in lines:
            attribute = line.attribute_id
            option = by_ml_id.get(kept.get(attribute.id)) \
                or by_name.get(_norm(attribute.name)) \
                or by_ml_id.get(VARIATION_SYNONYMS.get(_norm(attribute.name), ''))
            self.env['outside.ml.publish.mapping'].create({
                'wizard_id': self.id,
                'odoo_attribute_id': attribute.id,
                'option_id': option.id if option else False,
            })

    def _shipping_payload(self):
        shipping = {'mode': self.shipping_mode, 'local_pick_up': False,
                    'free_shipping': bool(self.free_shipping) and self.shipping_mode == 'me2'}
        if self.shipping_mode == 'me2':
            # Sin free_methods ML responde 'User has not mode me1' aunque el modo sea me2.
            shipping['free_methods'] = []
            if self._dimensions():
                shipping['dimensions'] = self._dimensions()
        return shipping

    def _dimensions(self):
        """Medidas en el formato de Mercado Envíos: 'altoxanchoxlargo,peso' (cm enteros, gramos)."""
        values = (self.package_height, self.package_width, self.package_length, self.package_weight)
        if not all(v > 0 for v in values):
            return ''
        height, width, length, weight = (max(1, int(round(v))) for v in values)
        return '%sx%sx%s,%s' % (height, width, length, weight)

    @staticmethod
    def _to_jpeg(data):
        """JPEG RGB sobre fondo blanco: Odoo 19 guarda las imágenes en WebP y ML no siempre las acepta.

        Una imagen chica (menos de 500 px en su lado mayor una vez quitados los bordes blancos, que ML descuenta) se
        agranda: el producto ocupa el 90 % de un lienzo blanco de 1200 x 1200."""
        image = Image.open(io.BytesIO(data))
        image.load()
        if image.mode in ('RGBA', 'LA', 'P'):
            image = image.convert('RGBA')
            background = Image.new('RGB', image.size, (255, 255, 255))
            background.paste(image, mask=image.getchannel('A'))
            image = background
        elif image.mode != 'RGB':
            image = image.convert('RGB')
        bbox = image.convert('L').point(lambda p: 255 if p < 245 else 0).getbbox()
        content = image.crop(bbox) if bbox else image
        if max(content.size) < MIN_PICTURE_SIDE:
            scale = PICTURE_CANVAS * 0.9 / max(content.size)
            content = content.resize((max(1, round(content.width * scale)), max(1, round(content.height * scale))),
                                     Image.LANCZOS)
            image = Image.new('RGB', (PICTURE_CANVAS, PICTURE_CANVAS), (255, 255, 255))
            image.paste(content, ((PICTURE_CANVAS - content.width) // 2, (PICTURE_CANVAS - content.height) // 2))
        out = io.BytesIO()
        image.save(out, format='JPEG', quality=92)
        return out.getvalue()

    def _upload_picture(self, name, data):
        """Sube una imagen a ML: su id."""
        connection = self.connection_id
        token = connection._mercadolibre_token()
        try:
            data = self._to_jpeg(data)
        except Exception as error:  # imagen ilegible: se sube tal cual y ML decide
            _logger.info('No se pudo convertir %s a JPEG: %s', name, error)
        for attempt in range(3):
            response = requests.post(API + '/pictures/items/upload', timeout=60,
                                     headers={'Authorization': 'Bearer %s' % token},
                                     files={'file': (name, data, guess_mimetype(data) or 'image/jpeg')})
            if response.status_code == 401 and not attempt:
                token = connection._mercadolibre_token(force=True)
                continue
            if response.status_code >= 500 and attempt < 2:
                time.sleep(2)
                continue
            break
        if response.status_code >= 400:
            raise UserError(_('Mercado Libre rechazó la imagen %s: %s', name, error_message(response)))
        return response.json().get('id')

    def _common_attributes(self, exclude):
        """Atributos comunes a todas las variantes (lista de la pestaña Atributos + paquete)."""
        attributes, package = [], {}
        for attr_id, (fname, unit) in PACKAGE_ATTRIBUTES.items():
            if self[fname] > 0:
                package[attr_id] = '%s %s' % (('%.1f' % self[fname]).rstrip('0').rstrip('.'), unit)
        attributes += [{'id': attr_id, 'value_name': value} for attr_id, value in package.items()]
        skip = set(package) | set(exclude)
        for line in self.attribute_ids.filtered(lambda line: line.attr_id not in skip and not line.per_variant):
            if line.value_id and (not line.value_name or line.value_name == line.value_id.name):
                attributes.append({'id': line.attr_id, 'value_id': line.value_id.ml_id})
            elif line.value_name:
                attributes.append({'id': line.attr_id, 'value_name': line.value_name.strip()})
        return attributes

    def _check(self):
        self.ensure_one()
        if not self.category_id:
            raise UserError(_('Elija la categoría de Mercado Libre.'))
        if not self.title:
            raise UserError(_('Escriba el título.'))
        if len(self.title) > TITLE_MAX:
            raise UserError(_('El título tiene %s caracteres; el máximo es %s.', len(self.title), TITLE_MAX))
        missing = self.attribute_ids.filtered(
            lambda line: line.required and not line.value_id and not line.value_name)
        if missing:
            raise UserError(_('Faltan atributos obligatorios: %s', ', '.join(missing.mapped('name'))))
        to_publish = self.variant_ids.filtered(lambda v: v.publish and not v.item_id)
        if not to_publish:
            raise UserError(_('Marque al menos una variante para publicar.'))
        for line in to_publish:
            if line.price <= 0:
                raise UserError(_('%s: el precio debe ser mayor que cero.', line.product_id.display_name))
            if line.available_quantity < 1:
                raise UserError(_('%s: sin stock; Mercado Libre exige al menos 1 unidad.',
                                  line.product_id.display_name))
        return to_publish

    def _payload(self, line, pictures):
        """El ítem de una variante."""
        self.ensure_one()
        variant = line.product_id
        mapped = {m.option_id.ml_id for m in self.mapping_ids if m.option_id}
        attributes = [a for a in self._common_attributes(exclude=mapped) if a['id'] != 'SELLER_SKU']
        # SKU siempre de la variante: ML lo marca "oculto" en la categoría y sin él no se puede volver a vincular.
        attributes.append({'id': 'SELLER_SKU', 'value_name': variant.default_code})
        if self.is_multi:
            if self.attribute_ids.filtered(lambda a: a.attr_id == 'PART_NUMBER'):
                attributes.append({'id': 'PART_NUMBER', 'value_name': self._part_number(variant)})
            gtin_line = self.attribute_ids.filtered(lambda a: a.attr_id == 'GTIN')
            if variant.barcode and gtin_line:
                attributes.append({'id': 'GTIN', 'value_name': variant.barcode})
                attributes = [a for a in attributes if a['id'] != 'EMPTY_GTIN_REASON']
        attributes += line._variation_attributes()
        price = line.price
        if self.currency_code in self.connection_id._MERCADOLIBRE_ZERO_DECIMALS:
            price = int(round(price))
        name = ('%s %s' % (self.title, line.name_suffix)).strip() if line.name_suffix else self.title
        payload = {
            'category_id': self.category_id,
            'price': price,
            'currency_id': self.currency_code,
            'available_quantity': line.available_quantity,
            'buying_mode': 'buy_it_now',
            'listing_type_id': self.listing_type_id,
            'condition': self.condition,
            'shipping': self._shipping_payload(),
            'pictures': [{'id': pid} for pid in pictures],
            'attributes': attributes,
        }
        payload['family_name' if self.use_family_name else 'title'] = name[:TITLE_MAX]
        return payload

    def _send_item(self, path, payload):
        """POST de un ítem: la respuesta, o MercadoLibreError con cada causa y su tipo (error/warning) y código."""
        connection = self.connection_id
        token = connection._mercadolibre_token()
        for attempt in range(2):
            response = requests.post(API + path, json=payload, timeout=60, headers={
                'Authorization': 'Bearer %s' % token, 'Accept': 'application/json'})
            if response.status_code == 401 and not attempt:
                token = connection._mercadolibre_token(force=True)
                continue
            break
        try:
            body = response.json() if response.content else {}
        except ValueError:
            body = {}
        if response.status_code < 400:
            return body if isinstance(body, dict) else {}
        body = body if isinstance(body, dict) else {}
        causes = ['[%s] %s: %s' % (c.get('type') or '?', c.get('code') or c.get('cause_id') or '?',
                                   c.get('message') or '')
                  for c in body.get('cause') or [] if isinstance(c, dict)]
        text = '%s (HTTP %s, %s %s)' % (body.get('message') or body.get('error') or 'Error', response.status_code,
                                       'POST', path)
        if causes:
            text += ':\n' + '\n'.join(causes)
        sent = ', '.join(a.get('id') or '?' for a in payload.get('attributes') or [])
        if sent:
            text += '\n' + _('Atributos enviados: %s', sent)
        raise MercadoLibreError(text, status_code=response.status_code, error=body.get('error'))

    def _send_with_family_name(self, path, payload):
        """Envía el ítem; si ML pide family_name en vez de title (User Products), reintenta una vez."""
        try:
            return self._send_item(path, payload)
        except MercadoLibreError as error:
            if self.use_family_name or 'family_name' not in str(error):
                raise
            self.use_family_name = True
            payload['family_name'] = payload.pop('title')
            return self._send_item(path, payload)

    # --- botones -----------------------------------------------------------------------------------------

    def action_suggest(self):
        self.ensure_one()
        self.category_id = False
        self._suggest_categories()
        return self._reopen()

    def action_load_category(self):
        """Carga la categoría escrita a mano y sus atributos."""
        self.ensure_one()
        if not self.category_id:
            raise UserError(_('Escriba el ID de la categoría (p. ej. MLC1234).'))
        try:
            self._set_category(self.category_id.strip().upper())
        except MercadoLibreError as error:
            raise UserError(_('Mercado Libre no reconoce la categoría: %s', error)) from error
        return self._reopen()

    def action_publish(self):
        """Crea una publicación por variante marcada (sin /items/validate previo; si ML rechaza un ítem no se crea
        nada para esa variante y se sigue con las demás)."""
        self.ensure_one()
        to_publish = self._check()
        connection, client = self.connection_id, self._client()
        uploaded = {}  # imagen (modelo, id) -> id en ML: cada imagen se sube una sola vez
        done, failed = [], []
        for line in to_publish:
            try:
                pictures = []
                for key, name, value in line._image_sources():
                    if key not in uploaded:
                        uploaded[key] = self._upload_picture(name, base64.b64decode(value))
                    pictures.append(uploaded[key])
                if not pictures:
                    raise UserError(_('Sin imágenes: Mercado Libre exige al menos una.'))
                item = self._send_with_family_name('/items', self._payload(line, pictures))
            except (MercadoLibreError, UserError) as error:
                line.write({'item_status': _('Error'), 'error': str(error)})
                failed.append(line)
                continue
            item_id = item.get('id')
            connection._bind(line.product_id, item_id)
            note = ''
            if self.description:
                try:
                    client._call('POST', '/items/%s/description' % item_id, json={'plain_text': self.description})
                except MercadoLibreError as error:
                    note = _('La descripción no se pudo agregar: %s', error)
            line.write({'item_id': item_id, 'item_status': item.get('status') or '', 'publish': False,
                        'permalink': item.get('permalink') or '', 'error': note or False})
            done.append(line)
            # Lo publicado y vinculado queda guardado aunque falle una variante posterior.
            self.env.cr.commit()
        if done:
            # Lo usado queda en el producto para la próxima vez (y para el listado de exportación).
            template_vals = {'ml_category_id': self.category_id, 'ml_category_name': self.category_name}
            for field in ('length', 'width', 'height'):
                if self['package_%s' % field] > 0:
                    template_vals['ml_package_%s' % field] = self['package_%s' % field]
            if self.package_weight > 0:
                template_vals['ml_package_weight'] = self.package_weight / 1000.0
            self.product_tmpl_id.sudo().write(template_vals)
            body = _('Publicado en Mercado Libre (%s):', connection.name) + '\n' + '\n'.join(
                '%s: %s %s %s' % (line.product_id.display_name, line.item_id, line.item_status, line.permalink or '')
                for line in done)
            self.product_tmpl_id.message_post(body=body)
            _logger.info('Publicado en Mercado Libre: %s', ', '.join(line.item_id for line in done))
        if not self.env.context.get('ml_batch'):
            # Botón del producto: el listado "Exportación de productos" muestra este resultado (la exportación masiva
            # escribe el suyo).
            parts = []
            if done:
                parts.append(_('Publicadas %s: %s', len(done), ', '.join(
                    '%s %s' % (line.default_code, line.item_id) for line in done)))
            parts += ['%s: %s' % (line.default_code, line.error) for line in failed]
            parts += ['%s: %s' % (line.default_code, line.error) for line in done if line.error]
            self.product_tmpl_id.sudo().write({
                'ml_export_state': 'error' if not done else ('partial' if failed else 'done'),
                'ml_export_message': '\n'.join(parts),
                'ml_export_date': fields.Datetime.now(),
                'ml_export_options': False,
            })
        if failed or any(line.error for line in done):
            self.write({
                'result': _('Publicadas: %(done)s. Con error: %(failed)s. Vea la columna Resultado de cada variante.',
                            done=len(done), failed=len(failed)),
                'result_ok': not failed,
            })
            return self._reopen()
        permalink = done[0].permalink if len(done) == 1 else ''
        message = _('Publicadas %s publicaciones en Mercado Libre.', len(done)) if len(done) > 1 else \
            _('Publicado: %s (%s).', done[0].item_id, done[0].item_status)
        # display_notification pone cada enlace en un %s del mensaje.
        message = message.replace('%', '%%') + (' %s' if permalink else '')
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Mercado Libre'),
                'message': message,
                'type': 'success',
                'links': [{'label': _('Ver publicación'), 'url': permalink}] if permalink else [],
                'next': {'type': 'ir.actions.act_window_close'},
            },
        }


class OutsideMlPublishVariant(models.TransientModel):
    _name = 'outside.ml.publish.variant'
    _description = 'Variante a publicar en Mercado Libre'

    wizard_id = fields.Many2one('outside.ml.publish', required=True, ondelete='cascade')
    product_id = fields.Many2one('product.product', string='Variante', required=True, readonly=True)
    default_code = fields.Char(related='product_id.default_code', string='SKU')
    values_text = fields.Char(string='Valores', compute='_compute_values_text')
    name_suffix = fields.Char(string='Agregado al nombre', compute='_compute_values_text',
                              help='Valores de atributos sin equivalente en ML: se agregan al nombre.')
    publish = fields.Boolean(string='Publicar')
    price = fields.Float(string='Precio', digits=(16, 2))
    available_quantity = fields.Integer(string='Stock')
    image_count = fields.Integer(string='Imágenes', compute='_compute_image_count')
    item_id = fields.Char(string='Publicación ML', readonly=True)
    item_status = fields.Char(string='Estado', readonly=True)
    permalink = fields.Char(string='Enlace', readonly=True)
    error = fields.Text(string='Resultado', readonly=True)

    @api.depends('product_id', 'wizard_id.mapping_ids.option_id')
    def _compute_values_text(self):
        for line in self:
            values = line.product_id.product_template_attribute_value_ids
            line.values_text = ', '.join(values.mapped('name'))
            unmapped = line.wizard_id.mapping_ids.filtered(lambda m: not m.option_id).odoo_attribute_id
            line.name_suffix = ' '.join(values.filtered(lambda v: v.attribute_id in unmapped).mapped('name'))

    @api.depends('product_id')
    def _compute_image_count(self):
        for line in self:
            line.image_count = len(line._image_sources())

    def _image_sources(self):
        """[(clave, nombre, base64)]: la imagen de la variante y luego las del producto (website_sale _get_images),
        máx. 10. Sin bin_size: con él un binario devuelve su tamaño ('45.2 Kb'), no los datos."""
        self.ensure_one()
        variant = self.product_id.with_context(bin_size=False)
        records = variant._get_images() if hasattr(variant, '_get_images') else [variant]
        sources, seen = [], set()
        for record in records:
            record = record.with_context(bin_size=False)
            value = record.image_1920
            if not value:
                continue
            # La imagen principal de una variante sin imagen propia es la del producto: misma clave para no repetirla.
            if record._name == 'product.product' and not record.image_variant_1920:
                key = ('product.template', record.product_tmpl_id.id)
            else:
                key = (record._name, record.id)
            if key in seen:
                continue
            seen.add(key)
            sources.append((key, '%s-%s-%s.jpg' % (variant.default_code or variant.id, key[0], key[1]), value))
        return sources[:MAX_PICTURES]

    def _variation_attributes(self):
        """Atributos de variación de ML de esta variante, desde sus valores de Odoo."""
        self.ensure_one()
        attributes = []
        for mapping in self.wizard_id.mapping_ids.filtered('option_id'):
            value = self.product_id.product_template_attribute_value_ids.filtered(
                lambda v: v.attribute_id == mapping.odoo_attribute_id)[:1]
            if value:
                attributes.append({'id': mapping.option_id.ml_id, 'value_name': value.name})
        return attributes


class OutsideMlPublishMappingOption(models.TransientModel):
    _name = 'outside.ml.publish.mapping.option'
    _description = 'Atributo de ML disponible para variaciones'
    _order = 'variation desc, name'

    wizard_id = fields.Many2one('outside.ml.publish', required=True, ondelete='cascade')
    ml_id = fields.Char(required=True)
    name = fields.Char(required=True)
    plain_name = fields.Char()
    variation = fields.Boolean()


class OutsideMlPublishMapping(models.TransientModel):
    _name = 'outside.ml.publish.mapping'
    _description = 'Atributo de Odoo -> atributo de ML'

    wizard_id = fields.Many2one('outside.ml.publish', required=True, ondelete='cascade')
    odoo_attribute_id = fields.Many2one('product.attribute', string='Atributo en Odoo', readonly=True)
    option_id = fields.Many2one('outside.ml.publish.mapping.option', string='Atributo en Mercado Libre',
                                domain="[('wizard_id', '=', wizard_id)]",
                                help='Vacío: el valor se agrega al nombre y esa variante se publica aparte.')


class OutsideMlPublishCategory(models.TransientModel):
    _name = 'outside.ml.publish.category'
    _description = 'Categoría sugerida de Mercado Libre'

    wizard_id = fields.Many2one('outside.ml.publish', required=True, ondelete='cascade')
    category_id = fields.Char(string='ID', readonly=True)
    name = fields.Char(string='Categoría', readonly=True)
    domain_name = fields.Char(string='Dominio', readonly=True)

    def action_choose(self):
        self.ensure_one()
        self.wizard_id._set_category(self.category_id)
        return self.wizard_id._reopen()


class OutsideMlPublishAttribute(models.TransientModel):
    _name = 'outside.ml.publish.attribute'
    _description = 'Atributo de la publicación de Mercado Libre'
    _order = 'sequence, id'

    wizard_id = fields.Many2one('outside.ml.publish', required=True, ondelete='cascade')
    sequence = fields.Integer()
    attr_id = fields.Char(string='ID', readonly=True)
    name = fields.Char(string='Atributo', readonly=True)
    required = fields.Boolean(string='Obligatorio', readonly=True)
    conditional = fields.Boolean(string='Según el caso', readonly=True,
                                 help='ML lo exige solo en algunos casos (p. ej. motivo de no tener código de barras).')
    per_variant = fields.Boolean(string='Por variante', readonly=True)
    value_type = fields.Char(string='Tipo', readonly=True)
    hint = fields.Char(string='Ayuda', readonly=True)
    value_ids = fields.One2many('outside.ml.publish.attribute.value', 'attribute_line_id')
    value_id = fields.Many2one('outside.ml.publish.attribute.value', string='Valor de la lista',
                               domain="[('attribute_line_id', '=', id)]")
    value_name = fields.Char(string='Valor')
    has_values = fields.Boolean(compute='_compute_has_values')

    @api.depends('value_ids')
    def _compute_has_values(self):
        for line in self:
            line.has_values = bool(line.value_ids)

    def _match_value(self):
        """Si el texto coincide con un valor de la lista de ML, usa ese valor."""
        for line in self.filtered(lambda line: line.value_name and line.value_ids):
            match = line.value_ids.filtered(lambda v: v.name.strip().lower() == line.value_name.strip().lower())[:1]
            if match:
                line.value_id = match

    @api.onchange('value_id')
    def _onchange_value_id(self):
        if self.value_id:
            self.value_name = self.value_id.name


class OutsideMlPublishAttributeValue(models.TransientModel):
    _name = 'outside.ml.publish.attribute.value'
    _description = 'Valor posible de un atributo de Mercado Libre'
    _rec_name = 'name'

    attribute_line_id = fields.Many2one('outside.ml.publish.attribute', required=True, ondelete='cascade')
    ml_id = fields.Char(required=True)
    name = fields.Char(required=True)
