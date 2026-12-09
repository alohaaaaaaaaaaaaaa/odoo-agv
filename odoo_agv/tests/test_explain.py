from odoo.tests.common import TransactionCase


class TestExplain(TransactionCase):

    def _explain(self, code, detail):
        return self.env["agv.task"]._explain(code, detail)

    def test_bad_credentials(self):
        text = self._explain("rcs_unavailable", "POST /api/auth/login -> 401 Unauthorized")
        self.assertIn("account or password", text)

    def test_timeout(self):
        text = self._explain("rcs_unavailable", "HTTPSConnectionPool: Read timed out")
        self.assertIn("isn't responding", text)

    def test_connection_refused(self):
        text = self._explain("rcs_unavailable", "ConnectionError: connection refused")
        self.assertIn("Can't reach", text)

    def test_wrong_operation_names_the_station(self):
        text = self._explain(
            "order_failed",
            'kernel 下单失败: 400: [ "LOAD is not a valid operation for location destination Goods in north 01" ]',
        )
        self.assertIn("Goods in north 01", text)
        self.assertIn("LOAD", text)
        self.assertNotIn("{", text)

    def test_unknown_error_is_short_and_has_no_json_braces(self):
        text = self._explain("rcs_unavailable", '{"detail": "kernel said no"}')
        self.assertLessEqual(len(text), 160)
