from odoo.tests.common import TransactionCase


class TestDashboard(TransactionCase):
    def test_counts_follow_the_tasks(self):
        before = self.env["agv.task"].dashboard_data()
        task = self.env["agv.task"].create({"odoo_ref": "TEST/DASH"})
        after = self.env["agv.task"].dashboard_data()
        self.assertEqual(after["today"], before["today"] + 1)
        self.assertEqual(after["active"], before["active"] + 1)

        task._transition("exception", actor="test")
        broken = self.env["agv.task"].dashboard_data()
        self.assertEqual(broken["exception"], before["exception"] + 1)
        self.assertEqual(broken["active"], before["active"])

    def test_connected_flag_follows_the_setting(self):
        params = self.env["ir.config_parameter"].sudo()
        params.set_str("odoo_agv.rcs_url", "https://example.invalid")
        self.assertTrue(self.env["agv.task"].dashboard_data()["connected"])

    def test_recent_rows_carry_a_compact_time(self):
        task = self.env["agv.task"].create({"odoo_ref": "TEST/WHEN"})
        row = next(
            item
            for item in self.env["agv.task"].dashboard_data()["recent"]
            if item["id"] == task.id
        )
        self.assertTrue(row["when"])
