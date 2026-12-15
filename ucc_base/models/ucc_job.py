import json

from odoo import api, fields, models


class UccJob(models.Model):
    _name = 'ucc.job'
    _description = 'Commerce connector background job'
    _order = 'id'

    connection_id = fields.Many2one('ucc.connection', required=True, ondelete='cascade', index=True)
    operation = fields.Char(required=True)
    # A job carries either an Odoo record (model + res_id) or an inbound JSON payload.
    model = fields.Char(index=True)
    res_id = fields.Integer()
    payload = fields.Text()
    state = fields.Selection(
        [('new', 'New'), ('done', 'Done'), ('failed', 'Failed')],
        default='new', required=True, index=True,
    )
    attempts = fields.Integer(default=0)
    max_attempts = fields.Integer(default=3)
    error = fields.Text()
    retry_after = fields.Datetime(
        help='A failed job waits until this time before its next attempt (exponential back-off).')

    # Minutes to wait before attempt N+1 after N failures, so a flaky store is not hammered.
    _RETRY_BACKOFF_MINUTES = 5

    # Operation name -> method every channel adapter implements on ucc.connection.
    _HANDLERS = {
        'export_product': '_export_product',
        'export_customer': '_export_customer',
        'export_stock': '_export_stock',
        'import_order': '_import_order',
        'import_product': '_import_product_payload',
        'import_customer': '_import_one_customer',
        'export_tracking': '_export_tracking',
        'export_order_status': '_export_order_status',
    }

    def run(self):
        """Execute each job once; on failure, count the attempt and retry until max_attempts."""
        for job in self:
            # Adapter-specific operations (no core handler) run the connection's `_job_<operation>`.
            method = self._HANDLERS.get(job.operation) or '_job_%s' % job.operation
            argument = self.env[job.model].browse(job.res_id) if job.model else json.loads(job.payload or 'null')
            try:
                # A savepoint so a failed operation rolls back without poisoning the transaction.
                with self.env.cr.savepoint():
                    getattr(job.connection_id, method)(argument)
                job.state = 'done'
                job.retry_after = False
            except Exception as error:  # a job must capture any failure and decide to retry
                job.attempts += 1
                job.error = str(error)
                if job.attempts >= job.max_attempts:
                    job.state = 'failed'
                else:
                    # Hold the next attempt back, longer after each failure.
                    job.state = 'new'
                    job.retry_after = fields.Datetime.add(
                        fields.Datetime.now(), minutes=self._RETRY_BACKOFF_MINUTES * job.attempts)
        return True

    @api.model
    def run_pending(self, limit=100):
        """Cron entry point: run the pending jobs that are due (past any back-off delay)."""
        now = fields.Datetime.now()
        jobs = self.search([
            ('state', '=', 'new'),
            '|', ('retry_after', '=', False), ('retry_after', '<=', now),
        ], limit=limit)
        jobs.run()
        return len(jobs)
