"""RCS order outcomes. An HTTP response alone never proves a vehicle stopped."""

TERMINAL = {"FINISHED", "FAILED", "UNROUTABLE", "WITHDRAWN"}
READ_PERMISSIONS = {"map:read", "vehicle:read", "kernel:read", "order:read"}
REQUIRED_PERMISSIONS = READ_PERMISSIONS | {"order:create", "order:cancel"}


class RcsError(Exception):
    def __init__(self, message, kind="error", *, code="", state="", retryable=False):
        super().__init__(message)
        self.kind = kind
        self.code = code
        self.state = state
        self.retryable = retryable

    @classmethod
    def from_response(cls, method, path, response):
        try:
            data = response.json()
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        status = response.status_code
        detail = str(data.get("detail") or data.get("message") or response.reason or "")[:300]
        return cls(
            f"{method} {path} → {status}: {detail}", f"http_{status}",
            code=data.get("code") or "",
            state=data.get("state") or response.headers.get("X-Order-State", ""),
            retryable=data.get("retryable") is True,
        )


def submission_issue(exc):
    """Return the operator-facing issue and whether it must retain the original order."""
    if exc.code in ("IDEMPOTENCY_CONFLICT", "DUPLICATE_ORDER_NAME"):
        return "order_conflict", True
    if exc.state == "WITHDRAWING" or exc.code == "ORDER_WITHDRAWING":
        return "withdraw_pending", True
    if exc.state or exc.code in ("ORDER_RESULT_UNKNOWN", "ORDER_FAILED", "ORDER_ALREADY_FINISHED", "ORDER_WITHDRAWN"):
        return "result_unknown", True
    if exc.code in ("NO_AVAILABLE_VEHICLE", "VEHICLE_OFFLINE"):
        return ("vehicle_unavailable", False) if exc.retryable else ("order_failed", False)
    if exc.code in ("INVALID_OPERATION", "LOCATION_NOT_FOUND"):
        return "operation_invalid", False
    if exc.code == "ROUTE_UNREACHABLE":
        return "route_unreachable", False
    if exc.code in ("ROUTE_QUERY_FAILED", "MODEL_BUSY", "KERNEL_UNAVAILABLE"):
        return "rcs_unavailable", False
    if exc.code in ("LOCATION_LOCKED", "INVALID_DESTINATION", "VEHICLE_NOT_FOUND", "INVALID_VEHICLE"):
        return "order_failed", False
    if exc.kind in ("not_configured", "login", "http_401", "http_403") or exc.code == "SITE_MISMATCH":
        return "rcs_unavailable", False
    # Pre-1.1 servers did not send stable error codes. Only explicit rejections
    # can be retried as a new request. A timeout or unknown outcome stays bound.
    text = str(exc)
    if not exc.code and "→ 409" in text and (
        "没有可执行的车辆" in text or "当前不可执行" in text or "no vehicle" in text.lower()
    ):
        return "vehicle_unavailable", False
    if not exc.code and "not a valid operation" in text.lower():
        return "operation_invalid", False
    if exc.kind in ("http_400", "http_422"):
        return "order_failed", False
    return "result_unknown", True


def withdrawal_confirmed(response):
    return (
        isinstance(response, dict)
        and response.get("state") == "WITHDRAWN"
        and response.get("pending", False) is False
        and response.get("ok", True) is True
    )


def verified_state(detail):
    """A terminal ledger entry must agree with the live kernel if present."""
    state = str(detail.get("state") or "").upper()
    kernel = str(detail.get("kernel_state") or "").upper()
    # openTCS may report FAILED after withdrawing a running transport.
    withdrawal_or_failure = state in ("WITHDRAWN", "FAILED") and kernel in ("FAILED", "UNROUTABLE")
    if state in TERMINAL and kernel and state != kernel and not withdrawal_or_failure:
        return "RECONCILING"
    return state
