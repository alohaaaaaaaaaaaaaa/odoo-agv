"""The 设置 page: read and save the connection and the two switches.

Backs a small client action instead of Odoo's generic settings form, so the
page can save as you type and check the connection by itself.
"""
import secrets
from urllib.parse import urlparse

from odoo import api, fields, models
from odoo.exceptions import AccessError

from ..services.engine import is_unreachable
from ..services.rcs_client import RcsClient, RcsError
from .agv_task import compact_time

PREFIX = "odoo_agv."
TEXT_KEYS = ("rcs_url", "rcs_user", "site_code", "odoo_url")
BOOL_KEYS = ("auto_dispatch", "posting_enabled")
PASSWORD_KEY = "odoo_agv.rcs_password"
WEBHOOK_SECRET_KEY = "odoo_agv.webhook_secret"


class AgvSettings(models.AbstractModel):
    _name = "agv.settings"
    _description = "搬运设置"

    def _check(self):
        if not self.env.user.has_group("odoo_agv.group_agv_manager"):
            raise AccessError("只有搬运管理员可以修改设置。")
        return self.env["ir.config_parameter"].sudo()

    @api.model
    def load(self):
        params = self._check()
        values = {key: params.get_str(PREFIX + key) or "" for key in TEXT_KEYS}
        values.update({key: params.get_bool(PREFIX + key, True) for key in BOOL_KEYS})
        values["has_password"] = bool(params.get_str(PASSWORD_KEY))
        values["webhook"] = self._webhook(params)
        values["status"] = self._status(params)
        return values

    @api.model
    def save(self, values):
        params = self._check()
        changed_connection = False
        for key in TEXT_KEYS:
            if key in values:
                value = (values[key] or "").strip()
                if key in ("rcs_url", "odoo_url"):
                    value = value.rstrip("/")
                    if value.endswith("/api"):
                        value = value[:-4]
                if value != (params.get_str(PREFIX + key) or ""):
                    params.set_str(PREFIX + key, value)
                    changed_connection = True
        for key in BOOL_KEYS:
            if key in values:
                params.set_bool(PREFIX + key, bool(values[key]))
        if values.get("password"):
            params.set_str(PASSWORD_KEY, values["password"])
            changed_connection = True
        if changed_connection:
            # credentials or address changed: forget the token and the old verdict
            for key in ("token", "token_expires", "last_ok_at", "last_error"):
                params.set_str(PREFIX + key, "")
        return self.load()

    def _webhook(self, params):
        """What to paste into RCS-Web's ORDER_WEBHOOKS, and whether it is working."""
        from ..controllers.webhook import WEBHOOK_PATH

        secret = params.get_str(WEBHOOK_SECRET_KEY)
        if not secret:
            secret = secrets.token_urlsafe(24)
            params.set_str(WEBHOOK_SECRET_KEY, secret)
        # the address the scheduler uses to reach Odoo; often not the one the
        # browser uses (another machine, another container)
        base = (params.get_str(PREFIX + "odoo_url") or params.get_str("web.base.url") or "").rstrip("/")
        url = base + WEBHOOK_PATH
        return {"url": url, "secret": secret, "line": f"{url}|{secret}"}

    @api.model
    def new_webhook_secret(self):
        params = self._check()
        params.set_str(WEBHOOK_SECRET_KEY, secrets.token_urlsafe(24))
        return self.load()

    @api.model
    def test(self):
        params = self._check()
        info = {}
        try:
            info = RcsClient(self.env).ping()
        except RcsError:
            pass
        except Exception as exc:  # noqa: BLE001
            # anything unexpected is still "could not connect", never a crash
            params.set_str(PREFIX + "last_error", f"连接 RCS-Web 失败：{exc}"[:300])
        values = self.load()
        values["status"] = self._status(params, info)
        return values

    def _status(self, params, info=None):
        """One line, plus a tone: ok / bad / off."""
        url = params.get_str(PREFIX + "rcs_url")
        if not url:
            return {"tone": "off", "text": "未连接", "detail": "填写调度系统的地址和账号后会自动连接。"}
        error = params.get_str(PREFIX + "last_error")
        if error:
            code = "rcs_unavailable" if is_unreachable(error) else "order_failed"
            return {"tone": "bad", "text": "连不上", "detail": self.env["agv.task"]._explain(code, error)}
        last_ok = params.get_str(PREFIX + "last_ok_at")
        if not last_ok:
            return {"tone": "off", "text": "还没有连接过", "detail": ""}
        host = urlparse(url).netloc or url
        parts = [host]
        if info and info.get("vehicles"):
            parts.append(f"{info['vehicles']} 辆车")
        when = compact_time(self.env, fields.Datetime.to_datetime(last_ok))
        detail = " · ".join(parts) + (f" · {when} 确认" if when and not info else "")
        return {"tone": "ok", "text": "已连接", "detail": detail}
