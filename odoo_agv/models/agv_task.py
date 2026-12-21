import logging
import uuid
from html import escape
from typing import ClassVar

from babel.dates import format_date, format_skeleton
from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools.misc import babel_locale_parse
from odoo.tools.translate import LazyTranslate

from ..services.connection import Connection

_logger = logging.getLogger(__name__)
_lt = LazyTranslate(__name__)

TASK_STATES = [
    ("created", "Waiting for vehicle"),
    ("dispatched", "Vehicle assigned"),
    ("transporting", "In transit"),
    ("confirmed", "Delivered"),
    ("posting", "Updating stock"),
    ("posted", "Done"),
    ("exception", "Needs attention"),
    ("retrying", "Retrying"),
    ("cancelled", "Cancelled"),
    ("compensated", "Reversed"),
]

TRANSITIONS = {
    "created": {"dispatched", "exception", "cancelled"},
    "dispatched": {"transporting", "confirmed", "exception", "cancelled"},
    "transporting": {"confirmed", "exception", "cancelled"},
    "confirmed": {"posting", "exception", "cancelled"},
    "posting": {"posted", "confirmed", "exception"},
    "posted": {"compensated"},
    "exception": {"retrying", "dispatched", "transporting", "confirmed", "cancelled", "compensated"},
    "retrying": {"dispatched", "exception", "cancelled"},
    "cancelled": set(),
    "compensated": set(),
}

TERMINAL = {"posted", "cancelled", "compensated"}
SYSTEM_ACTORS = {"system", "test", None, False}

EVENT_REASONS = (
    _lt("Cancelled by hand"),
    _lt("Previous dispatch result unknown. Check the original order."),
    _lt("Dispatching again"),
    _lt("Goods checked. Previous order was %s."),
    _lt("Delivery reviewed. Inventory handled separately."),
    _lt("Goods verified. Resubmitting the original request."),
    _lt("Following the dispatch order again"),
    _lt("Updating stock again"),
)
RUNNING = ["created", "dispatched", "transporting", "confirmed", "posting", "retrying"]
FLOW_STEPS = ["created", "dispatched", "transporting", "confirmed", "posted"]
FLOW_LABELS = {
    "created": _lt("Queued"),
    "dispatched": _lt("Assigned"),
    "transporting": _lt("In transit"),
    "confirmed": _lt("Delivered"),
    "posted": _lt("Stock updated"),
}

BULK_RETRY = ("rcs_unavailable", "vehicle_unavailable", "timeout")
POSTING_ISSUES = ("posting_failed", "conflict", "picking_not_ready", "delivery_review")


def user_locale(env):
    return babel_locale_parse(env.context.get("lang") or env.user.lang or "en_US")


def day_label(env, day, today):
    days = (today - day).days
    if days == 0:
        return env._("Today")
    if days == 1:
        return env._("Yesterday")
    return format_skeleton("MMMd", day, locale=user_locale(env))


def compact_time(env, value):
    if not value:
        return ""
    local = fields.Datetime.context_timestamp(env["res.users"], value)
    today = fields.Date.context_today(env["res.users"])
    clock = local.strftime("%H:%M")
    if local.date() == today:
        return clock
    return f"{day_label(env, local.date(), today)} {clock}"


def selection_labels(env, model, field):
    return dict(env[model]._fields[field]._description_selection(env))


def fmt_qty(value):
    return f"{value:g}" if value is not None else ""


class AgvTask(models.Model):
    _name = "agv.task"
    _description = "Transport task"
    _order = "create_date desc, id desc"
    _rec_name = "odoo_ref"

    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company, index=True)
    _identity_uniq = models.Constraint("unique(task_id)", "This task ID is already in use.")
    _order_uniq = models.Constraint("unique(rcs_order)", "This dispatch order is already linked to a task.")

    def init(self):
        self.env.cr.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS agv_task_active_move_line
            ON agv_task (move_line_id) WHERE move_line_id IS NOT NULL
            AND state NOT IN ('posted', 'cancelled', 'compensated')
        """)

    task_id = fields.Char(
        "Internal ID", required=True, index=True, copy=False,
        default=lambda self: str(uuid.uuid4()),
    )
    state = fields.Selection(TASK_STATES, "Status", default="created", index=True)
    state_label = fields.Char("Status text", compute="_compute_state_label")
    state_since = fields.Datetime("In this status since", default=fields.Datetime.now, index=True)
    cancelled_by_hand = fields.Boolean("Cancelled by hand", readonly=True, copy=False)
    seq = fields.Integer("Event count", default=0)

    picking_id = fields.Many2one("stock.picking", "Transfer", index=True, ondelete="set null")
    move_line_id = fields.Many2one("stock.move.line", "Move line", ondelete="set null")
    product_id = fields.Many2one("product.product", "Product", index=True)
    priority = fields.Selection([("0", "Normal"), ("1", "Urgent")], "Priority", default="0", index=True)
    scheduled_date = fields.Datetime("Scheduled", index=True)
    quantity = fields.Float("Quantity")
    goods = fields.Char("Goods", compute="_compute_goods")
    odoo_ref = fields.Char("Reference", index=True)
    source_location_id = fields.Many2one("stock.location", "From", ondelete="set null")
    target_location_id = fields.Many2one("stock.location", "To", ondelete="set null")
    source_location = fields.Char("From (path)")
    target_location = fields.Char("To (path)")
    source_short = fields.Char("From", compute="_compute_short")
    target_short = fields.Char("To", compute="_compute_short")

    rcs_order = fields.Char("Dispatch order", index=True)
    rcs_state = fields.Char("Dispatch status")
    dispatch_payload = fields.Json("Dispatch request", copy=False, readonly=True)
    withdraw_intent = fields.Selection(
        [("manual", "Cancel task"), ("system", "Transfer stopped"), ("reroute", "Change route")],
        "Withdrawal reason", copy=False, readonly=True,
    )
    rcs_attempt = fields.Integer("Dispatch attempts", default=0)
    vehicle = fields.Char("Vehicle")
    when = fields.Char("Created", compute="_compute_when")
    last_error = fields.Text("Last error")
    last_polled_at = fields.Datetime("Last checked")

    event_ids = fields.One2many("agv.task.event", "task_id", "Events")
    timeline_html = fields.Html("Timeline", compute="_compute_timeline", sanitize=False)
    stepper_html = fields.Html("Progress", compute="_compute_stepper", sanitize=False)
    exception_ids = fields.One2many("agv.exception", "task_id", "Issues")
    open_exception_id = fields.Many2one("agv.exception", compute="_compute_open_exception")
    open_exception_reason = fields.Char("Why it stopped", compute="_compute_open_exception")
    open_exception_detail = fields.Text("Details", compute="_compute_open_exception")
    open_exception_code = fields.Char(compute="_compute_open_exception")
    can_retry = fields.Boolean(compute="_compute_open_exception")
    can_redispatch = fields.Boolean(compute="_compute_open_exception")
    can_dispatch = fields.Boolean(compute="_compute_open_exception")
    auto_dispatch = fields.Boolean(compute="_compute_open_exception")
    open_exception_code_stored = fields.Char("Issue code", index=True, copy=False)
    status_line = fields.Char("Now", compute="_compute_status_line")


    @api.depends("create_date")
    @api.depends_context("lang")
    def _compute_when(self):
        for task in self:
            task.when = compact_time(self.env, task.create_date)

    def _cancel_note(self):
        last = self.event_ids.filtered(lambda e: e.to_state == "cancelled")[:1]
        if last.event_type == "picking" and last.reason_args:
            return self.env._(last.reason_args)
        return self.env._("Cancelled. Stock was not changed.")

    @api.depends("state")
    @api.depends_context("lang")
    def _compute_state_label(self):
        labels = selection_labels(self.env, "agv.task", "state")
        for task in self:
            task.state_label = labels.get(task.state, "")

    @api.depends("source_location", "target_location", "source_location_id", "target_location_id")
    def _compute_short(self):
        for task in self:
            task.source_short = task.source_location_id.name or (task.source_location or "").split("/")[-1]
            task.target_short = task.target_location_id.name or (task.target_location or "").split("/")[-1]

    @api.depends(
        "picking_id.move_ids.product_id", "picking_id.move_ids.product_uom_qty",
        "move_line_id", "move_line_id.product_id", "product_id", "quantity",
    )
    @api.depends_context("lang")
    def _compute_goods(self):
        for task in self:
            line = task.move_line_id
            if line:
                task.goods = f"{line.product_id.display_name} × {fmt_qty(task.quantity)}"
                continue
            if task.product_id:
                task.goods = f"{task.product_id.display_name} × {fmt_qty(task.quantity)}"
                continue
            moves = task.picking_id.move_ids.filtered(lambda m: m.state != "cancel")
            if moves:
                first = moves[0]
                text = f"{first.product_id.display_name} × {fmt_qty(first.product_uom_qty)}"
                if len(moves) > 1:
                    text = self.env._("%(goods)s and %(count)s more", goods=text, count=len(moves) - 1)
                task.goods = text
            elif task.move_line_id:
                task.goods = f"{task.move_line_id.product_id.display_name} × {fmt_qty(task.quantity)}"
            else:
                if not task.quantity:
                    task.goods = ""
                elif task.quantity == 1:
                    task.goods = self.env._("1 unit")
                else:
                    task.goods = self.env._("%s units", fmt_qty(task.quantity))

    @api.depends("state", "rcs_state", "vehicle", "state_since", "open_exception_reason", "event_ids.reason", "event_ids.reason_args")
    @api.depends_context("lang")
    def _compute_status_line(self):
        params = Connection(self.env)
        auto = params.get_bool("odoo_agv.auto_dispatch", True)
        posting = params.get_bool("odoo_agv.posting_enabled", True)
        for task in self:
            _ = self.env._
            vehicle = task.vehicle or _("The vehicle")
            line = {
                "created": _("Looking for a vehicle") if auto else _("Auto-dispatch is paused. Dispatch it yourself."),
                "retrying": _("Dispatching again"),
                "dispatched": _("%(vehicle)s is on its way to %(place)s", vehicle=vehicle, place=task.source_short),
                "transporting": _("%(vehicle)s is taking it to %(place)s", vehicle=vehicle, place=task.target_short),
                "confirmed": _("Delivered. Updating stock now.") if posting else _("Delivered. Validate the transfer in Inventory."),
                "posting": _("Updating stock"),
                "posted": _("Done. Stock is updated."),
                "cancelled": task._cancel_note(),
                "compensated": _("Reversed"),
                "exception": task.open_exception_reason or _("Needs attention"),
            }.get(task.state, "")
            if task.state == "dispatched" and task.rcs_state == "SUBMITTING":
                line = _("Waiting for the dispatch receipt.")
            task.status_line = line

    @api.depends("state", "event_ids.to_state")
    @api.depends_context("lang")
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
                    f'<span class="agv-step-label">{escape(self.env._(FLOW_LABELS[name]))}</span></div>'
                )
            parts.append("</div>")
            task.stepper_html = "".join(parts)

    @api.depends(
        "event_ids.to_state", "event_ids.reason", "event_ids.reason_args", "event_ids.occurred_at",
        "event_ids.actor", "state", "exception_ids.raw_detail",
    )
    @api.depends_context("lang")
    def _compute_timeline(self):
        labels = selection_labels(self.env, "agv.task", "state")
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
                who = "" if event.actor in SYSTEM_ACTORS else escape(event.actor_label or "")
                reason = event.reason_text
                note = f'<div class="agv-tl-note">{escape(reason)}</div>' if reason else ""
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

    @api.depends("state", "rcs_state", "rcs_order", "exception_ids.state", "exception_ids.reason_code", "exception_ids.raw_detail")
    @api.depends_context("lang")
    def _compute_open_exception(self):
        labels = selection_labels(self.env, "agv.exception", "reason_code")
        auto = Connection(self.env).get_bool("odoo_agv.auto_dispatch", True)
        for task in self:
            exception = task.exception_ids.filtered(lambda e: e.state in ("open", "claimed"))[:1]
            task.open_exception_id = exception
            task.open_exception_code = exception.reason_code or False
            task.open_exception_reason = labels.get(exception.reason_code) if exception else False
            task.open_exception_detail = exception.detail or False
            task.can_redispatch = bool(
                task.state == "exception" and task.rcs_order
                and task.rcs_state in ("WITHDRAWN", "FAILED", "UNROUTABLE")
                and exception.reason_code in ("order_withdrawn", "order_failed")
            )
            task.can_retry = task.state in ("exception", "retrying") and not task.can_redispatch
            task.auto_dispatch = auto
            task.can_dispatch = task.state == "created" and not auto


    def _transition(self, to_state, actor="system", reason=None, event_type=None, reason_args=None):
        self.ensure_one()
        current = self.state
        if to_state not in TRANSITIONS.get(current, set()):
            labels = selection_labels(self.env, "agv.task", "state")
            raise UserError(self.env._(
                "This task is “%(current)s” and can't become “%(target)s”.",
                current=labels.get(current, current), target=labels.get(to_state, to_state),
            ))
        self.env["agv.task.event"].sudo().create(
            {
                "task_id": self.id,
                "seq": self.seq + 1,
                "event_type": event_type or "transition",
                "from_state": current,
                "to_state": to_state,
                "actor": actor,
                "reason": reason,
                "reason_args": reason_args,
            }
        )
        self.write({"state": to_state, "seq": self.seq + 1, "state_since": fields.Datetime.now()})
        if to_state in ("cancelled", "compensated"):
            self._resolve_exceptions("cancel")
        elif to_state not in ("exception", "retrying"):
            self._resolve_exceptions("retry" if actor not in ("system", "opentcs", "test") else "auto")
        return True

    @api.model
    def _create_from_picking(self, picking, line):
        if (picking.company_id != self.env.company or line.company_id != self.env.company
                or line.picking_id != picking or line.quantity <= 0):
            return self.browse()
        for task in self.search([("move_line_id", "=", line.id)]):
            if task.state in ("posted", "compensated"):
                continue
            if task.state == "cancelled" and not task.cancelled_by_hand:
                continue
            return self.browse()
        task = self.create(
            {
                "company_id": picking.company_id.id,
                "picking_id": picking.id,
                "move_line_id": line.id,
                "product_id": line.product_id.id,
                "priority": picking.priority or "0",
                "scheduled_date": picking.scheduled_date,
                "quantity": line.quantity,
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
        self.ensure_one()
        line = self.move_line_id
        picking = (line.picking_id if line else False) or self.picking_id
        if not line:
            return line, picking.location_id if picking else False, picking.location_dest_id if picking else False, 0.0
        return line, line.location_id, line.location_dest_id, line.quantity

    def _adopt_line(self):
        """Re-attach a task to the new move line after Inventory reservation was redone."""
        self.ensure_one()
        picking = self.picking_id
        if not picking or picking.state in ("done", "cancel"):
            return self.env["stock.move.line"]
        lines = picking.move_line_ids.filtered(
            lambda l: (l.quantity or 0) > 0
            and (not self.delivery_snapshot or self._matches_line(l))
            and (not self.rcs_order or self.delivery_snapshot)
            and (not self.product_id or l.product_id == self.product_id)
            and (not self.source_location_id or l.location_id == self.source_location_id)
            and (not self.target_location_id or l.location_dest_id == self.target_location_id)
        )
        claimed = self.env["agv.task"].search(
            [
                ("id", "!=", self.id),
                ("move_line_id", "in", lines.ids),
                ("state", "not in", ("posted", "cancelled", "compensated")),
            ]
        ).mapped("move_line_id")
        if len(lines) != 1 or claimed:
            return self.env["stock.move.line"]
        line = lines
        if line:
            self.write({"move_line_id": line.id, "product_id": line.product_id.id, "quantity": line.quantity})
        return line

    def _sync_from_picking(self):
        self.ensure_one()
        line = self.move_line_id or self._adopt_line()
        if not line or line.picking_id != self.picking_id or self.rcs_order:
            return False
        src, dst, qty = line.location_id, line.location_dest_id, line.quantity
        vals = {}
        if line.product_id != self.product_id:
            vals["product_id"] = line.product_id.id
        if qty != self.quantity:
            vals["quantity"] = qty
        if src and src != self.source_location_id:
            vals.update(source_location_id=src.id, source_location=src.complete_name)
        if dst and dst != self.target_location_id:
            vals.update(target_location_id=dst.id, target_location=dst.complete_name)
        picking = line.picking_id or self.picking_id
        if picking and (picking.priority or "0") != (self.priority or "0"):
            vals["priority"] = picking.priority or "0"
        if picking and picking.scheduled_date != self.scheduled_date:
            vals["scheduled_date"] = picking.scheduled_date
        if vals:
            self.write(vals)
        return bool(vals)

    def _resolve_exceptions(self, action="retry"):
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


    def _for_action(self):
        self.check_access("read")
        if not self.env.su and not self.env.user.has_group("odoo_agv.group_agv_user"):
            raise AccessError(self.env._("You cannot manage transport tasks."))
        if any(task.company_id != self.env.company for task in self):
            raise AccessError(self.env._("Switch to the company that owns this transfer."))
        pickings = self.mapped("picking_id")
        if pickings:
            pickings.check_access("write")
        return self.sudo()

    def action_retry(self):
        tasks = self._for_action()
        if len(tasks) == 1:
            tasks._retry_one()
            return True
        return tasks._retry_each()

    def _retry_each(self):
        from ..services.engine import TaskEngine

        engine = TaskEngine(self.env)
        fixed = stuck = 0
        for task in self.filtered(lambda t: t.state == "exception"):
            try:
                with self.env.cr.savepoint():
                    task._retry_one(bulk=True, engine=engine)
            except UserError:
                pass
            if task.state == "exception":
                stuck += 1
            else:
                fixed += 1
        return self._summary(fixed, stuck)

    def _summary(self, fixed, stuck):
        _ = self.env._
        if not fixed and not stuck:
            message, kind = _("No transport tasks need a retry."), "info"
        elif not stuck:
            message = _("1 transport task is back on track.") if fixed == 1 else _("%s transport tasks are back on track.", fixed)
            kind = "success"
        else:
            message = _("%(fixed)s are back on track. %(stuck)s still failed. Open them to see why.", fixed=fixed, stuck=stuck)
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
            raise UserError(self.env._("The system is working on this task. Try again in a few seconds."))

    def _retry_one(self, bulk=False, automatic=False, engine=None):
        from ..services.engine import KERNEL_LIVE, WATCHED, TaskEngine

        self.ensure_one()
        self._lock_or_raise()
        if self.state not in ("exception", "retrying"):
            raise UserError(self.env._("This task doesn't need a retry."))
        engine = engine or TaskEngine(self.env)
        code = self.open_exception_code_stored
        if bulk and code not in BULK_RETRY:
            return
        if automatic and (self.rcs_order or not engine.params.get_bool("odoo_agv.auto_dispatch", True)):
            return
        if code == "order_conflict" or self.can_redispatch:
            raise UserError(self.env._("Verify the original order and the goods before dispatching again."))
        if code == "delivery_review":
            if self.picking_id.state != "done":
                raise UserError(self.env._("Check the goods and validate the transfer in Inventory first."))
            self.write({"withdraw_intent": False})
        if self.withdraw_intent:
            engine._read_order(self)
            if (self.withdraw_intent and self.open_exception_code_stored == "withdraw_pending"
                    and self.rcs_state in KERNEL_LIVE):
                engine._after_commit(self, "withdraw")
            return
        user = self.env.user.name
        if code in POSTING_ISSUES or self._state_before_exception() == "confirmed":
            self._transition("confirmed", actor=user, reason="Updating stock again")
            engine.post_one(self)
        elif self.rcs_order:
            if code == "picking_changed":
                engine.request_withdraw(self, "reroute")
            elif code in WATCHED:
                engine.recheck(self)
            else:
                engine._read_order(self)
        else:
            if self.state == "exception":
                self._transition("retrying", actor=user, reason="Dispatching again")
            engine.dispatch_one(self, manual=not automatic)

    def action_recover_missing(self):
        from ..services.engine import TaskEngine

        task = self._for_action()
        task.ensure_one()
        if not self.env.user.has_group("odoo_agv.group_agv_manager"):
            raise AccessError(self.env._("Only transport managers can recover a missing order."))
        task._lock_or_raise()
        TaskEngine(task.env).recover_missing(task)
        return True

    def action_close_review(self):
        task = self._for_action()
        task.ensure_one()
        task._lock_or_raise()
        if (not self.env.user.has_group("odoo_agv.group_agv_manager")
                or task.state != "exception"
                or task.open_exception_code_stored not in ("delivery_review", "order_conflict")
                or (task.open_exception_code_stored == "delivery_review"
                    and task.rcs_state not in ("FINISHED", "FAILED", "UNROUTABLE"))
                or (task.picking_id and task.picking_id.state not in ("cancel", "done") and not task.picking_id.agv_skip)):
            raise UserError(self.env._("Reconcile the cancelled or excluded transfer in Inventory first."))
        task.write({"withdraw_intent": False, "cancelled_by_hand": True})
        task._transition("cancelled", actor=self.env.user.name, reason="Delivery reviewed. Inventory handled separately.")
        return True

    def action_redispatch(self):
        from ..services.engine import TaskEngine

        task = self._for_action()
        task.ensure_one()
        task._lock_or_raise()
        if not task.can_redispatch:
            raise UserError(self.env._("Verify the original order and the goods before dispatching again."))
        engine = TaskEngine(task.env)
        task._transition("retrying", actor=self.env.user.name,
                         reason="Goods checked. Previous order was %s.", reason_args=task.rcs_order)
        task.write({"rcs_order": False, "rcs_state": False, "withdraw_intent": False,
                    "dispatch_payload": False, "delivery_snapshot": False})
        engine.dispatch_one(task, manual=True)
        return True

    def action_dispatch_now(self):
        from ..services.engine import TaskEngine

        tasks = self._for_action()
        engine = TaskEngine(tasks.env)
        for task in tasks:
            task._lock_or_raise()
            if task.state != "created":
                raise UserError(self.env._("A vehicle was already dispatched for this task."))
            engine.dispatch_one(task, manual=True)
        return True

    @api.model
    def retry_all_stuck(self):
        tasks = self.search([
            ("company_id", "=", self.env.company.id), ("state", "=", "exception"),
            ("open_exception_code_stored", "in", BULK_RETRY),
        ])
        return tasks._for_action()._retry_each()

    def action_cancel(self):
        from ..services.engine import TaskEngine

        tasks = self._for_action()
        engine = TaskEngine(tasks.env)
        for task in tasks:
            task._lock_or_raise()
            if task.state in TERMINAL:
                raise UserError(self.env._("This task has already finished and can't be cancelled."))
            engine.request_withdraw(task, "manual")
        return True

    @api.model
    def _retry_where(self, domain):
        from ..services.engine import TaskEngine

        engine = TaskEngine(self.env)
        tasks = self.search([("company_id", "=", self.env.company.id), ("state", "=", "exception")] + domain)
        done = 0
        for task in tasks:
            try:
                with self.env.cr.savepoint():
                    task._retry_one(automatic=True, engine=engine)
                    done += 1 if task.state != "exception" else 0
            except UserError:
                continue
        return done

    @api.model
    def _explain(self, code, detail):
        import re

        _ = self.env._
        text = detail or ""
        lowered = text.lower()
        if code == "order_conflict":
            return _("The order or site does not match the saved request. Check both systems before handling the goods.")
        if code in ("order_lost", "result_unknown"):
            return _("The outcome is unknown. Retry only checks the original order. Verify the vehicle and goods in RCS.")
        if code == "withdraw_pending":
            return _("Waiting for withdrawal confirmation. Check the vehicle in RCS. No replacement will be sent.")
        if code == "delivery_review":
            return _("The order ended before cancellation was confirmed. Check the goods and reconcile the transfer in Inventory.")
        if code == "dispatch_paused":
            return _("Auto-dispatch is paused. Dispatch it yourself.")
        if code == "route_unreachable":
            return _("Check the route between the two mapped stations in RCS.")
        if code == "weight_unknown":
            return _("Set a positive product weight to check the load limit.")
        if code == "operation_invalid" or "not a valid operation" in lowered:
            match = re.search(r"(\w+) is not a valid operation for location (?:destination )?(.+?)[\"\]\s]*$", text)
            if match:
                return _(
                    "Station “%(station)s” doesn't support “%(operation)s”. Check the location mapping.",
                    station=match.group(2).strip(), operation=match.group(1),
                )
            return _("Check the station and its supported actions in the location mapping.")
        if code == "rcs_unavailable":
            if "no rcs-web address" in lowered:
                return _("No dispatch system address yet. Add it in Settings.")
            if "401" in text or "403" in text or "login failed" in lowered:
                return _("The dispatch system account or password is wrong. Check them in Settings.")
            if "not rcs-web" in lowered or "did not return api data" in lowered:
                return _("This address doesn't point to the dispatch system. Check the address in Settings.")
            if "timed out" in lowered or "timeout" in lowered:
                return _("The dispatch system isn't responding. Check the network and that the dispatch system is running.")
            return _("Can't reach the dispatch system. Check the address and the network.")
        if code == "mapping_missing":
            if not Connection(self.env).get_bool("odoo_agv.auto_dispatch", True):
                return _("Map “%s” to a fleet station and retry manually.", text)
            return _("“%s” has no fleet station yet. Once the location mapping is set, the task is dispatched again.", text)
        if code == "order_failed":
            return _("The order failed. Check the vehicle, goods and route before dispatching again.")
        if code == "order_withdrawn":
            return _("The order was withdrawn. Check the vehicle and the goods before dispatching again.")
        if code == "posting_failed":
            return _("Delivered, but stock wasn't updated. Retry only updates stock; no vehicle is sent again.")
        if code == "picking_not_ready":
            state = {"draft": _("Draft"), "waiting": _("Waiting another operation"), "confirmed": _("Waiting")}.get(text, text)
            return _(
                "Delivered, but the stock transfer was changed to “%s” during transport, so stock can't be updated. "
                "Set the transfer back to Ready in Inventory, or validate it there, then retry.",
                state,
            )
        if code == "conflict":
            return _("The transfer was edited during transport. Check it, then retry; retry only updates stock.")
        if code == "timeout":
            minutes, _sep, state = text.partition("\n")
            label = selection_labels(self.env, "agv.task", "state").get(state, state)
            if minutes.isdigit():
                return _("No progress for %(minutes)s minutes (%(state)s). Retry keeps following the same order; no vehicle is sent twice.", minutes=minutes, state=label)
            return _("%s. Retry keeps following the same order; no vehicle is sent twice.", text)
        if code == "vehicle_unavailable":
            if "→ 409" in text and not Connection(self.env).get_bool("odoo_agv.auto_dispatch", True):
                return _("Auto-dispatch is paused. Retry once a vehicle is available.")
            if "→ 409" in text:
                why = re.search(r"（(.+?)）|\((.+?)\)", text)
                reason = next((g for g in why.groups() if g), "") if why else ""
                head = _("No vehicle can take this task right now (%s).", reason) if reason else _("No vehicle can take this task right now.")
                return head + " " + _("Vehicles may be offline, in the wrong place, or unable to reach these stations. It is dispatched on its own once a vehicle is available; you can also check the vehicles in the dispatch system.")
            if text.isdigit():
                return _("No vehicle has taken this task for %s minutes. All vehicles may be busy, charging, or offline. It recovers on its own once a vehicle takes it; you can also check the vehicles in the dispatch system.", text)
            return _("%s. It recovers on its own once a vehicle takes it; you can also check the vehicles in the dispatch system.", text)
        if code == "picking_changed":
            if text.startswith("delivered\n"):
                _tag, old, new = (text.split("\n") + ["", ""])[:3]
                return _(
                    "Delivered to “%(old)s” on the original route, but the stock transfer's destination was changed to “%(new)s”. "
                    "Change the destination back in Inventory and retry, or cancel this task and handle the transfer by hand.",
                    old=old, new=new,
                )
            return _("%s. Check the goods. Retry requests withdrawal of any active order first.", text)
        if code == "overweight":
            return _(
                "This task is heavier than the load limit (%s). Lower the quantity, split the transfer, or raise the limit in Settings.",
                text,
            )
        if code == "internal_error":
            return _("Something unexpected went wrong with this task: %s. You can retry; if it keeps happening, send the technical details to your administrator.", text)
        return text[:160]

    @api.model
    def dashboard_data(self):
        self.check_access("read")
        today = fields.Date.context_today(self)
        today_label = format_date(today, "full", locale=user_locale(self.env))
        start = fields.Datetime.to_datetime(str(today))
        tz_start = fields.Datetime.context_timestamp(self, start)
        offset = tz_start.utcoffset()
        utc_start = start - offset if offset else start
        scope = [("company_id", "=", self.env.company.id)]
        today_domain = scope + [("create_date", ">=", utc_start)]
        params = Connection(self.env)


        connection = {
            "configured": bool(params.get_str("odoo_agv.rcs_url")),
            "ok": bool(params.get_str("odoo_agv.last_ok_at")) and not params.get_str("odoo_agv.last_error"),
            "last_ok": compact_time(self.env, fields.Datetime.to_datetime(params.get_str("odoo_agv.last_ok_at") or None)),
            "error": params.get_str("odoo_agv.last_error"),
            "auto_dispatch": params.get_bool("odoo_agv.auto_dispatch", True),
        }
        exceptions = self.search(scope + [("state", "=", "exception")], limit=3, order="state_since")
        return {
            "today": self.search_count(today_domain),
            "active": self.search_count(scope + [("state", "in", RUNNING)]),
            "posted": self.search_count(scope + [("state", "=", "posted"), ("state_since", ">=", utc_start)]),
            "exception": self.search_count(scope + [("state", "=", "exception")]),
            "retryable": self.search_count(
                scope + [("state", "=", "exception"), ("open_exception_code_stored", "in", BULK_RETRY)]
            ),
            "waiting": self.search_count(scope + [("state", "=", "created")]),
            "connected": connection["configured"],
            "connection": connection,
            "today_label": today_label,
            "attention": [
                {
                    "id": t.id,
                    "ref": t.odoo_ref,
                    "reason": t.open_exception_reason or self.env._("Needs attention"),
                    "since": compact_time(self.env, t.state_since),
                }
                for t in exceptions
            ],
            "recent": self._recent_rows(8),
        }

    def _recent_rows(self, limit):
        rows = []
        for task in self.search([("company_id", "=", self.env.company.id)], limit=limit, order="state_since desc, id desc"):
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

        for company in self.env["res.company"].sudo().search([]):
            env = self.sudo().with_context(allowed_company_ids=[company.id]).env
            if not Connection(env).get_str("odoo_agv.rcs_url"):
                continue
            try:
                with env.cr.savepoint():
                    TaskEngine(env).tick()
            except Exception:
                _logger.exception("odoo_agv: transport cycle failed for company %s", company.id)

    @api.model
    def _on_order_change(self, change):
        from ..services.engine import TaskEngine

        name = (change or {}).get("order")
        if not name:
            return False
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
    _description = "Transport task event"
    _order = "occurred_at desc, seq desc"

    task_id = fields.Many2one("agv.task", required=True, ondelete="cascade", index=True)
    seq = fields.Integer("Sequence")
    event_type = fields.Char("Type")
    from_state = fields.Selection(TASK_STATES, "From")
    to_state = fields.Selection(TASK_STATES, "To")
    actor = fields.Char("Actor")
    actor_label = fields.Char("Who", compute="_compute_actor_label")
    reason = fields.Char("Reason")
    reason_args = fields.Char("Reason values")
    reason_text = fields.Char("Reason text", compute="_compute_reason_text")
    occurred_at = fields.Datetime("Time", default=fields.Datetime.now, index=True)

    ACTOR_LABELS: ClassVar[dict] = {"system": _lt("System"), "opentcs": _lt("Dispatch system"), "test": _lt("System"), "user": ""}

    @api.depends("reason", "reason_args")
    @api.depends_context("lang")
    def _compute_reason_text(self):
        for event in self:
            if not event.reason:
                event.reason_text = False
                continue
            if event.reason_args:
                event.reason_text = self.env._(event.reason, self.env._(event.reason_args))
            else:
                event.reason_text = self.env._(event.reason)

    @api.depends("actor")
    @api.depends_context("lang")
    def _compute_actor_label(self):
        for event in self:
            label = self.ACTOR_LABELS.get((event.actor or "").lower())
            event.actor_label = self.env._(label) if label else (event.actor or "")
