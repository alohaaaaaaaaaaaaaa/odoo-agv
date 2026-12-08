"""RCS-Web tells us an order's state changed: look at that order now.

The notification is only a hint. We never trust its state; we fetch the
order detail and run the normal engine step, so a duplicate, out-of-order
or forged (but correctly signed) call costs one extra lookup and nothing more.
"""
import hashlib
import hmac
import json
import logging
import time

from odoo import http
from odoo.http import request

_logger = logging.getLogger(__name__)

WEBHOOK_PATH = "/odoo_agv/rcs/webhook"
MAX_AGE_S = 300


def signature_ok(secret, timestamp, body, received):
    if not secret or not timestamp or not received:
        return False
    expected = "sha256=" + hmac.new(
        secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, received)


class RcsWebhook(http.Controller):
    @http.route(WEBHOOK_PATH, type="http", methods=["POST"], auth="none", csrf=False, save_session=False, readonly=False)
    def order_changed(self):
        req = request.httprequest
        body = req.get_data()
        env = request.env(su=True)
        secret = env["ir.config_parameter"].get_str("odoo_agv.webhook_secret")
        timestamp = req.headers.get("X-RCS-Timestamp", "")
        try:
            fresh = abs(time.time() - int(timestamp)) <= MAX_AGE_S
        except ValueError:
            fresh = False
        if not fresh or not signature_ok(secret, timestamp, body, req.headers.get("X-RCS-Signature", "")):
            _logger.warning("odoo_agv: rejected RCS webhook (bad signature or timestamp)")
            return request.make_json_response({"ok": False}, status=403)
        try:
            change = json.loads(body)
        except ValueError:
            return request.make_json_response({"ok": False}, status=400)
        # act as the cron's user, so stock posting has a user and a company
        cron = env.ref("odoo_agv.ir_cron_agv_tick", raise_if_not_found=False)
        user = cron.user_id if cron else env.ref("base.user_root")
        task_env = request.env(user=user.id, su=True, context={"allowed_company_ids": user.company_ids.ids})
        handled = task_env["agv.task"]._on_order_change(change)
        return request.make_json_response({"ok": True, "handled": handled})
