"""Per-service usage webhooks: call a user-defined HTTP endpoint when usage
crosses a notification threshold, and optionally again when it drops back
below it (a refill / new period) -- e.g. to switch an agent to another
provider when one runs out of credit, and back once it refills.

Config lives in the service's `notify_thresholds["webhook"]`:

    {"enabled": bool, "url": str, "method": "POST", "headers": "<JSON object>",
     "body": str, "on_recover": bool, "recover_body": str}

`url`, `headers` and both bodies accept `{{variable}}` placeholders (see
`template_vars`). Values are URL-encoded in the URL and JSON-string-escaped
in the bodies, so `"name": "{{service_name}}"` stays valid JSON whatever the
service is called.
"""
import json
import logging
import re
import urllib.parse
from datetime import datetime, timezone

import httpx

logger = logging.getLogger(__name__)

METHODS = ("POST", "PUT", "PATCH", "GET", "DELETE")
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-z_]+)\s*\}\}")


class WebhookError(Exception):
    pass


def get_config(notify_thresholds: dict | None) -> dict | None:
    """The service's webhook config, or None when it's off or has no URL."""
    cfg = (notify_thresholds or {}).get("webhook")
    if not isinstance(cfg, dict) or not cfg.get("enabled"):
        return None
    if not str(cfg.get("url") or "").strip():
        return None
    return cfg


def template_vars(user_service: dict, event: str, threshold_type: str,
                  threshold, percent_used) -> dict:
    return {
        "event": event,  # exceeded | recovered | test
        "service_id": str(user_service.get("id", "")),
        "service_name": str(user_service.get("name", "")),
        "service_type": str(user_service.get("service_type", "")),
        "threshold_type": threshold_type,  # session | weekly | monthly
        "threshold": _fmt_num(threshold),
        "percent_used": _fmt_num(percent_used),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def _fmt_num(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(round(value, 2)) if isinstance(value, float) else str(value)


def render(template: str, variables: dict, escape=None) -> str:
    def sub(m):
        if m.group(1) not in variables:
            return m.group(0)  # unknown placeholder: leave it visible
        value = variables[m.group(1)]
        return escape(value) if escape else value
    return _PLACEHOLDER_RE.sub(sub, template or "")


def _json_escape(value: str) -> str:
    return json.dumps(value)[1:-1]


def build_request(cfg: dict, variables: dict, recovered: bool = False) -> dict:
    method = str(cfg.get("method") or "POST").upper()
    if method not in METHODS:
        raise WebhookError(f"Unsupported method {method}")

    url = render(str(cfg.get("url") or "").strip(), variables, urllib.parse.quote)
    if not re.match(r"^https?://", url, re.I):
        raise WebhookError("Webhook URL must start with http:// or https://")

    headers = {}
    raw_headers = str(cfg.get("headers") or "").strip()
    if raw_headers:
        try:
            parsed = json.loads(raw_headers)
        except json.JSONDecodeError as e:
            raise WebhookError(f"Headers are not valid JSON: {e.msg}")
        if not isinstance(parsed, dict):
            raise WebhookError("Headers must be a JSON object")
        headers = {str(k): render(str(v), variables) for k, v in parsed.items()}

    body_template = cfg.get("body") or ""
    if recovered and str(cfg.get("recover_body") or "").strip():
        body_template = cfg["recover_body"]
    body = None
    if method != "GET" and str(body_template).strip():
        body = render(str(body_template), variables, _json_escape)
        if not any(k.lower() == "content-type" for k in headers):
            try:
                json.loads(body)
                headers["Content-Type"] = "application/json"
            except json.JSONDecodeError:
                headers["Content-Type"] = "text/plain; charset=utf-8"

    return {"method": method, "url": url, "headers": headers, "content": body}


async def send(cfg: dict, variables: dict, recovered: bool = False) -> dict:
    """Fire the webhook. Returns {"status_code", "body"} for any 2xx, raises
    WebhookError otherwise (so the caller leaves the crossing unconsumed and
    a later refresh retries it)."""
    req = build_request(cfg, variables, recovered)
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0)) as client:
            r = await client.request(req["method"], req["url"], headers=req["headers"], content=req["content"])
    except httpx.HTTPError as e:
        raise WebhookError(f"Request failed: {type(e).__name__}")
    if not 200 <= r.status_code < 300:
        raise WebhookError(f"HTTP {r.status_code}: {r.text[:200].strip()}")
    return {"status_code": r.status_code, "body": r.text[:500]}
