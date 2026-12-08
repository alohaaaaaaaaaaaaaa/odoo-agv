from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase


class TestTaskState(TransactionCase):
    def _task(self):
        return self.env["agv.task"].create({"odoo_ref": "TEST/STATE"})

    def test_legal_chain(self):
        task = self._task()
        for state in ["dispatched", "transporting", "confirmed", "posting", "posted"]:
            task._transition(state, actor="test")
        self.assertEqual(task.state, "posted")
        self.assertEqual(task.seq, 5)

    def test_illegal_jump_is_refused(self):
        task = self._task()
        with self.assertRaises(UserError):
            task._transition("posted", actor="test")
        self.assertEqual(task.state, "created")

    def test_terminal_states_do_not_move(self):
        task = self._task()
        task._transition("cancelled", actor="test")
        with self.assertRaises(UserError):
            task._transition("dispatched", actor="test")

    def test_every_transition_writes_an_event(self):
        task = self._task()
        task._transition("dispatched", actor="test")
        self.assertEqual(len(task.event_ids), 1)
        self.assertEqual(task.event_ids.to_state, "dispatched")

    def test_exception_can_retry(self):
        task = self._task()
        task._transition("exception", actor="test")
        task._transition("retrying", actor="test")
        task._transition("dispatched", actor="test")
        self.assertEqual(task.state, "dispatched")

    def test_plain_user_can_move_a_task(self):
        """The log is written by the system, so a warehouse user can press 重试
        without the model's create rule."""
        group = self.env.ref("odoo_agv.group_agv_user")
        base_user = self.env.ref("base.group_user")
        user = self.env["res.users"].create(
            {
                "name": "仓库操作员",
                "login": "operator_test",
                "group_ids": [(6, 0, [base_user.id, group.id])],
            }
        )
        task = self._task()
        task.with_user(user)._transition("dispatched", actor="user")
        self.assertEqual(task.state, "dispatched")
        self.assertEqual(len(task.event_ids), 1)
