import time

import requests
from odoo import fields

from .connection import Connection
from .protocol import REQUIRED_PERMISSIONS, RcsError
from .session import SessionStore, access_token

USER_AGENT = "odoo-agv"
LAST_OK = "odoo_agv.last_ok_at"
LAST_ERROR = "odoo_agv.last_error"


class RcsClient:
    def __init__(self, env):
        self.env = env
        self.params = Connection(env)
        self.session = SessionStore(env.registry, self.params)
        self.base = self.session.setting("rcs_url").rstrip("/")
        self.username = self.session.setting("rcs_user")
        self.password = self.session.setting("rcs_password")
        self.site_code = self.session.setting("site_code") or None
        self.down = None

    def _healthy(self):
        if self.params.get_str(LAST_ERROR):
            self.params.set_str(LAST_ERROR, "")
        self.params.set_str(LAST_OK, fields.Datetime.to_string(fields.Datetime.now()))

    def _broken(self, message, kind="unreachable"):
        if self.params.get_str(LAST_ERROR) != message:
            self.params.set_str(LAST_ERROR, message[:300])
        raise RcsError(message, kind)

    def _exchange(self, refresh):
        endpoint = "refresh" if refresh else "login"
        payload = {"refresh_token": refresh} if refresh else {"username": self.username, "password": self.password}
        try:
            response = requests.post(
                f"{self.base}/api/auth/{endpoint}", json=payload,
                headers={"User-Agent": USER_AGENT}, timeout=10, allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise RcsError(f"Can't connect to RCS-Web: {type(exc).__name__}", "login") from None
        if refresh and response.status_code == 401:
            return self._exchange(None)
        if response.status_code != 200:
            raise RcsError(f"RCS-Web {endpoint} failed: {response.status_code}", "login")
        try:
            data = response.json()
            if not isinstance(data, dict):
                raise TypeError
            token = data.get("access_token")
            next_refresh = data.get("refresh_token") or ""
            expires = int(data.get("expires_in", 900))
            expires_at = time.time() + max(1, expires - 60)
            if not isinstance(token, str) or not token.strip() or expires <= 0:
                raise ValueError
            if not isinstance(next_refresh, str) or (refresh and next_refresh == refresh):
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            raise RcsError(f"Invalid RCS-Web {endpoint} response", "login") from None
        return {
            "access_token": token,
            "refresh_token": next_refresh,
            "expires_at": expires_at,
        }

    def _token(self, rejected=None):
        if not self.base:
            self._broken("No RCS-Web address configured", "not_configured")
        if self.down:
            raise RcsError(self.down, "login")
        try:
            return access_token(self.session, self._exchange, rejected)
        except RcsError as exc:
            self.down = str(exc)
            self._broken(self.down, "login")

    def _call(self, method, path, **kwargs):
        if self.down:
            raise RcsError(self.down, "unreachable")
        url = f"{self.base}{path}"
        token = self._token()
        headers = {"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT}
        try:
            response = requests.request(method, url, headers=headers, timeout=20, allow_redirects=False, **kwargs)
            if response.status_code == 401:
                headers = {**headers, "Authorization": f"Bearer {self._token(rejected=token)}"}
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
