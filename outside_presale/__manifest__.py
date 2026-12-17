{
    'name': 'Outside Sports - Venta en verde (preventa B2B)',
    'version': '19.0.1.0.1',
    'category': 'Website/eCommerce',
    'summary': 'Preventa de compras en tránsito: ribbon VENTA EN VERDE y un carrito verde por marca',
    'description': """
Venta en verde (preventa)
=========================
* En la orden de compra (confirmada) se activa la "Venta en verde" y se indica la
  fecha estimada de entrega.
* En los sitios con la opción activada (B2B), los productos de esas compras se
  siguen vendiendo con su stock normal mientras haya; al agotarse aparecen con
  el ribbon VENTA EN VERDE y se pueden comprar hasta la cantidad de la compra
  (menos lo ya vendido en verde).
* Lo que se compra en verde va a un carrito aparte (verde), uno por marca,
  porque cada marca puede tener otra fecha de entrega. Se cierra con el mismo
  checkout del B2B; el pedido queda confirmado con la fecha comprometida.
    """,
    'author': 'Outside Sports',
    'license': 'LGPL-3',
    'depends': ['website_sale_stock', 'purchase_stock', 'website_product_brands'],
    'data': [
        'data/product_ribbon_data.xml',
        'views/purchase_order_views.xml',
        'views/sale_order_views.xml',
        'views/website_views.xml',
        'views/templates.xml',
    ],
    'assets': {
        'web.assets_frontend': [
            'outside_presale/static/src/scss/presale.scss',
            'outside_presale/static/src/js/presale_cart.js',
        ],
    },
    'post_init_hook': 'post_init_hook',
    'installable': True,
}
