from odoo.exceptions import AccessError
from odoo.tests import HttpCase, TransactionCase, tagged, new_test_user


@tagged("post_install", "-at_install")
class TestSettings(TransactionCase):
    def setUp(self):
        super().setUp()
        self.Settings = self.env["agv.settings"]
        self.params = self.env["ir.config_parameter"].sudo()

    def test_save_cleans_the_address_and_keeps_the_password_hidden(self):
        data = self.Settings.save({"rcs_url": " https://rcs.example.com/api/ ", "password": "s3cret"})
        self.assertEqual(data["rcs_url"], "https://rcs.example.com")
        self.assertTrue(data["has_password"])
        self.assertNotIn("password", data)
        self.assertEqual(self.params.get_str("odoo_agv.rcs_password"), "s3cret")

    def test_empty_password_keeps_the_saved_one(self):
        self.Settings.save({"password": "keep-me"})
        self.Settings.save({"rcs_user": "odoo", "password": ""})
        self.assertEqual(self.params.get_str("odoo_agv.rcs_password"), "keep-me")

    def test_changing_the_address_forgets_the_old_verdict(self):
        self.params.set_str("odoo_agv.rcs_url", "https://a.example.com")
        self.params.set_str("odoo_agv.last_ok_at", "2026-01-01 00:00:00")
        self.params.set_str("odoo_agv.token", "old")
        data = self.Settings.save({"rcs_url": "https://b.example.com"})
        self.assertFalse(self.params.get_str("odoo_agv.token"))
        self.assertNotEqual(data["status"]["tone"], "ok")

    def test_switches(self):
        self.Settings.save({"auto_dispatch": False})
        self.assertFalse(self.params.get_bool("odoo_agv.auto_dispatch", True))
        self.assertFalse(self.Settings.load()["auto_dispatch"])

    def test_max_load(self):
        self.Settings.save({"max_load_kg": "25.5"})
        self.assertEqual(self.Settings.load()["max_load_kg"], 25.5)
        self.Settings.save({"max_load_kg": "-3"})
        self.assertEqual(self.Settings.load()["max_load_kg"], 0.0)

    def test_status_says_connected_in_few_words(self):
        self.params.set_str("odoo_agv.rcs_url", "https://rcs.example.com")
        self.params.set_str("odoo_agv.last_error", "")
        self.params.set_str("odoo_agv.last_ok_at", "2026-01-01 00:00:00")
        status = self.Settings.load()["status"]
        self.assertEqual((status["tone"], status["text"]), ("ok", "Connected"))
        self.assertIn("rcs.example.com", status["detail"])

    def test_plain_users_cannot_change_settings(self):
        user = new_test_user(self.env, login="agv_plain", groups="odoo_agv.group_agv_user")
        with self.assertRaises(AccessError):
            self.Settings.with_user(user).save({"auto_dispatch": False})


@tagged("post_install", "-at_install")
class TestListPages(TransactionCase):
    def test_map_page_lists_rows_and_what_is_waiting(self):
        location = self.env["stock.location"].create({"name": "Unmapped Bay", "usage": "internal"})
        task = self.env["agv.task"].create({
            "odoo_ref": "TEST/WAIT", "target_location_id": location.id, "target_location": location.complete_name,
        })
        from ..services.engine import TaskEngine
        TaskEngine(self.env)._raise(task, "mapping_missing", location.complete_name)
        data = self.env["agv.location.map"].page_data()
        waiting = {w["location"]: w for w in data["waiting"]}
        self.assertEqual(waiting[location.complete_name]["tasks"], 1)
        self.assertEqual(waiting[location.complete_name]["location_id"], location.id)

    def test_history_page_says_how_it_ended(self):
        task = self.env["agv.task"].create({"odoo_ref": "TEST/HIST"})
        from ..services.engine import TaskEngine
        TaskEngine(self.env)._raise(task, "timeout", "30\ndispatched")
        page = self.env["agv.exception"].history_page(True)
        row = next(r for r in page["rows"] if r["task_id"] == task.id)
        self.assertTrue(row["open"])
        self.assertEqual(row["outcome"], "Not resolved yet")
        self.assertEqual(row["day"], "Today")
        task._transition("cancelled", actor="test")
        task._resolve_exceptions("cancel")
        row = next(r for r in self.env["agv.exception"].history_page()["rows"] if r["task_id"] == task.id)
        self.assertIn("cancelled", row["outcome"])


@tagged("post_install", "-at_install")
class TestClientAnswers(TransactionCase):
    def test_a_web_page_instead_of_json_is_a_clear_error(self):
        from unittest.mock import MagicMock, patch
        from ..services.rcs_client import RcsClient, RcsError

        page = MagicMock(status_code=200, content=b"<!doctype html>", text="<!doctype html>")
        page.json.side_effect = ValueError("Expecting value")
        params = self.env["ir.config_parameter"].sudo()
        params.set_str("odoo_agv.rcs_url", "https://rcs.invalid")
        params.set_str("odoo_agv.token", "t")
        params.set_str("odoo_agv.token_expires", "9999999999")
        with patch("odoo.addons.odoo_agv.services.rcs_client.requests.request", return_value=page):
            with self.assertRaises(RcsError) as caught:
                RcsClient(self.env).vehicles()
        self.assertIn("did not return API data", str(caught.exception))

    def test_check_never_raises(self):
        from unittest.mock import patch

        self.env["ir.config_parameter"].sudo().set_str("odoo_agv.rcs_url", "https://rcs.invalid")
        with patch("odoo.addons.odoo_agv.models.agv_settings.RcsClient") as client:
            client.return_value.ping.side_effect = KeyError("sites")
            status = self.env["agv.settings"].test()["status"]
        self.assertEqual(status["tone"], "bad")

    def test_one_timeout_per_tick_not_one_per_task(self):
        from unittest.mock import patch
        import requests
        from ..services.rcs_client import RcsClient, RcsError

        params = self.env["ir.config_parameter"].sudo()
        params.set_str("odoo_agv.rcs_url", "https://rcs.invalid")
        params.set_str("odoo_agv.token", "t")
        params.set_str("odoo_agv.token_expires", "9999999999")
        client = RcsClient(self.env)
        with patch("odoo.addons.odoo_agv.services.rcs_client.requests.request",
                   side_effect=requests.ConnectTimeout("timed out")) as call:
            for name in ("a", "b", "c"):
                with self.assertRaises(RcsError):
                    client.order_detail(name)
        self.assertEqual(call.call_count, 1)


@tagged("post_install", "-at_install")
class TestWebhook(TransactionCase):
    def setUp(self):
        super().setUp()
        self.params = self.env["ir.config_parameter"].sudo()

    def test_settings_show_what_to_paste_into_rcs(self):
        hook = self.env["agv.settings"].load()["webhook"]
        self.assertTrue(hook["url"].endswith("/odoo_agv/rcs/webhook"))
        self.assertGreaterEqual(len(hook["secret"]), 24)
        self.assertEqual(hook["line"], f"{hook['url']}|{hook['secret']}")
        self.assertEqual(self.env["agv.settings"].load()["webhook"]["secret"], hook["secret"], "stable once made")

    def test_odoo_address_seen_by_the_scheduler(self):
        hook = self.env["agv.settings"].save({"odoo_url": "http://host.docker.internal:8069/"})["webhook"]
        self.assertEqual(hook["url"], "http://host.docker.internal:8069/odoo_agv/rcs/webhook")

    def test_new_secret(self):
        old = self.env["agv.settings"].load()["webhook"]["secret"]
        self.assertNotEqual(self.env["agv.settings"].new_webhook_secret()["webhook"]["secret"], old)

    def test_signature(self):
        import hashlib
        import hmac

        from ..controllers.webhook import signature_ok

        body = b'{"order":"x"}'
        good = "sha256=" + hmac.new(b"s3cret", b"1765180800." + body, hashlib.sha256).hexdigest()
        self.assertTrue(signature_ok("s3cret", "1765180800", body, good))
        self.assertFalse(signature_ok("s3cret", "1765180801", body, good))
        self.assertFalse(signature_ok("other", "1765180800", body, good))
        self.assertFalse(signature_ok("", "1765180800", body, good))


@tagged("post_install", "-at_install")
class TestWhoSeesIt(TransactionCase):
    def test_inventory_users_see_and_handle_tasks(self):
        user = new_test_user(self.env, login="agv_stock_only", groups="stock.group_stock_user")
        self.assertTrue(user.has_group("odoo_agv.group_agv_user"))
        self.assertFalse(user.has_group("odoo_agv.group_agv_manager"))
        task = self.env["agv.task"].create({"odoo_ref": "TEST/SEE"})
        self.assertEqual(task.with_user(user).state_label, "Waiting for vehicle")

    def test_inventory_users_cannot_change_settings(self):
        user = new_test_user(self.env, login="agv_stock_only2", groups="stock.group_stock_user")
        with self.assertRaises(AccessError):
            self.env["agv.settings"].with_user(user).save({"auto_dispatch": False})


@tagged("post_install", "-at_install")
class TestWebhookRoute(HttpCase):
    def _post(self, body, secret=None, timestamp=None):
        import hashlib
        import hmac
        import json
        import time

        raw = json.dumps(body).encode()
        ts = str(int(time.time()) if timestamp is None else timestamp)
        secret = secret or self.env["agv.settings"].load()["webhook"]["secret"]
        sig = "sha256=" + hmac.new(secret.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
        return self.url_open(
            "/odoo_agv/rcs/webhook", data=raw,
            headers={"Content-Type": "application/json", "X-RCS-Timestamp": ts, "X-RCS-Signature": sig},
        )

    def test_rejects_bad_signature_and_old_requests(self):
        self.assertEqual(self._post({"order": "x"}, secret="wrong").status_code, 403)
        self.assertEqual(self._post({"order": "x"}, timestamp=1).status_code, 403)

    def test_delivered_order_is_posted_through_the_route(self):
        from unittest.mock import patch

        from ..services import engine as engine_module
        from .test_engine import FakeRcs

        warehouse = self.env["stock.warehouse"].search([("company_id", "=", self.env.company.id)], limit=1)
        src = warehouse.lot_stock_id
        dst = self.env["stock.location"].create({"name": "Hook Bay", "location_id": src.id, "usage": "internal"})
        product = self.env["product.product"].create({"name": "Hook", "is_storable": True})
        self.env["stock.quant"]._update_available_quantity(product, src, 5)
        Map = self.env["agv.location.map"]
        for location, station in ((src, "Storage 01"), (dst, "Storage 02")):
            row = Map.search([("odoo_location", "=", location.complete_name)], limit=1)
            vals = {"location_id": location.id, "rcs_location": station,
                    "load_operation": "Load cargo", "unload_operation": "Unload cargo"}
            row.write(vals) if row else Map.create(vals)
        picking = self.env["stock.picking"].create({
            "picking_type_id": warehouse.int_type_id.id, "location_id": src.id, "location_dest_id": dst.id,
            "move_ids": [(0, 0, {"product_id": product.id, "product_uom_qty": 1, "uom_id": product.uom_id.id,
                                 "location_id": src.id, "location_dest_id": dst.id})],
        })
        picking.action_confirm()
        picking.action_assign()
        fake = FakeRcs(self.env)
        with patch.object(engine_module, "RcsClient", lambda env: fake):
            engine_module.TaskEngine(self.env).scan()
            task = self.env["agv.task"].search([("picking_id", "=", picking.id)])
            engine_module.TaskEngine(self.env).dispatch_one(task)
            fake.orders[task.rcs_order].update(state="FINISHED")
            response = self._post({"event_id": 1, "order": task.rcs_order, "state": "FINISHED"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["handled"])
        task.invalidate_recordset()
        self.assertEqual(task.state, "posted", task.last_error)
