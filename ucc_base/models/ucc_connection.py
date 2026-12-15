import json
from datetime import timedelta

from odoo import _, api, fields, models, release
from odoo.exceptions import UserError

# GeekoDev connectors the core plugs into, advertised when it runs on its own. Each real adapter
# also registers its channel (selection_add on `channel`); 'module' links to its Apps Store page
# and lets us tell an installed connector from one that is merely available.
UCC_CONNECTORS = [
    {'key': 'woocommerce', 'name': 'WooCommerce', 'module': 'ucc_woocommerce'},
    {'key': 'shopify', 'name': 'Shopify', 'module': 'ucc_shopify'},
    {'key': 'prestashop', 'name': 'PrestaShop', 'module': 'ucc_prestashop'},
    {'key': 'magento', 'name': 'Magento', 'module': 'ucc_magento'},
    {'key': 'amazon', 'name': 'Amazon', 'module': 'ucc_amazon'},
    {'key': 'etsy', 'name': 'Etsy', 'module': 'ucc_etsy'},
    {'key': 'mercadolibre', 'name': 'Mercado Libre', 'module': 'ucc_mercadolibre'},
    {'key': 'bigcommerce', 'name': 'BigCommerce', 'module': 'ucc_bigcommerce'},
    {'key': 'shopware', 'name': 'Shopware', 'module': 'ucc_shopware'},
    {'key': 'salla', 'name': 'Salla', 'module': 'ucc_salla'},
    {'key': 'bolcom', 'name': 'bol.com', 'module': 'ucc_bolcom'},
    {'key': 'ebay', 'name': 'eBay', 'module': 'ucc_ebay'},
    {'key': 'tiktokshop', 'name': 'TikTok Shop', 'module': 'ucc_tiktokshop'},
    # More channels coming soon.
]
UCC_MARKETPLACE_URL = 'https://apps.odoo.com/apps/browse?author=GeekoDev'


class UccConnection(models.Model):
    _name = 'ucc.connection'
    _description = 'Commerce connector store connection'

    name = fields.Char(required=True)
    # Extended by each channel adapter via selection_add (e.g. ucc_woocommerce adds 'woocommerce').
    channel = fields.Selection(selection=[], string='Channel')
    mapping_ids = fields.One2many('ucc.mapping', 'connection_id', string='Field mappings')
    # Order pipeline applied after an order is imported; each step implies the ones above it.
    auto_confirm_order = fields.Boolean(
        string='Confirm imported orders', default=False)
    auto_invoice = fields.Boolean(
        string='Create and post the invoice', default=False,
        help='Confirm the order, then create and validate its invoice.')
    auto_register_payment = fields.Boolean(
        string='Register the payment', default=False,
        help='Invoice the order, then register its payment in full.')
    push_tracking = fields.Boolean(
        string='Push tracking numbers', default=True,
        help='Send the carrier tracking number back to the store when a delivery is validated.')
    payment_journal_id = fields.Many2one(
        'account.journal', string='Payment journal',
        domain="[('type', 'in', ('bank', 'cash'))]",
        help='Journal used when the order workflow registers a payment (else the Odoo default).')
    payment_method_map_ids = fields.One2many(
        'ucc.payment.method.map', 'connection_id', string='Payment method journals',
        help='Route a specific store payment method to its own journal (else the payment journal above).')

    # Dashboard tiles (computed on read, not stored — the dashboard is always current).
    product_count = fields.Integer(compute='_compute_dashboard_counts', string='Products synced')
    order_count = fields.Integer(compute='_compute_dashboard_counts', string='Orders imported')
    job_pending_count = fields.Integer(compute='_compute_dashboard_counts', string='Pending jobs')
    job_failed_count = fields.Integer(compute='_compute_dashboard_counts', string='Failed jobs')
    job_done_count = fields.Integer(compute='_compute_dashboard_counts', string='Done jobs')

    def _compute_dashboard_counts(self):
        link = self.env['ucc.record.link']
        job = self.env['ucc.job']
        for conn in self:
            conn.product_count = link.search_count(
                [('connection_id', '=', conn.id), ('model', '=', 'product.product')])
            conn.order_count = link.search_count(
                [('connection_id', '=', conn.id), ('model', '=', 'sale.order')])
            conn.job_pending_count = job.search_count(
                [('connection_id', '=', conn.id), ('state', '=', 'new')])
            conn.job_failed_count = job.search_count(
                [('connection_id', '=', conn.id), ('state', '=', 'failed')])
            conn.job_done_count = job.search_count(
                [('connection_id', '=', conn.id), ('state', '=', 'done')])

    @api.model
    def get_dashboard_data(self):
        """Aggregate everything the OWL dashboard renders: KPIs, the orders trend, job states,
        recent jobs and per-connection sync health. Read with sudo (read-only overview)."""
        link = self.env['ucc.record.link'].sudo()
        job = self.env['ucc.job'].sudo()
        order_links = link.search([('model', '=', 'sale.order')])
        orders = self.env['sale.order'].sudo().browse(order_links.mapped('res_id')).exists()
        jobs_done = job.search_count([('state', '=', 'done')])
        jobs_pending = job.search_count([('state', '=', 'new')])
        jobs_failed = job.search_count([('state', '=', 'failed')])

        # Orders imported per day over the last 14 days (by order date).
        today = fields.Date.context_today(self)
        buckets = [today - timedelta(days=offset) for offset in range(13, -1, -1)]
        counts = {day: 0 for day in buckets}
        start = buckets[0]
        for order in orders:
            day = order.date_order and fields.Datetime.context_timestamp(self, order.date_order).date()
            if day and day >= start and day in counts:
                counts[day] += 1
        orders_series = [{'label': day.strftime('%b %d'), 'value': counts[day]} for day in buckets]

        recent = job.search([], order='id desc', limit=8)
        state_labels = dict(job.fields_get(['state'])['state']['selection'])  # translated in the user's language
        recent_jobs = [{
            'operation': j.operation,
            'record': self._job_record_label(j),
            'state': j.state,
            'state_label': state_labels.get(j.state, j.state),
            'attempts': j.attempts,
            'when': fields.Datetime.to_string(j.create_date) or '',
        } for j in recent]

        connections = []
        for conn in self.sudo().search([]):
            connections.append(dict(conn._dashboard_health(), name=conn.name, channel=conn.channel or ''))

        return {
            'kpis': {
                'products': link.search_count([('model', '=', 'product.product')]),
                'orders': len(order_links),
                'revenue': sum(orders.mapped('amount_total')),
                'currency': self.env.company.currency_id.symbol or '',
                'jobs_done': jobs_done,
                'jobs_pending': jobs_pending,
                'jobs_failed': jobs_failed,
            },
            'orders_series': orders_series,
            'job_states': {'done': jobs_done, 'pending': jobs_pending, 'failed': jobs_failed},
            'recent_jobs': recent_jobs,
            'connections': connections,
            # Lets the dashboard invite the user to get a connector when the core runs on its own.
            'connector_catalog': self.get_connector_catalog(),
        }

    @api.model
    def get_connector_catalog(self):
        """What the core shows about itself: the GeekoDev connectors it plugs into, which are
        installed, and where to get them. A connector counts as installed once it has added its
        channel to `ucc.connection`, so `has_connector` is simply whether any channel exists."""
        selection = self.fields_get(['channel'])['channel']['selection']
        installed_keys = {value for value, _label in selection}
        series = '%s.0' % release.version_info[0]
        connectors = [{
            'key': c['key'],
            'name': c['name'],
            'installed': c['key'] in installed_keys,
            'url': 'https://apps.odoo.com/apps/modules/%s/%s' % (series, c['module']),
        } for c in UCC_CONNECTORS]
        return {
            'has_connector': bool(installed_keys),
            'connectors': connectors,
            'marketplace_url': UCC_MARKETPLACE_URL,
        }

    @api.model
    def action_open_connections(self):
        """Connections menu target: the real list once a connector is installed, otherwise the
        dashboard, which invites the user to get one. The core does nothing on its own, so without
        a connector there is nothing to create here."""
        xml_id = ('ucc_base.ucc_connection_action'
                  if self.get_connector_catalog()['has_connector']
                  else 'ucc_base.ucc_dashboard_client')
        return self.env['ir.actions.actions']._for_xml_id(xml_id)

    def _job_record_label(self, job):
        """A readable label for a job's target: the record's name, else model #id, else 'payload'."""
        if not job.model:
            return 'payload'
        if job.model in self.env:
            record = self.env[job.model].sudo().browse(job.res_id).exists()
            if record:
                return record.display_name or ('%s #%s' % (job.model, job.res_id))
        return '%s #%s' % (job.model, job.res_id)

    def _dashboard_health(self, prefix='wc'):
        """The sync settings the dashboard shows for this connection. An adapter whose settings carry
        another field prefix overrides it for its channel (the default reads the WooCommerce ones)."""
        self.ensure_one()
        last_pull = '%s_last_order_pull' % prefix
        return {
            'scheduled_pull': self._dash_flag(self, '%s_auto_pull_orders' % prefix),
            'last_pull': (fields.Datetime.to_string(self[last_pull])
                          if last_pull in self._fields and self[last_pull] else ''),
            'status_push': self._dash_flag(self, '%s_push_order_status' % prefix),
            'stock_import': self._dash_flag(self, '%s_import_stock' % prefix),
            'webhooks': self._dash_flag(self, '%s_webhook_secret' % prefix),
        }

    @staticmethod
    def _dash_flag(conn, field_name):
        """A boolean store setting read defensively (the wc_* fields exist only with the adapter)."""
        return bool(conn[field_name]) if field_name in conn._fields else False

    # --- shared form buttons: each adapter handles its own channel and hands the others down
    # with super(); these end the chain with a clear refusal instead of an AttributeError.

    def _refuse_button(self):
        raise UserError(_('This action is not available for the %s channel.')
                        % (self.channel or _('(no channel)')))

    def action_test_connection(self):
        self._refuse_button()

    def action_import_orders(self):
        self._refuse_button()

    def action_import_all(self):
        self._refuse_button()

    def action_export_catalog(self):
        self._refuse_button()

    def action_export_customers(self):
        self._refuse_button()

    def action_register_webhooks(self):
        self._refuse_button()

    def action_link_listings(self):
        self._refuse_button()

    def action_push_stock_prices(self):
        self._refuse_button()

    def _ucc_linked_action(self, model, name):
        """Open the Odoo records of `model` bound to this connection."""
        self.ensure_one()
        ids = self.env['ucc.record.link'].sudo().search(
            [('connection_id', '=', self.id), ('model', '=', model)]).mapped('res_id')
        return {
            'type': 'ir.actions.act_window',
            'name': name,
            'res_model': model,
            'view_mode': 'list,form',
            'domain': [('id', 'in', ids)],
            'context': {'create': False},
        }

    def action_view_linked_products(self):
        """The product links of this connection, editable by hand (Outside Sports)."""
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id('ucc_base.ucc_record_link_product_action')
        action['domain'] = [('model', '=', 'product.product'), ('connection_id', '=', self.id)]
        action['context'] = {'default_model': 'product.product', 'default_connection_id': self.id}
        return action

    def action_view_linked_orders(self):
        return self._ucc_linked_action('sale.order', _('Imported orders'))

    def action_view_jobs(self):
        """Open this connection's background jobs (list / graph / pivot), grouped by state."""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': 'Jobs',
            'res_model': 'ucc.job',
            'view_mode': 'list,graph,pivot,form',
            'domain': [('connection_id', '=', self.id)],
            'context': {'search_default_group_state': 1},
        }

    def _enqueue(self, operation, record=None, payload=None):
        """Queue `operation` as a background job, carrying either an Odoo record or a JSON payload."""
        self.ensure_one()
        vals = {'connection_id': self.id, 'operation': operation}
        if record is not None:
            vals.update(model=record._name, res_id=record.id)
        if payload is not None:
            vals['payload'] = json.dumps(payload)
        return self.env['ucc.job'].create(vals)

    def _enqueue_unique(self, operation, record):
        """Enqueue `operation` on `record` unless an identical job is already pending (de-dupes triggers)."""
        self.ensure_one()
        existing = self.env['ucc.job'].search([
            ('connection_id', '=', self.id), ('operation', '=', operation),
            ('model', '=', record._name), ('res_id', '=', record.id), ('state', '=', 'new'),
        ], limit=1)
        return existing or self._enqueue(operation, record)

    def _mappings_for(self, model):
        """The field mappings configured for a given Odoo model on this connection."""
        self.ensure_one()
        return self.mapping_ids.filtered(lambda m: m.model == model)

    def _bind(self, record, external_id):
        """Create or update the link between `record` and `external_id` for this connection."""
        self.ensure_one()
        link = self.env['ucc.record.link'].search([
            ('connection_id', '=', self.id),
            ('model', '=', record._name),
            ('res_id', '=', record.id),
        ], limit=1)
        if link:
            link.external_id = str(external_id)
        else:
            link = self.env['ucc.record.link'].create({
                'connection_id': self.id,
                'model': record._name,
                'res_id': record.id,
                'external_id': str(external_id),
            })
        return link

    def _record_for(self, model, external_id):
        """Return the Odoo record bound to `external_id`, or an empty recordset."""
        self.ensure_one()
        link = self.env['ucc.record.link'].search([
            ('connection_id', '=', self.id),
            ('model', '=', model),
            ('external_id', '=', str(external_id)),
        ], limit=1)
        return self.env[model].browse(link.res_id) if link else self.env[model]

    def _external_id_for(self, record):
        """Return the external id bound to `record`, or False."""
        self.ensure_one()
        link = self.env['ucc.record.link'].search([
            ('connection_id', '=', self.id),
            ('model', '=', record._name),
            ('res_id', '=', record.id),
        ], limit=1)
        return link.external_id or False

    def _apply_order_workflow(self, order):
        """Carry a freshly imported order through the configured steps: confirm, invoice, pay.

        The steps cascade: invoicing needs a confirmed order and payment needs an invoice, so a
        later step enabled on its own pulls in the earlier ones."""
        self.ensure_one()
        if not (self.auto_confirm_order or self.auto_invoice or self.auto_register_payment):
            return
        # Import-driven state changes must not echo back to the store as a status push.
        order = order.with_context(ucc_no_status_push=True)
        order.action_confirm()
        if not (self.auto_invoice or self.auto_register_payment):
            return
        invoices = order._create_invoices()
        invoices.action_post()
        if not self.auto_register_payment:
            return
        self._register_invoice_payment(invoices, order.ucc_payment_method)

    def _payment_journal_for(self, payment_method):
        """The journal mapped to a store payment method, else the default payment journal (may be empty)."""
        self.ensure_one()
        if payment_method:
            mapping = self.payment_method_map_ids.filtered(
                lambda m: m.payment_method == payment_method)[:1]
            if mapping:
                return mapping.journal_id
        return self.payment_journal_id

    def _register_invoice_payment(self, invoices, payment_method=None):
        """Register a full payment for `invoices` through the standard payment wizard.

        The journal is the one mapped to the order's payment method, else the default."""
        self.ensure_one()
        vals = {}
        journal = self._payment_journal_for(payment_method)
        if journal:
            vals['journal_id'] = journal.id
        wizard = self.env['account.payment.register'].with_context(
            active_model='account.move', active_ids=invoices.ids).create(vals)
        wizard.action_create_payments()

    def _find_or_create_sale_tax(self, percent, included=False):
        """A sale tax of the given percent for the current company, created once and reused.

        Lets an imported order carry the store's tax so the Odoo total matches the channel total.
        The tax is added on top of the price unless `included` asks for a price-included one: a
        localization's included tax (or one the company default made included on Odoo 18+) would
        otherwise take the tax out of net channel prices.
        A zero (or missing) percent means no tax, which also clears a product's default tax."""
        self.ensure_one()
        percent = round(percent or 0.0, 4)
        if not percent:
            return self.env['account.tax']
        company = self.env.company
        tax_model = self.env['account.tax']
        domain = [
            ('type_tax_use', '=', 'sale'), ('amount_type', '=', 'percent'),
            ('amount', '=', percent), ('company_id', '=', company.id),
        ]
        same_rate = tax_model.search(domain)
        tax = same_rate.filtered(lambda t: bool(t.price_include) == bool(included))[:1]
        if tax:
            return tax
        name = 'Tax %g%%%s' % (percent, ' incl.' if included else '')
        # Tax names are unique per company: an older tax of the other kind may hold the plain name.
        if tax_model.with_context(active_test=False).search_count([
                ('name', '=', name), ('type_tax_use', '=', 'sale'), ('company_id', '=', company.id)]):
            name = '%s (%s)' % (name, 'included' if included else 'excluded')
        vals = {'name': name, 'amount': percent}
        # Odoo 18+ sets it through price_include_override (price_include is computed from it and
        # the company default); Odoo 17 stores price_include.
        if 'price_include_override' in tax_model._fields:
            vals['price_include_override'] = 'tax_included' if included else 'tax_excluded'
        else:
            vals['price_include'] = bool(included)
        # The new tax must post to the company's tax accounts, not fall back on the income account:
        # it copies the same rate's tax of the other kind (accounts and group), else the company's
        # default sale tax (accounts only, its group names another rate).
        twin = (same_rate - tax)[:1]
        default = company.account_sale_tax_id
        if twin or (default.amount_type == 'percent' and not default.children_tax_ids):
            template = twin or default
            for label in ('invoice_label', 'description'):
                if label in tax_model._fields and tax_model._fields[label].type == 'char':
                    vals[label] = '%g%%' % percent
            if not twin:
                vals['tax_group_id'] = self._connector_tax_group().id
            return template.copy(vals)
        vals.update({
            'type_tax_use': 'sale', 'amount_type': 'percent', 'company_id': company.id,
            'tax_group_id': self._connector_tax_group().id,
        })
        country = company.account_fiscal_country_id or company.country_id
        if country:
            vals['country_id'] = country.id
        return tax_model.create(vals)

    def _connector_tax_group(self):
        """A tax group of the current company for the taxes the connector creates."""
        company = self.env.company
        group = self.env['account.tax.group'].search([('company_id', '=', company.id)], limit=1)
        return group or self.env['account.tax.group'].create({'name': 'Connector', 'company_id': company.id})

    def _match_product(self, sku=False, barcode=False):
        """Find an existing product by internal reference, then barcode (for initial import)."""
        self.ensure_one()
        product = self.env['product.product']
        if sku:
            product = product.search([('default_code', '=', sku)], limit=1)
        if not product and barcode:
            product = self.env['product.product'].search([('barcode', '=', barcode)], limit=1)
        return product
