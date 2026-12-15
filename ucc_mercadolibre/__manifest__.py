{
    'name': 'Odoo Mercado Libre Connector',
    'version': '19.0.1.1.0',
    'summary': 'Link Odoo products to Mercado Libre listings, push stock and prices, import orders, confirm shipments',
    'category': 'Sales/Sales',
    'author': 'GeekoDev',
    'website': 'https://geekodev.com',
    'license': 'OPL-1',
    # First image is the Apps Store cover (the 'loempia_app_cover' box); the rest are screenshots.
    'images': ['static/description/hero.png'],
    'live_test_url': 'https://demo.geekodev.com/web/demo_login?redirect=/odoo/action-ucc_base.ucc_dashboard_client',
    # Launch price; raise to 299.0 when the launch ends.
    'price': 199.0,
    'currency': 'EUR',
    # 'delivery' brings carrier_tracking_ref on stock.picking for the shipment push; 'sale_stock' the delivery
    # creation that Full orders skip.
    'depends': ['ucc_base', 'delivery', 'sale_stock'],
    'data': [
        'security/ir.model.access.csv',
        'data/ucc_mercadolibre_cron.xml',
        'views/ucc_connection_views.xml',
        'views/stock_picking_views.xml',
        'wizard/ucc_mercadolibre_setup_views.xml',
    ],
    'installable': True,
    'application': True,
}
