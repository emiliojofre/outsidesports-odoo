import csv
import io
import unicodedata

from odoo import http
from odoo.fields import Command
from odoo.http import content_disposition, request

from odoo.addons.portal.controllers.portal import CustomerPortal


class ConsignmentPortal(CustomerPortal):

    def _prepare_portal_layout_values(self):
        values = super()._prepare_portal_layout_values()
        partner = request.env.user.partner_id
        values['consignment_location_count'] = len(
            request.env['stock.location']._get_portal_consignment_locations(partner))
        return values

    @staticmethod
    def _consignment_parse_qty(value):
        """Cantidad ingresada por el cliente: None si viene vacía o inválida."""
        value = (value or '').strip().replace(',', '.')
        if not value:
            return None
        try:
            qty = float(value)
        except ValueError:
            return None
        return qty if qty >= 0 else None

    def _consignment_locations(self):
        partner = request.env.user.partner_id
        return request.env['stock.location']._get_portal_consignment_locations(partner)

    def _render_consignment(self, locations, saved_count=None, error=None,
                            error_location=None, posted=None, error_details=None,
                            csv_summary=None):
        values = self._prepare_portal_layout_values()
        values.update({
            'page_name': 'consignment',
            'consignment_data': [{
                'location': location,
                'stock': location._get_consignment_stock(),
                'last_count': location.consignment_last_count_id,
            } for location in locations],
            'saved_count': saved_count,
            'error': error,
            'error_location': error_location,
            'posted': posted or {},
            'error_details': error_details or [],
            'csv_summary': csv_summary,
        })
        return request.render('outside_consignment.portal_my_consignment', values)

    @http.route(['/my/consignment'], type='http', auth='user', website=True)
    def portal_my_consignment(self, saved=None, zero=None, added=None, **kw):
        locations = self._consignment_locations()
        saved_count = None
        if saved and saved.isdigit():
            saved_count = request.env['stock.consignment.count'].sudo().search([
                ('id', '=', int(saved)), ('location_id', 'in', locations.ids)])
        csv_summary = None
        if saved_count and saved_count.source == 'csv' and str(zero).isdigit() and str(added).isdigit():
            csv_summary = {'zero': int(zero), 'added': int(added)}
        return self._render_consignment(
            locations, saved_count=saved_count, csv_summary=csv_summary)

    @http.route(['/my/consignment/submit'], type='http', auth='user', website=True,
                methods=['POST'])
    def portal_my_consignment_submit(self, location_id=None, note=None, **post):
        locations = self._consignment_locations()
        location = locations.filtered(lambda l: str(l.id) == str(location_id))
        if not location:
            return request.redirect('/my/consignment')

        stock = location._get_consignment_stock()
        lines = []
        missing = False
        invalid = []
        for product, qty_system in stock.items():
            qty_counted = self._consignment_parse_qty(post.get(f'qty_{product.id}'))
            if qty_counted is None:
                missing = True
                continue
            if not self._consignment_qty_ok(qty_counted):
                invalid.append(request.env._(
                    '%(ref)s: la cantidad "%(qty)s" debe ser un número entero entre 0 y %(max)s.',
                    ref=product.default_code or product.display_name,
                    qty=post.get(f'qty_{product.id}'),
                    max=f'{self._CONSIGNMENT_MAX_QTY:,}'.replace(',', '.')))
                continue
            lines.append((0, 0, {
                'product_id': product.id,
                'qty_system': qty_system,
                'qty_counted': qty_counted,
            }))
        if invalid:
            return self._render_consignment(
                locations, error='invalid', error_location=location,
                posted=dict(post, note=note or ''), error_details=invalid)
        if missing or not lines:
            return self._render_consignment(
                locations, error='missing' if missing else 'empty',
                error_location=location, posted=dict(post, note=note or ''))

        count = self._consignment_create_count(location, lines, note, 'form')
        return request.redirect(f'/my/consignment?saved={count.id}')

    def _consignment_create_count(self, location, lines, note, source, extra_message=None):
        partner = request.env.user.partner_id
        count = request.env['stock.consignment.count'].sudo().create({
            'location_id': location.id,
            'partner_id': partner.id,
            'user_id': request.env.user.id,
            'note': (note or '').strip() or False,
            'source': source,
            'line_ids': lines,
        })
        body = request.env._('Conteo ingresado desde el portal por %s.', partner.name)
        if extra_message:
            body = f'{body} {extra_message}'
        count.message_post(body=body, author_id=partner.id)
        return count

    # ------------------------------------------------------------------
    # Conteo por archivo CSV: referencia interna, cantidad
    # ------------------------------------------------------------------

    _CONSIGNMENT_CSV_MAX_SIZE = 2 * 1024 * 1024
    _CONSIGNMENT_MAX_QTY = 10000
    _CONSIGNMENT_MAX_ERRORS = 20
    _CONSIGNMENT_REF_HEADERS = {
        'referenciainterna', 'referencia', 'ref', 'codigo', 'cod', 'codigointerno',
        'codigoproducto', 'sku', 'defaultcode',
    }
    _CONSIGNMENT_QTY_HEADERS = {
        'cantidad', 'cant', 'conteo', 'conteoactual', 'qty', 'quantity', 'unidades',
    }

    def _consignment_read_csv(self, csv_file):
        """Lee el CSV y devuelve ({referencia: cantidad}, [errores])."""
        _ = request.env._
        data = csv_file.read() if csv_file else b''
        if not data:
            return {}, [_('Selecciona un archivo CSV con el conteo.')]
        if len(data) > self._CONSIGNMENT_CSV_MAX_SIZE:
            return {}, [_('El archivo es demasiado grande (máximo 2 MB).')]
        for encoding in ('utf-8-sig', 'cp1252', 'latin-1'):
            try:
                text = data.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        sample = text[:4096]
        try:
            delimiter = csv.Sniffer().sniff(sample, delimiters=';,\t').delimiter
        except csv.Error:
            delimiter = ';' if ';' in sample else ','

        rows = []
        for number, row in enumerate(csv.reader(io.StringIO(text), delimiter=delimiter), 1):
            cells = [cell.strip() for cell in row]
            while cells and not cells[-1]:
                cells.pop()  # columnas vacías al final (Excel)
            if cells:
                rows.append((number, cells))
        if not rows:
            return {}, [_('El archivo no tiene líneas con referencia y cantidad.')]

        ref_col, qty_col, has_header, error = self._consignment_csv_columns(rows)
        if error:
            return {}, [error]
        if has_header:
            rows = rows[1:]

        quantities, errors = {}, []
        for number, cells in rows:
            reference = cells[ref_col] if ref_col < len(cells) else ''
            raw_qty = cells[qty_col] if qty_col < len(cells) else ''
            if not reference:
                errors.append(_('Línea %s: falta la referencia interna.', number))
                continue
            qty = self._consignment_parse_qty(raw_qty)
            if qty is None or not self._consignment_qty_ok(qty):
                errors.append(self._consignment_qty_error(number, reference, raw_qty, qty))
                continue
            quantities[reference] = quantities.get(reference, 0) + qty
        if not quantities and not errors:
            errors.append(_('El archivo no tiene líneas con referencia y cantidad.'))
        if len(errors) > self._CONSIGNMENT_MAX_ERRORS:
            extra = len(errors) - self._CONSIGNMENT_MAX_ERRORS
            errors = errors[:self._CONSIGNMENT_MAX_ERRORS] + [
                _('… y %s errores más.', extra)]
        return quantities, errors

    @staticmethod
    def _consignment_header_key(value):
        """Encabezado normalizado: minúsculas, sin tildes, espacios ni guiones."""
        value = unicodedata.normalize('NFKD', value or '')
        value = ''.join(c for c in value if not unicodedata.combining(c)).lower()
        return ''.join(c for c in value if c.isalnum())

    def _consignment_csv_columns(self, rows):
        """Ubica las columnas de referencia y cantidad.

        Devuelve (col. referencia, col. cantidad, tiene encabezado, error).
        Con dos columnas se mantiene el formato de la plantilla
        (referencia, cantidad). Con más columnas la cantidad solo se toma de
        una columna cuyo encabezado lo diga, para no confundirla con otras
        columnas numéricas (p. ej. el código de barras)."""
        _ = request.env._
        width = max(len(cells) for _number, cells in rows)
        first = rows[0][1]
        keys = [self._consignment_header_key(cell) for cell in first]
        ref_cols = [i for i, key in enumerate(keys) if key in self._CONSIGNMENT_REF_HEADERS]
        qty_cols = [i for i, key in enumerate(keys) if key in self._CONSIGNMENT_QTY_HEADERS]
        has_header = bool(ref_cols or qty_cols) or (
            len(first) >= 2 and self._consignment_parse_qty(first[1]) is None)

        if width < 2:
            return 0, 1, has_header, _(
                'El archivo debe tener dos columnas: referencia interna y cantidad.')
        if len(qty_cols) > 1 or len(ref_cols) > 1:
            return 0, 1, has_header, _(
                'El encabezado tiene más de una columna de referencia o de cantidad (%s). '
                'Deja una sola de cada una.', ', '.join(first))
        if width == 2 and not qty_cols:
            return 0, 1, has_header, None
        if not qty_cols:
            return 0, 1, has_header, _(
                'El archivo tiene %s columnas y no pudimos identificar cuál es la cantidad. '
                'Usa la plantilla o deja solo dos columnas: referencia interna y cantidad '
                '(si mantienes más columnas, la de cantidad debe llamarse "cantidad").', width)
        qty_col = qty_cols[0]
        ref_col = ref_cols[0] if ref_cols else (0 if qty_col != 0 else 1)
        if width > 2 and not ref_cols:
            return ref_col, qty_col, has_header, _(
                'El archivo tiene %s columnas y no pudimos identificar cuál es la referencia '
                'interna. Usa la plantilla o deja solo dos columnas: referencia interna y '
                'cantidad (si mantienes más columnas, la de referencia debe llamarse '
                '"referencia").', width)
        return ref_col, qty_col, has_header, None

    def _consignment_qty_ok(self, qty):
        return qty == int(qty) and qty <= self._CONSIGNMENT_MAX_QTY

    def _consignment_qty_error(self, number, reference, raw_qty, qty):
        _ = request.env._
        message = _('Línea %(line)s: la cantidad "%(qty)s" de %(ref)s no es válida; debe ser '
                    'un número entero entre 0 y %(max)s.',
                    line=number, qty=raw_qty, ref=reference,
                    max=f'{self._CONSIGNMENT_MAX_QTY:,}'.replace(',', '.'))
        if qty is not None and qty > self._CONSIGNMENT_MAX_QTY and len(raw_qty) >= 8:
            message += ' ' + _('¿Es un código de barras?')
        return message

    def _consignment_csv_lines(self, location, quantities):
        """Líneas del conteo a partir del CSV: los productos en consignación que
        no vienen en el archivo se cuentan en 0 y las referencias que no están
        en la ubicación se agregan con stock 0. Devuelve (líneas, errores,
        n° completados con 0, n° agregados)."""
        _ = request.env._
        quantities = dict(quantities)
        lines, errors = [], []
        zero_filled = 0
        for product, qty_system in location._get_consignment_stock().items():
            code = product.default_code
            if code and code in quantities:
                qty_counted = quantities.pop(code)
            else:
                qty_counted = 0
                zero_filled += 1
            lines.append(Command.create({
                'product_id': product.id,
                'qty_system': qty_system,
                'qty_counted': qty_counted,
            }))

        added = 0
        if quantities:
            products = request.env['product.product'].sudo().search(
                [('default_code', 'in', list(quantities))])
            by_code = {}
            for product in products:
                by_code.setdefault(product.default_code, products.browse())
                by_code[product.default_code] |= product
            for code, qty in quantities.items():
                matches = by_code.get(code)
                if not matches:
                    errors.append(_('La referencia %s no existe en nuestro catálogo.', code))
                elif len(matches) > 1:
                    errors.append(_('La referencia %s corresponde a más de un producto: '
                                    'escríbenos para revisarla.', code))
                else:
                    lines.append(Command.create({
                        'product_id': matches.id,
                        'qty_system': 0,
                        'qty_counted': qty,
                    }))
                    added += 1
        return lines, errors, zero_filled, added

    @http.route(['/my/consignment/upload'], type='http', auth='user', website=True,
                methods=['POST'])
    def portal_my_consignment_upload(self, location_id=None, csv_file=None, note=None, **post):
        locations = self._consignment_locations()
        location = locations.filtered(lambda l: str(l.id) == str(location_id))
        if not location:
            return request.redirect('/my/consignment')

        quantities, errors = self._consignment_read_csv(csv_file)
        if not errors:
            lines, errors, zero_filled, added = self._consignment_csv_lines(location, quantities)
        if errors:
            return self._render_consignment(
                locations, error='csv', error_location=location, error_details=errors)

        summary = request.env._(
            'Archivo CSV: %(read)s referencias leídas, %(zero)s productos completados con 0 '
            'y %(added)s productos agregados que no estaban en la ubicación.',
            read=len(quantities), zero=zero_filled, added=added)
        count = self._consignment_create_count(
            location, lines, note, 'csv', extra_message=summary)
        return request.redirect(
            f'/my/consignment?saved={count.id}&zero={zero_filled}&added={added}')

    @http.route(['/my/consignment/template/<int:location_id>'], type='http', auth='user',
                website=True)
    def portal_my_consignment_template(self, location_id, **kw):
        """Plantilla CSV con las referencias en consignación y la cantidad
        vacía, separada por punto y coma (lo que abre bien Excel en Chile)."""
        locations = self._consignment_locations()
        location = locations.filtered(lambda l: l.id == location_id)
        if not location:
            return request.redirect('/my/consignment')
        buffer = io.StringIO()
        writer = csv.writer(buffer, delimiter=';')
        writer.writerow(['referencia_interna', 'cantidad'])
        for product in location._get_consignment_stock():
            if product.default_code:
                writer.writerow([product.default_code, ''])
        content = buffer.getvalue().encode('utf-8-sig')
        filename = f'conteo_{location.name}.csv'.replace(' ', '_')
        return request.make_response(content, headers=[
            ('Content-Type', 'text/csv; charset=utf-8'),
            ('Content-Length', len(content)),
            ('Content-Disposition', content_disposition(filename)),
        ])
