from contextlib import contextmanager

from odoo.http import request, route

from odoo.addons.website_sale.controllers.cart import Cart

from ..models.website import CART_SESSION_KEY

_SESSION_KEYS = (CART_SESSION_KEY, 'website_sale_cart_quantity')


class PresaleCart(Cart):

    @contextmanager
    def _presale_use_cart(self, order):
        """Ejecuta el agregado estándar sobre `order` sin cambiar el carrito de la sesión."""
        session = request.session
        saved = {key: session.get(key) for key in _SESSION_KEYS}
        saved_cart = request.cart
        request.cart = order
        try:
            yield
        finally:
            request.cart = saved_cart
            for key, value in saved.items():
                if value is None:
                    session.pop(key, None)
                else:
                    session[key] = value

    @route()
    def cart(self, id=None, access_token=None, revive_method='', **post):
        website = request.website
        if website.presale_enabled and post.pop('carrito', None) == 'normal':
            website._presale_deactivate()
            return request.redirect('/shop/cart')
        return super().cart(id=id, access_token=access_token, revive_method=revive_method, **post)

    @route('/shop/verde/<int:order_id>', type='http', auth='user', website=True, sitemap=False)
    def presale_cart(self, order_id, **kwargs):
        website = request.website
        order = website._presale_carts().filtered(lambda o: o.id == order_id)
        if order:
            website._presale_activate(order)
        return request.redirect('/shop/cart')

    @route()
    def add_to_cart(self, product_template_id, product_id, quantity=1.0, **kwargs):
        website = request.website
        if not website.presale_enabled or website.is_public_user():
            return super().add_to_cart(product_template_id, product_id, quantity=quantity, **kwargs)

        product = request.env['product.product'].browse(product_id).exists()
        info = website._presale_info(product)
        active = request.cart
        presale_active = bool(active and active.presale_brand_id)

        def regular_add(qty):
            if presale_active:
                with self._presale_use_cart(website._presale_search_regular_cart()):
                    return super(PresaleCart, self).add_to_cart(
                        product_template_id, product_id, quantity=qty, **kwargs)
            return super(PresaleCart, self).add_to_cart(
                product_template_id, product_id, quantity=qty, **kwargs)

        if not info:
            res = regular_add(quantity)
            return self._presale_finish(res)

        # Stock primero: lo que alcance del stock normal va al carrito normal;
        # el resto, al carrito verde de la marca.
        qty = int(quantity or 1)
        regular = website._presale_regular_cart()
        if regular:
            regular_free = regular._get_free_qty(product) - regular._get_cart_qty(product.id)
        else:
            regular_free = website._presale_real_qty(product)
        regular_qty = int(max(min(qty, regular_free), 0))
        presale_qty = qty - regular_qty

        res = regular_qty and regular_add(regular_qty)
        if presale_qty:
            presale_cart = website._presale_get_or_create_cart(info['brand'])
            with self._presale_use_cart(presale_cart):
                presale_res = super().add_to_cart(
                    product_template_id, product_id, quantity=presale_qty, **kwargs)
            added = presale_res.get('quantity') and presale_qty
            date = info['date'] and info['date'].strftime('%d/%m/%Y')
            msg = request.env._(
                'VENTA EN VERDE %(brand)s: %(qty)s unidad(es) en el carrito verde%(date)s.',
                brand=info['brand'].name, qty=presale_qty,
                date=date and request.env._(' (entrega estimada %s)', date) or '')
            if regular_qty:
                msg = request.env._(
                    '%(reg)s unidad(es) al carrito normal (stock disponible). ', reg=regular_qty) + msg
            if not added and presale_res.get('notification_info', {}).get('warning'):
                msg = presale_res['notification_info']['warning']
            notification = presale_res.setdefault('notification_info', {})
            prev_warning = notification.get('warning')
            notification['warning'] = msg if not prev_warning or added else prev_warning
            if res and res.get('notification_info', {}).get('lines'):
                notification['lines'] = res['notification_info']['lines'] + notification.get('lines', [])
            res = presale_res
        return self._presale_finish(res)

    def _presale_finish(self, res):
        website = request.website
        res['cart_quantity'] = website._presale_regular_cart_qty()
        res['presale_carts'] = website._presale_header_carts()
        return res
