from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged

from ..services import engine as engine_module
from ..services.engine import TaskEngine
from ..services.rcs_client import RcsError


class FakeRcs:

    def __init__(self, env):
        self.env = env
        self.orders = {}
        self.create_error = None
        self.withdrawn = []

    def vehicles(self):
        return getattr(self, "fleet", [{"name": "AGV-01", "integrationLevel": "TO_BE_UTILIZED", "state": "IDLE"}])

    def create_order(self, name, destinations, idempotency_key=None):
        if self.create_error:
            if isinstance(self.create_error, RcsError):
                raise self.create_error
            raise RcsError(self.create_error)
        self.orders[name] = {"state": "DISPATCHABLE", "destinations": deepcopy(destinations)}
        return {"name": name, "state": "CREATED"}

    def order_detail(self, name):
        if name not in self.orders:
            raise RcsError(f"GET /api/orders/{name}/detail → 404：订单不存在")
        order = self.orders[name]
        return {
            "name": name, "state": order["state"], "vehicle": order.get("vehicle"),
            "kernel_state": order.get("kernel_state"),
            "destinations": [{"location": d["locationName"], "operation": d["operation"]}
                             for d in order["destinations"]],
        }

    feed = None

    def changes(self, after=None, limit=200):
        if self.feed is None:
            raise RcsError("GET /api/orders/changes → 404：Not Found")
        rows = [c for c in self.feed if after is not None and c["event_id"] > after]
        last = self.feed[-1]["event_id"] if self.feed else 0
        return {"changes": rows, "next": rows[-1]["event_id"] if rows else (after if after is not None else last)}

    def change(self, name, state):
        self.orders[name]["state"] = state
        if self.feed is not None:
            last = self.feed[-1]["event_id"] if self.feed else 0
            self.feed.append({"event_id": last + 1, "order": name, "state": state})

    def withdraw(self, name):
        self.withdrawn.append(name)
        if self.orders[name]["state"] == "FINISHED":
            raise RcsError("Already finished", "http_409", state="FINISHED")
        if getattr(self, "pending", False):
            return {"order": name, "state": "WITHDRAWING", "pending": True}
        self.orders[name]["state"] = "WITHDRAWN"
        return {"order": name, "state": "WITHDRAWN", "pending": False}


@tagged("post_install", "-at_install")
class TestEngine(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.warehouse = cls.env["stock.warehouse"].search([("company_id", "=", cls.env.company.id)], limit=1)
        cls.src = cls.warehouse.lot_stock_id
        cls.dst = cls.env["stock.location"].create({"name": "Line Side", "location_id": cls.src.id, "usage": "internal"})
        cls.product = cls.env["product.product"].create({"name": "Servo", "type": "consu", "is_storable": True})
        cls.env["stock.quant"]._update_available_quantity(cls.product, cls.src, 100)
        cls.env["ir.config_parameter"].sudo().set_str("odoo_agv.rcs_url", "https://rcs.invalid")

    def setUp(self):
        super().setUp()
        self.fake = FakeRcs(self.env)
        patcher = patch.object(engine_module, "RcsClient", lambda env: self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        # TransactionCase rolls back its cursor. Run the same sender against
        # this transaction, except in tests explicitly exercising the boundary.
        sender = patch.object(TaskEngine, "_after_commit", TaskEngine._send_prepared)
        sender.start()
        self.addCleanup(sender.stop)

    def _picking(self, qty=3):
        picking = self.env["stock.picking"].create(
            {
                "picking_type_id": self.warehouse.int_type_id.id,
                "location_id": self.src.id,
                "location_dest_id": self.dst.id,
                "move_ids": [
                    (0, 0, {
                        "product_id": self.product.id,
                        "product_uom_qty": qty,
                        "uom_id": self.product.uom_id.id,
                        "location_id": self.src.id,
                        "location_dest_id": self.dst.id,
                    })
                ],
            }
        )
        picking.action_confirm()
        picking.action_assign()
        return picking

    def _map_both(self, load="Load cargo", unload="Unload cargo"):
        Map = self.env["agv.location.map"]
        for location, station in ((self.src, "Storage 01"), (self.dst, "Storage 02")):
            vals = {"location_id": location.id, "rcs_location": station, "load_operation": load, "unload_operation": unload}
            existing = Map.search([("odoo_location", "=", location.complete_name)], limit=1)
            if existing:
                existing.write(vals)
            else:
                Map.create(vals)

    def _unmap(self):
        self.env["agv.location.map"].search(
            [("odoo_location", "in", [self.src.complete_name, self.dst.complete_name])]
        ).unlink()

    def _task(self, picking):
        return self.env["agv.task"].search([("picking_id", "=", picking.id)], limit=1)


    def test_full_run_posts_stock_once(self):
        self._map_both()
        picking = self._picking()
        engine = TaskEngine(self.env)
        engine.tick()
        task = self._task(picking)
        self.assertEqual(task.state, "dispatched")
        self.assertEqual(task.goods, "Servo × 3")

        self.fake.orders[task.rcs_order].update(state="BEING_PROCESSED", vehicle="AGV-01")
        engine.tick()
        self.assertEqual(task.state, "transporting")
        self.assertEqual(task.vehicle, "AGV-01")

        self.fake.orders[task.rcs_order]["state"] = "FINISHED"
        engine.tick()
        self.assertEqual(task.state, "posted")
        self.assertEqual(picking.state, "done")

    def test_multi_line_picking_waits_for_every_line(self):
        """A transfer with lines to two destinations gets one task per line and posts only after both arrive."""
        self._map_both()
        dest2 = self.env["stock.location"].create(
            {"name": "Line Side 2", "location_id": self.src.id, "usage": "internal"}
        )
        self.env["agv.location.map"].create(
            {
                "location_id": dest2.id,
                "rcs_location": "Storage 03",
                "load_operation": "Load cargo",
                "unload_operation": "Unload cargo",
            }
        )
        picking = self.env["stock.picking"].create(
            {
                "picking_type_id": self.warehouse.int_type_id.id,
                "location_id": self.src.id,
                "location_dest_id": dest2.id,
                "move_ids": [
                    (0, 0, {
                        "product_id": self.product.id,
                        "product_uom_qty": 2,
                        "uom_id": self.product.uom_id.id,
                        "location_id": self.src.id,
                        "location_dest_id": self.dst.id,
                    }),
                    (0, 0, {
                        "product_id": self.product.id,
                        "product_uom_qty": 3,
                        "uom_id": self.product.uom_id.id,
                        "location_id": self.src.id,
                        "location_dest_id": dest2.id,
                    }),
                ],
            }
        )
        picking.action_confirm()
        picking.action_assign()
        self.assertEqual(len(picking.move_line_ids), 2)
        engine = TaskEngine(self.env)
        engine.tick()
        tasks = self.env["agv.task"].search([("picking_id", "=", picking.id)], order="id")
        self.assertEqual(len(tasks), 2)
        self.assertEqual(set(tasks.mapped("target_location_id").ids), {self.dst.id, dest2.id})

        first, second = tasks
        self.fake.orders[first.rcs_order]["state"] = "FINISHED"
        self.fake.orders[second.rcs_order]["state"] = "BEING_PROCESSED"
        engine.tick()
        self.assertEqual(first.state, "confirmed")
        self.assertEqual(picking.state, "assigned")
        self.assertEqual(self.env["stock.quant"]._get_available_quantity(self.product, self.dst), 0)
        self.assertEqual(self.env["stock.quant"]._get_available_quantity(self.product, dest2), 0)

        self.fake.orders[second.rcs_order]["state"] = "FINISHED"
        engine.tick()
        self.assertEqual(picking.state, "done")
        self.assertEqual(set(tasks.mapped("state")), {"posted"})
        self.assertEqual(self.env["stock.quant"]._get_available_quantity(self.product, self.dst), 2)
        self.assertEqual(self.env["stock.quant"]._get_available_quantity(self.product, dest2), 3)

    def test_cancel_by_hand_is_not_created_again(self):
        self._map_both()
        picking = self._picking()
        engine = TaskEngine(self.env)
        engine.tick()
        task = self._task(picking)
        with patch("odoo.addons.odoo_agv.services.rcs_client.RcsClient", lambda env: self.fake):
            task.action_cancel()
        engine.tick()
        self.assertEqual(
            self.env["agv.task"].search_count([("picking_id", "=", picking.id)]), 1,
            "a task cancelled by a person must not come back on the next scan",
        )
        self.assertEqual(task.state, "cancelled")

    def test_urgent_transfer_is_dispatched_first(self):
        self._map_both()
        normal = self._picking()
        urgent = self._picking()
        urgent.priority = "1"
        TaskEngine(self.env).tick()
        tasks = self.env["agv.task"].search([("picking_id", "in", [normal.id, urgent.id])])
        by_picking = {task.picking_id.id: task for task in tasks}
        self.assertEqual(by_picking[urgent.id].priority, "1")
        self.assertEqual(next(iter(self.fake.orders)), by_picking[urgent.id].task_id)

    def test_transfer_marked_as_skipped_gives_no_task(self):
        self._map_both()
        picking = self._picking()
        picking.agv_skip = True
        TaskEngine(self.env).tick()
        self.assertFalse(self._task(picking))
        self.assertFalse(self.fake.orders)

    def test_marking_a_transfer_as_skipped_stops_the_task(self):
        self._map_both()
        picking = self._picking()
        engine = TaskEngine(self.env)
        engine.tick()
        task = self._task(picking)
        picking.agv_skip = True
        engine.tick()
        self.assertEqual(task.state, "cancelled")
        self.assertIn(task.rcs_order, self.fake.withdrawn)

    def test_overweight_task_waits_for_a_higher_limit(self):
        self._map_both()
        heavy = self.env["product.product"].create(
            {"name": "Heavy", "type": "consu", "is_storable": True, "weight": 10}
        )
        self.env["stock.quant"]._update_available_quantity(heavy, self.src, 10)
        self.env["ir.config_parameter"].sudo().set_str("odoo_agv.max_load_kg", "20")
        picking = self.env["stock.picking"].create(
            {
                "picking_type_id": self.warehouse.int_type_id.id,
                "location_id": self.src.id,
                "location_dest_id": self.dst.id,
                "move_ids": [
                    (0, 0, {
                        "product_id": heavy.id,
                        "product_uom_qty": 3,
                        "uom_id": heavy.uom_id.id,
                        "location_id": self.src.id,
                        "location_dest_id": self.dst.id,
                    })
                ],
            }
        )
        picking.action_confirm()
        picking.action_assign()
        engine = TaskEngine(self.env)
        engine.tick()
        task = self._task(picking)
        self.assertEqual(task.open_exception_code, "overweight")
        self.assertIn("30 kg", task.open_exception_detail)
        self.assertFalse(self.fake.orders)

        self.env["ir.config_parameter"].sudo().set_str("odoo_agv.max_load_kg", "40")
        task.action_retry()
        self.assertEqual(task.state, "dispatched")


    def test_fixing_the_mapping_redispatches(self):
        self._unmap()
        picking = self._picking()
        TaskEngine(self.env).tick()
        task = self._task(picking)
        self.assertEqual(task.state, "exception")
        self.assertEqual(task.open_exception_code, "mapping_missing")
        self.assertIn("has no fleet station yet", task.open_exception_detail)

        self._map_both()
        self.assertEqual(task.state, "dispatched", "saving the mapping must re-dispatch what it was blocking")
        self.assertFalse(task.open_exception_id)

    def test_wrong_operation_is_its_own_reason_and_retryable(self):
        self._map_both(load="LOAD")
        self.fake.create_error = (
            'POST /api/orders → 502：{"detail":"kernel 下单失败: 400: '
            '[ \\"LOAD is not a valid operation for location destination Storage 01\\" ]"}'
        )
        picking = self._picking()
        TaskEngine(self.env).tick()
        task = self._task(picking)
        self.assertEqual(task.open_exception_code, "operation_invalid")
        self.assertIn("Storage 01", task.open_exception_detail)

        self.fake.create_error = None
        self.env["agv.location.map"].search([]).write({"load_operation": "Load cargo"})
        self.assertEqual(task.state, "dispatched")


    def test_posting_failure_retry_does_not_send_a_second_order(self):
        self._map_both()
        picking = self._picking()
        engine = TaskEngine(self.env)
        engine.tick()
        task = self._task(picking)
        self.fake.orders[task.rcs_order]["state"] = "FINISHED"
        with patch.object(type(picking), "_post_agv_move", side_effect=Exception("db busy")):
            engine.tick()
        self.assertEqual(task.state, "exception")
        self.assertEqual(task.open_exception_code, "posting_failed")
        orders_before = len(self.fake.orders)

        task.action_retry()
        self.assertEqual(task.state, "posted")
        self.assertEqual(len(self.fake.orders), orders_before, "retrying a posting must not dispatch again")

    def test_one_bad_task_does_not_undo_the_others(self):
        self._map_both()
        good, bad = self._picking(), self._picking()
        engine = TaskEngine(self.env)
        engine.tick()
        for picking in (good, bad):
            self.fake.orders[self._task(picking).rcs_order]["state"] = "FINISHED"
        original = type(good)._post_agv_move

        def flaky(picking, *args, **kwargs):
            if picking.id == bad.id:
                raise RuntimeError("boom")
            return original(picking, *args, **kwargs)

        with patch.object(type(good), "_post_agv_move", flaky):
            engine.tick()
        self.assertEqual(self._task(good).state, "posted")
        self.assertEqual(self._task(bad).state, "exception")


    def test_lost_order_becomes_an_exception(self):
        self._map_both()
        picking = self._picking()
        engine = TaskEngine(self.env)
        engine.tick()
        task = self._task(picking)
        self.fake.orders[task.rcs_order]["state"] = "LOST"
        engine.tick()
        self.assertEqual(task.state, "exception")
        self.assertEqual(task.open_exception_code, "order_lost")

    def test_cancel_withdraws_the_vehicle(self):
        self._map_both()
        picking = self._picking()
        TaskEngine(self.env).tick()
        task = self._task(picking)
        with patch("odoo.addons.odoo_agv.services.rcs_client.RcsClient", lambda env: self.fake):
            task.action_cancel()
        self.assertEqual(task.state, "cancelled")
        self.assertIn(task.rcs_order, self.fake.withdrawn)

    def test_auto_dispatch_off_holds_new_tasks(self):
        self._map_both()
        self.env["ir.config_parameter"].sudo().set_bool("odoo_agv.auto_dispatch", False)
        picking = self._picking()
        TaskEngine(self.env).tick()
        self.assertEqual(self._task(picking).state, "created")
        self.assertFalse(self.fake.orders)

    def test_lost_resolves_to_the_real_outcome(self):
        self._map_both()
        picking = self._picking()
        engine = TaskEngine(self.env)
        engine.tick()
        task = self._task(picking)
        self.fake.orders[task.rcs_order]["state"] = "LOST"
        engine.tick()
        self.assertEqual(task.open_exception_code, "order_lost")
        self.fake.orders[task.rcs_order]["state"] = "WITHDRAWN"
        engine.tick()
        self.assertEqual(task.open_exception_code, "order_withdrawn")
        self.assertEqual(len(task.exception_ids.filtered(lambda e: e.state != "resolved")), 1)


    def _delivered(self):
        self._map_both()
        picking = self._picking()
        engine = TaskEngine(self.env)
        engine.tick()
        task = self._task(picking)
        self.fake.orders[task.rcs_order]["state"] = "FINISHED"
        return engine, picking, task

    def test_picking_reset_to_draft_says_so(self):
        engine, picking, task = self._delivered()
        picking.do_unreserve()
        picking.move_ids._action_reset_to_draft()
        self.assertEqual(picking.state, "draft")
        engine.tick()
        self.assertEqual(task.state, "exception")
        self.assertEqual(task.open_exception_code, "picking_not_ready")
        self.assertIn("Draft", task.open_exception_detail)

        picking.action_confirm()
        picking.action_assign()
        orders = len(self.fake.orders)
        task.action_retry()
        self.assertEqual(task.state, "posted")
        self.assertEqual(picking.state, "done")
        self.assertEqual(len(self.fake.orders), orders)

    def test_picking_done_by_hand_finishes_the_task(self):
        engine, picking, task = self._delivered()
        for ml in picking.move_line_ids:
            ml.picked = True
        picking.with_context(skip_backorder=True).button_validate()
        self.assertEqual(picking.state, "done")
        engine.tick()
        self.assertEqual(task.state, "posted")
        self.assertFalse(task.open_exception_id)

    def test_picking_cancelled_after_delivery_needs_review(self):
        engine, picking, task = self._delivered()
        picking.action_cancel()
        engine.tick()
        engine.tick()
        self.assertEqual(task.open_exception_code, "delivery_review")
        task.action_close_review()
        self.assertEqual(task.state, "cancelled")
        self.assertFalse(picking.agv_task_id)


    def test_cancelled_before_dispatch_sends_no_vehicle(self):
        self._map_both()
        self.env["ir.config_parameter"].sudo().set_bool("odoo_agv.auto_dispatch", False)
        picking = self._picking()
        engine = TaskEngine(self.env)
        engine.tick()
        task = self._task(picking)
        picking.action_cancel()
        task.action_dispatch_now()
        self.assertEqual(task.state, "cancelled")
        self.assertFalse(self.fake.orders)

    def test_done_by_hand_before_dispatch_sends_no_vehicle(self):
        self._map_both()
        self.env["ir.config_parameter"].sudo().set_bool("odoo_agv.auto_dispatch", False)
        picking = self._picking()
        TaskEngine(self.env).tick()
        task = self._task(picking)
        for ml in picking.move_line_ids:
            ml.picked = True
        picking.with_context(skip_backorder=True).button_validate()
        task.action_dispatch_now()
        self.assertEqual(task.state, "cancelled")
        self.assertFalse(self.fake.orders)
        self.assertIn("was done in Inventory", task.status_line)

    def test_cancelled_while_driving_withdraws_the_vehicle(self):
        self._map_both()
        picking = self._picking()
        engine = TaskEngine(self.env)
        engine.tick()
        task = self._task(picking)
        self.fake.orders[task.rcs_order]["state"] = "BEING_PROCESSED"
        engine.tick()
        self.assertEqual(task.state, "transporting")
        picking.action_cancel()
        engine.tick()
        self.assertEqual(task.state, "cancelled")
        self.assertIn(task.rcs_order, self.fake.withdrawn)

    def test_dispatch_uses_the_route_as_it_is_now(self):
        self._map_both()
        other = self.env["stock.location"].create({"name": "Dock", "location_id": self.src.id, "usage": "internal"})
        self.env["agv.location.map"].create({"location_id": other.id, "rcs_location": "Storage 03",
                                              "load_operation": "Load cargo", "unload_operation": "Unload cargo"})
        self.env["ir.config_parameter"].sudo().set_bool("odoo_agv.auto_dispatch", False)
        picking = self._picking()
        TaskEngine(self.env).tick()
        task = self._task(picking)
        picking.move_line_ids.write({"location_dest_id": other.id})
        task.action_dispatch_now()
        self.assertEqual(task.state, "dispatched")
        self.assertEqual(task.target_location_id, other)
        dest = self.fake.orders[task.rcs_order]["destinations"][-1]["locationName"]
        self.assertEqual(dest, "Storage 03")

    def test_destination_changed_while_driving_redispatches_on_retry(self):
        self._map_both()
        other = self.env["stock.location"].create({"name": "Dock 2", "location_id": self.src.id, "usage": "internal"})
        self.env["agv.location.map"].create({"location_id": other.id, "rcs_location": "Storage 04",
                                              "load_operation": "Load cargo", "unload_operation": "Unload cargo"})
        picking = self._picking()
        engine = TaskEngine(self.env)
        engine.tick()
        task = self._task(picking)
        first = task.rcs_order
        picking.move_line_ids.write({"location_dest_id": other.id})
        engine.tick()
        self.assertEqual(task.open_exception_code, "picking_changed")
        self.assertIn("Dock 2", task.open_exception_detail)
        task.action_retry()
        self.assertEqual(task.open_exception_code, "order_withdrawn")
        self.assertEqual(len(self.fake.orders), 1)
        self.assertTrue(task.can_redispatch)
        task.action_redispatch()
        self.assertEqual(task.state, "dispatched")
        self.assertIn(first, self.fake.withdrawn)
        self.assertNotEqual(task.rcs_order, first)
        self.assertEqual(self.fake.orders[task.rcs_order]["destinations"][-1]["locationName"], "Storage 04")


    def test_no_vehicle_takes_the_order(self):
        self._map_both()
        picking = self._picking()
        engine = TaskEngine(self.env)
        engine.tick()
        task = self._task(picking)
        engine.tick()
        task.state_since = task.state_since - timedelta(minutes=20)
        engine.tick()
        self.assertEqual(task.open_exception_code, "vehicle_unavailable")
        self.assertIn("No vehicle has taken this task", task.open_exception_detail)
        self.fake.orders[task.rcs_order].update(state="BEING_PROCESSED", vehicle="AGV-02")
        engine.tick()
        self.assertEqual(task.state, "transporting")
        self.assertEqual(len(self.fake.orders), 1)


    def test_unexpected_error_is_its_own_reason(self):
        self._map_both()
        picking = self._picking()
        engine = TaskEngine(self.env)
        engine.tick()
        task = self._task(picking)
        with patch.object(type(engine), "poll_one", side_effect=ValueError("bad payload")):
            engine.tick()
        self.assertEqual(task.open_exception_code, "internal_error")
        self.assertIn("bad payload", task.open_exception_detail)

    def test_retry_all_after_scheduler_restart(self):
        self._map_both()
        pickings = [self._picking() for _ in range(3)]
        engine = TaskEngine(self.env)
        engine.tick()
        tasks = self.env["agv.task"].search([("picking_id", "in", [p.id for p in pickings])])
        for task in tasks:
            self.fake.orders[task.rcs_order]["state"] = "LOST"
        engine.tick()
        self.assertEqual(set(tasks.mapped("open_exception_code")), {"order_lost"})
        self.assertFalse(set(tasks.mapped("open_exception_code")) & {"vehicle_unavailable", "timeout"})
        for task in tasks:
            del self.fake.orders[task.rcs_order]
        self.env["agv.task"].retry_all_stuck()
        tasks.action_retry()
        tasks[0].action_retry()
        self.assertEqual(set(tasks.mapped("state")), {"exception"})
        self.assertEqual(set(tasks.mapped("rcs_attempt")), {1})
        self.assertFalse(self.fake.orders)

    def test_locked_task_is_skipped_not_doubled(self):
        self._map_both()
        picking = self._picking()
        engine = TaskEngine(self.env)
        engine.scan()
        task = self._task(picking)
        with patch.object(engine_module, "lock_task", lambda env, t: False):
            engine.dispatch()
        self.assertEqual(task.state, "created")
        self.assertFalse(self.fake.orders)

    def test_auto_dispatch_off_says_so_on_the_task(self):
        self.env["ir.config_parameter"].sudo().set_bool("odoo_agv.auto_dispatch", False)
        self._map_both()
        picking = self._picking()
        TaskEngine(self.env).tick()
        task = self._task(picking)
        self.assertTrue(task.can_dispatch)
        self.assertIn("Auto-dispatch is paused", task.status_line)
        task.action_dispatch_now()
        self.assertEqual(task.state, "dispatched")

    def test_order_unknown_to_the_scheduler_is_lost_at_once(self):
        self._map_both()
        picking = self._picking()
        engine = TaskEngine(self.env)
        engine.tick()
        task = self._task(picking)
        del self.fake.orders[task.rcs_order]
        engine.tick()
        self.assertEqual(task.open_exception_code, "order_lost")

    def test_no_vehicle_at_all_waits_and_dispatches_by_itself(self):
        self._map_both()
        self.fake.create_error = (
            'POST /api/orders → 409：{"detail":"没有可执行的车辆：请先处理车辆位置不匹配、无法出发或路线不通的问题"}'
        )
        self.fake.fleet = [{"name": "AGV-01", "integrationLevel": "TO_BE_RESPECTED", "state": "IDLE"}]
        picking = self._picking()
        engine = TaskEngine(self.env)
        engine.tick()
        task = self._task(picking)
        self.assertEqual(task.open_exception_code, "vehicle_unavailable")
        self.assertIn("dispatched on its own once a vehicle is available", task.open_exception_detail)
        self.assertEqual(task.rcs_attempt, 0, "a refused order was never recorded: keep its name")

        self.fake.create_error = None
        self.fake.fleet = [{"name": "AGV-01", "integrationLevel": "TO_BE_UTILIZED", "state": "IDLE"}]
        task.last_polled_at = False
        engine.tick()
        self.assertEqual(task.state, "dispatched")
        self.assertEqual(task.rcs_order, task.task_id)


    def _webhook_body(self, name, event_id=1):
        return {"event_id": event_id, "order": name, "state": "FINISHED"}

    def test_notification_posts_stock_at_once(self):
        self._map_both()
        picking = self._picking()
        engine = TaskEngine(self.env)
        engine.tick()
        task = self._task(picking)
        self.fake.orders[task.rcs_order].update(state="FINISHED", vehicle="AGV-02")
        self.assertTrue(self.env["agv.task"]._on_order_change(self._webhook_body(task.rcs_order)))
        self.assertEqual(task.state, "posted", "a delivered load is posted on the notification itself")
        self.assertEqual(picking.state, "done")

    def test_notification_state_is_never_trusted(self):
        self._map_both()
        picking = self._picking()
        TaskEngine(self.env).tick()
        task = self._task(picking)
        self.env["agv.task"]._on_order_change(self._webhook_body(task.rcs_order))
        self.assertEqual(task.state, "dispatched")

    def test_notification_for_unknown_or_finished_order_is_ignored(self):
        self.assertFalse(self.env["agv.task"]._on_order_change({"order": "nobody-knows-this"}))
        self.assertFalse(self.env["agv.task"]._on_order_change({}))

    def test_change_feed_catches_up_and_replaces_per_order_polling(self):
        self.fake.feed = []
        self.env["ir.config_parameter"].sudo().set_str("odoo_agv.changes_cursor", "")
        self._map_both()
        pickings = [self._picking(), self._picking()]
        engine = TaskEngine(self.env)
        engine.tick()
        tasks = [self._task(p) for p in pickings]
        cursor = self.env["ir.config_parameter"].sudo().get_str("odoo_agv.changes_cursor")
        self.assertEqual(cursor, "0", "first call only learns where the feed is")

        asked = []
        original = self.fake.order_detail
        self.fake.order_detail = lambda name: asked.append(name) or original(name)
        engine.tick()
        self.assertEqual(asked, [], "nothing changed: no per-order lookups while the feed works")

        self.fake.change(tasks[0].rcs_order, "FINISHED")
        engine.tick()
        self.assertEqual(tasks[0].state, "posted")
        self.assertEqual(tasks[1].state, "dispatched")
        self.assertEqual(asked, [tasks[0].rcs_order])

    def test_without_a_change_feed_every_moving_order_is_polled(self):
        self._map_both()
        picking = self._picking()
        engine = TaskEngine(self.env)
        engine.tick()
        task = self._task(picking)
        self.fake.orders[task.rcs_order]["state"] = "FINISHED"
        engine.tick()
        self.assertEqual(task.state, "posted")

    def test_prepared_order_is_durable_before_post(self):
        self._map_both()
        picking = self._picking()
        engine = TaskEngine(self.env)
        with patch.object(TaskEngine, "_after_commit") as enqueue:
            engine.scan()
            task = self._task(picking)
            engine.dispatch_one(task)
            enqueue.assert_called_once_with(task, "create")
            self.assertFalse(self.fake.orders)
            self.assertEqual(task.rcs_order, task.task_id)
            self.assertTrue(task._delivery_matches())
        engine._send_prepared(task, "create")
        engine._send_prepared(task, "create")
        self.assertEqual(list(self.fake.orders), [task.task_id])

    def test_lost_receipt_recovers_only_the_original(self):
        self._map_both()
        picking = self._picking()
        original = self.fake.create_order

        def lost_receipt(*args, **kwargs):
            original(*args, **kwargs)
            raise RcsError("gateway timeout", "http_502", state="RECONCILING", code="ORDER_RESULT_UNKNOWN")

        self.fake.create_order = lost_receipt
        engine = TaskEngine(self.env)
        engine.scan()
        task = self._task(picking)
        engine.dispatch_one(task)
        self.assertEqual(task.open_exception_code, "result_unknown")
        self.fake.change(task.task_id, "FINISHED")
        task.action_retry()
        engine.tick()
        self.assertEqual(task.state, "posted")
        self.assertEqual(list(self.fake.orders), [task.task_id])

    def test_pending_withdrawal_stays_open_until_withdrawn(self):
        self._map_both()
        self.fake.pending = True
        picking = self._picking()
        engine = TaskEngine(self.env)
        engine.tick()
        task = self._task(picking)
        task.action_cancel()
        self.assertEqual(task.open_exception_code, "withdraw_pending")
        self.assertFalse(task.cancelled_by_hand)
        self.fake.change(task.rcs_order, "WITHDRAWING")
        engine.tick()
        self.assertEqual(task.state, "exception")
        self.fake.change(task.rcs_order, "WITHDRAWN")
        engine.tick()
        self.assertEqual(task.state, "cancelled")
        self.assertTrue(task.cancelled_by_hand)
        engine.tick()
        self.assertEqual(len(self.fake.orders), 1)

    def test_delivery_during_withdrawal_needs_review(self):
        self._map_both()
        self.fake.pending = True
        picking = self._picking()
        engine = TaskEngine(self.env)
        engine.tick()
        task = self._task(picking)
        task.action_cancel()
        self.fake.change(task.rcs_order, "FINISHED")
        engine.handle_order(task.rcs_order)
        self.assertEqual(task.open_exception_code, "delivery_review")
        self.assertEqual(picking.state, "assigned")
        with self.assertRaises(UserError):
            task.action_retry()
        self.assertEqual(len(self.fake.orders), 1)

    def test_wrong_order_never_updates_stock_or_withdraws_other_vehicle(self):
        engine, picking, task = self._delivered()
        self.fake.orders[task.rcs_order]["destinations"][0]["locationName"] = "Other"
        engine.tick()
        self.assertEqual(task.open_exception_code, "order_conflict")
        task.action_cancel()
        self.assertFalse(self.fake.withdrawn)
        self.assertEqual(picking.state, "assigned")

    def test_conflicting_kernel_terminal_state_does_not_post(self):
        engine, picking, task = self._delivered()
        self.fake.orders[task.rcs_order]["kernel_state"] = "WITHDRAWN"
        engine.tick()
        self.assertEqual(task.open_exception_code, "result_unknown")
        self.assertEqual(picking.state, "assigned")

    def test_quiet_feed_does_not_hide_local_stop(self):
        self.fake.feed = []
        self._map_both()
        picking = self._picking()
        engine = TaskEngine(self.env)
        engine.tick()
        task = self._task(picking)
        picking.agv_skip = True
        engine.tick()
        self.assertIn(task.rcs_order, self.fake.withdrawn)

    def test_cursor_ahead_of_restored_rcs_forces_recheck(self):
        self.fake.feed = []
        engine, _picking, task = self._delivered()
        engine.params.set_str("odoo_agv.changes_cursor", "1962")
        engine.tick()
        self.assertEqual(engine.params.get_str("odoo_agv.changes_cursor"), "0")
        self.assertEqual(task.state, "posted")

    def test_receipt_does_not_override_a_local_quantity_change(self):
        engine, picking, task = self._delivered()
        task.move_line_id.quantity = 2
        engine.handle_order(task.rcs_order)
        self.assertEqual(task.open_exception_code, "picking_changed")
        self.assertEqual(picking.state, "assigned")
        self.assertEqual(task.delivery_snapshot["contents"]["quantity"], 3)

    def test_auto_dispatch_pause_includes_waiting_for_vehicle(self):
        self._map_both()
        picking = self._picking()
        self.fake.create_error = RcsError("busy", code="NO_AVAILABLE_VEHICLE", retryable=True)
        engine = TaskEngine(self.env)
        engine.tick()
        task = self._task(picking)
        engine.params.set_bool("odoo_agv.auto_dispatch", False)
        self.fake.create_error = None
        task.last_polled_at = False
        engine.tick()
        self.assertFalse(self.fake.orders)
        task.action_retry()
        self.assertEqual(list(self.fake.orders), [task.task_id])

    def test_manual_posting_syncs_without_timeout(self):
        engine, picking, task = self._delivered()
        engine.params.set_bool("odoo_agv.posting_enabled", False)
        engine.tick()
        self.assertEqual(task.state, "confirmed")
        task.state_since -= timedelta(minutes=20)
        engine.tick()
        self.assertEqual(task.state, "confirmed")
        picking.move_line_ids.picked = True
        picking.with_context(skip_backorder=True).button_validate()
        engine.tick()
        self.assertEqual(task.state, "posted")
        self.assertFalse(picking.agv_task_id)
