from odoo import api, fields, models


class StockPicking(models.Model):
    _inherit = "stock.picking"

    # ---- posting: the trust anchor -----------------------------------------
    # Everything that guarantees "one task, one posting" lives in this block:
    # the idempotency key, its unique constraint and post_agv_move. Keep it
    # small and change it only with tests (tests/test_post_agv_move.py).

    agv_task_id = fields.Char(
        "AGV Task",
        index=True,
        copy=False,
        readonly=True,
        help="Idempotency key for the AGV posting. Set exactly once, at the "
        "end of a successful posting, inside the same transaction.",
    )

    # UNIQUE allows multiple NULLs, so ordinary pickings are unaffected.
    _agv_task_uniq = models.Constraint(
        "unique(agv_task_id)",
        "This AGV task has already been posted.",
    )

    def post_agv_move(self, task_id, lines, expected_write_date=None):
        """Post one AGV move exactly once.

        Returns ``{"status": "posted" | "duplicate" | "conflict" | "rejected", ...}``.
        The picking row is locked, ``agv_task_id`` is stamped last, and the
        unique constraint on it makes a second post impossible.
        """
        self.ensure_one()
        Picking = self.env["stock.picking"]

        # already posted?
        already = Picking.search(
            [("agv_task_id", "=", task_id), ("state", "=", "done")],
            limit=1,
        )
        if already:
            return {"status": "duplicate", "picking_id": already.id}

        self.env.cr.execute(
            "SELECT id FROM stock_picking WHERE id = %s FOR UPDATE", (self.id,)
        )
        picking = Picking.browse(self.id)
        picking.invalidate_recordset()

        # written by someone else?
        if expected_write_date and str(picking.write_date) != expected_write_date:
            return {
                "status": "conflict",
                "current_write_date": str(picking.write_date),
            }

        requested = [line for line in lines if line.get("quantity", 0) > 0]
        if not requested:
            return {"status": "rejected", "reason": "ZERO_QUANTITY"}

        # reserve so move lines exist
        if picking.state in ("draft", "confirmed", "waiting"):
            picking.action_confirm()
            picking.action_assign()
            picking.invalidate_recordset()

        if not picking.move_line_ids:
            return {"status": "rejected", "reason": "NOT_ASSIGNED"}

        for line in requested:
            move_line = picking.move_line_ids.filtered(
                lambda ml, lid=line["move_line_id"]: ml.id == lid
            )
            if not move_line:
                return {
                    "status": "rejected",
                    "reason": f"MOVE_LINE_NOT_FOUND:{line['move_line_id']}",
                }
            move_line.quantity = line["quantity"]
            move_line.picked = True

        # skip_backorder: the remainder becomes a backorder, no wizard
        picking.with_context(skip_backorder=True).button_validate()

        # judge by state, not by button_validate's return value
        picking.invalidate_recordset()
        if picking.state != "done":
            return {
                "status": "rejected",
                "reason": f"NOT_DONE:{picking.state}",
            }

        # stamp the key last, in the same transaction
        picking.write({"agv_task_id": task_id})

        backorder = picking.backorder_ids[:1]
        return {
            "status": "posted",
            "picking_id": picking.id,
            "backorder_id": backorder.id if backorder else None,
        }

    # ---- link to the tasks -------------------------------------------------

    agv_task_ids = fields.One2many("agv.task", "picking_id", "搬运单")
    agv_task_count = fields.Integer("搬运单数", compute="_compute_agv_task")
    agv_task_state_label = fields.Char("搬运状态", compute="_compute_agv_task")

    @api.depends("agv_task_ids.state")
    def _compute_agv_task(self):
        for picking in self:
            tasks = picking.agv_task_ids
            picking.agv_task_count = len(tasks)
            latest = tasks.sorted("create_date", reverse=True)[:1]
            picking.agv_task_state_label = latest.state_label or ""

    # ---- react at once instead of waiting for the next minute ---------------

    def _agv_wake(self):
        cron = self.env.ref("odoo_agv.ir_cron_agv_tick", raise_if_not_found=False)
        if cron:
            cron.sudo()._trigger()

    def write(self, vals):
        result = super().write(vals)
        if "state" in vals or "location_dest_id" in vals or "location_id" in vals:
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
            "name": "搬运单",
            "res_model": "agv.task",
            "view_mode": "list,form",
            "domain": [("picking_id", "=", self.id)],
        }
