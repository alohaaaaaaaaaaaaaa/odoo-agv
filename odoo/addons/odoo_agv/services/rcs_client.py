import logging
import time

import requests

from odoo import fields

_logger = logging.getLogger(__name__)

TOKEN = "odoo_agv.token"
TOKEN_EXPIRES = "odoo_agv.token_expires"
LAST_OK = "odoo_agv.last_ok_at"
LAST_ERROR = "odoo_agv.last_error"


class RcsError(Exception):
    def __init__(self, message, kind="error"):
        super().__init__(message)
        self.kind = kind


class RcsClient:
    def __init__(self, env):
        self.env = env
        self.params = env["ir.config_parameter"].sudo()
        self.base = (self.params.get_str("odoo_agv.rcs_url") or "").rstrip("/")
        self.username = self.params.get_str("odoo_agv.rcs_user") or ""
        self.password = self.params.get_str("odoo_agv.rcs_password") or ""
        self.site_code = self.params.get_str("odoo_agv.site_code") or None
        self.down = None


    def _healthy(self):
        if self.params.get_str(LAST_ERROR):
            self.params.set_str(LAST_ERROR, "")
        self.params.set_str(LAST_OK, fields.Datetime.to_string(fields.Datetime.now()))

    def _broken(self, message, kind="unreachable"):
        if self.params.get_str(LAST_ERROR) != message:
            self.params.set_str(LAST_ERROR, message[:300])
        raise RcsError(message, kind)


    def _login(self):
        if not self.base:
            self._broken("No RCS-Web address configured", "not_configured")
        if self.down:
            raise RcsError(self.down, "unreachable")
        try:
            response = requests.post(
                f"{self.base}/api/auth/login",
                json={"username": self.username, "password": self.password},
                timeout=10,
            )
        except requests.RequestException as exc:
            self.down = f"Can't connect to RCS-Web: {exc}"
            self._broken(self.down)
        if response.status_code != 200:
            self._broken(f"RCS-Web login failed: {response.status_code} {response.text[:200]}", "login")
        try:
            data = response.json()
        except ValueError:
            self._broken("This address is not RCS-Web: the login endpoint did not return API data", "not_rcs")
        token = data.get("access_token") or ""
        expires = int(data.get("expires_in") or 900)
        self.params.set_str(TOKEN, token)
        self.params.set_str(TOKEN_EXPIRES, str(time.time() + max(60, expires - 60)))
        return token

    def _token(self):
        token = self.params.get_str(TOKEN)
        expires = float(self.params.get_str(TOKEN_EXPIRES) or 0)
        if token and time.time() < expires:
            return token
        return self._login()

    def _call(self, method, path, **kwargs):
        if self.down:
            raise RcsError(self.down, "unreachable")
        url = f"{self.base}{path}"
        headers = {"Authorization": f"Bearer {self._token()}"}
        try:
            response = requests.request(method, url, headers=headers, timeout=20, **kwargs)
            if response.status_code == 401:
                headers = {"Authorization": f"Bearer {self._login()}"}
                response = requests.request(method, url, headers=headers, timeout=20, **kwargs)
        except requests.RequestException as exc:
            self.down = f"Can't connect to RCS-Web: {exc}"
            self._broken(self.down)
        if response.status_code >= 500 and response.status_code != 502:
            self._broken(f"{method} {path} → {response.status_code}: {response.text[:300]}", "server")
        self._healthy()
        if response.status_code >= 400:
            raise RcsError(f"{method} {path} → {response.status_code}: {response.text[:300]}", f"http_{response.status_code}")
        return self._json(response, f"{method} {path}")

    def _json(self, response, what):
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError:
            raise RcsError(f"{what} did not return API data. Check that the address points to RCS-Web itself.", "not_rcs") from None


    def ping(self):
        if not self.base:
            self._broken("No RCS-Web address configured", "not_configured")
        try:
            status = requests.get(f"{self.base}/api/auth/status", timeout=5).json()
        except requests.RequestException as exc:
            self._broken(f"Can't connect to RCS-Web: {exc}")
        except ValueError:
            self._broken("This address is not RCS-Web: /api/auth/status did not return API data", "not_rcs")
        self._login()
        sites = self._call("GET", "/api/sites")
        vehicles = []
        try:
            vehicles = self.vehicles() or []
        except RcsError:
            pass
        return {
            "initialized": status.get("initialized"),
            "sites": len(sites or []),
            "vehicles": len(vehicles) if isinstance(vehicles, list) else 0,
        }

    def create_order(self, name, destinations, idempotency_key=None):
        body = {"name": name, "destinations": destinations}
        if idempotency_key:
            body["idempotency_key"] = idempotency_key
        if self.site_code:
            body["site_code"] = self.site_code
        return self._call("POST", "/api/orders", json=body)

    def order_detail(self, name):
        return self._call("GET", f"/api/orders/{name}/detail")

    def withdraw(self, name):
        return self._call("POST", f"/api/orders/{name}/withdraw")

    def changes(self, after=None, limit=200):
        params = {"limit": limit}
        if after is not None:
            params["after"] = after
        return self._call("GET", "/api/orders/changes", params=params)

    def vehicles(self):
        return self._call("GET", "/api/kernel/v1/vehicles")

    def plant_model(self):
        return self._call("GET", "/api/kernel/v1/plantModel")
