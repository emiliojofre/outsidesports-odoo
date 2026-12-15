{
    'name': 'Universal Commerce Connector',
    'version': '19.0.1.5.0',
    'summary': 'Reusable core for GeekoDev e-commerce connectors: sync engine, field mapping, job queue',
    'category': 'Sales/Sales',
    'author': 'GeekoDev',
    'website': 'https://geekodev.com',
    'license': 'OPL-1',
    # First image is the Apps Store cover (the 'loempia_app_cover' box); the rest are screenshots.
    'images': ['static/description/banner.png'],
    'live_test_url': 'https://demo.geekodev.com/web/demo_login?redirect=/odoo/action-ucc_base.ucc_dashboard_client',
    # Free reusable core; the paid channel adapters (ucc_woocommerce, ...) depend on it.
    'depends': ['sale_management', 'stock', 'account'],
    'data': [
        'security/ucc_security.xml',
        'security/ir.model.access.csv',
        'data/ucc_cron.xml',
        'views/ucc_connection_views.xml',
        'views/ucc_record_link_views.xml',
        'views/ucc_job_views.xml',
        'views/product_views.xml',
    ],
    'assets': {
        'web.assets_backend': [
            'ucc_base/static/src/css/dashboard.css',
            'ucc_base/static/src/dashboard/dashboard.css',
            'ucc_base/static/src/dashboard/dashboard.js',
            'ucc_base/static/src/dashboard/dashboard.xml',
        ],
    },
    'installable': True,
    'application': False,
}
