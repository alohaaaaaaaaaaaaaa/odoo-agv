"""The WES loop: scan Odoo, dispatch to RCS-Web, poll, post back.

Everything runs inside Odoo's cron. The only outbound calls are short HTTP
requests; the posting itself is an Odoo transaction (``post_agv_move``).

Rules every step follows:
- one task at a time, inside its own savepoint, holding a row lock on the
  task: a failure never undoes other tasks, and the cron and a person
  pressing a button never act on the same task at once;
- the stock picking can change at any moment in Inventory: every step looks
  at it again before acting.
"""
import logging
from datetime import timedelta

import psycopg2

from odoo import fields
from odoo.exceptions import UserError

from .rcs_client import RcsClient, RcsError

_logger = logging.getLogger(__name__)

PICKING_CODES = ("internal", "incoming", "outgoing")
KERNEL_QUEUED = {"CREATED", "RAW", "ACTIVE", "DISPATCHABLE"}
KERNEL_RUNNING = {"DISPATCHED", "BEING_PROCESSED", "TRAVELLING"}
KERNEL_DONE = {"FINISHED"}
KERNEL_FAILED = {"FAILED", "UNROUTABLE"}
KERNEL_WITHDRAWN = {"WITHDRAWN"}
# RCS-Web marks a ledger order LOST when the kernel no longer knows it
KERNEL_LOST = {"LOST"}
KERNEL_LIVE = KERNEL_QUEUED | KERNEL_RUNNING

# how long a task may sit in one state before someone should look at it
STALL_MINUTES = {"dispatched": 15, "transporting": 30, "confirmed": 10}
# reasons the scheduler itself can clear: keep checking and recover on our own
WATCHED = ("order_lost", "timeout", "vehicle_unavailable")
TERMINAL = {"posted", "cancelled", "compensated"}


def is_unreachable(text):
    lowered = text.lower()
    return (
        "连接 RCS-Web 失败" in text
        or "登录失败" in text
        or "没有配置 RCS-Web 地址" in text
        or " 401" in text
        or " 403" in text
        or "timed out" in lowered
    )


def no_vehicle(text):
    """RCS-Web refuses an order up front when no vehicle can run it (409)."""
    return "→ 409" in text and ("没有可执行的车辆" in text or "当前不可执行" in text)


def error_text(exc):
    """A short, human sentence for an unexpected error."""
    if isinstance(exc, UserError):
        return str(exc.args[0] if exc.args else exc)
    first = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
    return first[:300]


def lock_task(env, task):
    """Row-lock ``task`` for this transaction. False when someone else holds it."""
    try:
        with env.cr.savepoint():
            env.cr.execute("SELECT id FROM agv_task WHERE id = %s FOR UPDATE NOWAIT", (task.id,))
    except psycopg2.errors.LockNotAvailable:
        return False
    task.invalidate_recordset()
    return True


class TaskEngine:
    def __init__(self, env):
        self.env = env
        self.client = RcsClient(env)
        self.params = env["ir.config_parameter"].sudo()

    def tick(self):
        self.scan()
        if self.params.get_bool("odoo_agv.auto_dispatch", True):
            self.dispatch()
        self.poll()
        self.post()
        self.watch_stalls()

    def handle_order(self, name):
        """Something happened to this scheduler order: look at its task now."""
        Task = self.env["agv.task"]
        task = Task.search([("rcs_order", "=", name)], limit=1)
        if not task:
            return False
        if task.state in ("dispatched", "transporting"):
            self._isolated(task, lambda: self.poll_one(task))
        elif task.state == "exception" and task.open_exception_code_stored in WATCHED:
            self._isolated(task, lambda: self.recheck(task))
        else:
            return False
        # a delivered load is posted right away, not on the next round
        if task.state == "confirmed" and self.params.get_bool("odoo_agv.posting_enabled", True):
            self._isolated(task, lambda: self.post_one(task))
        return True

    def follow_changes(self):
        """Catch up on every order that changed since last time, in one request.

        Covers notifications that never arrived. Returns False when the
        scheduler has no change feed (older RCS-Web), so the caller can fall
        back to asking about each order.
        """
        cursor = self.params.get_str("odoo_agv.changes_cursor")
        try:
            data = self.client.changes(int(cursor) if cursor else None)
        except RcsError as exc:
            if "→ 404" in str(exc) or "→ 405" in str(exc):
                return False
            raise
        names = {c.get("order") for c in data.get("changes") or [] if c.get("order")}
        for name in names:
            self.handle_order(name)
        if data.get("next") is not None:
            self.params.set_str("odoo_agv.changes_cursor", str(data["next"]))
        return True

    def busy(self):
        """Is anything moving, or waiting on the scheduler, right now?"""
        return bool(self.env["agv.task"].search_count(
            ["|", ("state", "in", ("created", "retrying", "dispatched", "transporting", "confirmed")),
             "&", ("state", "=", "exception"), ("open_exception_code_stored", "in", WATCHED)],
            limit=1,
        ))

    # ---- helpers -----------------------------------------------------------

    def _isolated(self, task, fn):
        """Run ``fn`` locked and in a savepoint; an unexpected failure becomes a stuck task."""
        try:
            with self.env.cr.savepoint():
                if not lock_task(self.env, task):
                    return None  # someone is handling this task right now
                return fn()
        except Exception as exc:  # noqa: BLE001
            _logger.exception("odoo_agv: task %s failed", task.id)
            task.invalidate_recordset()
            try:
                with self.env.cr.savepoint():
                    self._raise(task, "internal_error", error_text(exc))
            except Exception:  # noqa: BLE001
                _logger.exception("odoo_agv: could not record the failure of task %s", task.id)
            return None

    def _stop(self, task, reason):
        """Cancel the task because of its picking; tell the vehicle to stop if it has the order."""
        note = reason
        if task.rcs_order and task.state in ("dispatched", "transporting", "exception", "retrying"):
            try:
                self.client.withdraw(task.rcs_order)
                note += "，已通知车辆停止"
            except RcsError:
                note += "（没能通知调度系统，请到调度系统确认车辆已停止）"
        task._transition("cancelled", actor="system", reason=note)
        task._resolve_exceptions("cancel")

    def _picking_gone(self, task):
        """Stop the task if its picking was deleted or cancelled. True when stopped."""
        picking = task.picking_id
        if not picking:
            self._stop(task, "库存单据已经删除")
            return True
        if picking.state == "cancel":
            self._stop(task, "库存单据已在库存里取消")
            return True
        return False

    # ---- 1. scan -----------------------------------------------------------

    def scan(self):
        Picking = self.env["stock.picking"]
        pickings = Picking.search(
            [
                ("state", "=", "assigned"),
                ("picking_type_id.code", "in", PICKING_CODES),
            ],
            limit=20,
            order="id",
        )
        created = 0
        for picking in pickings:
            if picking.agv_task_ids.filtered(lambda t: t.state not in TERMINAL):
                continue
            line = picking.move_line_ids.filtered(lambda l: (l.quantity or 0) > 0)[:1]
            if not line:
                continue
            if self.env["agv.task"].create_from_picking(picking, line):
                created += 1
        return created

    # ---- 2. dispatch -------------------------------------------------------

    def _mapping(self, task):
        Map = self.env["agv.location.map"]
        source = Map.find_for(task.source_location_id, task.source_location)
        target = Map.find_for(task.target_location_id, task.target_location)
        missing = [
            name
            for name, found in ((task.source_location, source), (task.target_location, target))
            if not found
        ]
        if missing:
            return None, missing
        return (
            source.rcs_location,
            target.rcs_location,
            source.load_operation or "NOP",
            target.unload_operation or "NOP",
        ), []

    def dispatch(self):
        tasks = self.env["agv.task"].search(
            [("state", "in", ("created", "retrying"))], limit=20, order="id"
        )
        for task in tasks:
            self._isolated(task, lambda task=task: self.dispatch_one(task))

    def _picking_ready_for_dispatch(self, task):
        """Only send a vehicle for a picking that still needs one."""
        if self._picking_gone(task):
            return False
        picking = task.picking_id
        if picking.state == "done":
            self._stop(task, "库存单据已在库存里完成，不需要车辆搬运")
            return False
        if picking.state != "assigned":
            # it will come back as a new task when it is ready again
            self._stop(task, "库存单据不再是就绪状态；重新就绪后会自动再建搬运单")
            return False
        return True

    def dispatch_one(self, task):
        """Try a single task now, so 重试 does not wait for the next tick."""
        if task.state not in ("created", "retrying"):
            return False
        if not self._picking_ready_for_dispatch(task):
            return False
        # route and quantity as they are now, not as they were when the task was made
        task._sync_from_picking()
        mapping, missing = self._mapping(task)
        if mapping is None:
            self._raise(task, "mapping_missing", "、".join(missing))
            return False
        source, target, load_op, unload_op = mapping
        destinations = [
            {"locationName": source, "operation": load_op},
            {"locationName": target, "operation": unload_op},
        ]
        attempt = (task.rcs_attempt or 0) + 1
        # a failed order keeps its key in the RCS ledger: retry under a new name
        order_name = task.task_id if attempt == 1 else f"{task.task_id}-{attempt}"
        try:
            result = self.client.create_order(order_name, destinations, idempotency_key=order_name)
        except RcsError as exc:
            text = str(exc)
            if no_vehicle(text):
                # nothing was recorded on the scheduler side: keep the same order name
                self._raise(task, "vehicle_unavailable", text)
                return False
            if is_unreachable(text):
                code = "rcs_unavailable"
            elif "not a valid operation" in text.lower():
                code = "operation_invalid"
            else:
                code = "order_failed"
            task.write({"rcs_attempt": attempt})
            self._raise(task, code, text)
            return False
        task.write(
            {
                "rcs_order": result.get("name") or order_name,
                "rcs_state": result.get("state") or "CREATED",
                "rcs_attempt": attempt,
                "last_error": False,
            }
        )
        task._transition("dispatched", actor="system")
        return True

    # ---- 3. poll -----------------------------------------------------------

    # with a change feed, a moving task is still looked at directly this often,
    # in case the scheduler's own record of it was lost
    QUIET_RECHECK = timedelta(minutes=5)

    def poll(self):
        domain = [("state", "in", ("dispatched", "transporting"))]
        try:
            followed = self.follow_changes()
        except RcsError:
            followed = False
        if followed:
            quiet = fields.Datetime.now() - self.QUIET_RECHECK
            domain += ["|", ("last_polled_at", "=", False), ("last_polled_at", "<", quiet)]
        tasks = self.env["agv.task"].search(domain, limit=50, order="id")
        for task in tasks:
            self._isolated(task, lambda task=task: self.poll_one(task))
        watched = self.env["agv.task"].search(
            [("state", "=", "exception"), ("open_exception_code_stored", "in", WATCHED)], limit=30
        )
        for task in watched:
            self._isolated(task, lambda task=task: self.recheck(task))

    def _route_changed(self, task, target_only=False):
        """What changed in the picking's route since the vehicle was sent, or ''."""
        line, src, dst, _qty = task._picking_route()
        if not line:
            return ""
        changes = []
        if not target_only and task.source_location_id and src and src != task.source_location_id:
            changes.append(f"取货地点从「{task.source_location}」改成了「{src.complete_name}」")
        if task.target_location_id and dst and dst != task.target_location_id:
            changes.append(f"目的地从「{task.target_location}」改成了「{dst.complete_name}」")
        return ("库存单据在搬运途中被改过：" + "；".join(changes)) if changes else ""

    def _read_order(self, task):
        name = task.rcs_order or task.task_id
        detail = self.client.order_detail(name)
        state = str(detail.get("state") or "").upper()
        vehicle = detail.get("vehicle") or detail.get("intended_vehicle") or False
        task.write(
            {
                "rcs_state": state,
                "vehicle": vehicle or task.vehicle,
                "last_polled_at": fields.Datetime.now(),
                "last_error": False,
            }
        )
        return name, state

    def poll_one(self, task):
        if task.state not in ("dispatched", "transporting"):
            return
        if self._picking_gone(task):
            return
        changed = self._route_changed(task)
        if changed:
            self._raise(task, "picking_changed", changed)
            return
        try:
            name, state = self._read_order(task)
        except RcsError as exc:
            if "→ 404" in str(exc):
                # the scheduler has no record of it at all: nobody is driving it
                self._raise(task, "order_lost", f"调度系统找不到订单 {task.rcs_order}")
                return
            # transient: try again next tick; a long silence is caught by watch_stalls
            task.write({"last_error": str(exc)[:2000]})
            return
        if state in KERNEL_FAILED:
            self._raise(task, "order_failed", f"调度订单 {name} 状态 {state}")
        elif state in KERNEL_WITHDRAWN:
            self._raise(task, "order_withdrawn", f"调度订单 {name} 被撤销")
        elif state in KERNEL_LOST:
            self._raise(task, "order_lost", f"调度系统找不到订单 {name}")
        elif state in KERNEL_DONE:
            if task.state == "dispatched":
                task._transition("transporting", actor="opentcs")
            task._transition("confirmed", actor="opentcs")
        elif state in KERNEL_RUNNING and task.state == "dispatched":
            task._transition("transporting", actor="opentcs")

    def recheck(self, task):
        """A stuck task whose cause lives in the scheduler: recover when it moves on."""
        code = task.open_exception_code_stored
        if task.state != "exception" or code not in WATCHED:
            return
        if code == "vehicle_unavailable" and task._state_before_exception() in ("created", "retrying"):
            self._redispatch_when_a_vehicle_is_free(task)
            return
        if not task.rcs_order:
            return
        if self._picking_gone(task):
            return
        try:
            name, state = self._read_order(task)
        except RcsError:
            return
        if state in KERNEL_WITHDRAWN:
            self._raise(task, "order_withdrawn", f"调度订单 {name} 被撤销")
        elif state in KERNEL_FAILED:
            self._raise(task, "order_failed", f"调度订单 {name} 状态 {state}")
        elif state in KERNEL_DONE and task._state_before_exception() != "confirmed":
            task._transition("confirmed", actor="opentcs", reason="调度系统确认已送达，自动恢复")
        elif state in KERNEL_RUNNING and code in ("vehicle_unavailable", "order_lost"):
            # a vehicle took it: back on track. A *timeout* while running stays
            # stuck until it actually arrives, or it would flap every half hour.
            task._transition("transporting", actor="opentcs", reason="车辆已接单，自动恢复")
        elif state in KERNEL_QUEUED and code == "order_lost":
            task._transition("dispatched", actor="opentcs", reason="调度系统重新找到了这单")

    REDISPATCH_SECONDS = 10

    def _redispatch_when_a_vehicle_is_free(self, task):
        """Refused for lack of vehicles: try again, but only when one looks usable."""
        if self._picking_gone(task):
            return
        now = fields.Datetime.now()
        if task.last_polled_at and (now - task.last_polled_at).total_seconds() < self.REDISPATCH_SECONDS:
            return
        task.write({"last_polled_at": now})
        try:
            vehicles = self.client.vehicles() or []
        except RcsError:
            return
        usable = [
            v for v in vehicles
            if v.get("integrationLevel") == "TO_BE_UTILIZED" and v.get("state") not in ("ERROR", "UNAVAILABLE", "UNKNOWN")
        ]
        if not usable:
            return
        task._transition("retrying", actor="system", reason="有车可用了，自动重新派车")
        self.dispatch_one(task)

    # ---- 4. post -----------------------------------------------------------

    def post(self):
        if not self.params.get_bool("odoo_agv.posting_enabled", True):
            return 0
        tasks = self.env["agv.task"].search([("state", "=", "confirmed")], limit=10, order="id")
        posted = 0
        for task in tasks:
            if self._isolated(task, lambda task=task: self.post_one(task)):
                posted += 1
        return posted

    def post_one(self, task):
        if task.state != "confirmed":
            return False
        picking = task.picking_id
        if not picking:
            self._stop(task, "库存单据已经删除")
            return False
        # someone may have handled the picking in Inventory while the vehicle drove
        if picking.state == "done":
            # already posted by hand: stock is right, nothing left to do
            task._transition("posting", actor="system")
            task._transition("posted", actor="system", reason="库存单据已在库存里手动完成")
            return True
        if picking.state == "cancel":
            self._stop(task, "库存单据已在库存里取消")
            return False
        if picking.state != "assigned":
            self._raise(task, "picking_not_ready", picking.state)
            return False
        changed = self._route_changed(task, target_only=True)
        if changed:
            _line, _src, dst, _qty = task._picking_route()
            self._raise(
                task, "picking_changed",
                f"货已按原路线送到「{task.target_location}」，但库存单据的目的地被改成了「{dst.complete_name}」",
            )
            return False
        # the vehicle moved the whole load: post every reserved line of the picking
        lines = [
            {"move_line_id": ml.id, "quantity": ml.quantity}
            for ml in picking.move_line_ids
            if (ml.quantity or 0) > 0
        ]
        if not lines:
            self._raise(task, "posting_failed", "NO_LINES")
            return False
        task._transition("posting", actor="system")
        try:
            with self.env.cr.savepoint():
                result = picking.post_agv_move(task.task_id, lines)
        except Exception as exc:  # noqa: BLE001
            task.invalidate_recordset()
            task._transition("confirmed", actor="system", reason="更新库存出错，已回滚")
            self._raise(task, "posting_failed", error_text(exc))
            return False
        status = (result or {}).get("status")
        if status in ("posted", "duplicate"):
            task._transition("posted", actor="system", reason="重复过账已忽略" if status == "duplicate" else None)
            return True
        task._transition("confirmed", actor="system", reason="更新库存没有完成")
        if status == "conflict":
            self._raise(task, "conflict", "")
        else:
            self._raise(task, "posting_failed", (result or {}).get("reason") or str(result))
        return False

    # ---- 5. stalls ---------------------------------------------------------

    def watch_stalls(self):
        """A task sitting in one state too long is a problem someone should see."""
        now = fields.Datetime.now()
        for state, minutes in STALL_MINUTES.items():
            tasks = self.env["agv.task"].search(
                [("state", "=", state), ("state_since", "<", now - timedelta(minutes=minutes))],
                limit=20,
            )
            for task in tasks:
                self._isolated(task, lambda task=task, minutes=minutes: self._stalled(task, minutes))

    def _stalled(self, task, minutes):
        if task.state not in STALL_MINUTES:
            return
        if task.state == "dispatched" and (task.rcs_state or "").upper() in KERNEL_QUEUED:
            self._raise(task, "vehicle_unavailable", f"已经 {minutes} 分钟没有车接这单")
        else:
            self._raise(task, "timeout", f"已经 {minutes} 分钟没有进展（{task.state_label}）")

    # ---- exceptions --------------------------------------------------------

    def _raise(self, task, code, detail):
        if task.state in TERMINAL:
            return
        Exc = self.env["agv.exception"]
        explained = self.env["agv.task"]._explain(code, detail)
        open_exc = Exc.search(
            [("task_id", "=", task.id), ("state", "in", ("open", "claimed"))], limit=1
        )
        if open_exc:
            if open_exc.reason_code != code or open_exc.detail != explained:
                # one open exception per task, describing the latest cause
                open_exc.write({"reason_code": code, "detail": explained, "state": "open"})
        else:
            Exc.create({"task_id": task.id, "reason_code": code, "detail": explained})
        if task.state != "exception":
            labels = dict(Exc._fields["reason_code"].selection)
            task._transition("exception", actor="system", reason=labels.get(code, code))
        task.write({"last_error": (detail or "")[:2000], "open_exception_code_stored": code})
