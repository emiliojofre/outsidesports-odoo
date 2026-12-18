{
    'name': 'Outside Sports - Gestión de consignaciones',
    'version': '19.0.1.3.1',
    'category': 'Inventory/Inventory',
    'summary': 'Ubicaciones de consignación por cliente y conteos desde el portal B2B',
    'description': """
Gestión de consignaciones
=========================
* Campo "Contacto responsable" en las ubicaciones de inventario.
* Inventario > Operaciones > Gestión de consignaciones: kanban con las
  ubicaciones de consignación de los clientes, su stock actual y el último
  conteo ingresado, y botón "Generar movimientos": presupuesto con lo vendido
  (despacho desde la ubicación del cliente) y devoluciones sin validar de lo
  contado de más, desde la última venta de consignación del producto.
* Portal (Mi cuenta): el cliente ve los productos que tiene en consignación
  e ingresa el conteo actual después de un periodo de venta, a mano o
  subiendo un CSV (referencia interna, cantidad).
    """,
    'author': 'Outside Sports',
    'license': 'LGPL-3',
    'depends': ['stock', 'sale_stock', 'portal', 'website'],
    'data': [
        'security/ir.model.access.csv',
        'data/ir_sequence_data.xml',
        'views/stock_consignment_count_views.xml',
        'views/stock_location_views.xml',
        'views/sale_order_views.xml',
        'views/portal_templates.xml',
    ],
    'installable': True,
    'application': False,
}
