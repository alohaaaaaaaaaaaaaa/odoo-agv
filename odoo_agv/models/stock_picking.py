from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError


class _PostingRejected(Exception):
    """Keep the rejection result while rolling back the whole validation."""


class StockPicking(models.Model):
    _inherit = "stock.picking"

    agv_task_id = fields.Char(
        "AGV Task",
        index=True,
        copy=False,
        readonly=True,
        help="Idempotency key for the AGV posting. Set exactly once, at the "
        "end of a successful posting, inside the same transaction.",
    )

    _agv_task_uniq = models.Constraint(
        "unique(agv_task_id)",
        "This AGV task has already been posted.",
    )
    agv_skip = fields.Boolean("Not handled by AGV", default=False, copy=True)

    def _post_agv_move(self, task_id, lines, expected_write_date=None):
        self.ensure_one()
        self.check_access("write")
        try:
            with self.env.cr.savepoint():
                return self._validate_agv_move(task_id, lines, expected_write_date)
        except _PostingRejected as exc:
            return {"status": "rejected", "reason": str(exc)}

    def _validate_agv_move(self, task_id, lines, expected_write_date):
        if not task_id:
            raise _PostingRejected("TASK_ID_REQUIRED")
        Picking = self.env["stock.picking"]

        already = Picking.search(
            [("agv_task_id", "=", task_id), ("state", "=", "done")],
            limit=1,
        )
        if already:
            if already != self:
                raise _PostingRejected("TASK_PICKING_MISMATCH")
            return {"status": "duplicate", "picking_id": already.id}

        self.env.cr.execute(
            "SELECT id FROM stock_picking WHERE id = %s FOR UPDATE", (self.id,)
        )
        picking = Picking.browse(self.id)
        picking.invalidate_recordset()
        if picking.state == "done":
            return {"status": "duplicate", "picking_id": picking.id}
        if picking.state == "cancel" or picking.agv_skip:
            raise _PostingRejected("NOT_ASSIGNED")

        if expected_write_date and str(picking.write_date) != expected_write_date:
            return {
                "status": "conflict",
                "current_write_date": str(picking.write_date),
            }

        requested = {}
        for line in lines:
            if line.get("quantity", 0) <= 0:
                continue
            line_id = line["move_line_id"]
            if line_id in requested:
                raise _PostingRejected("DUPLICATE_MOVE_LINE")
            requested[line_id] = line["quantity"]
        if not requested:
            raise _PostingRejected("ZERO_QUANTITY")

        # A webhook may already hold another task for this picking. Do not
        # wait for it while holding the picking lock.
        self.env.cr.execute(
            "SELECT id FROM agv_task WHERE picking_id = %s ORDER BY id FOR UPDATE NOWAIT",
            (self.id,),
        )
        tasks = self.env["agv.task"].browse([row[0] for row in self.env.cr.fetchall()])
        tasks.invalidate_recordset()
        if not tasks and picking.state in ("draft", "confirmed", "waiting"):
            picking.action_confirm()
            picking.action_assign()
            picking.invalidate_recordset()

        self.env.cr.execute(
            "SELECT id FROM stock_move WHERE picking_id = %s ORDER BY id FOR UPDATE",
            (self.id,),
        )
        self.env["stock.move"].browse([row[0] for row in self.env.cr.fetchall()]).invalidate_recordset()
        self.env.cr.execute(
            "SELECT id FROM stock_move_line WHERE picking_id = %s ORDER BY id FOR UPDATE",
            (self.id,),
        )
        move_lines = self.env["stock.move.line"].browse([row[0] for row in self.env.cr.fetchall()])
        move_lines.invalidate_recordset()
        if not move_lines:
            raise _PostingRejected("NOT_ASSIGNED")

        missing = requested.keys() - move_lines.ids
        if missing:
            raise _PostingRejected(f"MOVE_LINE_NOT_FOUND:{min(missing)}")
        if tasks:
            picking._check_agv_receipts(tasks, task_id, move_lines, requested)
        for move_line in move_lines:
            if move_line.id in requested:
                if not tasks:
                    # Standalone server-side postings can request a partial
                    # delivery. An AGV posting always uses the verified lines.
                    move_line.quantity = requested[move_line.id]
                move_line.picked = True

        picking.with_context(skip_backorder=True).button_validate()

        picking.invalidate_recordset()
        if picking.state != "done":
            raise _PostingRejected(f"NOT_DONE:{picking.state}")

        picking.sudo().write({"agv_task_id": task_id})

        backorder = picking.backorder_ids[:1]
        return {
            "status": "posted",
            "picking_id": picking.id,
            "backorder_id": backorder.id if backorder else None,
        }

    def _check_agv_receipts(self, tasks, task_id, move_lines, requested):
        """The final callback posts the entire transfer, including earlier deliveries."""
        live = tasks.filtered(lambda task: task.state not in ("cancelled", "compensated"))
        posting = live.filtered(lambda task: task.task_id == task_id)
        expected = {line.id: line.quantity for line in move_lines if line.quantity > 0}
        if (
            self.state != "assigned"
            or len(posting) != 1
            or posting.state != "posting"
            or any(task.state != "confirmed" for task in live - posting)
            or requested != expected
            or len(live) != len(expected)
            or set(live.move_line_id.ids) != expected.keys()
        ):
            raise UserError(self.env._("Verify delivery for every stock line before updating inventory."))
        for task in live:
            task._check_delivery()

    agv_task_ids = fields.One2many("agv.task", "picking_id", "Transport tasks")
    agv_task_count = fields.Integer("Transport task count", compute="_compute_agv_task")
    agv_task_state_label = fields.Char("Transport status", compute="_compute_agv_task")

    @api.depends("agv_task_ids.state")
    @api.depends_context("lang")
    def _compute_agv_task(self):
        for picking in self:
            tasks = picking.agv_task_ids
            picking.agv_task_count = len(tasks)
            latest = tasks.sorted("create_date", reverse=True)[:1]
            picking.agv_task_state_label = latest.state_label or ""


    def _agv_wake(self):
        cron = self.env.ref("odoo_agv.ir_cron_agv_tick", raise_if_not_found=False)
        if cron:
            cron.sudo()._trigger()

    @api.model_create_multi
    def create(self, vals_list):
        if not self.env.su and (
            self.env.context.get("default_agv_task_id") or any(v.get("agv_task_id") for v in vals_list)
        ):
            raise AccessError(self.env._("Only the dispatch system can set the stock posting reference."))
        return super().create(vals_list)

    def write(self, vals):
        if "agv_task_id" in vals and not self.env.su:
            raise AccessError(self.env._("Only the dispatch system can set the stock posting reference."))
        result = super().write(vals)
        if (
            "state" in vals
            or "location_dest_id" in vals
            or "location_id" in vals
            or "agv_skip" in vals
            or "priority" in vals
        ):
            self._agv_wake()
        return result

    def _compute_state(self):
        before = {p.id: p.state for p in self}
        super()._compute_state()
        if any(p.state != before.get(p.id) for p in self if p.id):
            self._agv_wake()

    def action_view_agv_tasks(self):
        self.ensure_one()
        tasks = self.agv_task_ids
        if len(tasks) == 1:
            return tasks.action_open()
        return {
            "type": "ir.actions.act_window",
            "name": self.env._("Transport tasks"),
            "res_model": "agv.task",
            "view_mode": "list,form",
            "domain": [("picking_id", "=", self.id)],
        }
