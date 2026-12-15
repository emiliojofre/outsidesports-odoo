{
    'name': 'Outside Sports: publicar productos en Mercado Libre',
    'version': '19.0.1.1.0',
    'summary': 'Crea las publicaciones de Mercado Libre de un producto (una por variante) y las deja vinculadas',
    'category': 'Sales/Sales',
    'author': 'Outside Sports',
    'license': 'LGPL-3',
    'depends': ['ucc_mercadolibre', 'website_sale'],
    'data': [
        'security/ir.model.access.csv',
        'wizard/ml_publish_views.xml',
        'views/product_template_views.xml',
    ],
    'installable': True,
    'application': False,
}
