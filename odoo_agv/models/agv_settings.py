import math
import secrets
from urllib.parse import urlparse

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError

from ..services.connection import Connection
from ..services.engine import is_unreachable
from ..services.rcs_client import RcsClient, RcsError
from ..services.session import clear_session
from .agv_task import TERMINAL, compact_time

PREFIX = "odoo_agv."
TEXT_KEYS = ("rcs_url", "rcs_user", "site_code", "odoo_url")
BOOL_KEYS = ("auto_dispatch", "posting_enabled")
MAX_LOAD_KEY = "odoo_agv.max_load_kg"
PASSWORD_KEY = "odoo_agv.rcs_password"
WEBHOOK_SECRET_KEY = "odoo_agv.webhook_secret"
PERMISSIONS_KEY = "odoo_agv.permissions_verified"


def _clean_url(value, *, rcs):
    if not value:
        return ""
    url = urlparse(value)
    if (
        url.scheme not in ("http", "https") or not url.hostname or url.username is not None
        or url.port == 0 or url.netloc.endswith(":") or "%" in url.netloc
        or any(c in value for c in ("?", "#", "\\", ",", "|"))
        or any(c.isspace() or not c.isprintable() for c in value)
    ):
        raise ValueError
    path = url.path.rstrip("/")
    if rcs and path.endswith("/api"):
        path = path[:-4].rstrip("/")
    return url._replace(path=path).geturl()


class AgvSettings(models.AbstractModel):
    _name = "agv.settings"
    _description = "Transport settings"

    def _check(self):
        if not self.env.user.has_group("odoo_agv.group_agv_manager"):
            raise AccessError(self.env._("Only transport managers can change these settings."))
        return Connection(self.env)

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
        previous = {key: params.get_str(PREFIX + key) or "" for key in TEXT_KEYS}
        changes = {}
        for key in TEXT_KEYS:
            if key in values:
                value = (values[key] or "").strip()
                if key in ("rcs_url", "odoo_url"):
                    try:
                        value = _clean_url(value, rcs=key == "rcs_url")
                    except ValueError:
                        raise UserError(self.env._("Enter an HTTP or HTTPS address without credentials, query or fragment.")) from None
                if value != previous[key]:
                    changes[key] = value
        changed_target = "rcs_url" in changes or "site_code" in changes
        changed_account = "rcs_url" in changes or "rcs_user" in changes
        if changed_target:
            target = {**previous, **changes}
            orders = self.env["agv.task"].sudo().search([
                ("company_id", "=", params.company_id),
                ("state", "not in", list(TERMINAL)),
                "|", ("rcs_order", "!=", False), ("state", "in", ("dispatched", "transporting", "confirmed", "posting")),
            ])
            for order in orders:
                payload = order.dispatch_payload or {}
                # An upgraded secondary company must be able to reconnect to
                # the original site. Never let it issue commands to a new one.
                if (payload.get("legacy") and not previous["rcs_url"] and "site_code" not in values
                        and not target["site_code"] and payload.get("base") == target["rcs_url"]):
                    changes["site_code"] = target["site_code"] = payload["site"]
                if payload.get("base") != target["rcs_url"] or payload.get("site") != target["site_code"]:
                    raise UserError(self.env._("Finish or cancel outstanding dispatch orders before changing the dispatch system or site."))
        password = values.get("password")
        if password and "password_target" in values:
            target = values["password_target"]
            try:
                same_url = _clean_url(target["rcs_url"].strip(), rcs=True) == changes.get("rcs_url", previous["rcs_url"])
                same_user = target["rcs_user"].strip() == changes.get("rcs_user", previous["rcs_user"])
            except (AttributeError, KeyError, TypeError, ValueError):
                same_url = same_user = False
            if not (same_url and same_user):
                raise UserError(self.env._("The dispatch address or account changed. Reload settings and enter the password again."))
        if "max_load_kg" in values:
            try:
                limit = float(values["max_load_kg"] or 0)
                if not math.isfinite(limit):
                    raise ValueError
            except (TypeError, ValueError, OverflowError):
                raise UserError(self.env._("Enter a valid maximum load in kilograms.")) from None
            params.set_str(MAX_LOAD_KEY, str(max(0.0, limit)))
        for key, value in changes.items():
            params.set_str(PREFIX + key, value)
        for key in BOOL_KEYS:
            if key in values:
                params.set_bool(PREFIX + key, bool(values[key]))
        if password or changed_account:
            params.set_str(PASSWORD_KEY, password or "")
        if changed_target:
            params.set_str(PREFIX + "changes_cursor", "")
        if changed_target or changed_account or password:
            clear_session(self.env.cr, params)
            params.set_bool(PERMISSIONS_KEY, False)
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
        suffix = "" if params.primary else f"/{params.company_id}"
        url = base + WEBHOOK_PATH + suffix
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
            params.set_bool(PERMISSIONS_KEY, info.get("permissions_verified") is True)
        except RcsError as exc:
            params.set_str(PREFIX + "last_error", str(exc)[:300])
        except Exception as exc:  # noqa: BLE001 - never return remote response bodies or credentials
            params.set_str(PREFIX + "last_error", f"Can't connect to RCS-Web: {type(exc).__name__}")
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
            detail = self.env["agv.task"]._explain("rcs_unavailable", error) if is_unreachable(error) else error
            return {"tone": "bad", "text": _("Can't connect"), "detail": detail}
        last_ok = params.get_str(PREFIX + "last_ok_at")
        if not last_ok:
            return {"tone": "off", "text": _("Not connected yet"), "detail": ""}
        host = urlparse(url).netloc or url
        parts = [host]
        if info and info.get("vehicles"):
            parts.append(_("1 vehicle") if info["vehicles"] == 1 else _("%s vehicles", info["vehicles"]))
        if not params.get_bool(PERMISSIONS_KEY, False):
            parts.append(_("Dispatch permissions could not be verified."))
        when = compact_time(self.env, fields.Datetime.to_datetime(last_ok))
        if when and not info:
            parts.append(_("checked %s", when))
        return {"tone": "ok", "text": _("Connected"), "detail": " · ".join(parts)}
