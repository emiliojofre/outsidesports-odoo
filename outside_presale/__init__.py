from . import models
from . import controllers


def post_init_hook(env):
    # Activa la venta en verde en el sitio B2B.
    b2b = env['website'].search([('domain', 'ilike', 'b2b')], limit=1) or env['website'].browse(2).exists()
    b2b.presale_enabled = True
