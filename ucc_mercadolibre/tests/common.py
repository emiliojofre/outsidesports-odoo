"""Test doubles shared by the ucc_mercadolibre tests: an in-memory Mercado Libre, a connection factory and payloads
shaped like the documented JSON (docs/api/mercadolibre, sections A to D)."""
import copy
from datetime import timedelta

from odoo import fields

from ..models.mercadolibre_client import MercadoLibreError, MercadoLibreThrottled

SELLER = 779432305
APP = 5503910054141466


def mercadolibre_connection(env, **vals):
    """An authorized Mercado Libre connection (no network: tests patch `_mercadolibre_client`)."""
    # Imported lines get a sale tax, which needs a country; a real install always has a company country.
    if not env.company.country_id:
        env.company.country_id = env.ref('base.ar').id
    values = {
        'name': 'Mercado Libre', 'channel': 'mercadolibre', 'mercadolibre_client_id': str(APP),
        'mercadolibre_client_secret': 'secret', 'mercadolibre_access_token': 'APP_USR-1',
        'mercadolibre_refresh_token': 'TG-1', 'mercadolibre_user_id': str(SELLER), 'mercadolibre_site_id': 'MLA',
        'mercadolibre_token_expires_at': fields.Datetime.now() + timedelta(hours=3),
    }
    values.update(vals)
    return env['ucc.connection'].create(values)


def item(item_id='MLA1001', sku='MUG-1', variations=None, status='active', logistic_type='drop_off', tags=None,
         shipping_tags=None, currency='ARS', user_product_id='MLAU1001', family_name=None, inventory_id=None):
    """An item as GET /items/{id}?include_attributes=all returns it (SELLER_SKU attribute, legacy variations)."""
    return {
        'id': item_id, 'site_id': 'MLA', 'title': 'Mug', 'status': status, 'currency_id': currency, 'price': 1000,
        'available_quantity': 5, 'family_name': family_name, 'user_product_id': user_product_id,
        'inventory_id': inventory_id, 'tags': tags or [],
        'attributes': [{'id': 'SELLER_SKU', 'name': 'SKU', 'value_name': sku}] if sku else [],
        'seller_custom_field': None, 'variations': variations or [],
        'shipping': {'mode': 'me2', 'logistic_type': logistic_type, 'tags': shipping_tags or []},
    }


def variation(variation_id, sku, user_product_id=None, custom_field=None):
    return {'id': variation_id, 'price': 1000, 'available_quantity': 2, 'seller_custom_field': custom_field,
            'user_product_id': user_product_id, 'attribute_combinations': [{'id': 'COLOR', 'value_name': str(variation_id)}],
            'attributes': [{'id': 'SELLER_SKU', 'name': 'SKU', 'value_name': sku}] if sku else []}


def order(order_id=2000009713473608, pack_id=None, items=None, status='paid', shipment_id=44028792542, buyer_id=6427433,
          taxes=None, currency='ARS', tags=None, date_created='2024-11-01T09:34:59.000-04:00', billing_info_id=None):
    """An order as GET /orders/{id} (x-format-new) returns it: one order = one item(-variation), N units."""
    items = items if items is not None else [order_item()]
    total = round(sum(i['unit_price'] * i['quantity'] for i in items), 2)
    buyer = {'id': buyer_id}
    if billing_info_id:
        buyer['billing_info'] = {'id': billing_info_id}
    return {
        'id': order_id, 'pack_id': pack_id, 'date_created': date_created, 'last_updated': date_created,
        'status': status, 'status_detail': None, 'total_amount': total, 'paid_amount': total, 'currency_id': currency,
        'order_items': items, 'payments': [{'id': 1, 'status': 'approved', 'payment_method_id': 'account_money',
                                            'transaction_amount': total, 'marketplace_fee': 0}],
        'shipping': {'id': shipment_id}, 'buyer': buyer, 'seller': {'id': SELLER},
        'taxes': {'amount': taxes, 'currency_id': currency if taxes else None, 'id': None},
        'tags': tags or ['paid'], 'cancel_detail': None, 'context': {'site': 'MLA', 'channel': 'marketplace'},
    }


def order_item(item_id='MLA1001', variation_id=None, sku='MUG-1', quantity=2, unit_price=1000.0, sale_fee=130.0):
    return {'item': {'id': item_id, 'title': 'Mug', 'variation_id': variation_id, 'seller_sku': sku,
                     'seller_custom_field': None},
            'quantity': quantity, 'unit_price': unit_price, 'full_unit_price': unit_price, 'sale_fee': sale_fee,
            'currency_id': 'ARS', 'listing_type_id': 'gold_special'}


def shipment(shipment_id=44028792542, mode='me2', logistic_type='drop_off', cost=0.0, status='ready_to_ship',
             receiver='Juan Perez', street='Avenida Corrientes', number='1234', zip_code='C1043', city='Buenos Aires',
             state='AR-C', country='AR', tracking_number=None):
    """A shipment as GET /shipments/{id} (x-format-new) returns it."""
    return {
        'id': shipment_id, 'status': status, 'substatus': None, 'tracking_number': tracking_number,
        'logistic': {'direction': 'forward', 'mode': mode, 'type': logistic_type},
        'source': {'site_id': 'MLA'},
        'destination': {'type': 'buying_address', 'receiver_id': 6427433, 'receiver_name': receiver,
                        'receiver_phone': '11 12345678',
                        'shipping_address': {'address_line': '%s %s' % (street, number), 'street_name': street,
                                             'street_number': number, 'zip_code': zip_code,
                                             'city': {'id': None, 'name': city}, 'state': {'id': state, 'name': 'Capital Federal'},
                                             'country': {'id': country, 'name': 'Argentina'}, 'comment': 'Piso 3'}},
        'lead_time': {'cost': cost, 'list_cost': cost, 'currency_id': 'ARS', 'service_id': 154,
                      'shipping_method': {'id': 182, 'name': 'Normal'}},
    }


class FakeMercadoLibreClient:
    """Stands in for MercadoLibreClient: an in-memory seller account, every write recorded."""

    def __init__(self):
        self.page_size = 50
        self.me = {'id': SELLER, 'nickname': 'TESTSELLER', 'site_id': 'MLA'}
        self.users = {SELLER: dict(self.me, tags=['normal'])}
        self.items = {}
        self.item_updates = []
        self.migrations = {}
        self.up_stock = {}
        self.up_stock_puts = []
        self.orders = {}
        self.packs = {}
        self.shipments = {}
        self.billing = {}
        self.order_searches = []
        self.shipment_notifications = []
        self.shipment_updates = []
        self.labels = []
        self.missed = []
        self.revoked = []
        self.feedbacks = []
        # Failure switches.
        self.throttle = False
        self.price_automation = False
        self.feedback_refused = False

    def _check(self):
        if self.throttle:
            raise MercadoLibreThrottled('Mercado Libre rate limited the call: retry later.')

    # --- helpers ----------------------------------------------------------------------------------

    def add_item(self, data):
        self.items[data['id']] = copy.deepcopy(data)
        return self

    def add_order(self, data, shipment_data=None):
        self.orders[data['id']] = copy.deepcopy(data)
        if shipment_data:
            self.shipments[shipment_data['id']] = copy.deepcopy(shipment_data)
        return self

    # --- the MercadoLibreClient interface -----------------------------------------------------------

    def get_me(self):
        self._check()
        return copy.deepcopy(self.me)

    def get_user(self, user_id):
        return copy.deepcopy(self.users.get(int(user_id), {}))

    def revoke(self, user_id, app_id):
        self.revoked.append((str(user_id), str(app_id)))

    def get_resource(self, path):
        raise NotImplementedError

    def missed_feeds(self, app_id, offset=0, limit=10):
        return copy.deepcopy(self.missed[offset:offset + limit])

    def scan_item_ids(self, user_id, scroll_id=None):
        ids = sorted(self.items)
        start = int(scroll_id or 0)
        batch = ids[start:start + self.page_size]
        return batch, (str(start + self.page_size) if batch else None)

    def get_item(self, item_id, attributes=None):
        self._check()
        if item_id not in self.items:
            raise MercadoLibreError('Mercado Libre answered 404 on GET /items/%s: not found' % item_id, status_code=404)
        return copy.deepcopy(self.items[item_id])

    def update_item(self, item_id, payload):
        self._check()
        if self.price_automation and set(payload) == {'price'}:
            raise MercadoLibreError('Mercado Libre answered 400 on PUT /items/%s: price automation is active' % item_id,
                                    status_code=400)
        self.item_updates.append((item_id, copy.deepcopy(payload)))
        return {'id': item_id}

    def get_migration(self, item_id):
        return copy.deepcopy(self.migrations.get(item_id, {}))

    def get_user_product_stock(self, user_product_id):
        return copy.deepcopy(self.up_stock.get(user_product_id, {'locations': []})), '7'

    def put_user_product_stock(self, user_product_id, location_type, payload, version):
        self.up_stock_puts.append((user_product_id, location_type, copy.deepcopy(payload), version))
        return {}

    def search_orders(self, seller_id, updated_from, offset=0):
        self._check()
        self.order_searches.append((updated_from, offset))
        rows = sorted(self.orders.values(), key=lambda o: o['id'])
        return copy.deepcopy(rows[offset:offset + self.page_size]), len(rows)

    def get_order(self, order_id):
        self._check()
        if int(order_id) not in self.orders:
            raise MercadoLibreError('Mercado Libre answered 404 on GET /orders/%s: Order not found' % order_id,
                                    status_code=404)
        return copy.deepcopy(self.orders[int(order_id)])

    def get_pack(self, pack_id):
        return copy.deepcopy(self.packs[int(pack_id)])

    def get_shipment(self, shipment_id):
        self._check()
        if int(shipment_id) not in self.shipments:
            raise MercadoLibreError('Mercado Libre answered 404 on GET /shipments/%s: not found' % shipment_id,
                                    status_code=404)
        return copy.deepcopy(self.shipments[int(shipment_id)])

    def post_feedback(self, order_id, payload):
        self._check()
        if self.feedback_refused:
            raise MercadoLibreError('Mercado Libre answered 400 on POST /orders/%s/feedback: You can\'t submit a not '
                                    'fulfilled feedback after order has expired.' % order_id, status_code=400)
        self.feedbacks.append((int(order_id), copy.deepcopy(payload)))
        return {}

    def get_billing_info(self, site_id, billing_info_id):
        return copy.deepcopy(self.billing.get(str(billing_info_id), {}))

    def notify_shipped(self, shipment_id, payload):
        self._check()
        self.shipment_notifications.append((int(shipment_id), copy.deepcopy(payload)))
        return {'status': 'OK'}

    def update_shipment(self, shipment_id, payload):
        self._check()
        self.shipment_updates.append((int(shipment_id), copy.deepcopy(payload)))
        return {}

    def get_labels(self, shipment_ids):
        self.labels.append(list(shipment_ids))
        return b'%PDF-1.4 label'


class Unreachable:
    """A client whose token is refused."""

    def get_me(self):
        raise MercadoLibreError('Mercado Libre answered 401 on GET /users/me: invalid access token', status_code=401)
