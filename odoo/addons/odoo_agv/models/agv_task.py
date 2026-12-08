"""Task state machine, inside Odoo.

The event table is the truth; ``agv.task.state`` is a projection of it. Every
transition goes through :meth:`AgvTask._transition`, which refuses illegal
moves.
"""
import uuid
from html import escape

from odoo import api, fields, models
from odoo.exceptions import UserError

TASK_STATES = [
    ("created", "等待派车"),
    ("dispatched", "已派车"),
    ("transporting", "搬运中"),
    ("confirmed", "已送达"),
    ("posting", "更新库存"),
    ("posted", "已完成"),
    ("exception", "需要处理"),
    ("retrying", "重试中"),
    ("cancelled", "已取消"),
    ("compensated", "已撤销"),
]

TRANSITIONS = {
    "created": {"dispatched", "exception", "cancelled"},
    "dispatched": {"transporting", "confirmed", "exception", "cancelled"},
    "transporting": {"confirmed", "exception", "cancelled"},
    "confirmed": {"posting", "exception", "cancelled"},
    "posting": {"posted", "confirmed", "exception"},
    "posted": {"compensated"},
    # retry resumes from the step that failed, see action_retry
    "exception": {"retrying", "dispatched", "transporting", "confirmed", "cancelled", "compensated"},
    "retrying": {"dispatched", "exception", "cancelled"},
    "cancelled": set(),
    "compensated": set(),
}

TERMINAL = {"posted", "cancelled", "compensated"}
RUNNING = ["created", "dispatched", "transporting", "confirmed", "posting", "retrying"]
FLOW_STEPS = ["created", "dispatched", "transporting", "confirmed", "posted"]
FLOW_LABELS = {
    "created": "等待派车",
    "dispatched": "已派车",
    "transporting": "搬运中",
    "confirmed": "已送达",
    "posted": "库存已更新",
}

# where a task should go back to when 重试 is pressed, by exception reason
RESUME_AT = {
    "posting_failed": "confirmed",
    "conflict": "confirmed",
    "picking_not_ready": "confirmed",
    # decided from the last state before the exception
    "timeout": None,
    "vehicle_unavailable": None,
    "picking_changed": None,
    "internal_error": None,
}
# reasons a plain 重试 can fix without anyone changing anything first
BULK_RETRY = (
    "rcs_unavailable", "order_failed", "order_withdrawn", "order_lost",
    "vehicle_unavailable", "timeout", "internal_error",
)


def compact_time(env, value):
    if not value:
        return ""
    local = fields.Datetime.context_timestamp(env["res.users"], value)
    today = fields.Date.context_today(env["res.users"])
    if local.date() == today:
        return local.strftime("%H:%M")
    if (today - local.date()).days == 1:
        return "昨天 " + local.strftime("%H:%M")
    return f"{local.month}月{local.day}日 {local:%H:%M}"


def fmt_qty(value):
    return f"{value:g}" if value is not None else ""


class AgvTask(models.Model):
    _name = "agv.task"
    _description = "搬运单"
    _order = "create_date desc, id desc"
    _rec_name = "odoo_ref"

    task_id = fields.Char(
        "内部编号", required=True, index=True, copy=False,
        default=lambda self: str(uuid.uuid4()),
    )
    state = fields.Selection(TASK_STATES, "状态", default="created", index=True)
    state_label = fields.Char("状态文字", compute="_compute_state_label")
    state_since = fields.Datetime("进入当前状态", default=fields.Datetime.now, index=True)
    seq = fields.Integer("记录数", default=0)

    picking_id = fields.Many2one("stock.picking", "单据", index=True, ondelete="set null")
    move_line_id = fields.Many2one("stock.move.line", "明细", ondelete="set null")
    quantity = fields.Float("数量")
    goods = fields.Char("搬什么", compute="_compute_goods")
    odoo_ref = fields.Char("单号", index=True)
    source_location_id = fields.Many2one("stock.location", "从", ondelete="set null")
    target_location_id = fields.Many2one("stock.location", "到", ondelete="set null")
    source_location = fields.Char("从（路径）")
    target_location = fields.Char("到（路径）")
    source_short = fields.Char("从", compute="_compute_short")
    target_short = fields.Char("到", compute="_compute_short")

    rcs_order = fields.Char("调度订单", index=True)
    rcs_state = fields.Char("调度状态")
    rcs_attempt = fields.Integer("派单次数", default=0)
    vehicle = fields.Char("车辆")
    when = fields.Char("建单", compute="_compute_when")
    last_error = fields.Text("最后错误")
    last_polled_at = fields.Datetime("最后查询")

    event_ids = fields.One2many("agv.task.event", "task_id", "事件")
    timeline_html = fields.Html("经过", compute="_compute_timeline", sanitize=False)
    stepper_html = fields.Html("进度", compute="_compute_stepper", sanitize=False)
    exception_ids = fields.One2many("agv.exception", "task_id", "异常")
    open_exception_id = fields.Many2one("agv.exception", compute="_compute_open_exception")
    open_exception_reason = fields.Char("为什么卡住", compute="_compute_open_exception")
    open_exception_detail = fields.Text("说明", compute="_compute_open_exception")
    open_exception_code = fields.Char(compute="_compute_open_exception")
    can_retry = fields.Boolean(compute="_compute_open_exception")
    can_dispatch = fields.Boolean(compute="_compute_open_exception")
    auto_dispatch = fields.Boolean(compute="_compute_open_exception")
    # stored copy of the open reason, so tasks can be searched by it
    open_exception_code_stored = fields.Char("卡住原因代码", index=True, copy=False)
    status_line = fields.Char("现在", compute="_compute_status_line")

    # ---- display -----------------------------------------------------------

    @api.depends("create_date")
    def _compute_when(self):
        for task in self:
            task.when = compact_time(self.env, task.create_date)

    def _cancel_note(self):
        last = self.event_ids.filtered(lambda e: e.to_state == "cancelled")[:1]
        if last.reason and last.reason.startswith("库存单据"):
            return last.reason.split("，")[0].split("（")[0]
        return "已取消，库存没有变动"

    @api.depends("state")
    def _compute_state_label(self):
        labels = dict(TASK_STATES)
        for task in self:
            task.state_label = labels.get(task.state, "")

    @api.depends("source_location", "target_location", "source_location_id", "target_location_id")
    def _compute_short(self):
        for task in self:
            task.source_short = task.source_location_id.name or (task.source_location or "").split("/")[-1]
            task.target_short = task.target_location_id.name or (task.target_location or "").split("/")[-1]

    @api.depends("picking_id.move_ids.product_id", "picking_id.move_ids.product_uom_qty", "move_line_id", "quantity")
    def _compute_goods(self):
        for task in self:
            moves = task.picking_id.move_ids.filtered(lambda m: m.state != "cancel")
            if moves:
                first = moves[0]
                text = f"{first.product_id.display_name} × {fmt_qty(first.product_uom_qty)}"
                if len(moves) > 1:
                    text += f" 等 {len(moves)} 种"
                task.goods = text
            elif task.move_line_id:
                task.goods = f"{task.move_line_id.product_id.display_name} × {fmt_qty(task.quantity)}"
            else:
                task.goods = f"{fmt_qty(task.quantity)} 件" if task.quantity else ""

    @api.depends("state", "vehicle", "state_since", "open_exception_reason", "event_ids.reason")
    def _compute_status_line(self):
        """One short sentence: where the task is and what happens next."""
        auto = self.env["ir.config_parameter"].sudo().get_bool("odoo_agv.auto_dispatch", True)
        for task in self:
            vehicle = task.vehicle or "车辆"
            line = {
                "created": "正在找车" if auto else "自动派车已暂停，等你派车",
                "retrying": "正在重新派车",
                "dispatched": f"{vehicle} 正在赶往 {task.source_short}",
                "transporting": f"{vehicle} 正在送往 {task.target_short}",
                "confirmed": "货已送达，马上更新库存",
                "posting": "正在更新库存",
                "posted": "已完成，库存已更新",
                "cancelled": task._cancel_note(),
                "compensated": "已撤销",
                "exception": task.open_exception_reason or "需要处理",
            }.get(task.state, "")
            task.status_line = line

    @api.depends("state", "event_ids.to_state")
    def _compute_stepper(self):
        for task in self:
            reached = "created"
            for event in task.event_ids.sorted("seq"):
                if event.to_state in FLOW_STEPS:
                    reached = event.to_state
            if task.state in FLOW_STEPS:
                reached = task.state
            reached_at = FLOW_STEPS.index(reached)
            stuck = task.state == "exception"
            stopped = task.state in ("cancelled", "compensated")
            # the step being worked on: the one after the last reached step
            current = None if stopped or task.state == "posted" else min(reached_at + 1, len(FLOW_STEPS) - 1)
            parts = ['<div class="agv-stepper%s">' % (" is-stopped" if stopped else "")]
            for position, name in enumerate(FLOW_STEPS):
                classes = "agv-step"
                if position <= reached_at:
                    classes += " is-done"
                elif position == current:
                    classes += " is-current" + (" is-bad" if stuck else "")
                parts.append(
                    f'<div class="{classes}"><span class="agv-step-dot"></span>'
                    f'<span class="agv-step-label">{escape(FLOW_LABELS[name])}</span></div>'
                )
            parts.append("</div>")
            task.stepper_html = "".join(parts)

    @api.depends(
        "event_ids.to_state", "event_ids.reason", "event_ids.occurred_at",
        "event_ids.actor", "state", "exception_ids.detail",
    )
    def _compute_timeline(self):
        labels = dict(TASK_STATES)
        for task in self:
            events = task.event_ids.sorted(
                lambda event: (event.occurred_at or event.create_date, event.seq),
                reverse=True,
            )
            parts = ['<div class="agv-timeline">']
            for index, event in enumerate(events):
                classes = "agv-tl-item"
                if index == 0:
                    classes += " is-current"
                if event.to_state == "exception":
                    classes += " is-bad"
                elif event.to_state == "posted":
                    classes += " is-ok"
                state = escape(labels.get(event.to_state, event.to_state or ""))
                who = escape(event.actor_label or "")
                if who == "系统":
                    who = ""
                note = f'<div class="agv-tl-note">{escape(event.reason)}</div>' if event.reason else ""
                parts.append(
                    f'<div class="{classes}">'
                    f'<span class="agv-tl-dot"></span>'
                    f'<div class="agv-tl-body">'
                    f'<div class="agv-tl-head"><span class="agv-tl-state">{state}</span>'
                    f'<span class="agv-tl-who">{who}</span>'
                    f'<span class="agv-tl-time">{escape(compact_time(self.env, event.occurred_at))}</span></div>'
                    f"{note}</div></div>"
                )
            parts.append("</div>")
            task.timeline_html = "".join(parts)

    @api.depends("exception_ids.state", "exception_ids.reason_code", "exception_ids.detail")
    def _compute_open_exception(self):
        Exc = self.env["agv.exception"]
        labels = dict(Exc._fields["reason_code"].selection)
        auto = self.env["ir.config_parameter"].sudo().get_bool("odoo_agv.auto_dispatch", True)
        for task in self:
            exception = task.exception_ids.filtered(lambda e: e.state in ("open", "claimed"))[:1]
            task.open_exception_id = exception
            task.open_exception_code = exception.reason_code or False
            task.open_exception_reason = labels.get(exception.reason_code) if exception else False
            task.open_exception_detail = exception.detail or False
            task.can_retry = task.state in ("exception", "retrying")
            task.auto_dispatch = auto
            task.can_dispatch = task.state == "created" and not auto

    # ---- transitions -------------------------------------------------------

    def _transition(self, to_state, actor="system", reason=None, event_type=None):
        """Append an event and move the projection. Illegal moves raise."""
        self.ensure_one()
        current = self.state
        if to_state not in TRANSITIONS.get(current, set()):
            labels = dict(TASK_STATES)
            raise UserError(
                f"这单现在是「{labels.get(current, current)}」，不能变成「{labels.get(to_state, to_state)}」。"
            )
        self.env["agv.task.event"].sudo().create(
            {
                "task_id": self.id,
                "seq": self.seq + 1,
                "event_type": event_type or "transition",
                "from_state": current,
                "to_state": to_state,
                "actor": actor,
                "reason": reason,
            }
        )
        self.write({"state": to_state, "seq": self.seq + 1, "state_since": fields.Datetime.now()})
        if to_state in ("cancelled", "compensated"):
            self._resolve_exceptions("cancel")
        elif to_state not in ("exception", "retrying"):
            # retrying keeps the exception open until the retry succeeds
            self._resolve_exceptions("retry" if actor not in ("system", "opentcs", "test") else "auto")
        return True

    @api.model
    def create_from_picking(self, picking, line):
        self.env.cr.execute(
            "SELECT id FROM agv_task WHERE picking_id = %s AND state NOT IN "
            "('posted', 'cancelled', 'compensated') LIMIT 1",
            (picking.id,),
        )
        if self.env.cr.fetchone():
            return self.browse()
        task = self.create(
            {
                "picking_id": picking.id,
                "move_line_id": line.id,
                "quantity": line.quantity or line.product_uom_qty,
                "odoo_ref": picking.name,
                "source_location_id": line.location_id.id,
                "target_location_id": line.location_dest_id.id,
                "source_location": line.location_id.complete_name,
                "target_location": line.location_dest_id.complete_name,
            }
        )
        self.env["agv.task.event"].sudo().create(
            {"task_id": task.id, "seq": 1, "event_type": "created", "to_state": "created", "actor": "system"}
        )
        task.write({"seq": 1})
        return task

    def _picking_route(self):
        """(line, from, to, quantity) as the picking says *now*."""
        self.ensure_one()
        picking = self.picking_id
        line = picking.move_line_ids.filtered(lambda l: (l.quantity or 0) > 0)[:1]
        if not line:
            return line, picking.location_id, picking.location_dest_id, 0.0
        return line, line.location_id, line.location_dest_id, line.quantity

    def _sync_from_picking(self):
        """Take the picking's current route and quantity before sending a vehicle."""
        self.ensure_one()
        line, src, dst, qty = self._picking_route()
        vals = {}
        if line and line != self.move_line_id:
            vals["move_line_id"] = line.id
        if line and qty != self.quantity:
            vals["quantity"] = qty
        if src and src != self.source_location_id:
            vals.update(source_location_id=src.id, source_location=src.complete_name)
        if dst and dst != self.target_location_id:
            vals.update(target_location_id=dst.id, target_location=dst.complete_name)
        if vals:
            self.write(vals)
        return bool(vals)

    def _resolve_exceptions(self, action="retry"):
        """The task moved on; whatever was blocking it no longer applies."""
        open_exceptions = self.exception_ids.filtered(lambda e: e.state in ("open", "claimed"))
        if self.open_exception_code_stored:
            self.write({"open_exception_code_stored": False})
        if open_exceptions:
            open_exceptions.write(
                {
                    "state": "resolved",
                    "action_taken": action,
                    "resolved_at": fields.Datetime.now(),
                    "claimed_by": open_exceptions.claimed_by.id or (self.env.uid if action != "auto" else False),
                }
            )

    def _state_before_exception(self):
        last = self.event_ids.filtered(lambda e: e.to_state == "exception").sorted("seq")[-1:]
        return last.from_state if last else "created"

    # ---- user actions ------------------------------------------------------

    def action_retry(self):
        """Resume from the step that failed; never send a vehicle twice.

        One task: errors are shown. Several (bulk 重试): each is tried on its
        own and the user gets one summary.
        """
        if len(self) == 1:
            self._retry_one()
            return True
        return self._retry_each()

    def _retry_each(self):
        fixed = stuck = 0
        for task in self.filtered(lambda t: t.state in ("exception", "retrying")):
            try:
                with self.env.cr.savepoint():
                    task._retry_one()
            except UserError:
                pass
            if task.state == "exception":
                stuck += 1
            else:
                fixed += 1
        return self._summary(fixed, stuck)

    def _summary(self, fixed, stuck):
        if not fixed and not stuck:
            message, kind = "没有需要重试的搬运单。", "info"
        elif not stuck:
            message, kind = f"{fixed} 张搬运单已经恢复。", "success"
        else:
            message = f"{fixed} 张已经恢复，{stuck} 张还是没成功，点开看原因。"
            kind = "warning"
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "message": message,
                "type": kind,
                "sticky": False,
                "next": {"type": "ir.actions.client", "tag": "soft_reload"},
            },
        }

    def _lock_or_raise(self):
        from ..services.engine import lock_task

        if not lock_task(self.env, self):
            raise UserError("系统正在处理这单，过几秒再试。")

    def _retry_one(self):
        from ..services.engine import TaskEngine

        self.ensure_one()
        task = self
        task._lock_or_raise()
        if task.state not in ("exception", "retrying"):
            raise UserError("这单现在不需要重试。")
        engine = TaskEngine(self.env)
        code = task.open_exception_code
        before = task._state_before_exception()
        resume = RESUME_AT.get(code, "dispatch")
        if resume is None:
            resume = before if before in ("dispatched", "transporting", "confirmed") else "dispatch"
        user = self.env.user.name
        if code == "picking_changed" and resume != "confirmed":
            # the old order goes somewhere that is no longer right: replace it
            if task.rcs_order:
                try:
                    engine.client.withdraw(task.rcs_order)
                except Exception:  # noqa: BLE001
                    raise UserError("没能撤回原来的调度订单，车辆可能还在按旧路线走。请稍后再试。") from None
            resume = "dispatch"
        if resume in ("dispatched", "transporting") and task.rcs_order:
            # the vehicle already has the order: keep watching it
            task._transition(resume, actor=user, reason="继续跟踪调度订单")
            engine.poll_one(task)
        elif resume == "confirmed":
            task._transition("confirmed", actor=user, reason="重新更新库存")
            engine.post_one(task)
        else:
            if task.state == "exception":
                task._transition("retrying", actor=user, reason="重新派车")
            engine.dispatch_one(task)

    def action_dispatch_now(self):
        """Send a vehicle by hand while 自动派车 is off."""
        from ..services.engine import TaskEngine

        engine = TaskEngine(self.env)
        for task in self:
            task._lock_or_raise()
            if task.state != "created":
                raise UserError("这单已经派过车了。")
            engine.dispatch_one(task)
        return True

    @api.model
    def retry_all_stuck(self):
        """The dashboard's 全部重试: everything a plain retry can fix."""
        tasks = self.search(
            [("state", "=", "exception"), ("open_exception_code_stored", "in", BULK_RETRY)]
        )
        return tasks._retry_each()

    def action_cancel(self):
        """Stop the task; if a vehicle already has it, withdraw it too."""
        from ..services.rcs_client import RcsClient, RcsError

        client = None
        for task in self:
            task._lock_or_raise()
            if task.state in TERMINAL:
                raise UserError("这单已经结束，不能再取消。")
            note = "人工取消"
            if task.rcs_order and task.state in ("dispatched", "transporting", "exception", "retrying"):
                client = client or RcsClient(self.env)
                try:
                    client.withdraw(task.rcs_order)
                    note = "人工取消，已通知车辆停止"
                except RcsError:
                    note = "人工取消（没能通知调度系统，请到调度系统确认车辆已停止）"
            task._transition("cancelled", actor=self.env.user.name, reason=note)
            task._resolve_exceptions("cancel")
        return True

    @api.model
    def retry_where(self, domain):
        """Retry every open exception task matching ``domain`` (used after fixing a mapping)."""
        tasks = self.search([("state", "=", "exception")] + domain)
        done = 0
        for task in tasks:
            try:
                with self.env.cr.savepoint():
                    task._retry_one()
                    done += 1 if task.state != "exception" else 0
            except UserError:
                continue
        return done

    @api.model
    def _explain(self, code, detail):
        """One sentence a warehouse person can act on, never a stack trace."""
        text = detail or ""
        lowered = text.lower()
        if code == "operation_invalid" or "not a valid operation" in lowered:
            import re

            match = re.search(r"(\w+) is not a valid operation for location (?:destination )?(.+?)[\"\]\s]*$", text)
            if match:
                return f"站点「{match.group(2).strip()}」不支持动作「{match.group(1)}」。改好库位对照后会自动重新派车。"
            return "库位对照里的装卸动作，车队地图上的站点不支持。改好库位对照后会自动重新派车。"
        if code == "rcs_unavailable":
            if "没有配置" in text:
                return "还没有填写调度系统地址，请在 设置 → 连接调度系统 里填写。"
            if "401" in text or "403" in text or "登录失败" in text:
                return "调度系统的账号或密码不对，请在 设置 → 连接调度系统 里检查。"
            if "timed out" in lowered or "timeout" in lowered:
                return "调度系统没有响应，请检查网络或调度系统是否在运行。"
            return "连不上调度系统，请检查地址和网络。"
        if code == "mapping_missing":
            return f"「{text}」还没有对应的车队站点。配好库位对照后会自动重新派车。"
        if code == "order_failed":
            return "调度系统没有接受这单，可能是站点之间没有可走的路线，或者没有可用的车。"
        if code == "order_withdrawn":
            return "调度系统那边撤销了这单。重试会重新派车。"
        if code == "order_lost":
            return "调度系统里找不到这单了，可能被清理过。重试会重新派车。"
        if code == "posting_failed":
            return "货已送达，但库存没有更新成功。重试只会更新库存，不会再派车。"
        if code == "picking_not_ready":
            state = {"draft": "草稿", "waiting": "等待其他作业", "confirmed": "等待备货"}.get(text, text)
            return (
                f"货已送达，但库存单据在搬运途中被改成了「{state}」，现在不能入账。"
                "请在库存里把单据重新确认到「就绪」，或直接在库存里完成它；之后点重试。"
            )
        if code == "conflict":
            return "单据在搬运过程中被人改过。确认单据后重试，只会更新库存。"
        if code == "timeout":
            return f"{text}。重试会继续跟踪，不会重复派车。"
        if code == "vehicle_unavailable" and "→ 409" in text:
            import re

            why = re.search(r"（(.+?)）", text)
            reason = f"（{why.group(1)}）" if why else ""
            return (
                f"现在没有能接这单的车{reason}：车辆可能都不在线、位置不对，或者到不了这两个站点。"
                "有车可用后会自动派车，不用管它；也可以去调度系统看看车辆状态。"
            )
        if code == "vehicle_unavailable":
            return (
                f"{text}：可能所有车都在忙、没电，或者不在线。"
                "有车接单后会自动恢复；也可以去调度系统看看车辆状态。"
            )
        if code == "picking_changed":
            if text.startswith("货已"):
                return f"{text}。请在库存里把目的地改回去后重试；或者取消这单，在库存里手动处理。"
            return f"{text}。重试会撤回原来的调度订单，按新路线重新派车。"
        if code == "internal_error":
            return f"处理这单时出了意外的错误：{text}。可以重试；如果一直这样，请把技术信息发给管理员。"
        return text[:160]

    # ---- dashboard ---------------------------------------------------------

    @api.model
    def dashboard_data(self):
        """One call for the landing screen."""
        today = fields.Date.context_today(self)
        weekday = "一二三四五六日"[today.weekday()]
        today_label = f"{today.month} 月 {today.day} 日 · 星期{weekday}"
        start = fields.Datetime.to_datetime(str(today))
        # create_date is UTC; context_today is local: compare in local terms
        tz_start = fields.Datetime.context_timestamp(self, start)
        offset = tz_start.utcoffset()
        utc_start = start - offset if offset else start
        today_domain = [("create_date", ">=", utc_start)]
        params = self.env["ir.config_parameter"].sudo()


        connection = {
            "configured": bool(params.get_str("odoo_agv.rcs_url")),
            "ok": bool(params.get_str("odoo_agv.last_ok_at")) and not params.get_str("odoo_agv.last_error"),
            "last_ok": compact_time(self.env, fields.Datetime.to_datetime(params.get_str("odoo_agv.last_ok_at") or None)),
            "error": params.get_str("odoo_agv.last_error"),
            "auto_dispatch": params.get_bool("odoo_agv.auto_dispatch", True),
        }
        exceptions = self.search([("state", "=", "exception")], limit=3, order="state_since")
        return {
            "today": self.search_count(today_domain),
            "active": self.search_count([("state", "in", RUNNING)]),
            # completed today, whenever it was created
            "posted": self.search_count([("state", "=", "posted"), ("state_since", ">=", utc_start)]),
            "exception": self.search_count([("state", "=", "exception")]),
            # stuck for reasons a plain 重试 can fix (e.g. after the scheduler restarted)
            "retryable": self.search_count(
                [("state", "=", "exception"), ("open_exception_code_stored", "in", BULK_RETRY)]
            ),
            "waiting": self.search_count([("state", "=", "created")]),
            "connected": connection["configured"],
            "connection": connection,
            "today_label": today_label,
            "attention": [
                {
                    "id": t.id,
                    "ref": t.odoo_ref,
                    "reason": t.open_exception_reason or "需要处理",
                    "since": compact_time(self.env, t.state_since),
                }
                for t in exceptions
            ],
            "recent": self._recent_rows(8),
        }

    def _recent_rows(self, limit):
        rows = []
        # most recently changed first: what just happened is what matters
        for task in self.search([], limit=limit, order="state_since desc, id desc"):
            rows.append(
                {
                    "id": task.id,
                    "odoo_ref": task.odoo_ref,
                    "state": task.state,
                    "state_label": task.state_label,
                    "from": task.source_short,
                    "to": task.target_short,
                    "goods": task.goods,
                    "vehicle": task.vehicle or "",
                    "when": compact_time(self.env, task.state_since) or task.when,
                }
            )
        return rows

    @api.model
    def _cron_tick(self):
        from ..services.engine import TaskEngine

        return TaskEngine(self.env).tick()

    @api.model
    def _on_order_change(self, change):
        """Called by the RCS-Web webhook. Returns True when a task was looked at."""
        from ..services.engine import TaskEngine

        name = (change or {}).get("order")
        if not name:
            return False
        # the catch-up cursor is moved only by follow_changes: a notification
        # can arrive after an earlier one was lost, and must not skip it
        return TaskEngine(self.env).handle_order(str(name))

    def action_open(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": self.odoo_ref,
            "res_model": "agv.task",
            "res_id": self.id,
            "views": [(False, "form")],
            "target": "current",
        }

    def action_open_picking(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "res_model": "stock.picking",
            "res_id": self.picking_id.id,
            "views": [(False, "form")],
            "target": "current",
        }

    def action_fix_mapping(self):
        self.ensure_one()
        return self.open_exception_id.action_fix_mapping()


class AgvTaskEvent(models.Model):
    _name = "agv.task.event"
    _description = "搬运单经过"
    _order = "occurred_at desc, seq desc"

    task_id = fields.Many2one("agv.task", required=True, ondelete="cascade", index=True)
    seq = fields.Integer("序号")
    event_type = fields.Char("类型")
    from_state = fields.Selection(TASK_STATES, "从")
    to_state = fields.Selection(TASK_STATES, "变成")
    actor = fields.Char("操作者")
    actor_label = fields.Char("谁", compute="_compute_actor_label")
    reason = fields.Char("原因")
    occurred_at = fields.Datetime("时间", default=fields.Datetime.now, index=True)

    ACTOR_LABELS = {"system": "系统", "opentcs": "调度系统", "test": "系统", "user": ""}

    @api.depends("actor")
    def _compute_actor_label(self):
        for event in self:
            event.actor_label = self.ACTOR_LABELS.get((event.actor or "").lower(), event.actor or "")
