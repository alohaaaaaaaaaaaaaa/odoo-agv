from unittest.mock import MagicMock, patch

from odoo.exceptions import AccessError, UserError
from odoo.tests import HttpCase, TransactionCase, new_test_user, tagged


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
        self.Settings.save({"rcs_url": "https://rcs.example.com", "rcs_user": "odoo", "password": "keep-me"})
        self.Settings.save({"rcs_user": "odoo", "password": ""})
        self.assertEqual(self.params.get_str("odoo_agv.rcs_password"), "keep-me")

    def test_new_login_or_server_cannot_reuse_old_credentials(self):
        self.Settings.save({"rcs_url": "https://first.example.com", "rcs_user": "one", "password": "s3cret"})
        self.params.set_str("odoo_agv.changes_cursor", "87")
        self.assertFalse(self.Settings.save({"rcs_user": "two", "password": ""})["has_password"])
        self.assertEqual(self.params.get_str("odoo_agv.changes_cursor"), "87")
        self.Settings.save({"password": "new-account"})
        self.assertFalse(self.Settings.save({"rcs_url": "https://second.example.com"})["has_password"])
        self.assertFalse(self.params.get_str("odoo_agv.changes_cursor"))
        with self.assertRaises(UserError):
            self.Settings.save({
                "password": "stale-tab",
                "password_target": {"rcs_url": "https://first.example.com", "rcs_user": "two"},
            })
        self.assertFalse(self.Settings.load()["has_password"])

    def test_odoo_address_alone_does_not_reset_dispatch_credentials(self):
        self.Settings.save({"rcs_url": "https://first.example.com", "rcs_user": "one", "password": "s3cret"})
        self.params.set_str("odoo_agv.token", "working")
        self.assertTrue(self.Settings.save({"odoo_url": "http://odoo:8069"})["has_password"])
        self.assertEqual(self.params.get_str("odoo_agv.token"), "working")

    def test_only_valid_base_addresses_are_saved(self):
        self.assertEqual(self.Settings.save({"rcs_url": "http://api"})["rcs_url"], "http://api")
        self.assertEqual(self.Settings.save({"rcs_url": "http://[::1]:8000/proxy/api/"})["rcs_url"], "http://[::1]:8000/proxy")
        for key in ("rcs_url", "odoo_url"):
            for address in (
                "ftp://host", "http://", "https://name:pwd@host", "http://host:99999", "http://host:bad",
                "https://host?q=1", "http://host#here", "http://host/|secret", "http://host,extra",
                "https://bad host", "https://bad\nhost", "https://bad\\host",
            ):
                with self.subTest(key=key, address=address), self.assertRaises(UserError):
                    self.Settings.save({key: address})

    def test_first_connection_of_migrated_company_requires_the_original_site(self):
        company = self.env["res.company"].create({"name": "AGV legacy site"})
        settings = self.Settings.sudo().with_company(company)
        self.env["agv.task"].sudo().with_company(company).create({
            "odoo_ref": "OLD", "state": "dispatched", "rcs_order": "old-order",
            "dispatch_payload": {"legacy": True, "base": "https://old.example", "site": "A", "order": "old-order"},
        })
        with self.assertRaises(UserError):
            settings.save({"rcs_url": "https://other.example"})
        data = settings.save({"rcs_url": "https://old.example"})
        self.assertEqual(data["site_code"], "A")
        self.assertFalse(data["has_password"])

    def test_live_dispatch_prevents_target_switch_only_in_its_company(self):
        self.Settings.save({"rcs_url": "http://original", "site_code": "A"})
        self.params.set_str("odoo_agv.changes_cursor", "19")
        task = self.env["agv.task"].sudo().create({
            "odoo_ref": "TEST/SWITCH", "state": "exception", "rcs_order": "uncertain-order",
        })
        for values in ({"rcs_url": "http://new"}, {"rcs_url": ""}, {"site_code": "B"}):
            with self.assertRaises(UserError):
                self.Settings.save(values)
        self.assertEqual(self.Settings.load()["site_code"], "A")
        self.assertEqual(self.params.get_str("odoo_agv.changes_cursor"), "19")
        company = self.env["res.company"].create({"name": "AGV independent site"})
        other = self.Settings.sudo().with_company(company)
        other.save({"rcs_url": "http://second", "site_code": "C", "password": "second", "auto_dispatch": False})
        other.save({"site_code": "D"})
        self.assertEqual(other.load()["site_code"], "D")
        self.assertEqual(self.Settings.load()["rcs_url"], "http://original")
        self.assertFalse(self.Settings.load()["has_password"])
        self.assertFalse(other.load()["auto_dispatch"])
        task._transition("cancelled", actor="test")
        self.Settings.save({"site_code": "B"})
        self.assertFalse(self.params.get_str("odoo_agv.changes_cursor"))

    def test_changing_the_address_forgets_the_old_verdict(self):
        self.params.set_str("odoo_agv.rcs_url", "https://a.example.com")
        self.params.set_str("odoo_agv.last_ok_at", "2026-01-01 00:00:00")
        self.params.set_str("odoo_agv.token", "old")
        data = self.Settings.save({"rcs_url": "https://b.example.com"})
        self.assertFalse(self.params.get_str("odoo_agv.token"))
        self.assertNotEqual(data["status"]["tone"], "ok")

    def test_settings_only_clear_the_changed_company_session(self):
        from ..services.connection import Connection
        from ..services.session import SESSION

        company = self.env["res.company"].create({"name": "Independent auth"})
        other = self.Settings.sudo().with_company(company)
        other_key = Connection(other.env).key(SESSION)
        self.params.set_str(other_key, "other")
        for change in ({"site_code": "A"}, {"rcs_user": "service"}, {"password": "new"},
                       {"rcs_url": "https://new.example.com"}):
            self.env.cr.execute(
                "INSERT INTO ir_config_parameter (key, value) VALUES (%s, 'current') "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (SESSION,),
            )
            self.Settings.save({"odoo_url": "https://erp.example.com"})
            self.env.cr.execute("SELECT value FROM ir_config_parameter WHERE key = %s", (SESSION,))
            self.assertEqual(self.env.cr.fetchone(), ("current",))
            self.Settings.save(change)
            self.env.cr.execute(
                "SELECT key FROM ir_config_parameter WHERE key IN %s", ((SESSION, other_key),),
            )
            self.assertEqual(self.env.cr.fetchall(), [(other_key,)])

    def test_switches(self):
        self.Settings.save({"auto_dispatch": False})
        self.assertFalse(self.params.get_bool("odoo_agv.auto_dispatch", True))
        self.assertFalse(self.Settings.load()["auto_dispatch"])

    def test_max_load(self):
        self.Settings.save({"max_load_kg": "25.5"})
        self.assertEqual(self.Settings.load()["max_load_kg"], 25.5)
        self.Settings.save({"max_load_kg": "-3"})
        self.assertEqual(self.Settings.load()["max_load_kg"], 0.0)
        for bad in ("nan", "Infinity", "abc"):
            with self.assertRaises(UserError):
                self.Settings.save({"max_load_kg": bad})

    def test_older_rcs_does_not_imply_verified_permissions(self):
        self.params.set_str("odoo_agv.rcs_url", "https://rcs.example.com")
        self.params.set_str("odoo_agv.last_error", "")
        self.params.set_str("odoo_agv.last_ok_at", "2026-01-01 00:00:00")
        with patch("odoo.addons.odoo_agv.models.agv_settings.RcsClient") as client:
            client.return_value.ping.return_value = {"vehicles": 2, "permissions_verified": False}
            self.assertIn("could not be verified", self.Settings.test()["status"]["detail"])
            self.assertIn("could not be verified", self.Settings.load()["status"]["detail"])
            client.return_value.ping.return_value = {"vehicles": 2, "permissions_verified": True}
            self.assertNotIn("could not be verified", self.Settings.test()["status"]["detail"])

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
    def test_company_and_location_identity_take_precedence_over_path(self):
        Map = self.env["agv.location.map"].sudo()
        company = self.env["res.company"].create({"name": "AGV separate map"})
        other = Map.with_company(company)
        location, duplicate = self.env["stock.location"].create([
            {"name": "Shared text", "usage": "internal"}, {"name": "Shared text", "usage": "internal"},
        ])
        linked = Map.create({"location_id": location.id, "rcs_location": "One"})
        path = location.complete_name
        fallback = other.create({"odoo_location": path, "rcs_location": "Two"})
        self.assertEqual(Map.find_for(location, path), linked)
        self.assertFalse(Map.find_for(duplicate, path))
        self.assertFalse(Map.find_for(False, path))
        self.assertEqual(other.find_for(False, path), fallback)
        self.assertFalse(other.find_for(location, path))
        self.assertNotIn(fallback.id, [r["id"] for r in Map.page_data()["rows"]])
        self.assertNotIn(linked.id, [r["id"] for r in other.page_data()["rows"]])

    def test_mapping_changes_respect_paused_dispatch(self):
        Map = self.env["agv.location.map"]
        with patch.object(type(self.env["agv.task"]), "_retry_where", return_value=0) as retry:
            self.env["agv.settings"].save({"auto_dispatch": False})
            row = Map.create({"odoo_location": "Test/Pause", "rcs_location": "One"})
            row.write({"rcs_location": "Two"})
            retry.assert_not_called()
            self.env["agv.settings"].save({"auto_dispatch": True})
            row.with_context(agv_no_heal=True).write({"rcs_location": "Three"})
            retry.assert_not_called()
            row.write({"rcs_location": "Four"})
            retry.assert_called_once()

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
        from ..services.rcs_client import RcsClient, RcsError

        page = MagicMock(status_code=200, content=b"<!doctype html>", text="<!doctype html>")
        page.json.side_effect = ValueError("Expecting value")
        params = self.env["ir.config_parameter"].sudo()
        params.set_str("odoo_agv.rcs_url", "https://rcs.invalid")
        with (
            patch.object(RcsClient, "_token", return_value="t"),
            patch("odoo.addons.odoo_agv.services.rcs_client.requests.request", return_value=page),
            self.assertRaises(RcsError) as caught,
        ):
            RcsClient(self.env).vehicles()
        self.assertIn("did not return API data", str(caught.exception))

    def test_check_never_raises(self):
        self.env["ir.config_parameter"].sudo().set_str("odoo_agv.rcs_url", "https://rcs.invalid")
        with patch("odoo.addons.odoo_agv.models.agv_settings.RcsClient") as client:
            client.return_value.ping.side_effect = KeyError("sites")
            status = self.env["agv.settings"].test()["status"]
        self.assertEqual(status["tone"], "bad")

    def test_one_timeout_per_tick_not_one_per_task(self):
        import requests

        from ..services.rcs_client import RcsClient, RcsError

        params = self.env["ir.config_parameter"].sudo()
        params.set_str("odoo_agv.rcs_url", "https://rcs.invalid")
        client = RcsClient(self.env)
        with (
            patch.object(client, "_token", return_value="t"),
            patch("odoo.addons.odoo_agv.services.rcs_client.requests.request",
                  side_effect=requests.ConnectTimeout("timed out")) as call,
        ):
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
        self.assertFalse(signature_ok("s3cret", "1765180800", body, "sha256=" + "é" * 64))
        self.assertFalse(signature_ok("s3cret", "1765180800", body, good + "\n"))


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
    def _post(self, body, secret=None, timestamp=None, path="/odoo_agv/rcs/webhook"):
        import hashlib
        import hmac
        import json
        import time

        raw = json.dumps(body).encode()
        ts = str(int(time.time()) if timestamp is None else timestamp)
        secret = secret or self.env["agv.settings"].load()["webhook"]["secret"]
        sig = "sha256=" + hmac.new(secret.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
        return self.url_open(
            path, data=raw,
            headers={"Content-Type": "application/json", "X-RCS-Timestamp": ts, "X-RCS-Signature": sig},
        )

    def test_rejects_bad_signature_and_old_requests(self):
        self.assertEqual(self._post({"order": "x"}, secret="wrong").status_code, 403)
        self.assertEqual(self._post({"order": "x"}, timestamp=1).status_code, 403)

    def test_rejects_malformed_signed_changes(self):
        for change in ([], None, {}, {"order": 12}, {"order": "bad/path"}, {"order": "x", "event_id": True}):
            with self.subTest(change=change):
                self.assertEqual(self._post(change).status_code, 400)

    def test_company_route_and_secret_are_bound(self):
        company = self.env["res.company"].create({"name": "AGV webhook destination"})
        hook = self.env["agv.settings"].sudo().with_company(company).load()["webhook"]
        path = f"/odoo_agv/rcs/webhook/{company.id}"
        self.assertTrue(hook["url"].endswith(path))
        payload = {"event_id": 9, "order": "test-hook"}
        self.assertEqual(self._post(payload, path=path).status_code, 403)
        self.assertEqual(self._post(payload, secret=hook["secret"]).status_code, 403)
        with patch("odoo.addons.odoo_agv.services.engine.TaskEngine.handle_order", autospec=True, return_value=False) as handler:
            response = self._post(payload, path=path, secret=hook["secret"])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(handler.call_args.args[0].env.company.id, company.id)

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
        with patch.object(engine_module, "RcsClient", lambda env: fake), patch.object(
            engine_module.TaskEngine, "_after_commit", engine_module.TaskEngine._send_prepared
        ):
            engine_module.TaskEngine(self.env).scan()
            task = self.env["agv.task"].search([("picking_id", "=", picking.id)])
            engine_module.TaskEngine(self.env).dispatch_one(task)
            fake.orders[task.rcs_order].update(state="FINISHED")
            response = self._post({"event_id": 1, "order": task.rcs_order, "state": "FINISHED"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["handled"])
        task.invalidate_recordset()
        self.assertEqual(task.state, "posted", task.last_error)
