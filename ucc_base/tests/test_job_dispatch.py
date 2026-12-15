from unittest.mock import patch

from odoo.tests.common import TransactionCase


class TestJobDispatch(TransactionCase):
    """A job runs the handler of its operation; an adapter-specific operation `x` runs `_job_x`."""

    def test_an_adapter_operation_runs_its_job_method(self):
        conn = self.env['ucc.connection'].create({'name': 'S'})
        partner = self.env['res.partner'].create({'name': 'P'})
        job = conn._enqueue('acme_publish', partner)

        with patch.object(type(conn), '_job_acme_publish', create=True) as handler:
            job.run()

        handler.assert_called_once_with(partner)
        self.assertEqual(job.state, 'done')

    def test_an_unknown_operation_fails_the_job(self):
        conn = self.env['ucc.connection'].create({'name': 'S'})
        job = conn._enqueue('nobody_handles_this', self.env['res.partner'].create({'name': 'P'}))

        job.run()

        self.assertTrue(job.error)
        self.assertNotEqual(job.state, 'done')
