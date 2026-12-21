import logging
from datetime import datetime, timedelta

import psycopg2

from odoo import fields
from odoo.exceptions import UserError
from odoo.tools.translate import LazyTranslate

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
WATCHED = ("order_lost", "timeout", "vehicle_unavailable")
TERMINAL = {"posted", "cancelled", "compensated"}

EVENT_REASONS = (
    _lt("%s; couldn't reach the dispatch system, check there that the vehicle has stopped"),
    _lt("%s; the vehicle was told to stop"),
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


UNREACHABLE_KINDS = ("unreachable", "not_configured", "login", "not_rcs", "server", "http_401", "http_403")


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


def no_vehicle(text):
    return "→ 409" in text and ("没有可执行的车辆" in text or "当前不可执行" in text or "no vehicle" in text.lower())


def error_text(exc):
    if isinstance(exc, UserError):
        return str(exc.args[0] if exc.args else exc)
    first = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
    return first[:300]


def lock_task(env, task):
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
        if task.state == "confirmed" and self.params.get_bool("odoo_agv.posting_enabled", True):
            self._isolated(task, lambda: self.post_one(task))
        return True

    def follow_changes(self):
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
        return bool(self.env["agv.task"].search_count(
            ["|", ("state", "in", ("created", "retrying", "dispatched", "transporting", "confirmed")),
             "&", ("state", "=", "exception"), ("open_exception_code_stored", "in", WATCHED)],
            limit=1,
        ))


    def _isolated(self, task, fn):
        try:
            with self.env.cr.savepoint():
                if not lock_task(self.env, task):
                    return None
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
        note = "%s"
        if task.rcs_order and task.state in ("dispatched", "transporting", "exception", "retrying"):
            try:
                self.client.withdraw(task.rcs_order)
                note = "%s; the vehicle was told to stop"
            except RcsError:
                note = "%s; couldn't reach the dispatch system, check there that the vehicle has stopped"
        task._transition("cancelled", actor="system", reason=note, event_type="picking", reason_args=reason)
        task._resolve_exceptions("cancel")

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
        covered = set(
            self.env["agv.task"]
            .search(
                [
                    ("move_line_id", "!=", False),
                    "|",
                    ("state", "not in", ("posted", "cancelled", "compensated")),
                    "&",
                    ("state", "=", "cancelled"),
                    ("cancelled_by_hand", "=", True),
                ]
            )
            .mapped("move_line_id")
            .ids
        )
        domain = [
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
        tasks = self.env["agv.task"].search([("state", "in", ("created", "retrying"))])
        tasks = tasks.sorted(
            key=lambda t: (t.priority != "1", t.scheduled_date or datetime.max, t.id)
        )[:20]
        for task in tasks:
            self._isolated(task, lambda task=task: self.dispatch_one(task))

    def _task_picking(self, task):
        line = task.move_line_id
        picking = line.picking_id if line else task.picking_id
        if picking and picking != task.picking_id:
            task.write({"picking_id": picking.id, "odoo_ref": picking.name})
        return picking

    def _waiting_for_lines(self, task):
        """True while another line of the same transfer has not been delivered yet."""
        picking = self._task_picking(task)
        if not picking:
            return False
        for line in picking.move_line_ids.filtered(lambda l: (l.quantity or 0) > 0):
            tasks = self.env["agv.task"].search([("move_line_id", "=", line.id)])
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

    def dispatch_one(self, task):
        if task.state not in ("created", "retrying"):
            return False
        if not self._picking_ready_for_dispatch(task):
            return False
        task._sync_from_picking()
        if not task.move_line_id:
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
        try:
            result = self.client.create_order(order_name, destinations, idempotency_key=order_name)
        except RcsError as exc:
            text = str(exc)
            if no_vehicle(text):
                self._raise(task, "vehicle_unavailable", text)
                return False
            if exc.kind in UNREACHABLE_KINDS or is_unreachable(text):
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
        if not task.move_line_id:
            picking = self._task_picking(task)
            if picking and picking.state == "assigned":
                self._stop(task, "The stock transfer changed; a new task is created for its current lines")
                return
        changed = self._route_changed(task)
        if changed:
            self._raise(task, "picking_changed", changed)
            return
        try:
            name, state = self._read_order(task)
        except RcsError as exc:
            if exc.kind == "http_404" or "→ 404" in str(exc):
                self._raise(task, "order_lost", task.rcs_order)
                return
            task.write({"last_error": str(exc)[:2000]})
            return
        if state in KERNEL_FAILED:
            self._raise(task, "order_failed", f"{name}: {state}")
        elif state in KERNEL_WITHDRAWN:
            self._raise(task, "order_withdrawn", name)
        elif state in KERNEL_LOST:
            self._raise(task, "order_lost", name)
        elif state in KERNEL_DONE:
            if task.state == "dispatched":
                task._transition("transporting", actor="opentcs")
            task._transition("confirmed", actor="opentcs")
        elif state in KERNEL_RUNNING and task.state == "dispatched":
            task._transition("transporting", actor="opentcs")

    def recheck(self, task):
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
            self._raise(task, "order_withdrawn", name)
        elif state in KERNEL_FAILED:
            self._raise(task, "order_failed", f"{name}: {state}")
        elif state in KERNEL_DONE and task._state_before_exception() != "confirmed":
            task._transition("confirmed", actor="opentcs", reason="The dispatch system confirmed delivery. Recovered on its own.")
        elif state in KERNEL_RUNNING and code in ("vehicle_unavailable", "order_lost"):
            task._transition("transporting", actor="opentcs", reason="A vehicle took the order. Recovered on its own.")
        elif state in KERNEL_QUEUED and code == "order_lost":
            task._transition("dispatched", actor="opentcs", reason="The dispatch system found this order again")

    REDISPATCH_SECONDS = 10

    def _redispatch_when_a_vehicle_is_free(self, task):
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
        task._transition("retrying", actor="system", reason="A vehicle is available. Dispatching again.")
        self.dispatch_one(task)


    def post(self):
        if not self.params.get_bool("odoo_agv.posting_enabled", True):
            return 0
        tasks = self.env["agv.task"].search([("state", "=", "confirmed")], order="id")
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
        if picking.state != "assigned":
            self._raise(task, "picking_not_ready", picking.state)
            return False
        if not task.move_line_id:
            task._sync_from_picking()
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
        except Exception as exc:  # noqa: BLE001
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
            tasks = self.env["agv.task"].search(
                [("state", "=", state), ("state_since", "<", now - timedelta(minutes=minutes))],
                limit=20,
            )
            for task in tasks:
                self._isolated(task, lambda task=task, minutes=minutes: self._stalled(task, minutes))

    def _stalled(self, task, minutes):
        if task.state not in STALL_MINUTES:
            return
        if task.state == "confirmed" and self._waiting_for_lines(task):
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
