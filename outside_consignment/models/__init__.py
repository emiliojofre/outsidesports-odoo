# Orden importante: la vista SQL (stock_consignment_report) se crea en su
# init() y necesita las tablas de conteos y la columna consignment_partner_id.
from . import sale_order
from . import stock_consignment_count
from . import stock_location
from . import stock_return_picking
from . import stock_consignment_report
