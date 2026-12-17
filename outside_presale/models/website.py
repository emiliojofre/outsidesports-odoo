from odoo import SUPERUSER_ID, api, fields, models
from odoo.http import request

PRESALE_SESSION_KEY = 'outside_presale_cart_id'
CART_SESSION_KEY = 'sale_order_id'


class Website(models.Model):
    _inherit = 'website'

    presale_enabled = fields.Boolean(
        string='Venta en verde',
        help='Ofrece en preventa (ribbon VENTA EN VERDE, carrito verde por marca) los '
             'productos de las compras marcadas como "Venta en verde".')

    # ------------------------------------------------------------------
    # Disponibilidad en verde
    # ------------------------------------------------------------------

    @api.model
    def _presale_stock_data(self):
        """{product_id: {'remaining', 'date', 'brand'}} de las compras en venta en verde.

        Se guarda en la petición: la tienda lo consulta por cada producto del listado.
        """
        cached = getattr(request, '_outside_presale_data', None) if request else None
        if cached is not None:
            return cached
        PurchaseLine = self.env['purchase.order.line'].sudo()
        data = {}
        for line in PurchaseLine.search(PurchaseLine._presale_active_domain()):
            brand = line.product_id.product_brand_id
            if not brand or line.qty_received > 0:
                continue
            info = data.setdefault(line.product_id.id, {
                'qty': 0.0, 'sold': 0.0, 'date': False, 'brand': brand,
            })
            info['qty'] += line.product_qty
            info['sold'] += line.presale_sold_qty
            date = line.order_id.presale_date
            if date and (not info['date'] or date < info['date']):
                info['date'] = date
        for info in data.values():
            info['remaining'] = max(info['qty'] - info['sold'], 0.0)
        if request:
            request._outside_presale_data = data
        return data

    @api.model
    def _presale_remaining_qty(self, product):
        info = self._presale_stock_data().get(product.id)
        return info['remaining'] if info else 0.0

    def _presale_info(self, product):
        """Datos de venta en verde del producto en este sitio, o None."""
        self.ensure_one()
        if not self.presale_enabled or not product:
            return None
        info = self._presale_stock_data().get(product.id)
        return info if info and info['remaining'] > 0 else None

    def _presale_real_qty(self, product):
        """Stock normal de la tienda (sin sumar la venta en verde)."""
        return self.with_context(presale_skip=True)._get_product_available_qty(product.sudo())

    def _presale_is_green(self, product):
        """Se muestra como VENTA EN VERDE: tiene cupo en verde y ya no hay stock normal."""
        return bool(self._presale_info(product)) and self._presale_real_qty(product) <= 0

    def _get_product_available_qty(self, product, **kwargs):
        qty = super()._get_product_available_qty(product, **kwargs)
        if self.env.context.get('presale_skip') or not self.presale_enabled:
            return qty
        info = self._presale_info(product)
        if info:
            qty = max(qty, 0.0) + info['remaining']
        return qty

    # ------------------------------------------------------------------
    # Carritos
    # ------------------------------------------------------------------

    def _presale_partner(self):
        user = self.env.user
        if not self.presale_enabled or not user or user._is_public():
            return self.env['res.partner']
        return user.partner_id

    def _presale_carts(self):
        partner = self._presale_partner()
        if not partner:
            return self.env['sale.order'].sudo()
        return self.env['sale.order'].sudo().search([
            ('partner_id', '=', partner.id),
            ('website_id', '=', self.id),
            ('state', '=', 'draft'),
            ('presale_brand_id', '!=', False),
        ], order='id')

    def _presale_search_regular_cart(self):
        partner = self.env.user.partner_id
        if self.env.user._is_public():
            return self.env['sale.order'].sudo()
        return self.env['sale.order'].sudo().search([
            ('partner_id', '=', partner.id),
            ('website_id', '=', self.id),
            ('state', '=', 'draft'),
            ('presale_brand_id', '=', False),
        ], limit=1, order='id desc')

    def _presale_regular_cart(self):
        cart = request.cart
        if cart and not cart.presale_brand_id:
            return cart
        return self._presale_search_regular_cart()

    def _presale_get_or_create_cart(self, brand):
        cart = self._presale_carts().filtered(lambda o: o.presale_brand_id == brand)[:1]
        if cart:
            return cart
        partner = self.env.user.partner_id
        vals = self._prepare_sale_order_values(partner)
        vals['presale_brand_id'] = brand.id
        cart = self.env['sale.order'].with_user(SUPERUSER_ID).with_company(self.company_id).create(vals)
        return cart.with_user(self.env.user).sudo()

    def _presale_activate(self, order):
        """El carrito verde pasa a ser el carrito de la sesión (para cerrarlo)."""
        request.session[CART_SESSION_KEY] = order.id
        request.session[PRESALE_SESSION_KEY] = order.id
        request.session['website_sale_cart_quantity'] = order.cart_quantity
        request.cart = order

    def _presale_deactivate(self):
        request.session.pop(PRESALE_SESSION_KEY, None)
        regular = self._presale_search_regular_cart()
        request.session[CART_SESSION_KEY] = regular.id
        request.session['website_sale_cart_quantity'] = regular.cart_quantity
        request.cart = regular

    def _get_and_cache_current_cart(self):
        order = super()._get_and_cache_current_cart()
        if not self.presale_enabled or not request:
            return order
        presale_id = request.session.get(PRESALE_SESSION_KEY)
        if order and order.presale_brand_id and order.id != presale_id:
            # Un carrito verde solo es "el carrito" si el cliente lo eligió.
            regular = self._presale_search_regular_cart()
            request.session[CART_SESSION_KEY] = regular.id
            request.session['website_sale_cart_quantity'] = regular.cart_quantity
            if presale_id:
                request.session.pop(PRESALE_SESSION_KEY, None)
            return regular
        if presale_id and order.id != presale_id:
            request.session.pop(PRESALE_SESSION_KEY, None)
            if not order:
                # Se cerró el carrito verde: se retoma el carrito normal.
                order = self._presale_search_regular_cart()
                request.session[CART_SESSION_KEY] = order.id
                request.session['website_sale_cart_quantity'] = order.cart_quantity
        return order

    def _presale_is_active(self):
        return bool(self.presale_enabled and request and request.session.get(PRESALE_SESSION_KEY))

    def _presale_regular_cart_qty(self):
        return int(self._presale_regular_cart().cart_quantity or 0)

    def _presale_header_carts(self):
        """Datos de los carritos verdes del cliente para el encabezado."""
        res = []
        for order in self._presale_carts():
            res.append({
                'id': order.id,
                'qty': int(order.cart_quantity or 0),
                'brand': order.presale_brand_id.name,
                'date': order.presale_date and order.presale_date.strftime('%d/%m/%Y') or '',
                'url': '/shop/verde/%s' % order.id,
                'active': request.session.get(PRESALE_SESSION_KEY) == order.id,
            })
        return [r for r in res if r['qty'] or r['active']]
