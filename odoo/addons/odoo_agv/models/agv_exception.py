"""Why a task is stuck.

An exception belongs to a task and is fixed from the task: the user never
has to learn a second kind of record. This model keeps the history (who
fixed what, when) and the per-reason rules.
"""
from odoo import api, fields, models
from odoo.exceptions import UserError

REASON_CODES = [
    ("rcs_unavailable", "连不上调度系统"),
    ("mapping_missing", "库位还没对照"),
    ("operation_invalid", "装卸动作不对"),
    ("order_failed", "调度系统没接单"),
    ("order_withdrawn", "调度系统撤单了"),
    ("order_lost", "调度系统找不到这单"),
    ("vehicle_unavailable", "没有可用的车"),
    ("posting_failed", "库存没更新成功"),
    ("conflict", "单据被改过"),
    ("picking_not_ready", "库存单据被改回去了"),
    ("picking_changed", "库存单据路线被改了"),
    ("timeout", "太久没有进展"),
    ("internal_error", "系统出错"),
]

# what the primary button does for each reason
PRIMARY_ACTION = {
    "mapping_missing": "fix_mapping",
    "operation_invalid": "fix_mapping",
    "rcs_unavailable": "fix_connection",
}


class AgvException(models.Model):
    _name = "agv.exception"
    _description = "搬运单卡住的原因"
    _order = "priority, create_date desc"

    name = fields.Char("标题", compute="_compute_title")
    priority = fields.Integer("优先级", compute="_compute_priority", store=True)
    task_id = fields.Many2one("agv.task", "搬运单", required=True, ondelete="cascade", index=True)
    reason_code = fields.Selection(REASON_CODES, "为什么卡住", required=True)
    detail = fields.Text("说明")
    state = fields.Selection(
        [("open", "待处理"), ("claimed", "处理中"), ("resolved", "已解决")], "处理状态",
        default="open", index=True,
    )
    claimed_by = fields.Many2one("res.users", "处理人")
    action_taken = fields.Char("怎么处理的")
    resolved_at = fields.Datetime("解决时间")
    reason_label = fields.Char("原因", compute="_compute_reason_label")
    primary_action = fields.Char(compute="_compute_reason_label")

    @api.depends("reason_code")
    def _compute_reason_label(self):
        labels = dict(self._fields["reason_code"].selection)
        for record in self:
            record.reason_label = labels.get(record.reason_code, "")
            record.primary_action = PRIMARY_ACTION.get(record.reason_code, "retry")

    @api.depends("state")
    def _compute_priority(self):
        order = {"open": 0, "claimed": 1, "resolved": 2}
        for record in self:
            record.priority = order.get(record.state, 3)

    @api.depends("task_id", "reason_code")
    def _compute_title(self):
        labels = dict(self._fields["reason_code"].selection)
        for record in self:
            ref = record.task_id.odoo_ref or "搬运单"
            reason = labels.get(record.reason_code, "")
            record.name = f"{ref} · {reason}" if reason else ref

    @api.model
    def history_page(self, only_open=False, limit=60, offset=0):
        """The 处理记录 page: newest first, grouped by day on the client."""
        domain = [("state", "!=", "resolved")] if only_open else []
        records = self.search(domain, order="create_date desc, id desc", limit=limit, offset=offset)
        actions = {"auto": "自动恢复", "retry": "重试", "cancel": "取消了搬运单"}
        today = fields.Date.context_today(self)
        rows = []
        for record in records:
            local = fields.Datetime.context_timestamp(self, record.create_date)
            days = (today - local.date()).days
            day = "今天" if days == 0 else "昨天" if days == 1 else f"{local.month} 月 {local.day} 日"
            if record.state == "resolved":
                how = actions.get(record.action_taken, record.action_taken or "已解决")
                who = record.claimed_by.name if record.claimed_by else ""
                outcome = f"{who} {how}".strip() if how != "自动恢复" else how
            else:
                outcome = "还没解决"
            rows.append(
                {
                    "id": record.id,
                    "task_id": record.task_id.id,
                    "ref": record.task_id.odoo_ref or "搬运单",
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
        """Exceptions are handled on the task itself."""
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
        # one row: open it; none missing yet: create it prefilled; else the list
        missing = [
            (loc, path)
            for loc, path in ((task.source_location_id, task.source_location), (task.target_location_id, task.target_location))
            if not Map.find_for(loc, path)
        ]
        if missing:
            location, path = missing[0]
            return {
                "type": "ir.actions.act_window",
                "name": "新建库位对照",
                "res_model": "agv.location.map",
                "views": [(False, "form")],
                "target": "new",
                "context": {"default_location_id": location.id, "default_odoo_location": path},
            }
        if len(rows) == 1:
            return {
                "type": "ir.actions.act_window",
                "name": "库位对照",
                "res_model": "agv.location.map",
                "res_id": rows.id,
                "views": [(False, "form")],
                "target": "new",
            }
        action = self.env["ir.actions.actions"]._for_xml_id("odoo_agv.action_agv_location_map")
        action["domain"] = [("id", "in", rows.ids)]
        return action

    def action_retry(self):
        for record in self:
            record.write({"claimed_by": self.env.uid, "state": "claimed"})
            record.task_id._retry_one()
            if record.task_id.state == "exception":
                fresh = record.task_id.open_exception_id
                raise UserError(f"还是没成功：{fresh.detail if fresh else '调度系统没接受这单'}")

    def action_cancel(self):
        for record in self:
            record.task_id.action_cancel()
