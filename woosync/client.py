import base64
import json
import re
import socket
import ssl
import time
from datetime import timedelta
from urllib import error, parse, request

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from .models import SyncState, WooRequestHour


class WooError(Exception):
    """A problem talking to the website. The message is safe to show: it never contains the keys."""

    def __init__(
        self,
        message,
        *,
        endpoint="",
        status_code=None,
        response_body="",
        request_payload=None,
        retryable=False,
    ):
        super().__init__(message)
        self.endpoint = endpoint
        self.status_code = status_code
        self.response_body = response_body
        self.request_payload = request_payload or {}
        self.retryable = retryable

    def add_request_context(self, endpoint, payload):
        self.endpoint = endpoint
        self.request_payload = {
            key: payload[key]
            for key in ("manage_stock", "stock_quantity")
            if key in payload
        }
        return self

    def __str__(self):
        details = []
        if self.endpoint:
            details.append(f"endpoint={self.endpoint}")
        if self.status_code is not None:
            details.append(f"HTTP {self.status_code}")
        if self.request_payload:
            details.append(f"request={json.dumps(self.request_payload, sort_keys=True)}")
        if self.response_body:
            details.append(f"WooCommerce response={self.response_body}")
        return f"{self.args[0]} ({'; '.join(details)})" if details else self.args[0]


def _http_message(code, response_body=None, credentials=(), request_target="the request"):
    if code in (401, 403):
        try:
            payload = json.loads(response_body.decode("utf-8", errors="replace"))
        except (AttributeError, ValueError):
            payload = None
        if isinstance(payload, dict) and payload.get("code") in {
            "woocommerce_rest_cannot_edit",
            "woocommerce_rest_cannot_view",
        }:
            resource_action = "edit" if payload["code"].endswith("_edit") else "view"
            return (
                f"The connected WooCommerce account cannot {resource_action} this resource "
                f"for {request_target} (HTTP {code}, {payload['code']}). Check the account's "
                "product permissions and API key access."
            )
        if (
            isinstance(payload, dict)
            and payload.get("code") == "woocommerce_rest_authentication_error"
            and "write permissions" in str(payload.get("message") or "").casefold()
        ):
            return (
                f"The WooCommerce API key has no write permission for {request_target} "
                f"(HTTP {code}). Use a Read/Write key and restart the sync worker."
            )
        return (
            f"The website refused {request_target} (HTTP {code}). Check WOO_CONSUMER_KEY and "
            "WOO_CONSUMER_SECRET, and that the key has Read/Write permission. If they are right, the host may be "
            "removing the login header: add WOO_QUERY_AUTH=1 to .env."
        )
    if code == 404:
        return ("The WooCommerce API was not found (HTTP 404). Check the website address, that WooCommerce is active, "
                "and that Settings > Permalinks is set to 'Post name'.")
    if code == 429:
        return "The website says there were too many requests. It will be tried again on the next sync."
    if code >= 500:
        return f"The website had an error (HTTP {code}). It will be tried again on the next sync."
    if code == 400 and response_body:
        try:
            payload = json.loads(response_body.decode("utf-8", errors="replace"))
        except (AttributeError, ValueError):
            payload = None
        if isinstance(payload, dict) and isinstance(payload.get("message"), str):
            message = re.sub(r"<[^>]*>", " ", payload["message"])
            message = " ".join(message.split())
            for credential in credentials:
                if credential:
                    message = message.replace(credential, "[redacted]")
                    message = message.replace(parse.quote(credential), "[redacted]")
                    message = message.replace(parse.quote(credential, safe=""), "[redacted]")
            message = message[:300]
            api_code = payload.get("code")
            code_detail = (
                f", {api_code}" if isinstance(api_code, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", api_code)
                else ""
            )
            if message:
                return f"The website refused {request_target} (HTTP 400{code_detail}): {message}"
    return f"The website refused the request (HTTP {code})."


def _safe_response_body(response_body, credentials):
    text = response_body.decode("utf-8", errors="replace")
    for credential in credentials:
        if credential:
            text = text.replace(credential, "[redacted]")
            text = text.replace(parse.quote(credential), "[redacted]")
            text = text.replace(parse.quote(credential, safe=""), "[redacted]")
    text = re.sub(
        r"(?i)(consumer_(?:key|secret)(?:%3[dD]|=))[^&\s\"']+",
        r"\1[redacted]",
        text,
    )
    text = re.sub(
        r"(?i)(authorization\s*[:=]\s*basic\s+)[A-Za-z0-9+/=]+",
        r"\1[redacted]",
        text,
    )
    return text[:2000]


class WooClient:
    MAX_PAGES = 200

    def __init__(self, url=None, key=None, secret=None, timeout=None, query_auth=None):
        cfg = getattr(settings, "WOOSYNC", None) or {}
        self.url = (cfg.get("URL", "") if url is None else url).strip().rstrip("/")
        self.key = cfg.get("KEY", "") if key is None else key
        self.secret = cfg.get("SECRET", "") if secret is None else secret
        self.timeout = timeout or cfg.get("TIMEOUT", 20)
        self.query_auth = cfg.get("QUERY_AUTH", False) if query_auth is None else query_auth
        self.last_http_status = None
        self.last_request = None
        self.last_duration = 0.0
        self._last_request_finished = None

        if not (self.url and self.key and self.secret):
            raise WooError(
                "The website connection is not set up. Add WOO_URL, WOO_CONSUMER_KEY and "
                "WOO_CONSUMER_SECRET to the .env file, "
                "then restart the server."
            )
        if not self.url.lower().startswith("https://"):
            raise WooError("The website address must start with https://. The keys are never sent over plain http.")

    def _request(self, method, path, params=None, body=None):
        state = SyncState.objects.filter(pk=1).only(
            "is_paused", "circuit_open_until", "circuit_reason"
        ).first()
        if state and state.is_paused:
            raise WooError("Website sync is manually paused.")
        if state and state.circuit_open_until and state.circuit_open_until > timezone.now():
            until = timezone.localtime(state.circuit_open_until).strftime("%H:%M")
            raise WooError(f"Website sync is paused until {until}.")

        if self._last_request_finished is not None:
            elapsed = time.monotonic() - self._last_request_finished
            if elapsed < 1.5:
                time.sleep(1.5 - elapsed)
        self.last_http_status = None
        started = time.monotonic()
        query = dict(params or {})
        headers = {"Accept": "application/json", "User-Agent": "Artyflakes-POS-sync/1.0"}
        if self.query_auth:
            query["consumer_key"] = self.key
            query["consumer_secret"] = self.secret
        else:
            token = base64.b64encode(f"{self.key}:{self.secret}".encode()).decode()
            headers["Authorization"] = f"Basic {token}"

        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        url = f"{self.url}/wp-json/wc/v3/{path.lstrip('/')}"
        if query:
            url += "?" + parse.urlencode(query)
        req = request.Request(url, data=data, method=method, headers=headers)

        try:
            with request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
                response_headers = resp.headers
                self.last_http_status = getattr(resp, "status", None)
                if self.last_http_status is None and hasattr(resp, "getcode"):
                    self.last_http_status = resp.getcode()
        except error.HTTPError as exc:
            response_body = exc.read(8192)
            endpoint = f"{method} /{path.lstrip('/')}"
            self.last_http_status = exc.code
            self._record_request(started, failed=True)
            if exc.code in (429, 503):
                self._open_circuit(f"HTTP {exc.code}")
            raise WooError(
                _http_message(
                    exc.code, response_body, (self.key, self.secret), endpoint
                ),
                endpoint=endpoint,
                status_code=exc.code,
                response_body=_safe_response_body(response_body, (self.key, self.secret)),
                retryable=exc.code in (429, 500, 502, 503, 504),
            ) from None
        except error.URLError as exc:
            endpoint = f"{method} /{path.lstrip('/')}"
            reason = getattr(exc, "reason", None)
            self._record_request(started, failed=True)
            if isinstance(reason, ssl.SSLError):
                raise WooError(
                    "The website's security certificate could not be verified. Check the address and that the SSL "
                    "certificate is valid.",
                    endpoint=endpoint,
                ) from None
            if isinstance(reason, (socket.timeout, TimeoutError)):
                message = "The website took too long to answer. It will be tried again on the next sync."
                self._open_circuit("request timeout")
            else:
                message = "The website could not be reached. Check the internet connection and the website address."
            raise WooError(message, endpoint=endpoint, retryable=True) from None
        except (socket.timeout, TimeoutError):
            self._record_request(started, failed=True)
            self._open_circuit("request timeout")
            raise WooError(
                "The website took too long to answer. It will be tried again on the next sync.",
                endpoint=f"{method} /{path.lstrip('/')}",
                retryable=True,
            ) from None

        self._record_request(started, failed=False)
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            raise WooError(
                "The website answered with something that is not WooCommerce data. Check the website address and "
                "that Permalinks is set to 'Post name'."
            ) from None
        return payload, response_headers

    def _record_request(self, started, failed):
        self.last_duration = time.monotonic() - started
        self._last_request_finished = time.monotonic()
        hour = timezone.now().replace(minute=0, second=0, microsecond=0)
        with transaction.atomic():
            metric, created = WooRequestHour.objects.get_or_create(hour=hour)
            updates = {"request_count": F("request_count") + 1}
            if failed:
                updates["error_count"] = F("error_count") + 1
            WooRequestHour.objects.filter(pk=metric.pk).update(**updates)
            WooRequestHour.objects.filter(hour__lt=hour - timedelta(days=2)).delete()

    @staticmethod
    def _open_circuit(reason):
        state = SyncState.load()
        state.circuit_open_until = timezone.now() + timedelta(minutes=30)
        state.circuit_reason = reason
        state.save(update_fields=["circuit_open_until", "circuit_reason"])

    def get_page(self, path, params=None):
        """One page. Returns (data, headers)."""
        return self._request("GET", path, params)

    def get_all(self, path, params=None):
        """Every page of a list, 100 at a time."""
        params = dict(params or {})
        try:
            requested_page_size = int(params.get("per_page", 100))
        except (TypeError, ValueError):
            requested_page_size = 100
        params["per_page"] = min(100, max(1, requested_page_size))
        out, page = [], 1
        while page <= self.MAX_PAGES:
            params["page"] = page
            payload, headers = self._request("GET", path, params)
            if not isinstance(payload, list):
                raise WooError("The website answered with unexpected data.")
            out.extend(payload)
            try:
                total_pages = int(headers.get("X-WP-TotalPages", 1))
            except (TypeError, ValueError):
                total_pages = 1
            if total_pages > self.MAX_PAGES:
                raise WooError(
                    f"The website returned more than {self.MAX_PAGES} pages for this request. "
                    "Narrow the sync before retrying."
                )
            if page >= total_pages or not payload:
                break
            page += 1
        return out

    def verify_connection(self):
        payload, headers = self.get_page("products", {"per_page": 1, "_fields": "id"})
        if not isinstance(payload, list):
            raise WooError("The website answered with unexpected data.")
        return headers

    def post(self, path, body):
        payload, _ = self._request("POST", path, body=body)
        if not isinstance(payload, dict):
            raise WooError("The website answered with unexpected data.")
        return payload

    def put(self, path, body):
        payload, _ = self._request("PUT", path, body=body)
        if not isinstance(payload, dict):
            raise WooError("The website answered with unexpected data.")
        return payload
