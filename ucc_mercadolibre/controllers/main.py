import html
import json
import logging

from odoo import http
from odoo.http import request

from ..models.ucc_connection import NOTIFICATION_ROUTE, OAUTH_ROUTE

_logger = logging.getLogger(__name__)

# The largest notification body read (they are unsigned: a bigger one is not Mercado Libre's).
MAX_NOTIFICATION_BYTES = 8192


class MercadoLibreController(http.Controller):
    """Mercado Libre's redirect after the seller's consent, and its notifications. Thin glue over the model."""

    @http.route(OAUTH_ROUTE, type='http', auth='user', methods=['GET'])
    def oauth(self, code=None, state=None, error=None, **kwargs):
        """The consent page sends the seller back with the code and the state the connection issued."""
        connection = request.env['ucc.connection'].search(
            [('channel', '=', 'mercadolibre'), ('mercadolibre_oauth_state', '=', state or '-')], limit=1) if state else None
        if not connection:
            return request.make_response('Unknown or expired authorization request: start it again from Odoo.', status=400)
        if error or not code:
            return request.make_response('Mercado Libre did not authorize the application: %s'
                                         % html.escape(error or 'no code'), status=400)
        try:
            connection._mercadolibre_complete_authorization(code)
        except Exception as failure:  # shown to the merchant who just authorized
            _logger.warning('Mercado Libre authorization failed for connection %s: %s', connection.name, failure)
            return request.make_response('Mercado Libre authorization failed: %s' % html.escape(str(failure)), status=400)
        return request.redirect('/web#id=%d&model=ucc.connection&view_type=form' % connection.id)

    @http.route(NOTIFICATION_ROUTE, type='http', auth='public', methods=['POST'], csrf=False)
    def notification(self, **kwargs):
        """Always 200, at once (Mercado Libre wants it within 500 ms and disables topics that time out): the body
        is only checked and queued, the job reads the resource. Unknown, malformed or oversized notifications are
        dropped (a documented one is a few hundred bytes: products-receive-notifications)."""
        length = request.httprequest.content_length
        if length is None or length > MAX_NOTIFICATION_BYTES:
            return request.make_response('ok', status=200)
        try:
            body = json.loads(request.httprequest.get_data()[:MAX_NOTIFICATION_BYTES] or b'{}')
            request.env['ucc.connection'].sudo()._mercadolibre_receive_notification(
                body, source_ip=request.httprequest.remote_addr)
        except ValueError:
            pass
        return request.make_response('ok', status=200)
