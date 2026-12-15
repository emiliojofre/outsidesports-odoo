{
    'name': 'Outside Sports: publicar productos en Mercado Libre',
    'version': '19.0.1.0.1',
    'summary': 'Crea la publicación de Mercado Libre de un producto sin variantes y la deja vinculada',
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
