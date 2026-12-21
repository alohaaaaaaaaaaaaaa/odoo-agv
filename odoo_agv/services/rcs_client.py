import time

import requests
from odoo import fields

from .connection import Connection
from .protocol import REQUIRED_PERMISSIONS, RcsError

TOKEN = "odoo_agv.token"
TOKEN_EXPIRES = "odoo_agv.token_expires"
LAST_OK = "odoo_agv.last_ok_at"
LAST_ERROR = "odoo_agv.last_error"


class RcsClient:
    def __init__(self, env):
        self.env = env
        self.params = Connection(env)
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
                timeout=10, allow_redirects=False,
            )
        except requests.RequestException as exc:
            self.down = f"Can't connect to RCS-Web: {type(exc).__name__}"
            self._broken(self.down, "login")
        if response.status_code != 200:
            self._broken(f"RCS-Web login failed: {response.status_code}", "login")
        try:
            data = response.json()
        except ValueError:
            self._broken("This address is not RCS-Web: the login endpoint did not return API data", "not_rcs")
        if not isinstance(data, dict) or not data.get("access_token"):
            self._broken("No access token returned by RCS-Web", "login")
        token = data["access_token"]
        try:
            expires = int(data.get("expires_in") or 900)
        except (TypeError, ValueError):
            self._broken("Invalid token lifetime returned by RCS-Web", "login")
        self.params.set_str(TOKEN, token)
        self.params.set_str(TOKEN_EXPIRES, str(time.time() + max(1, expires - 60)))
        return token

    def _token(self):
        token = self.params.get_str(TOKEN)
        try:
            expires = float(self.params.get_str(TOKEN_EXPIRES) or 0)
        except (TypeError, ValueError):
            expires = 0
        if token and time.time() < expires:
            return token
        return self._login()

    def _call(self, method, path, **kwargs):
        if self.down:
            raise RcsError(self.down, "unreachable")
        url = f"{self.base}{path}"
        headers = {"Authorization": f"Bearer {self._token()}"}
        try:
            response = requests.request(method, url, headers=headers, timeout=20, allow_redirects=False, **kwargs)
            if response.status_code == 401:
                headers = {"Authorization": f"Bearer {self._login()}"}
                response = requests.request(method, url, headers=headers, timeout=20, allow_redirects=False, **kwargs)
        except requests.RequestException as exc:
            self.down = f"Can't connect to RCS-Web: {type(exc).__name__}"
            self._broken(self.down)
        if not 200 <= response.status_code < 300:
            error = RcsError.from_response(method, path, response)
            if response.status_code in (401, 403) or response.status_code >= 500:
                self.params.set_str(LAST_ERROR, str(error)[:300])
            raise error
        data = self._json(response, f"{method} {path}")
        if not isinstance(data, (dict, list)):
            self._broken(f"{method} {path} did not return API data", "not_rcs")
        # Successful background polling must not erase a failed site/permission check.
        return data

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
            response = requests.get(f"{self.base}/api/auth/status", timeout=5, allow_redirects=False)
            status = response.json()
        except (requests.RequestException, ValueError) as exc:
            self._broken(f"Can't connect to RCS-Web: {type(exc).__name__}")
        if response.status_code != 200 or not isinstance(status, dict) or status.get("mode") != "site":
            self._broken(self.env._("Connect to an RCS site, not the center."), "site")
        self._login()
        try:
            sites = self._call("GET", "/api/sites")
            if not isinstance(sites, list) or not sites or (
                self.site_code and self.site_code not in {site.get("code") for site in sites}
            ):
                self._broken(self.env._("Check the site code against the connected RCS site."), "site")
            identity = self._call("GET", "/api/auth/me")
            if not isinstance(identity, dict):
                self._broken("Invalid user data returned by RCS-Web", "not_rcs")
            permissions = identity.get("permissions")
            if permissions is not None and (not isinstance(permissions, list) or not REQUIRED_PERMISSIONS.issubset(permissions)):
                self._broken(self.env._("The account needs map, vehicle and order access, including dispatch and withdrawal."), "permission")
            vehicles = self.vehicles()
            if not isinstance(vehicles, list) or not isinstance(self.plant_model(), dict):
                self._broken("Invalid fleet data returned by RCS-Web", "not_rcs")
        except RcsError as exc:
            self.params.set_str(LAST_ERROR, str(exc)[:300])
            raise
        self._healthy()
        return {
            "initialized": status.get("initialized"),
            "sites": len(sites),
            "vehicles": len(vehicles),
            "permissions_verified": permissions is not None,
        }

    def create_order(self, name, destinations, idempotency_key=None):
        body = {"name": name, "destinations": destinations}
        if idempotency_key:
            body["idempotency_key"] = idempotency_key
        if self.site_code:
            body["site_code"] = self.site_code
        result = self._call("POST", "/api/orders", json=body)
        if not isinstance(result, dict) or result.get("name") != name or not result.get("state"):
            raise RcsError("Order receipt could not be verified", "not_rcs")
        return result

    def order_detail(self, name):
        result = self._call("GET", f"/api/orders/{name}/detail")
        if not isinstance(result, dict) or result.get("name") != name or not result.get("state"):
            raise RcsError("Order details could not be verified", "not_rcs")
        return result

    def withdraw(self, name):
        result = self._call("POST", f"/api/orders/{name}/withdraw")
        if not isinstance(result, dict) or result.get("order") != name:
            raise RcsError("Withdrawal receipt could not be verified", "not_rcs")
        return result

    def changes(self, after=None, limit=200):
        params = {"limit": limit}
        if after is not None:
            params["after"] = after
        return self._call("GET", "/api/orders/changes", params=params)

    def vehicles(self):
        return self._call("GET", "/api/kernel/v1/vehicles")

    def plant_model(self):
        return self._call("GET", "/api/kernel/v1/plantModel")
