"""Asistente 'Publicar en Mercado Libre': crea la publicación (POST /items) de un producto sin variantes con su
nombre, SKU, descripción, imágenes, precio y stock, y la deja vinculada en el conector (ucc.record.link).

Flujo: categoría sugerida por el predictor de ML (domain_discovery) -> atributos de la categoría
(/categories/{id}/attributes, los obligatorios y los habituales ya rellenos) -> Validar (POST /items/validate,
no crea nada) -> Publicar (sube imágenes, crea el ítem, agrega la descripción, vincula).
"""
import base64
import io
import json
import logging
import time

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
# Atributos que se rellenan desde Odoo y se agregan aunque la categoría no los exija.
USUAL_ATTRIBUTES = ('BRAND', 'MODEL', 'SELLER_SKU', 'GTIN')
# Medidas del paquete (Mercado Envíos las necesita para calcular el envío).
PACKAGE_ATTRIBUTES = {'SELLER_PACKAGE_LENGTH': ('package_length', 'cm'),
                      'SELLER_PACKAGE_WIDTH': ('package_width', 'cm'),
                      'SELLER_PACKAGE_HEIGHT': ('package_height', 'cm'),
                      'SELLER_PACKAGE_WEIGHT': ('package_weight', 'g')}


class OutsideMlPublish(models.TransientModel):
    _name = 'outside.ml.publish'
    _description = 'Publicar producto en Mercado Libre'

    product_tmpl_id = fields.Many2one('product.template', string='Producto', required=True, readonly=True)
    product_id = fields.Many2one('product.product', compute='_compute_product_id')
    connection_id = fields.Many2one(
        'ucc.connection', string='Conexión', domain="[('channel', '=', 'mercadolibre')]",
        default=lambda self: self._default_connection())
    site_id = fields.Char(related='connection_id.mercadolibre_site_id', string='Sitio')
    currency_code = fields.Char(string='Moneda', readonly=True)

    title = fields.Char(string='Título', help='Máximo 60 caracteres. Sin marca de otros ni palabras como "oferta".')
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
    price = fields.Float(string='Precio', digits=(16, 2),
                         help='Precio con IVA según la conexión (tarifa o precio de venta). Si lo cambia aquí, el '
                              'próximo envío de precios de Odoo lo reemplaza.')
    available_quantity = fields.Integer(string='Stock a publicar',
                                        help='Stock libre de la ubicación de la conexión (WH/Stock).')
    description = fields.Text(string='Descripción', help='Texto plano: Mercado Libre no acepta HTML, enlaces, '
                                                         'correos ni teléfonos.')
    image_count = fields.Integer(string='Imágenes', compute='_compute_image_count')
    attribute_ids = fields.One2many('outside.ml.publish.attribute', 'wizard_id', string='Atributos')
    use_family_name = fields.Boolean(
        string='Usar family_name', help='Vendedores con "User Products": ML pide family_name en vez de title.')
    picture_ids_json = fields.Text(string='Imágenes subidas', readonly=True)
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

    @api.depends('product_tmpl_id')
    def _compute_product_id(self):
        for wizard in self:
            wizard.product_id = wizard.product_tmpl_id.product_variant_ids[:1]

    @api.depends('result', 'result_ok')
    def _compute_result_parts(self):
        for wizard in self:
            wizard.result_success = wizard.result if wizard.result_ok else False
            wizard.result_error = wizard.result if not wizard.result_ok else False

    @api.depends('title')
    def _compute_title_length(self):
        for wizard in self:
            wizard.title_length = len(wizard.title or '')

    @api.depends('product_tmpl_id')
    def _compute_image_count(self):
        for wizard in self:
            wizard.image_count = len(wizard._image_sources())

    def _image_sources(self):
        """[(nombre, valor base64)] de la imagen principal y las adicionales (máx. 10). Se leen sin bin_size: el
        cliente web lo pone en el contexto y entonces un campo binario devuelve su tamaño ('45.2 Kb'), no los datos."""
        self.ensure_one()
        template = self.product_tmpl_id.with_context(bin_size=False)
        code = template.default_code or template.id
        sources = []
        if template.image_1920:
            sources.append(('%s.jpg' % code, template.image_1920))
        for extra in template.product_template_image_ids.sorted('sequence'):
            if extra.image_1920:
                sources.append(('%s-%s.jpg' % (code, extra.id), extra.image_1920))
        return sources[:MAX_PICTURES]

    def _images(self):
        """[(nombre, bytes)] de las imágenes a subir."""
        return [(name, base64.b64decode(value)) for name, value in self._image_sources()]

    def _brand_name(self):
        template = self.product_tmpl_id
        brand = template['product_brand_id'] if 'product_brand_id' in template._fields else False
        return brand.name if brand else ''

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
        connection, product = self.connection_id, self.product_id
        if not connection:
            raise UserError(_('No hay ninguna conexión de Mercado Libre.'))
        if connection._external_id_for(product):
            raise UserError(_('Este producto ya está vinculado a la publicación %s en "%s".',
                              connection._external_id_for(product), connection.name))
        if not product.default_code:
            raise UserError(_('El producto no tiene referencia interna: es el SKU con el que se vincula a ML.'))
        currency = SITE_CURRENCY.get(connection.mercadolibre_site_id or 'MLC', 'CLP')
        vals = {
            'currency_code': currency,
            'title': (self.product_tmpl_id.name or '')[:TITLE_MAX],
            'description': self._plain_description(),
            'available_quantity': connection._mercadolibre_stock_quantity(product),
        }
        price_error = False
        try:
            vals['price'] = connection._mercadolibre_price(product, currency)
        except UserError as error:
            price_error = str(error)
        vals['shipping_mode'] = self._preferred_shipping_mode(connection)
        if product.weight:
            vals['package_weight'] = round(product.weight * 1000)
        self.write(vals)
        self._suggest_categories()
        if price_error:
            self.result = price_error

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
        product = self.product_id
        return {
            'BRAND': self._brand_name(),
            'MODEL': self._model_name(),
            'SELLER_SKU': product.default_code or '',
            'GTIN': product.barcode or '',
        }.get(attr_id, '')

    def _load_attributes(self):
        self.ensure_one()
        previous = {line.attr_id: line for line in self.attribute_ids}
        kept = {a: (line.value_name, line.value_id.ml_id) for a, line in previous.items()}
        self.attribute_ids.unlink()
        attributes = self._client()._call('GET', '/categories/%s/attributes' % self.category_id) or []
        by_id = {a.get('id'): a for a in attributes}
        wanted = []
        for attribute in attributes:
            tags = attribute.get('tags') or {}
            if tags.get('read_only') or tags.get('hidden') or tags.get('fixed'):
                continue
            required = bool(tags.get('required') or tags.get('catalog_required'))
            if required or tags.get('conditional_required') or attribute.get('id') in USUAL_ATTRIBUTES:
                wanted.append((attribute, required, bool(tags.get('conditional_required'))))
        # Sin código de barras: ML pide el motivo (EMPTY_GTIN_REASON) cuando exige GTIN.
        if not self.product_id.barcode and 'GTIN' in by_id and 'EMPTY_GTIN_REASON' in by_id \
                and not any(a.get('id') == 'EMPTY_GTIN_REASON' for a, _r, _c in wanted):
            wanted.append((by_id['EMPTY_GTIN_REASON'], False, True))
        Line = self.env['outside.ml.publish.attribute']
        for sequence, (attribute, required, conditional) in enumerate(wanted):
            attr_id = attribute.get('id')
            units = ', '.join(u.get('name') or u.get('id') for u in attribute.get('allowed_units') or [])
            line = Line.create({
                'wizard_id': self.id,
                'sequence': (0 if required else 100) + sequence,
                'attr_id': attr_id,
                'name': attribute.get('name') or attr_id,
                'required': required,
                'conditional': conditional,
                'value_type': attribute.get('value_type') or '',
                'hint': _('Unidades: %s (p. ej. "675 g")', units) if units else (attribute.get('hint') or ''),
                'value_ids': [(0, 0, {'ml_id': str(v.get('id')), 'name': v.get('name') or str(v.get('id'))})
                              for v in attribute.get('values') or [] if v.get('id')],
            })
            name, value_ml_id = kept.get(attr_id, ('', ''))
            value = line.value_ids.filtered(lambda v: v.ml_id == value_ml_id)[:1] if value_ml_id else False
            if value:
                line.value_id = value
            else:
                line.value_name = name or self._attribute_default(attr_id)
                line._match_value()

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
        """JPEG RGB sobre fondo blanco: Odoo 19 guarda las imágenes en WebP y ML no siempre las acepta."""
        image = Image.open(io.BytesIO(data))
        image.load()
        if image.mode in ('RGBA', 'LA', 'P'):
            image = image.convert('RGBA')
            background = Image.new('RGB', image.size, (255, 255, 255))
            background.paste(image, mask=image.getchannel('A'))
            image = background
        elif image.mode != 'RGB':
            image = image.convert('RGB')
        out = io.BytesIO()
        image.save(out, format='JPEG', quality=92)
        return out.getvalue()

    def _upload_pictures(self):
        """Sube las imágenes del producto a ML (una vez por asistente): ids de imagen."""
        self.ensure_one()
        if self.picture_ids_json:
            return json.loads(self.picture_ids_json)
        connection = self.connection_id
        token = connection._mercadolibre_token()
        ids = []
        for name, data in self._images():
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
            ids.append(response.json().get('id'))
        if not ids:
            raise UserError(_('El producto no tiene imágenes: Mercado Libre exige al menos una.'))
        self.picture_ids_json = json.dumps(ids)
        return ids

    def _payload(self):
        self.ensure_one()
        if not self.category_id:
            raise UserError(_('Elija la categoría de Mercado Libre.'))
        if not self.title:
            raise UserError(_('Escriba el título.'))
        if len(self.title) > TITLE_MAX:
            raise UserError(_('El título tiene %s caracteres; el máximo es %s.', len(self.title), TITLE_MAX))
        if self.price <= 0:
            raise UserError(_('El precio debe ser mayor que cero.'))
        if self.available_quantity < 1:
            raise UserError(_('Sin stock en la ubicación de la conexión: Mercado Libre exige al menos 1 unidad.'))
        missing = self.attribute_ids.filtered(lambda line: line.required and not line.value_id and not line.value_name)
        if missing:
            raise UserError(_('Faltan atributos obligatorios: %s', ', '.join(missing.mapped('name'))))
        attributes = []
        package = {}
        for attr_id, (fname, unit) in PACKAGE_ATTRIBUTES.items():
            if self[fname] > 0:
                package[attr_id] = '%s %s' % (('%.1f' % self[fname]).rstrip('0').rstrip('.'), unit)
        attributes += [{'id': attr_id, 'value_name': value} for attr_id, value in package.items()]
        for line in self.attribute_ids.filtered(lambda line: line.attr_id not in package):
            if line.value_id and (not line.value_name or line.value_name == line.value_id.name):
                attributes.append({'id': line.attr_id, 'value_id': line.value_id.ml_id})
            elif line.value_name:
                attributes.append({'id': line.attr_id, 'value_name': line.value_name.strip()})
        price = self.price
        if self.currency_code in self.connection_id._MERCADOLIBRE_ZERO_DECIMALS:
            price = int(round(price))
        payload = {
            'category_id': self.category_id,
            'price': price,
            'currency_id': self.currency_code,
            'available_quantity': self.available_quantity,
            'buying_mode': 'buy_it_now',
            'listing_type_id': self.listing_type_id,
            'condition': self.condition,
            'shipping': self._shipping_payload(),
            'pictures': [{'id': pid} for pid in self._upload_pictures()],
            'attributes': attributes,
        }
        payload['family_name' if self.use_family_name else 'title'] = self.title
        return payload

    def _send_item(self, path, payload):
        """POST de un ítem ('/items/validate' o '/items'): la respuesta, o MercadoLibreError con cada causa y su
        tipo (error/warning) y código, para distinguir lo que bloquea de lo que solo avisa."""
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

    def _validate(self, payload):
        """POST /items/validate: no crea nada."""
        self._send_with_family_name('/items/validate', payload)
        return payload

    def _shipping_diagnostic(self, error):
        """Ante un error de envío: los modos de envío de la cuenta y el envío de una publicación ya vinculada."""
        text = str(error)
        if not any(word in text for word in ('me1', 'me2', 'shipping', 'dimension')):
            return ''
        connection, lines = self.connection_id, []
        try:
            client = self._client()
            prefs = client._call('GET', '/users/%s/shipping_preferences' % int(connection.mercadolibre_user_id)) or {}
            lines.append(_('Modos de envío de la cuenta: %s', ', '.join(prefs.get('modes') or []) or '-'))
            lines.append(_('Envío enviado: %s', json.dumps(self._shipping_payload())))
            params = {'category_id': self.category_id, 'item_price': self.price}
            if self._dimensions():
                params['dimensions'] = self._dimensions()
            try:
                modes = client._call('GET', '/users/%s/shipping_modes' % int(connection.mercadolibre_user_id),
                                     params=params) or []
                lines.append(_('Modos que ML permite para esta categoría/medidas/precio: %s', ', '.join(
                    '%s%s' % (m.get('mode'), ' (%s)' % ', '.join(sorted(m.get('shipping_attributes') or {}))
                              if m.get('shipping_attributes') else '') for m in modes) or '-'))
            except MercadoLibreError as modes_error:
                lines.append(_('Modos por categoría no disponibles: %s', modes_error))
            link = self.env['ucc.record.link'].sudo().search(
                [('connection_id', '=', connection.id), ('model', '=', 'product.product')], limit=1)
            if link:
                item_id = link.external_id.partition(':')[0]
                item = client.get_item(item_id)
                shipping = item.get('shipping') or {}
                package = {a.get('id'): a.get('value_name') for a in item.get('attributes') or []
                           if (a.get('id') or '').startswith('SELLER_PACKAGE')}
                lines.append(_('Publicación vinculada %(item)s: modo %(mode)s, logística %(logistic)s, envío gratis '
                               '%(free)s, dimensiones %(dims)s, paquete %(pkg)s', item=item_id,
                               mode=shipping.get('mode'), logistic=shipping.get('logistic_type'),
                               free=shipping.get('free_shipping'), dims=shipping.get('dimensions'),
                               pkg=package or '-'))
        except Exception as diag_error:  # solo informativo: nunca tapa el error original
            lines.append(_('Diagnóstico de envío no disponible: %s', diag_error))
        return '\n\n' + '\n'.join(lines)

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

    def action_validate(self):
        self.ensure_one()
        try:
            self._validate(self._payload())
        except (MercadoLibreError, UserError) as error:
            self.write({'result': _('Mercado Libre la rechazaría:\n%s', error) + self._shipping_diagnostic(error),
                        'result_ok': False})
        else:
            self.write({'result': _('Validación correcta: Mercado Libre aceptaría esta publicación.'),
                        'result_ok': True})
        return self._reopen()

    def action_publish(self):
        self.ensure_one()
        connection, product = self.connection_id, self.product_id
        if connection._external_id_for(product):
            raise UserError(_('Este producto ya está vinculado a %s.', connection._external_id_for(product)))
        client = self._client()
        try:
            # Sin /items/validate previo: con vendedores User Products la validación responde
            # 'User has not mode me1' aunque el envío sea me2. Si ML rechaza el POST no se crea nada.
            item = self._send_with_family_name('/items', self._payload())
        except MercadoLibreError as error:
            self.write({'result': _('Mercado Libre rechazó la publicación:\n%s', error) + self._shipping_diagnostic(error),
                        'result_ok': False})
            return self._reopen()
        item_id = item.get('id')
        if not item_id:
            raise UserError(_('Mercado Libre no devolvió el ID de la publicación: %s', item))
        connection._bind(product, item_id)
        notes = []
        if self.description:
            try:
                client._call('POST', '/items/%s/description' % item_id, json={'plain_text': self.description})
            except MercadoLibreError as error:
                notes.append(_('La descripción no se pudo agregar: %s', error))
        permalink = item.get('permalink') or ''
        body = _('Publicado en Mercado Libre (%(conn)s): %(item)s, %(status)s. %(link)s', conn=connection.name,
                 item=item_id, status=item.get('status') or '', link=permalink)
        self.product_tmpl_id.message_post(body='\n'.join([body] + notes))
        _logger.info('Producto %s publicado en Mercado Libre: %s', product.display_name, item_id)
        message = _('Publicado: %s (%s).', item_id, item.get('status') or '')
        if notes:
            message += ' ' + ' '.join(notes)
        # display_notification pone cada enlace en un %s del mensaje.
        message = message.replace('%', '%%') + (' %s' if permalink else '')
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Mercado Libre'),
                'message': message,
                'type': 'warning' if notes else 'success',
                'sticky': bool(notes),
                'links': [{'label': _('Ver publicación'), 'url': permalink}] if permalink else [],
                'next': {'type': 'ir.actions.act_window_close'},
            },
        }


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
        for line in self.filtered(lambda l: l.value_name and l.value_ids):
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
