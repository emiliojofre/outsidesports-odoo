{
    'name': 'Outside B2B Landing',
    'summary': 'Portada pública del B2B con login, registro de clientes, marcas y recién llegados',
    'description': """
Portada pública para los sitios con "B2B: require login" (addval_website_b2b_login).

* Los visitantes sin sesión ven en "/" una portada propia: presentación,
  botón "Solicita tu registro AQUÍ", login a la derecha, grilla de marcas y
  "Recién llegados" (3 productos al azar, con stock y sin precio, de cada
  uno de los 4 últimos embarques recibidos).
* Quien ya inició sesión sigue viendo la portada normal del sitio.
* /registro-b2b: formulario de solicitud de cuenta con la copia del e-RUT (PDF).
  Cada envío crea una oportunidad en el CRM (equipo por defecto del sitio,
  etiqueta "Registro B2B") con los archivos adjuntos. Las cuentas se siguen
  creando solo por invitación.
* Con cada solicitud se crea además el contacto de la empresa (datos del SII vía
  "Actualizar Datos SII", dirección del e-RUT, comuna y región del formulario,
  IVA afecto 1a categoría, plazo Crédito, tarifa Distribuidores (con oferta),
  Alas Express de la región, sitio B2B, persona de contacto y e-RUT adjunto) y
  se asigna a la oportunidad.
* Quedan públicas, además, las páginas de condiciones y políticas que se
  enlazan desde el pie de página.
""",
    'version': '19.0.1.1.5',
    'category': 'Website/Website',
    'author': 'Outside Sports',
    'license': 'LGPL-3',
    'depends': [
        'website_sale',
        'website_crm',
        'purchase_stock',
        'addval_website_b2b_login',
        'website_product_brands',
    ],
    'data': [
        'data/crm_tag.xml',
        'views/templates.xml',
    ],
    'assets': {
        'web.assets_frontend': [
            'outside_b2b_landing/static/src/scss/landing.scss',
        ],
    },
    'installable': True,
    'application': False,
}
