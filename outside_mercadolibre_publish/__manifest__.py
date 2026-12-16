{
    'name': 'Outside Sports: publicar productos en Mercado Libre',
    'version': '19.0.2.0.1',
    'summary': 'Crea las publicaciones de Mercado Libre de un producto (una por variante) o de muchos a la vez (Exportación de productos) y las deja vinculadas',
    'category': 'Sales/Sales',
    'author': 'Outside Sports',
    'license': 'LGPL-3',
    'depends': ['ucc_mercadolibre', 'website_sale', 'website_product_brands'],
    'data': [
        'security/ir.model.access.csv',
        'data/ml_export_cron.xml',
        'wizard/ml_publish_views.xml',
        'wizard/ml_batch_views.xml',
        'views/product_template_views.xml',
        'views/product_export_views.xml',
    ],
    'installable': True,
    'application': False,
}
