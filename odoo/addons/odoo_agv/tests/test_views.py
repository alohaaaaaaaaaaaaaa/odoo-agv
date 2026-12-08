from odoo.tests import tagged
from odoo.tests.common import TransactionCase


@tagged("post_install", "-at_install")
class TestViews(TransactionCase):
    """The curated views must exist; a missing view silently falls back to the
    auto-generated form, which dumps every field on the user."""

    def test_task_form_is_curated(self):
        view = self.env.ref("odoo_agv.view_agv_task_form")
        self.assertIn("agv-form", view.arch)
        self.assertIn("stepper_html", view.arch)
        self.assertNotIn("<group>", view.arch)

    def test_task_kanban_is_curated(self):
        view = self.env.ref("odoo_agv.view_agv_task_kanban")
        self.assertIn("agv-card", view.arch)

    def test_exceptions_are_handled_on_the_task(self):
        """需要处理 opens stuck tasks; the fix lives on the task form."""
        action = self.env.ref("odoo_agv.action_agv_task_attention")
        self.assertEqual(action.res_model, "agv.task")
        form = self.env.ref("odoo_agv.view_agv_task_form")
        self.assertIn("action_retry", form.arch)
        self.assertIn("action_fix_mapping", form.arch)

    def test_actions_offer_the_curated_views(self):
        for xmlid in ("odoo_agv.action_agv_task_all", "odoo_agv.action_agv_task", "odoo_agv.action_agv_task_attention"):
            action = self.env.ref(xmlid)
            self.assertIn("form", action.view_mode.split(","))
            self.assertIn("kanban", action.view_mode.split(","))
