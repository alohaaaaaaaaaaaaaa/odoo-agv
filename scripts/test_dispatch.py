"""Offline dispatch lifecycle tests. Run with python3 scripts/test_dispatch.py."""

import runpy
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from datetime import datetime
from importlib import import_module
from pathlib import Path
from threading import Barrier, Lock
from types import ModuleType
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch


def load_services():
    # Import only the service package's modules, without executing Odoo's addon initializer.
    package = ModuleType("_dispatch_services")
    package.__path__ = [str(Path(__file__).resolve().parents[1] / "odoo_agv/services")]
    modules = {
        package.__name__: package,
        "odoo": NS(fields=NS(Datetime=datetime, Json=lambda *a, **kw: False),
                   api=NS(Environment=lambda cr, *a, **kw: cr.env), models=NS(Model=object)),
        "odoo.exceptions": NS(UserError=ValueError),
        "odoo.tools.translate": NS(LazyTranslate=lambda name: lambda text: text),
        "psycopg2": NS(errors=NS(LockNotAvailable=BlockingIOError)),
        "requests": NS(RequestException=TimeoutError),
    }
    with patch.dict(sys.modules, modules):
        snapshot = runpy.run_path(str(Path(package.__path__[0]).parent / "models/delivery.py"))["AgvTask"]
        return import_module(f"{package.__name__}.engine"), import_module(f"{package.__name__}.rcs_client"), snapshot


engine, client, Delivery = load_services()
ORDER = "AGV-42"
ROUTE = [{"location": "A", "operation": "LOAD"}, {"location": "B", "operation": "UNLOAD"}]
API = "https://rcs.invalid/api"


def response(data, status=200):
    return NS(status_code=status, json=lambda: data, content=b"json", headers={}, reason="")


def detail(state, route=ROUTE, **metadata):
    return response({"name": ORDER, "state": state, "destinations": route, **metadata})


class Params(dict):
    get_str = get_bool = dict.get
    set_str = set_bool = dict.__setitem__

    def sudo(self):
        return self


class FakeTask(Delivery):
    id, task_id, state = 42, ORDER, "created"
    rcs_order = rcs_state = dispatch_payload = withdraw_intent = open_exception_code_stored = False
    rcs_attempt = 0
    source_location_id, target_location_id = 1, 2
    source_location, target_location = "A", "B"

    def __init__(self, company):
        self.company_id = company
        self.picking_id = NS(id=1, state="assigned", agv_skip=False, _post_agv_move=Mock(return_value={"status": "posted"}))
        self.move_line_id = NS(
            id=7, picking_id=self.picking_id, company_id=company, quantity=2, quantity_product_uom=2,
            product_id=NS(id=5, uom_id=NS(id=11)), move_id=NS(id=9), uom_id=NS(id=11),
            location_id=NS(id=1), location_dest_id=NS(id=2), lot_id=NS(id=3, name="batch-1"),
            lot_name=False, owner_id=NS(id=4), package_id=NS(id=5),
            result_package_id=NS(id=6), is_entire_pack=False,
        )
        self.picking_id.move_line_ids = Lines([self.move_line_id])

    def write(self, values):
        vars(self).update(values)

    def _transition(self, state, **kwargs):
        self.state = state
        if state != "exception":
            self.open_exception_code_stored = False

    def ensure_one(self):
        return self

    def _picking_route(self):
        return self.move_line_id, 1, 2, self.move_line_id.quantity

    def invalidate_recordset(self):
        pass

    _sync_from_picking = invalidate_recordset


class Lines(list):
    def filtered(self, fn):
        return list(filter(fn, self))


class Env(dict):
    uid, user = 1, NS(name="Operator")

    def __init__(self):
        self.company = NS(id=1)
        self.task = task = FakeTask(self.company)
        self.callbacks = []
        self.cr = NS(env=self, postcommit=NS(add=self.callbacks.append), savepoint=nullcontext,
                     execute=Mock(), fetchone=lambda: (task.id,))
        self.registry = NS(cursor=lambda: nullcontext(self.cr))
        self["agv.task"] = NS(browse=lambda task_id: task, search=lambda domain: [task])
        self["agv.exception"] = NS(search=lambda *a, **kw: None, create=Mock(),
                                   _fields={"reason_code": NS(selection=[])})
        self["agv.location.map"] = NS(find_for=lambda loc_id, name: NS(
            rcs_location=name, load_operation="LOAD", unload_operation="UNLOAD"))
        self["ir.config_parameter"] = Params({
            "odoo_agv.rcs_url": "https://rcs.invalid/", "odoo_agv.site_code": "factory",
        })

    def ref(self, name):
        return self.company

    def _(self, text, *args, **kwargs):
        return text % (args or kwargs)


class Authentication(unittest.TestCase):
    """Exercise the HTTP client with multiple workers sharing one session."""

    def setUp(self):
        self.env = Env()
        self.state = {}
        self.lock = Lock()
        self.post = Mock()
        self.request = Mock()
        for patcher in (
            patch.object(client.SessionStore, "locked", self.locked),
            patch.object(client.requests, "post", self.post, create=True),
            patch.object(client.requests, "request", self.request, create=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    @contextmanager
    def locked(self):
        with self.lock:
            yield self.state

    def worker(self):
        return client.RcsClient(self.env)

    def pair(self, number):
        return response({"access_token": f"a{number}", "refresh_token": f"r{number}", "expires_in": 900})

    def expire(self):
        self.state["expires_at"] = 0

    def test_rotation_survives_new_clients_and_only_sends_the_current_refresh(self):
        self.post.side_effect = [self.pair(i) for i in range(3)]
        self.assertEqual(self.worker()._token(), "a0")
        self.assertAlmostEqual(self.state["expires_at"] - client.time.time(), 840, delta=2)
        self.assertEqual(self.worker()._token(), "a0")
        for i in (1, 2):
            self.expire()
            self.assertEqual(self.worker()._token(), f"a{i}")
        self.assertEqual([c.args[0] for c in self.post.call_args_list],
                         [f"{API}/auth/login", f"{API}/auth/refresh", f"{API}/auth/refresh"])
        for i, call in enumerate(self.post.call_args_list[1:]):
            self.assertEqual(call.kwargs["json"], {"refresh_token": f"r{i}"})
            self.assertFalse(call.kwargs["allow_redirects"])

    def test_connection_check_reuses_session_and_rechecks_permissions(self):
        self.post.return_value = self.pair(0)
        self.request.side_effect = [
            response([{"code": "factory"}]), response({"permissions": sorted(client.REQUIRED_PERMISSIONS)}),
            response([]), response({}),
            response([{"code": "factory"}]), response({"permissions": []}),
        ]
        with patch.object(client.requests, "get", return_value=response({"mode": "site"}), create=True), \
             patch.object(client.RcsClient, "_healthy"):
            self.assertTrue(self.worker().ping()["permissions_verified"])
            with self.assertRaises(client.RcsError) as caught:
                self.worker().ping()
            self.assertEqual(caught.exception.kind, "permission")
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(self.request.call_count, 6)

    def test_invalid_refresh_logs_in_once_and_old_servers_without_refresh_still_work(self):
        self.post.side_effect = [self.pair(0), response({}, 401), response({"access_token": "legacy"}), self.pair(2)]
        self.assertEqual(self.worker()._token(), "a0")
        self.expire()
        self.assertEqual(self.worker()._token(), "legacy")
        self.assertEqual(self.state["refresh_token"], "")
        self.expire()
        self.assertEqual(self.worker()._token(), "a2")
        self.assertEqual([c.args[0].split("/")[-1] for c in self.post.call_args_list],
                         ["login", "refresh", "login", "login"])

    def test_rejected_access_retries_same_request_once_and_late_401_reuses_new_pair(self):
        self.post.side_effect = [self.pair(0), self.pair(1)]
        self.request.side_effect = [response({}, 401), detail("CREATED")]
        self.worker().create_order(ORDER, ROUTE, idempotency_key=ORDER)
        first, retry = self.request.call_args_list
        self.assertEqual(first.kwargs["json"], retry.kwargs["json"])
        self.assertEqual(first.kwargs["headers"]["Authorization"], "Bearer a0")
        self.assertEqual(retry.kwargs["headers"]["Authorization"], "Bearer a1")
        self.assertEqual(self.worker()._token(rejected="a0"), "a1")
        self.assertEqual(self.post.call_count, 2)

    def test_no_refresh_on_forbidden_and_no_unbounded_401_loop(self):
        self.post.side_effect = [self.pair(0), self.pair(1)]
        self.request.side_effect = [response({}, code) for code in (403, 401, 401)]
        for status in (403, 401):
            with self.assertRaises(client.RcsError) as caught:
                self.worker().vehicles()
            self.assertEqual(caught.exception.kind, f"http_{status}")
        self.assertEqual(self.request.call_count, 3)
        self.assertEqual(self.post.call_count, 2)

    def test_lost_reply_cannot_replay_refresh_or_cause_a_login_storm(self):
        for failure in (TimeoutError("secret"), response({}, 503), response({}, 429),
                        response({"access_token": "a1", "refresh_token": "r0"}), response([])):
            with self.subTest(failure=failure):
                self.state.clear()
                self.post.reset_mock()
                self.post.side_effect = [self.pair(0), failure, self.pair(2)]
                self.worker()._token()
                self.expire()
                for _ in range(3):
                    with self.assertRaises(client.RcsError) as caught:
                        self.worker().vehicles()
                    self.assertEqual(caught.exception.kind, "login")
                    self.assertNotIn("secret", str(caught.exception))
                self.request.assert_not_called()
                self.assertEqual(self.post.call_count, 2)
                self.assertNotIn("refresh_token", self.state)
                self.state["retry_after"] = 0
                self.assertEqual(self.worker()._token(), "a2")
                self.assertEqual(self.post.call_args.args, (f"{API}/auth/login",))

    def test_workers_share_one_exchange_and_interrupted_claim_never_reuses_old_token(self):
        def exchange(url, **kwargs):
            self.assertNotIn("refresh_token", self.state)
            self.assertIn("owner", self.state)
            client.time.sleep(0.025)
            return self.pair(self.post.call_count)

        self.post.side_effect = exchange
        with ThreadPoolExecutor(max_workers=6) as pool:
            for n in (1, 2):
                barrier = Barrier(6)
                def get_token(_, gate=barrier):
                    gate.wait(timeout=3)
                    return self.worker()._token()
                self.assertEqual(list(pool.map(get_token, range(6))), [f"a{n}"] * 6)
                self.assertEqual(self.post.call_count, n)
                self.expire()
        self.post.side_effect = [SystemExit(), self.pair(4)]
        with self.assertRaises(SystemExit):
            self.worker()._token()
        self.assertNotIn("refresh_token", self.state)
        self.state["busy_until"] = 0
        self.assertEqual(self.worker()._token(), "a4")
        self.assertEqual(self.post.call_args.args, (f"{API}/auth/login",))

    def test_late_response_after_configuration_change_does_not_replace_new_session(self):
        def switch(*args, **kwargs):
            self.state.clear()
            self.state.update(owner="other", busy_until=123)
            return self.pair(1)
        self.post.side_effect = switch
        with self.assertRaises(client.RcsError):
            self.worker()._token()
        self.assertEqual(self.state, {"owner": "other", "busy_until": 123})


class Dispatch(unittest.TestCase):
    def setUp(self):
        self.env = Env()
        self.task = self.env.task
        self.params = self.env["ir.config_parameter"]
        self.post_stock = self.task.picking_id._post_agv_move
        self.service = engine.TaskEngine(self.env)
        token = patch.object(client.RcsClient, "_token", return_value="cached")
        token.start()
        self.addCleanup(token.stop)
        http = patch.object(client.requests, "request", create=True)
        self.request = http.start()
        self.addCleanup(http.stop)
        # Production logs callback failures. Turn those into visible test failures.
        log = patch.object(engine._logger, "exception", side_effect=AssertionError("callback failed"))
        log.start()
        self.addCleanup(log.stop)

    def commit(self):
        self.assertEqual(len(self.env.callbacks), 1)
        self.env.callbacks.pop()()
        self.service = engine.TaskEngine(self.env)

    def reserve(self, manual=False):
        count = self.request.call_count
        self.assertTrue(self.service.dispatch_one(self.task, manual=manual))
        self.assertEqual(self.task.rcs_state, "SUBMITTING")
        self.assertEqual(self.task.rcs_order, ORDER)
        self.assertEqual(self.request.call_count, count)

    def submit(self, reply):
        self.reserve()
        self.request.side_effect = [reply]
        self.commit()
        self.assertEqual(self.request.call_args.args, ("POST", f"{API}/orders"))
        self.assertEqual(self.request.call_args.kwargs["json"], {
            "name": ORDER, "idempotency_key": ORDER, "site_code": "factory",
            "destinations": [{"locationName": d["location"], "operation": d["operation"]} for d in ROUTE],
        })

    def check_unknown(self, reply):
        self.submit(reply)
        self.assertEqual(self.task.open_exception_code_stored, "result_unknown")
        self.assertEqual((self.task.rcs_order, self.task.rcs_attempt), (ORDER, 1))
        self.assertFalse(self.service.dispatch_one(self.task, manual=True))
        self.request.side_effect = [detail("BEING_PROCESSED")]
        self.service.recheck(self.task)
        self.assertEqual(self.task.state, "transporting")
        self.assertEqual(self.request.call_args.args, ("GET", f"{API}/orders/{ORDER}/detail"))
        self.assertEqual(self.request.call_count, 2)
        self.assertFalse(self.env.callbacks)

    def test_one_timeout_per_dispatch_batch(self):
        tasks = [FakeTask(self.env.company) for _ in range(3)]
        self.env["agv.task"].browse = tasks.__getitem__
        for index, task in enumerate(tasks):
            task.id, task.task_id = index, f"order-{index}"
            self.service.dispatch_one(task)
        self.request.side_effect = TimeoutError()
        for callback in self.env.callbacks:
            callback()
        self.assertEqual(self.request.call_count, 1)
        self.assertEqual(tasks[0].rcs_order, "order-0")
        for task in tasks[1:]:
            self.assertFalse(task.rcs_order)
            self.assertEqual(task.open_exception_code_stored, "rcs_unavailable")

    def test_preflight_kernel_failure_is_not_an_ambiguous_submission(self):
        self.submit(response({"code": "KERNEL_UNAVAILABLE", "state": None, "retryable": True}, 502))
        self.assertEqual(self.task.open_exception_code_stored, "rcs_unavailable")
        self.assertFalse(self.task.rcs_order)
        self.assertEqual(self.task.rcs_attempt, 0)

    def test_order_name_conflict_is_never_followed_or_cancelled(self):
        self.submit(response({"code": "DUPLICATE_ORDER_NAME"}, 409))
        self.service.recheck(self.task)
        self.service.request_withdraw(self.task, "manual")
        self.assertEqual(self.task.open_exception_code_stored, "order_conflict")
        self.assertEqual(self.request.call_count, 1)
        self.assertFalse(self.env.callbacks)

    def test_missing_request_recovers_only_same_payload_and_key(self):
        self.submit(TimeoutError())
        original = self.request.call_args.kwargs["json"]
        missing = response({"code": "ORDER_NOT_FOUND"}, 404)
        self.request.side_effect = [missing, response({}, 404), missing, detail("CREATED")]
        self.service.recheck(self.task)
        self.assertEqual(self.task.open_exception_code_stored, "order_lost")
        with self.assertRaises(ValueError):
            self.service.recover_missing(self.task)
        self.assertFalse(self.env.callbacks)
        self.service.recover_missing(self.task)
        self.commit()
        self.assertEqual(self.request.call_args.kwargs["json"], original)
        self.assertEqual(self.task.rcs_attempt, 1)

    def test_crash_before_response_does_not_resend_on_restart(self):
        self.reserve()
        self.env.callbacks.clear()
        self.service = engine.TaskEngine(self.env)
        self.request.side_effect = [detail("DISPATCHED")]
        self.service.poll_one(self.task)
        self.assertEqual(self.task.state, "transporting")
        self.assertEqual(self.request.call_args.args[0], "GET")
        self.assertEqual(self.request.call_count, 1)

    def test_timeout_reconciles_original_order(self):
        self.check_unknown(TimeoutError())

    def test_502_reconciles_original_order(self):
        self.check_unknown(response({"code": "ORDER_RESULT_UNKNOWN", "state": "RECONCILING"}, 502))

    def test_proxy_502_without_code_keeps_order(self):
        self.check_unknown(response({}, 502))

    def test_no_vehicle_can_retry_original_name_only_when_enabled(self):
        self.submit(response({"code": "NO_AVAILABLE_VEHICLE", "retryable": True}, 409))
        self.assertEqual(self.task.open_exception_code_stored, "vehicle_unavailable")
        self.assertFalse(self.task.rcs_order)
        self.params["odoo_agv.auto_dispatch"] = False
        self.task.last_polled_at = False
        self.service.recheck(self.task)
        self.assertEqual(self.request.call_count, 1)
        self.params["odoo_agv.auto_dispatch"] = True
        self.task.last_polled_at = False
        self.request.side_effect = [
            response([{"integrationLevel": "TO_BE_UTILIZED", "state": "IDLE"}]), detail("CREATED")
        ]
        self.service.recheck(self.task)
        self.commit()
        self.assertEqual(self.task.rcs_order, ORDER)
        self.assertEqual(self.request.call_args.kwargs["json"]["idempotency_key"], ORDER)
        self.assertEqual(self.task.rcs_state, "CREATED")

    def test_auto_switch_checked_before_and_after_commit_but_manual_allowed(self):
        self.reserve()
        self.params["odoo_agv.auto_dispatch"] = False
        self.commit()
        self.assertEqual(self.task.open_exception_code_stored, "dispatch_paused")
        self.task._transition("retrying")
        self.assertFalse(self.service.dispatch_one(self.task))
        self.reserve(manual=True)
        self.request.assert_not_called()
        self.request.side_effect = [detail("CREATED")]
        self.commit()
        self.assertEqual(self.task.rcs_state, "CREATED")

    def test_stock_identity_includes_lot_package_owner_units_and_both_locations(self):
        self.reserve()
        line = self.task.move_line_id
        for attr in ("lot_id", "package_id", "result_package_id", "owner_id", "location_id",
                     "location_dest_id", "product_id", "uom_id", "move_id"):
            with self.subTest(attr=attr):
                old = getattr(line, attr).id
                getattr(line, attr).id = 999
                self.assertFalse(self.task._delivery_matches())
                getattr(line, attr).id = old
                self.assertTrue(self.task._delivery_matches())
        line.lot_id.name = "different"
        self.assertFalse(self.task._delivery_matches())

    def test_changed_quantity_before_commit_blocks_send(self):
        self.reserve()
        self.task.move_line_id.quantity += 1
        self.commit()
        self.request.assert_not_called()
        self.assertEqual(self.task.open_exception_code_stored, "picking_changed")

    def test_site_change_before_commit_blocks_send(self):
        self.reserve()
        self.params["odoo_agv.site_code"] = "another-site"
        self.commit()
        self.request.assert_not_called()
        self.assertEqual(self.task.open_exception_code_stored, "order_conflict")

    def withdraw(self, reply):
        self.submit(detail("CREATED"))
        self.service.request_withdraw(self.task, "manual")
        self.assertEqual(self.request.call_count, 1)
        self.assertEqual(self.task.open_exception_code_stored, "withdraw_pending")
        self.request.side_effect = [reply]
        self.commit()
        self.assertEqual(self.request.call_args.args, ("POST", f"{API}/orders/{ORDER}/withdraw"))

    def test_withdrawal_pending_until_confirmed(self):
        self.withdraw(response({"ok": True, "pending": True, "state": "WITHDRAWING", "order": ORDER}))
        self.assertEqual(self.task.state, "exception")
        self.assertEqual(self.task.withdraw_intent, "manual")
        self.request.side_effect = [detail("WITHDRAWN")]
        self.service.recheck(self.task)
        self.assertEqual(self.task.state, "cancelled")
        self.assertTrue(self.task.cancelled_by_hand)
        self.post_stock.assert_not_called()

    def test_withdrawal_of_another_order_does_not_close_this_task(self):
        self.withdraw(response({"ok": True, "pending": False, "state": "WITHDRAWN", "order": "another"}))
        self.assertEqual(self.task.open_exception_code_stored, "withdraw_pending")
        self.assertEqual(self.task.state, "exception")

    def test_confirmed_withdrawal_closes_task(self):
        self.withdraw(response({"ok": True, "pending": False, "state": "WITHDRAWN", "order": ORDER}))
        self.assertEqual(self.task.state, "cancelled")
        self.assertFalse(self.task.withdraw_intent)

    def test_withdrawal_initiated_by_rcs_also_requires_review_on_delivery(self):
        self.submit(detail("CREATED"))
        self.request.side_effect = [detail("WITHDRAWING"), detail("FINISHED")]
        self.service.poll_one(self.task)
        self.assertEqual(self.task.open_exception_code_stored, "withdraw_pending")
        self.service.recheck(self.task)
        self.assertEqual(self.task.open_exception_code_stored, "delivery_review")
        self.post_stock.assert_not_called()

    def test_finish_during_withdrawal_needs_review(self):
        self.withdraw(response({"code": "ORDER_ALREADY_FINISHED", "state": "FINISHED"}, 409))
        self.request.side_effect = [detail("FINISHED")]
        self.service.recheck(self.task)
        self.assertEqual(self.task.open_exception_code_stored, "delivery_review")
        self.assertFalse(self.service.post_one(self.task))
        self.post_stock.assert_not_called()

    def test_legacy_order_cannot_cross_sites_or_post_without_snapshot(self):
        self.submit(detail("CREATED"))
        self.task.dispatch_payload = {"legacy": True, "base": "https://rcs.invalid", "site": "factory", "order": ORDER}
        self.task.delivery_snapshot = False
        self.task.odoo_ref = "transfer-42"
        self.request.side_effect = [detail("FINISHED")]
        self.service.poll_one(self.task)
        self.assertEqual(self.task.state, "confirmed")
        self.assertFalse(self.service.post_one(self.task))
        self.assertEqual(self.task.open_exception_code_stored, "conflict")
        self.post_stock.assert_not_called()
        self.params["odoo_agv.site_code"] = "other"
        self.service.request_withdraw(self.task, "manual")
        self.assertEqual(self.task.open_exception_code_stored, "order_conflict")
        self.assertFalse(self.env.callbacks)

    def test_wrong_route_must_not_post_even_if_finished(self):
        self.submit(TimeoutError())
        self.request.side_effect = [detail("FINISHED", list(reversed(ROUTE)))]
        self.service.recheck(self.task)
        self.assertEqual(self.task.open_exception_code_stored, "order_conflict")
        self.assertFalse(self.service.post_one(self.task))
        self.post_stock.assert_not_called()

    def test_ledger_finish_conflicts_with_kernel_withdrawal(self):
        self.submit(detail("CREATED"))
        self.request.side_effect = [detail("FINISHED", kernel_state="WITHDRAWN")]
        self.service.poll_one(self.task)
        self.assertEqual(self.task.open_exception_code_stored, "result_unknown")
        self.assertFalse(self.service.post_one(self.task))
        self.post_stock.assert_not_called()

    def test_matching_route_posts_once_if_enabled(self):
        self.submit(detail("CREATED"))
        self.request.side_effect = [detail("FINISHED")]
        self.service.poll_one(self.task)
        self.assertEqual(self.task.state, "confirmed")
        self.params["odoo_agv.posting_enabled"] = False
        self.assertFalse(self.service.post_one(self.task))
        self.post_stock.assert_not_called()
        self.params["odoo_agv.posting_enabled"] = True
        self.assertTrue(self.service.post_one(self.task))
        self.assertFalse(self.service.post_one(self.task))
        self.post_stock.assert_called_once_with(ORDER, [{"move_line_id": 7, "quantity": 2}])


if __name__ == "__main__":
    unittest.main()
