from .common import order, shipment
from .test_order_import import OrderCase


class TestOrderPartners(OrderCase):
    """Mercado Libre gives no buyer e-mail or name on the order: the customer is the Mercado Libre buyer (bound by
    its id), built from the shipment's receiver address and the billing info."""

    def test_the_buyer_is_created_from_the_shipment_receiver_and_bound(self):
        partner = self._import(order()).partner_id

        self.assertEqual((partner.name, partner.street, partner.street2, partner.zip, partner.city, partner.phone),
                         ('Juan Perez', 'Avenida Corrientes 1234', 'Piso 3', 'C1043', 'Buenos Aires', '11 12345678'))
        self.assertEqual((partner.country_id.code, partner.state_id.code), ('AR', 'C'))
        self.assertEqual(self.conn._record_for('res.partner', '6427433'), partner)

    def test_the_same_buyer_comes_back_to_the_same_partner(self):
        first = self._import(order())

        self.assertEqual(self._import(order(order_id=2)).partner_id, first.partner_id)

    def test_the_billing_document_is_kept_as_the_partner_reference(self):
        self.fake.billing['BI-1'] = {'doc_type': 'DNI', 'doc_number': '30123456'}

        partner = self._import(order(billing_info_id='BI-1')).partner_id

        self.assertEqual(partner.ref, 'DNI 30123456')

    def test_another_address_of_a_known_buyer_becomes_a_reused_delivery_contact(self):
        first = self._import(order())
        elsewhere = shipment(shipment_id=2, receiver='Ana Perez', street='Calle Falsa', number='123', zip_code='B1636')
        second = self._import(order(order_id=2, shipment_id=2), elsewhere)
        third = self._import(order(order_id=3, shipment_id=2), elsewhere)

        delivery = second.partner_shipping_id
        self.assertEqual((delivery.type, delivery.name, delivery.street, delivery.parent_id),
                         ('delivery', 'Ana Perez', 'Calle Falsa 123', first.partner_id))
        self.assertEqual(third.partner_shipping_id, delivery)

    def test_an_order_without_shipment_still_gets_a_customer(self):
        partner = self._import(order(shipment_id=None), ship={}).partner_id

        self.assertEqual(partner.name, 'Mercado Libre buyer 6427433')
