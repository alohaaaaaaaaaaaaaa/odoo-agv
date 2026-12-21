import hashlib
import hmac
import json
import logging
import re
import time

from odoo import http
from odoo.http import request

from ..services.connection import Connection

_logger = logging.getLogger(__name__)

WEBHOOK_PATH = "/odoo_agv/rcs/webhook"
MAX_AGE_S = 300
MAX_BODY_BYTES = 16 * 1024
ORDER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


def signature_ok(secret, timestamp, body, received):
    if not secret or not re.fullmatch(r"[0-9]{1,12}", timestamp or ""):
        return False
    if not re.fullmatch(r"sha256=[0-9a-f]{64}", received or ""):
        return False
    expected = "sha256=" + hmac.new(
        secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, received)


def _valid_change(change, event_header):
    if not isinstance(change, dict):
        return False
    order = change.get("order")
    if not isinstance(order, str) or not ORDER_NAME.fullmatch(order):
        return False
    if "event_id" in change:
        event_id = change["event_id"]
        if type(event_id) is not int or event_id < 1:
            return False
    return event_header is None or event_header == str(change.get("event_id", ""))


class RcsWebhook(http.Controller):
    @http.route(WEBHOOK_PATH, type="http", methods=["POST"], auth="none", csrf=False, save_session=False, readonly=False)
    def order_changed(self):
        return self._receive()

    @http.route(WEBHOOK_PATH + "/<int:company_id>", type="http", methods=["POST"], auth="none", csrf=False, save_session=False, readonly=False)
    def company_order_changed(self, company_id):
        return self._receive(company_id)

    def _receive(self, company_id=None):
        req = request.httprequest
        if getattr(request, "env", None) is None or (req.content_length or 0) > MAX_BODY_BYTES:
            return request.make_json_response({"ok": False}, status=400)
        body = req.get_data()
        if len(body) > MAX_BODY_BYTES:
            return request.make_json_response({"ok": False}, status=400)
        timestamp = req.headers.get("X-RCS-Timestamp", "")
        if not re.fullmatch(r"[0-9]{1,12}", timestamp) or abs(time.time() - int(timestamp)) > MAX_AGE_S:
            return request.make_json_response({"ok": False}, status=403)
        env = request.env(su=True)
        main = env.ref("base.main_company")
        if company_id is None:
            company_id = main.id
        elif company_id == main.id or not 0 < company_id < 2**31:
            return request.make_json_response({"ok": False}, status=403)
        company = env["res.company"].browse(company_id).exists()
        if not company or not company.active:
            return request.make_json_response({"ok": False}, status=403)
        context = {"allowed_company_ids": [company_id]}
        env = env(context=context)
        secret = Connection(env).get_str("odoo_agv.webhook_secret")
        if not signature_ok(secret, timestamp, body, req.headers.get("X-RCS-Signature", "")):
            _logger.warning("odoo_agv: rejected RCS webhook (bad signature or timestamp)")
            return request.make_json_response({"ok": False}, status=403)
        try:
            change = json.loads(body.decode("utf-8"))
        except (ValueError, RecursionError):
            return request.make_json_response({"ok": False}, status=400)
        if not _valid_change(change, req.headers.get("X-RCS-Event-Id")):
            return request.make_json_response({"ok": False}, status=400)
        cron = env.ref("odoo_agv.ir_cron_agv_tick", raise_if_not_found=False)
        user = cron.user_id if cron else env.ref("base.user_root")
        task_env = request.env(user=user.id, su=True, context=context)
        # A signed notification only wakes the poller. Delivery still requires
        # reading the current order from this company's dispatch system.
        handled = task_env["agv.task"]._on_order_change(change)
        return request.make_json_response({"ok": True, "handled": handled})
