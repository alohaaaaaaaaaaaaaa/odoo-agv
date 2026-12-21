import logging
from datetime import datetime, timedelta

import psycopg2
from odoo import api, fields
from odoo.exceptions import UserError
from odoo.tools.translate import LazyTranslate

from .connection import Connection
from .protocol import submission_issue, verified_state, withdrawal_confirmed
from .rcs_client import RcsClient, RcsError

_logger = logging.getLogger(__name__)
_lt = LazyTranslate(__name__)

PICKING_CODES = ("internal", "incoming", "outgoing")
KERNEL_QUEUED = {"CREATED", "RAW", "ACTIVE", "DISPATCHABLE"}
KERNEL_RUNNING = {"DISPATCHED", "BEING_PROCESSED", "TRAVELLING"}
KERNEL_DONE = {"FINISHED"}
KERNEL_FAILED = {"FAILED", "UNROUTABLE"}
KERNEL_WITHDRAWN = {"WITHDRAWN"}
KERNEL_LOST = {"LOST"}
KERNEL_LIVE = KERNEL_QUEUED | KERNEL_RUNNING

STALL_MINUTES = {"dispatched": 15, "transporting": 30, "confirmed": 10}
WATCHED = ("order_lost", "timeout", "vehicle_unavailable", "result_unknown", "withdraw_pending")
TERMINAL = {"posted", "cancelled", "compensated"}

EVENT_REASONS = (
    _lt("The dispatch system withdrew this order."),
    _lt("A vehicle is available. Dispatching again."),
    _lt("A vehicle took the order. Recovered on its own."),
    _lt("Already posted; the duplicate was ignored"),
    _lt("The dispatch system confirmed delivery. Recovered on its own."),
    _lt("The dispatch system found this order again"),
    _lt("The stock transfer is no longer ready; a new task is created when it is ready again"),
    _lt("The stock transfer was cancelled in Inventory"),
    _lt("The stock transfer was deleted"),
    _lt("The stock transfer was done by hand in Inventory"),
    _lt("The stock transfer was done in Inventory, so no vehicle is needed"),
    _lt("The stock transfer changed; a new task is created for its current lines"),
    _lt("The stock transfer was already updated by another task"),
    _lt("The stock transfer is marked as not using AGV"),
    _lt("Updating stock did not finish"),
    _lt("Updating stock failed and was rolled back"),
)


def is_unreachable(text):
    lowered = text.lower()
    return (
        "can't connect to rcs-web" in lowered
        or "login failed" in lowered
        or "no rcs-web address" in lowered
        or " 401" in text
        or " 403" in text
        or "timed out" in lowered
    )


def error_text(exc):
    if isinstance(exc, UserError):
        return str(exc.args[0] if exc.args else exc)
    first = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
    return first[:300]


def lock_task(env, task):
    try:
        with env.cr.savepoint():
            env.cr.execute("SELECT id FROM agv_task WHERE id = %s FOR UPDATE NOWAIT", (task.id,))
            if not env.cr.fetchone():
                return False
    except psycopg2.errors.LockNotAvailable:
        return False
    task.invalidate_recordset()
    return True


class TaskEngine:
    def __init__(self, env):
        self.env = env
        self.client = RcsClient(env)
        self.params = Connection(env)
        self.scope = [("company_id", "=", env.company.id)]
        self.scheduled = set()
        # Share failures between post-commit callbacks, never database cursors
        # or environments. Creation and withdrawal have separate budgets.
        self.offline = {}

    def _tasks(self, domain, **kwargs):
        return self.env["agv.task"].search(self.scope + domain, **kwargs)

    def tick(self):
        self.scheduled.clear()
        self.offline = {}
        self.scan()
        if self.params.get_bool("odoo_agv.auto_dispatch", True):
            self.dispatch()
        self.poll()
        self.post()
        self.watch_stalls()

    def handle_order(self, name):
        task = self._tasks([("rcs_order", "=", name)], limit=1)
        if not task or task.id in self.scheduled:
            return False
        if task.state in ("dispatched", "transporting"):
            self._isolated(task, lambda: self.poll_one(task))
        elif task.state == "exception" and task.open_exception_code_stored in WATCHED:
            self._isolated(task, lambda: self.recheck(task))
        else:
            return False
        if task.state == "confirmed":
            self._isolated(task, lambda: self.post_one(task))
        return True

    def follow_changes(self):
        cursor = self.params.get_str("odoo_agv.changes_cursor")
        after = int(cursor) if cursor and cursor.isdecimal() else None
        try:
            data = self.client.changes(after)
            if not isinstance(data, dict) or not isinstance(data.get("changes"), list):
                return False
            changes = data["changes"]
            position = data.get("next")
            if type(position) is not int or position < 0:
                return False
            if after and not changes and position == after:
                # A restored RCS may be behind the Odoo backup. An empty page
                # echoes 'after', so ask for the actual high-water mark.
                latest = self.client.changes()
                high = latest.get("next") if isinstance(latest, dict) else None
                if type(high) is int and 0 <= high < after:
                    position = high
        except RcsError as exc:
            if exc.kind in ("http_404", "http_405") or "→ 404" in str(exc) or "→ 405" in str(exc):
                return False
            raise
        if after is None or position < after:
            # Record the recovery queue and cursor in the same transaction.
            # Polling drains the oldest rows first, even across restarts.
            self._tasks([("state", "in", ("dispatched", "transporting"))]).write({"last_polled_at": False})
        if any(not isinstance(row, dict) or not isinstance(row.get("order"), str) for row in changes):
            return False
        for name in dict.fromkeys(row["order"] for row in changes):
            self.handle_order(name)
        if position != after:
            self.params.set_str("odoo_agv.changes_cursor", str(position))
        return True

    def busy(self):
        return bool(self.env["agv.task"].search_count(
            self.scope + ["|", ("state", "in", ("created", "retrying", "dispatched", "transporting", "confirmed")),
             "&", ("state", "=", "exception"), ("open_exception_code_stored", "in", WATCHED)],
            limit=1,
        ))


    def _isolated(self, task, fn):
        try:
            with self.env.cr.savepoint():
                if not lock_task(self.env, task):
                    return None
                return fn()
        except Exception as exc:
            _logger.exception("odoo_agv: task %s failed", task.id)
            task.invalidate_recordset()
            try:
                with self.env.cr.savepoint():
                    self._raise(task, "internal_error", error_text(exc))
            except Exception:
                _logger.exception("odoo_agv: could not record the failure of task %s", task.id)
            return None

    def _after_commit(self, task, operation):
        """The durable order identity must survive any subsequent HTTP failure."""
        registry, uid = self.env.registry, self.env.uid
        task_id, company_id, name = task.id, task.company_id.id, task.rcs_order
        self.scheduled.add(task_id)
        offline = self.offline
        channel = "withdraw" if operation == "withdraw" else "create"

        def send():
            try:
                with registry.cursor() as cr:
                    env = api.Environment(cr, uid, {"allowed_company_ids": [company_id]}, su=True)
                    record = env["agv.task"].browse(task_id)
                    if lock_task(env, record) and record.company_id.id == company_id and record.rcs_order == name:
                        sender = TaskEngine(env)
                        if operation != "withdraw" and (
                            record.state != "dispatched" or record.rcs_state != "SUBMITTING" or record.withdraw_intent
                        ):
                            return
                        if operation == "withdraw" and not record.withdraw_intent:
                            return
                        if channel in offline:
                            if operation == "create":
                                sender._rejected(record, "rcs_unavailable", offline[channel])
                            elif operation == "recover":
                                sender._raise(record, "result_unknown", offline[channel])
                            else:
                                sender._raise(record, "withdraw_pending", offline[channel])
                            return
                        sender._send_prepared(record, operation)
                        if sender.client.down:
                            offline[channel] = sender.client.down
            except Exception:
                # A later tick queries this same order, never a replacement.
                _logger.exception("odoo_agv: could not confirm %s for %s", operation, name)

        self.env.cr.postcommit.add(send)

    def _endpoint(self):
        return {
            "base": (self.params.get_str("odoo_agv.rcs_url") or "").rstrip("/"),
            "site": self.params.get_str("odoo_agv.site_code") or "",
        }

    def _bound(self, task):
        payload = task.dispatch_payload
        if not task.rcs_order:
            return True
        return bool(payload and payload.get("order") == task.rcs_order
                    and all(payload.get(k) == v for k, v in self._endpoint().items()))

    def recover_missing(self, task):
        """Operator-verified recovery after a crash, using only the original request."""
        payload = task.dispatch_payload
        if (task.state != "exception" or task.open_exception_code_stored != "order_lost"
                or task.rcs_state not in ("SUBMITTING", "RECONCILING") or task.withdraw_intent
                or not payload or not payload.get("destinations") or not self._bound(task)
                or not task._delivery_matches() or not task.picking_id or task.picking_id.agv_skip
                or task.picking_id.state != "assigned" or not self._check_load_limit(task)):
            raise UserError(self.env._("The original request cannot be verified. Check the order in RCS."))
        try:
            self.client.order_detail(task.rcs_order)
        except RcsError as exc:
            if exc.kind != "http_404" or exc.code != "ORDER_NOT_FOUND":
                raise UserError(self.env._("RCS has not confirmed that the original order is missing.")) from exc
        else:
            self._read_order(task)
            return
        task.write({"rcs_state": "SUBMITTING", "last_polled_at": False})
        task._transition("dispatched", actor=self.env.user.name, reason="Goods verified. Resubmitting the original request.")
        self._after_commit(task, "recover")

    def _send_prepared(self, task, operation):
        if task.state in TERMINAL or not task.rcs_order:
            return
        if not self._bound(task):
            self._raise(task, "order_conflict", task.rcs_order)
            return
        if operation == "withdraw":
            if task.withdraw_intent and task.open_exception_code_stored == "withdraw_pending":
                self._send_withdrawal(task)
            return
        if task.state != "dispatched" or task.rcs_state != "SUBMITTING" or task.withdraw_intent:
            return
        payload = task.dispatch_payload
        picking = task.picking_id
        if (not picking or picking.agv_skip or picking.state != "assigned"
                or not task._delivery_matches() or payload["order"] != task.rcs_order):
            note = self.env._("The stock line changed before dispatch.")
            if operation == "recover":
                self._raise(task, "result_unknown", note)
            else:
                self._rejected(task, "picking_changed", note)
            return
        if operation != "recover" and not payload["manual"] and not self.params.get_bool("odoo_agv.auto_dispatch", True):
            self._rejected(task, "dispatch_paused", "")
            return
        try:
            result = self.client.create_order(task.rcs_order, payload["destinations"], idempotency_key=task.rcs_order)
        except RcsError as exc:
            code, keep = submission_issue(exc)
            if operation == "recover" and not keep:
                code, keep = "result_unknown", True
            if keep:
                task.write({"rcs_state": exc.state or "RECONCILING"})
                self._raise(task, code, str(exc))
            else:
                self._rejected(task, code, str(exc))
            return
        state = str(result.get("state") or "").upper()
        task.write({"rcs_state": state, "last_error": False})
        if state not in KERNEL_LIVE:
            # A replay may already be terminal. Verify its route via detail.
            self._raise(task, "result_unknown", task.rcs_order)

    def _rejected(self, task, code, detail):
        # Only explicit pre-dispatch rejections may release a reserved name.
        task.write({"rcs_order": False, "rcs_state": False, "rcs_attempt": task.rcs_attempt - 1,
                    "dispatch_payload": False, "delivery_snapshot": False, "last_polled_at": fields.Datetime.now()})
        self._raise(task, code, detail)

    def _cancelled(self, task, intent, reason=None):
        manual = intent == "manual"
        task.write({"withdraw_intent": False, "cancelled_by_hand": manual})
        if manual:
            task._transition("cancelled", actor=self.env.user.name, reason="Cancelled by hand")
        else:
            task._transition("cancelled", actor="system", reason="%s", event_type="picking",
                             reason_args=reason or "The dispatch system withdrew this order.")

    def _stop(self, task, reason):
        self.request_withdraw(task, "system", reason)

    def request_withdraw(self, task, intent, reason=None):
        if task.open_exception_code_stored == "order_conflict" or not self._bound(task):
            self._raise(task, "order_conflict", task.rcs_order)
            return
        if not task.rcs_order or (task.rcs_state in KERNEL_WITHDRAWN and task.open_exception_code_stored == "order_withdrawn"):
            self._cancelled(task, intent, reason)
            return
        if task.rcs_state in KERNEL_DONE | KERNEL_FAILED or task.state == "confirmed":
            self._raise(task, "delivery_review", task.rcs_order)
            return
        if task.withdraw_intent and (intent != "manual" or task.withdraw_intent == "manual"):
            return
        task.write({"withdraw_intent": intent})
        self._raise(task, "withdraw_pending", reason or task.rcs_order)
        self._after_commit(task, "withdraw")

    def _send_withdrawal(self, task):
        try:
            response = self.client.withdraw(task.rcs_order)
        except RcsError as exc:
            self._raise(task, "withdraw_pending", str(exc))
            return
        if withdrawal_confirmed(response):
            self._withdrawn(task)
        else:
            task.write({"rcs_state": "WITHDRAWING"})

    def _withdrawn(self, task):
        task.write({"rcs_state": "WITHDRAWN"})
        if task.withdraw_intent in ("manual", "system"):
            self._cancelled(task, task.withdraw_intent)
        else:
            task.write({"withdraw_intent": False})
            self._raise(task, "order_withdrawn", task.rcs_order)

    def _picking_gone(self, task):
        picking = self._task_picking(task)
        if not picking:
            self._stop(task, "The stock transfer was deleted")
            return True
        if picking.state == "cancel":
            self._stop(task, "The stock transfer was cancelled in Inventory")
            return True
        if picking.agv_skip:
            self._stop(task, "The stock transfer is marked as not using AGV")
            return True
        return False


    def scan(self):
        held = self._tasks([
            "|", ("state", "not in", list(TERMINAL)),
            "&", ("state", "=", "cancelled"), ("cancelled_by_hand", "=", True),
        ])
        blocked = set()
        for task in held:
            if not task.picking_id or task.picking_id.state in ("done", "cancel"):
                continue
            if not task.move_line_id and (task.state == "cancelled" or not self._isolated(task, task._adopt_line)):
                blocked.add(task.picking_id.id)
            if task.rcs_order and not task._delivery_matches():
                blocked.add(task.picking_id.id)
                if task.move_line_id:
                    blocked.add(task.move_line_id.picking_id.id)
        covered = held.mapped("move_line_id").ids
        domain = self.scope + [
            ("picking_id", "not in", list(blocked)),
            ("picking_id.state", "=", "assigned"),
            ("picking_id.picking_type_id.code", "in", PICKING_CODES),
            ("picking_id.agv_skip", "=", False),
            ("quantity", ">", 0),
        ]
        if covered:
            domain.append(("id", "not in", list(covered)))
        lines = self.env["stock.move.line"].search(domain, limit=100, order="id")
        lines = lines.sorted(
            key=lambda l: (l.picking_id.priority != "1", l.picking_id.scheduled_date or datetime.max, l.id)
        )
        created = 0
        for line in lines:
            if line.picking_id.state != "assigned":
                continue
            if self.env["agv.task"]._create_from_picking(line.picking_id, line):
                created += 1
        return created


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
        tasks = self._tasks([("state", "in", ("created", "retrying"))])
        tasks = tasks.sorted(
            key=lambda t: (t.priority != "1", t.scheduled_date or datetime.max, t.id)
        )[:20]
        for task in tasks:
            self._isolated(task, lambda task=task: self.dispatch_one(task))

    def _task_picking(self, task):
        return task.picking_id

    def _waiting_for_lines(self, task):
        """True while another line of the same transfer has not been delivered yet."""
        picking = self._task_picking(task)
        if not picking:
            return False
        for line in picking.move_line_ids.filtered(lambda l: (l.quantity or 0) > 0):
            tasks = self._tasks([("move_line_id", "=", line.id)])
            if any(t.state not in ("confirmed", "posted", "cancelled", "compensated") for t in tasks):
                return True
            if not any(t.state in ("confirmed", "posted") for t in tasks):
                return True
        return False

    def _task_weight_kg(self, task):
        line = task.move_line_id
        product = line.product_id if line else False
        if not line or not product or not product.weight:
            return 0.0
        qty = line.uom_id._compute_quantity(line.quantity or 0, product.uom_id)
        weight = qty * product.weight
        weight_uom = product.product_tmpl_id._get_weight_uom_id_from_ir_config_parameter()
        return weight_uom._compute_quantity(weight, self.env.ref("uom.product_uom_kgm"))

    def _check_load_limit(self, task):
        limit = float(self.params.get_str("odoo_agv.max_load_kg") or 0)
        if limit <= 0:
            return True
        weight = self._task_weight_kg(task)
        if weight <= 0:
            self._raise(task, "weight_unknown", task.odoo_ref)
            return False
        if weight > limit + 1e-9:
            self._raise(task, "overweight", f"{weight:g} kg > {limit:g} kg")
            return False
        return True

    def _picking_ready_for_dispatch(self, task):
        if self._picking_gone(task):
            return False
        picking = self._task_picking(task)
        if picking.state == "done":
            self._stop(task, "The stock transfer was done in Inventory, so no vehicle is needed")
            return False
        if picking.state != "assigned":
            self._stop(task, "The stock transfer is no longer ready; a new task is created when it is ready again")
            return False
        return True

    def dispatch_one(self, task, manual=False):
        if task.state not in ("created", "retrying"):
            return False
        if task.rcs_order or task.company_id != self.env.company:
            return False
        if not manual and not self.params.get_bool("odoo_agv.auto_dispatch", True):
            return False
        if not self._picking_ready_for_dispatch(task):
            return False
        task._sync_from_picking()
        line = task.move_line_id
        if not line or line.picking_id != task.picking_id or line.company_id != task.company_id or line.quantity <= 0:
            self._raise(task, "picking_changed", self.env._("The stock line for this task no longer exists."))
            return False
        if not self._check_load_limit(task):
            return False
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
        order_name = task.task_id if attempt == 1 else f"{task.task_id}-{attempt}"
        task._capture_delivery()
        task.write({
            "rcs_order": order_name,
            "rcs_attempt": attempt,
            "rcs_state": "SUBMITTING",
            "dispatch_payload": {**self._endpoint(), "order": order_name,
                                 "destinations": destinations, "manual": manual},
            "last_error": False, "last_polled_at": False, "vehicle": False,
        })
        task._transition("dispatched", actor="system")
        self._after_commit(task, "create")
        return True

    QUIET_RECHECK = timedelta(minutes=5)

    def poll(self):
        domain = [("state", "in", ("dispatched", "transporting"))]
        # Local stock changes do not produce RCS events. Never throttle them.
        active = self._tasks([
            "|", ("state", "in", ("dispatched", "transporting")),
            "&", ("state", "=", "exception"), ("rcs_order", "!=", False),
        ])
        for task in active:
            if task.id in self.scheduled or task.withdraw_intent:
                continue
            if task.state == "exception":
                # Preserve the specific issue until an operator intervenes.
                if task.open_exception_code_stored in ("order_conflict", "delivery_review"):
                    continue
                if not task.picking_id or task.picking_id.agv_skip or task.picking_id.state == "cancel":
                    self._isolated(task, lambda task=task: self._picking_gone(task))
            elif self._local_change(task):
                self._isolated(task, lambda task=task: self._check_local(task))
        try:
            followed = self.follow_changes()
        except RcsError:
            followed = False
        if followed:
            quiet = fields.Datetime.now() - self.QUIET_RECHECK
            domain += ["|", ("last_polled_at", "=", False), ("last_polled_at", "<", quiet)]
        tasks = self._tasks(domain, limit=50, order="last_polled_at asc nulls first, id")
        for task in tasks:
            if task.id not in self.scheduled:
                self._isolated(task, lambda task=task: self.poll_one(task))
        watched = self._tasks(
            [("state", "=", "exception"), ("open_exception_code_stored", "in", WATCHED)],
            limit=30, order="last_polled_at asc nulls first, id",
        )
        for task in watched:
            if task.id not in self.scheduled:
                self._isolated(task, lambda task=task: self.recheck(task))

    def _local_change(self, task):
        picking = task.picking_id
        return (not picking or picking.agv_skip or picking.state == "cancel"
                or (picking.state == "assigned" and task.delivery_snapshot and not task._delivery_matches()))

    def _check_local(self, task):
        if task.withdraw_intent or task.open_exception_code_stored == "withdraw_pending":
            return False
        if task.state not in ("dispatched", "transporting", "exception"):
            return True
        if self._picking_gone(task):
            return True
        if task.picking_id.state == "assigned" and task.delivery_snapshot and not task._delivery_matches():
            detail = self._route_changed(task) or self.env._("The stock line changed during transport.")
            self._raise(task, "picking_changed", detail)
            return True
        return False

    def _route_changed(self, task, target_only=False):
        line, src, dst, _qty = task._picking_route()
        if not line:
            return ""
        _ = self.env._
        changes = []
        if not target_only and task.source_location_id and src and src != task.source_location_id:
            changes.append(_("pick-up changed from “%(old)s” to “%(new)s”", old=task.source_location, new=src.complete_name))
        if task.target_location_id and dst and dst != task.target_location_id:
            changes.append(_("destination changed from “%(old)s” to “%(new)s”", old=task.target_location, new=dst.complete_name))
        if not changes:
            return ""
        return _("The stock transfer was changed during transport: %s", "; ".join(changes))

    def _read_order(self, task):
        if not task.rcs_order or not self._bound(task):
            self._raise(task, "order_conflict", task.rcs_order)
            return
        task.write({"last_polled_at": fields.Datetime.now()})
        try:
            detail = self.client.order_detail(task.rcs_order)
        except RcsError as exc:
            if task.withdraw_intent or task.open_exception_code_stored == "withdraw_pending":
                self._raise(task, "withdraw_pending", str(exc))
            elif exc.kind == "http_404" or "→ 404" in str(exc):
                self._raise(task, "order_lost", task.rcs_order)
            elif task.rcs_state == "SUBMITTING" or exc.state == "RECONCILING":
                self._raise(task, "result_unknown", str(exc))
            else:
                task.write({"last_error": str(exc)[:2000]})
            return
        payload = task.dispatch_payload
        if not payload.get("legacy"):
            stops = detail.get("destinations")
            if not isinstance(stops, list) or any(not isinstance(d, dict) for d in stops):
                self._raise(task, "result_unknown", task.rcs_order)
                return
            observed = [{"locationName": d.get("location"), "operation": d.get("operation")} for d in stops]
            if observed != payload["destinations"] or detail.get("name") != payload["order"]:
                self._raise(task, "order_conflict", task.rcs_order)
                return
        state = verified_state(detail)
        task.write({
            "rcs_state": state,
            "vehicle": detail.get("vehicle") or detail.get("intended_vehicle") or task.vehicle,
            "last_error": False,
        })
        if state in KERNEL_WITHDRAWN:
            self._withdrawn(task)
        elif task.withdraw_intent or task.open_exception_code_stored == "withdraw_pending":
            if state in KERNEL_DONE | KERNEL_FAILED:
                self._raise(task, "delivery_review", task.rcs_order)
            else:
                self._raise(task, "withdraw_pending", task.rcs_order)
        elif state in KERNEL_FAILED:
            self._raise(task, "order_failed", task.rcs_order)
        elif state in KERNEL_LOST:
            self._raise(task, "order_lost", task.rcs_order)
        elif state in KERNEL_DONE:
            if task.state == "dispatched":
                task._transition("transporting", actor="opentcs")
            task._transition("confirmed", actor="opentcs")
        elif state in KERNEL_RUNNING:
            if task.state == "dispatched" or (task.state == "exception" and task.open_exception_code_stored != "timeout"):
                task._transition("transporting", actor="opentcs")
        elif state in KERNEL_QUEUED:
            if task.state == "exception" and task.open_exception_code_stored in ("order_lost", "result_unknown"):
                task._transition("dispatched", actor="opentcs", reason="The dispatch system found this order again")
        elif state == "WITHDRAWING":
            self._raise(task, "withdraw_pending", task.rcs_order)
        else:
            self._raise(task, "result_unknown", task.rcs_order)

    def poll_one(self, task):
        if task.state in ("dispatched", "transporting") and not self._check_local(task):
            self._read_order(task)

    def recheck(self, task):
        code = task.open_exception_code_stored
        if task.state != "exception" or code not in WATCHED:
            return
        if code == "vehicle_unavailable" and not task.rcs_order:
            self._redispatch_when_a_vehicle_is_free(task)
            return
        if task.rcs_order and not self._check_local(task):
            self._read_order(task)

    REDISPATCH_SECONDS = 10

    def _redispatch_when_a_vehicle_is_free(self, task):
        if self._picking_gone(task):
            return
        now = fields.Datetime.now()
        if task.last_polled_at and (now - task.last_polled_at).total_seconds() < self.REDISPATCH_SECONDS:
            return
        task.write({"last_polled_at": now})
        if not self.params.get_bool("odoo_agv.auto_dispatch", True):
            return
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
        task._transition("retrying", actor="system", reason="A vehicle is available. Dispatching again.")
        self.dispatch_one(task)


    def post(self):
        tasks = self._tasks([("state", "=", "confirmed")], order="id")
        posted = 0
        for task in tasks:
            if self._isolated(task, lambda task=task: self.post_one(task)):
                posted += 1
        return posted

    def post_one(self, task):
        if task.state != "confirmed":
            return False
        picking = self._task_picking(task)
        if not picking:
            self._stop(task, "The stock transfer was deleted")
            return False
        if picking.state == "done":
            reason = "The stock transfer was done by hand in Inventory"
            if picking.agv_task_id and picking.agv_task_id != task.task_id:
                reason = "The stock transfer was already updated by another task"
            task._transition("posting", actor="system")
            task._transition("posted", actor="system", reason=reason)
            return True
        if picking.state == "cancel":
            self._stop(task, "The stock transfer was cancelled in Inventory")
            return False
        if picking.agv_skip:
            self._stop(task, "The stock transfer is marked as not using AGV")
            return False
        if not self.params.get_bool("odoo_agv.posting_enabled", True):
            return False
        if picking.state != "assigned":
            self._raise(task, "picking_not_ready", picking.state)
            return False
        if not task.move_line_id:
            task._adopt_line()
        if not task.move_line_id:
            self._raise(task, "picking_changed", self.env._("The stock line for this task no longer exists."))
            return False
        changed = self._route_changed(task, target_only=True)
        if changed:
            _line, _src, dst, _qty = task._picking_route()
            self._raise(
                task, "picking_changed",
                f"delivered\n{task.target_location}\n{dst.complete_name}",
            )
            return False
        if not task._delivery_matches():
            self._raise(task, "conflict", task.odoo_ref)
            return False
        if self._waiting_for_lines(task):
            return False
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
                result = picking._post_agv_move(task.task_id, lines)
        except psycopg2.errors.LockNotAvailable:
            task.invalidate_recordset()
            task._transition("confirmed", actor="system")
            return False
        except Exception as exc:
            _logger.exception("odoo_agv: stock validation failed for task %s", task.id)
            task.invalidate_recordset()
            task._transition("confirmed", actor="system", reason="Updating stock failed and was rolled back")
            self._raise(task, "posting_failed", error_text(exc))
            return False
        status = (result or {}).get("status")
        if status in ("posted", "duplicate"):
            task._transition("posted", actor="system", reason="Already posted; the duplicate was ignored" if status == "duplicate" else None)
            return True
        task._transition("confirmed", actor="system", reason="Updating stock did not finish")
        if status == "conflict":
            self._raise(task, "conflict", "")
        else:
            self._raise(task, "posting_failed", (result or {}).get("reason") or str(result))
        return False


    def watch_stalls(self):
        now = fields.Datetime.now()
        for state, minutes in STALL_MINUTES.items():
            if state == "confirmed" and not self.params.get_bool("odoo_agv.posting_enabled", True):
                continue
            tasks = self._tasks(
                [("state", "=", state), ("state_since", "<", now - timedelta(minutes=minutes))],
                limit=20,
            )
            for task in tasks:
                self._isolated(task, lambda task=task, minutes=minutes: self._stalled(task, minutes))

    def _stalled(self, task, minutes):
        if task.state not in STALL_MINUTES:
            return
        if task.state == "confirmed" and (
            not self.params.get_bool("odoo_agv.posting_enabled", True) or self._waiting_for_lines(task)
        ):
            return
        if task.state == "dispatched" and (task.rcs_state or "").upper() in KERNEL_QUEUED:
            self._raise(task, "vehicle_unavailable", str(minutes))
        else:
            self._raise(task, "timeout", f"{minutes}\n{task.state}")


    def _raise(self, task, code, detail):
        if task.state in TERMINAL:
            return
        Exc = self.env["agv.exception"]
        raw = (detail or "")[:2000]
        open_exc = Exc.search(
            [("task_id", "=", task.id), ("state", "in", ("open", "claimed"))], limit=1
        )
        if open_exc:
            if open_exc.reason_code != code or open_exc.raw_detail != raw:
                open_exc.write({"reason_code": code, "raw_detail": raw, "state": "open"})
        else:
            Exc.create({"task_id": task.id, "reason_code": code, "raw_detail": raw})
        if task.state != "exception":
            task._transition("exception", actor="system", reason=dict(Exc._fields["reason_code"].selection).get(code, code))
        task.write({"last_error": (detail or "")[:2000], "open_exception_code_stored": code})
