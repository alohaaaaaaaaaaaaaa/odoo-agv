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
MAX_LOAD_KEY = "odoo_agv.max_load_kg"
PASSWORD_KEY = "odoo_agv.rcs_password"
WEBHOOK_SECRET_KEY = "odoo_agv.webhook_secret"


class AgvSettings(models.AbstractModel):
    _name = "agv.settings"
    _description = "Transport settings"

    def _check(self):
        if not self.env.user.has_group("odoo_agv.group_agv_manager"):
            raise AccessError(self.env._("Only transport managers can change these settings."))
        return self.env["ir.config_parameter"].sudo()

    @api.model
    def load(self):
        params = self._check()
        values = {key: params.get_str(PREFIX + key) or "" for key in TEXT_KEYS}
        values.update({key: params.get_bool(PREFIX + key, True) for key in BOOL_KEYS})
        values["max_load_kg"] = float(params.get_str(MAX_LOAD_KEY) or 0)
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
        if "max_load_kg" in values:
            try:
                limit = max(0.0, float(values["max_load_kg"] or 0))
            except (TypeError, ValueError):
                limit = 0.0
            params.set_str(MAX_LOAD_KEY, str(limit))
        if values.get("password"):
            params.set_str(PASSWORD_KEY, values["password"])
            changed_connection = True
        if changed_connection:
            for key in ("token", "token_expires", "last_ok_at", "last_error"):
                params.set_str(PREFIX + key, "")
        return self.load()

    def _webhook(self, params):
        from ..controllers.webhook import WEBHOOK_PATH

        secret = params.get_str(WEBHOOK_SECRET_KEY)
        if not secret:
            secret = secrets.token_urlsafe(24)
            params.set_str(WEBHOOK_SECRET_KEY, secret)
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
            params.set_str(PREFIX + "last_error", f"Can't connect to RCS-Web: {exc}"[:300])
        values = self.load()
        values["status"] = self._status(params, info)
        return values

    def _status(self, params, info=None):
        _ = self.env._
        url = params.get_str(PREFIX + "rcs_url")
        if not url:
            return {"tone": "off", "text": _("Not connected"), "detail": _("Add the dispatch system address and account to connect.")}
        error = params.get_str(PREFIX + "last_error")
        if error:
            code = "rcs_unavailable" if is_unreachable(error) else "order_failed"
            return {"tone": "bad", "text": _("Can't connect"), "detail": self.env["agv.task"]._explain(code, error)}
        last_ok = params.get_str(PREFIX + "last_ok_at")
        if not last_ok:
            return {"tone": "off", "text": _("Not connected yet"), "detail": ""}
        host = urlparse(url).netloc or url
        parts = [host]
        if info and info.get("vehicles"):
            parts.append(_("1 vehicle") if info["vehicles"] == 1 else _("%s vehicles", info["vehicles"]))
        when = compact_time(self.env, fields.Datetime.to_datetime(last_ok))
        if when and not info:
            parts.append(_("checked %s", when))
        return {"tone": "ok", "text": _("Connected"), "detail": " · ".join(parts)}
