from odoo import api, fields, models

from .agv_task import day_label, selection_labels

REASON_CODES = [
    ("rcs_unavailable", "Can't reach the dispatch system"),
    ("mapping_missing", "Location not mapped yet"),
    ("operation_invalid", "Wrong load or unload action"),
    ("order_failed", "Dispatch failed"),
    ("order_withdrawn", "Dispatch system withdrew it"),
    ("order_lost", "Order not found"),
    ("result_unknown", "Waiting for order confirmation"),
    ("withdraw_pending", "Withdrawal pending"),
    ("delivery_review", "Check the delivery"),
    ("route_unreachable", "No route between stations"),
    ("order_conflict", "Order details do not match"),
    ("dispatch_paused", "Auto-dispatch is paused"),
    ("weight_unknown", "Product weight missing"),
    ("vehicle_unavailable", "No vehicle available"),
    ("overweight", "Load is too heavy"),
    ("posting_failed", "Stock wasn't updated"),
    ("conflict", "Transfer was edited"),
    ("picking_not_ready", "Transfer was set back"),
    ("picking_changed", "Transfer route changed"),
    ("timeout", "No progress for too long"),
    ("internal_error", "System error"),
]

PRIMARY_ACTION = {
    "mapping_missing": "fix_mapping",
    "operation_invalid": "fix_mapping",
    "rcs_unavailable": "fix_connection",
}


class AgvException(models.Model):
    _name = "agv.exception"
    _description = "Transport task issue"
    _order = "priority, create_date desc"

    name = fields.Char("Title", compute="_compute_title")
    priority = fields.Integer("Priority", compute="_compute_priority", store=True)
    task_id = fields.Many2one("agv.task", "Transport task", required=True, ondelete="cascade", index=True)
    reason_code = fields.Selection(REASON_CODES, "Reason", required=True)
    raw_detail = fields.Text("Raw details")
    detail = fields.Text("Details", compute="_compute_detail")
    state = fields.Selection(
        [("open", "Open"), ("claimed", "In progress"), ("resolved", "Resolved")], "Status",
        default="open", index=True,
    )
    claimed_by = fields.Many2one("res.users", "Handled by")
    action_taken = fields.Char("How it was handled")
    resolved_at = fields.Datetime("Resolved at")
    reason_label = fields.Char("Reason label", compute="_compute_reason_label")
    primary_action = fields.Char(compute="_compute_reason_label")

    @api.depends("reason_code")
    @api.depends_context("lang")
    def _compute_reason_label(self):
        labels = selection_labels(self.env, "agv.exception", "reason_code")
        for record in self:
            record.reason_label = labels.get(record.reason_code, "")
            record.primary_action = PRIMARY_ACTION.get(record.reason_code, "retry")

    @api.depends("reason_code", "raw_detail")
    @api.depends_context("lang")
    def _compute_detail(self):
        Task = self.env["agv.task"]
        for record in self:
            record.detail = Task._explain(record.reason_code, record.raw_detail) if record.reason_code else False

    @api.depends("state")
    def _compute_priority(self):
        order = {"open": 0, "claimed": 1, "resolved": 2}
        for record in self:
            record.priority = order.get(record.state, 3)

    @api.depends("task_id", "reason_code")
    @api.depends_context("lang")
    def _compute_title(self):
        labels = selection_labels(self.env, "agv.exception", "reason_code")
        for record in self:
            ref = record.task_id.odoo_ref or self.env._("Transport task")
            reason = labels.get(record.reason_code, "")
            record.name = f"{ref} · {reason}" if reason else ref

    @api.model
    def history_page(self, only_open=False, limit=60, offset=0):
        domain = [("state", "!=", "resolved")] if only_open else []
        records = self.search(domain, order="create_date desc, id desc", limit=limit, offset=offset)
        _ = self.env._
        today = fields.Date.context_today(self)
        rows = []
        for record in records:
            local = fields.Datetime.context_timestamp(self, record.create_date)
            day = day_label(self.env, local.date(), today)
            who = record.claimed_by.name if record.claimed_by else ""
            if record.state != "resolved":
                outcome = _("Not resolved yet")
            elif record.action_taken == "auto":
                outcome = _("Recovered on its own")
            elif record.action_taken == "cancel":
                outcome = _("%s cancelled the task", who) if who else _("The task was cancelled")
            elif record.action_taken == "retry":
                outcome = _("%s retried", who) if who else _("Retried")
            else:
                outcome = record.action_taken or _("Resolved")
            rows.append(
                {
                    "id": record.id,
                    "task_id": record.task_id.id,
                    "ref": record.task_id.odoo_ref or _("Transport task"),
                    "reason": record.reason_label,
                    "detail": record.detail or "",
                    "open": record.state != "resolved",
                    "outcome": outcome,
                    "day": day,
                    "time": f"{local:%H:%M}",
                }
            )
        return {
            "rows": rows,
            "more": self.search_count(domain) > offset + len(rows),
            "open_count": self.search_count([("state", "!=", "resolved")]),
        }

    def action_open(self):
        self.ensure_one()
        return self.task_id.action_open()

    def action_fix_mapping(self):
        self.ensure_one()
        task = self.task_id
        Map = self.env["agv.location.map"]
        rows = Map.browse()
        if task:
            for location, path in (
                (task.source_location_id, task.source_location),
                (task.target_location_id, task.target_location),
            ):
                rows |= Map.find_for(location, path)
        missing = [
            (loc, path)
            for loc, path in ((task.source_location_id, task.source_location), (task.target_location_id, task.target_location))
            if not Map.find_for(loc, path)
        ]
        if missing:
            location, path = missing[0]
            return {
                "type": "ir.actions.act_window",
                "name": self.env._("New location mapping"),
                "res_model": "agv.location.map",
                "views": [(False, "form")],
                "target": "new",
                "context": {"default_location_id": location.id, "default_odoo_location": path},
            }
        if len(rows) == 1:
            return {
                "type": "ir.actions.act_window",
                "name": self.env._("Location mapping"),
                "res_model": "agv.location.map",
                "res_id": rows.id,
                "views": [(False, "form")],
                "target": "new",
            }
        action = self.env["ir.actions.actions"]._for_xml_id("odoo_agv.action_agv_location_map")
        action["domain"] = [("id", "in", rows.ids)]
        return action

    def action_retry(self):
        self.check_access("read")
        return self.filtered(lambda issue: issue.state != "resolved").mapped("task_id").action_retry()

    def action_cancel(self):
        self.check_access("read")
        return self.filtered(lambda issue: issue.state != "resolved").mapped("task_id").action_cancel()
