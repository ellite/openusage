"""Google AI Studio credit balance.

The Gemini API itself never reports remaining quota or credit (an API key only
learns about limits from a 429), so this reads the same internal RPC the AI
Studio web app calls for its billing credits panel:

    POST alkalimakersuite-pa.clients6.google.com/$rpc/.../MakerSuiteService/BatchGetCredits
    body: [["billingAccounts/<id>"]]        (json+protobuf, positional arrays)

Auth is a Google browser session: the account cookies plus an `Authorization:
SAPISIDHASH ...` header derived from them (recomputed per request, see
`_sapisid_auth`), and AI Studio's own public web API key in `x-goog-api-key`.
Everything is captured from a pasted "Copy as cURL" (`parse_aistudio_curl`).

Response, one entry per credit grant (positions reverse-engineered, not
documented):
    [0] name ("Google Developer Program premium benefit - CREDIT_TYPE_MONTHLY")
    [1] billing account
    [2] total / [3] used / [4] remaining, each google.type.Money as
        [currency, units (str|null), nanos (int|null)]
    [5] credit id   [6] [state]   [7] [period start, unix seconds as str]
    [8] [expiry seconds as str, nanos]
"""
import hashlib
import logging
import time
from datetime import datetime, timezone

import httpx

from .gemini import _cookie_jar, _rotate_1psidts, _serialize_cookies, parse_cookie_string

logger = logging.getLogger(__name__)

CREDITS_URL = (
    "https://alkalimakersuite-pa.clients6.google.com/$rpc/"
    "google.internal.alkali.applications.makersuite.v1.MakerSuiteService/BatchGetCredits"
)
ORIGIN = "https://aistudio.google.com"
# AI Studio's public web-client key (ships in its JS bundle, same for everyone).
# Used only when the pasted cURL didn't carry one.
DEFAULT_WEB_API_KEY = "AIzaSyDdP816MREB3SkjZO04QXbjsigfcI0GWOs"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
)

SESSION_EXPIRED_MSG = "Google session expired — re-import a cURL from AI Studio in Settings"

_SAPISID_COOKIES = (
    ("SAPISIDHASH", "SAPISID"),
    ("SAPISID1PHASH", "__Secure-1PAPISID"),
    ("SAPISID3PHASH", "__Secure-3PAPISID"),
)


def _sapisid_auth(cookies: dict, origin: str = ORIGIN, now: int | None = None) -> str | None:
    """Google's first-party cookie auth header: for each SAPISID-family cookie,
    `<scheme> <ts>_<sha1("<ts> <cookie> <origin>")>`, all on one line."""
    ts = int(time.time()) if now is None else now
    parts = []
    for scheme, cookie_name in _SAPISID_COOKIES:
        value = cookies.get(cookie_name)
        if not value:
            continue
        digest = hashlib.sha1(f"{ts} {value} {origin}".encode()).hexdigest()
        parts.append(f"{scheme} {ts}_{digest}")
    return " ".join(parts) or None


def _money(raw) -> float | None:
    if not isinstance(raw, list) or len(raw) < 2:
        return None
    try:
        units = int(raw[1]) if raw[1] not in (None, "") else 0
        nanos = int(raw[2]) if len(raw) > 2 and raw[2] is not None else 0
    except (TypeError, ValueError):
        return None
    return round(units + nanos / 1e9, 6)


def _seconds(raw) -> int | None:
    if isinstance(raw, list) and raw:
        raw = raw[0]
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _iso(seconds: int | None) -> str | None:
    if seconds is None:
        return None
    return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat()


def _add_month(dt: datetime) -> datetime:
    year, month = (dt.year + 1, 1) if dt.month == 12 else (dt.year, dt.month + 1)
    for day in (dt.day, 30, 29, 28):
        try:
            return dt.replace(year=year, month=month, day=day)
        except ValueError:
            continue
    return dt


def _next_refill(period_start: int | None, now: datetime) -> str | None:
    """Monthly grants refill on the same day each month as the current period
    started. Google doesn't send the next refill date, so derive it."""
    if period_start is None:
        return None
    refill = datetime.fromtimestamp(period_start, tz=timezone.utc)
    for _ in range(24):
        refill = _add_month(refill)
        if refill > now:
            return refill.isoformat()
    return None


def _label(name: str) -> str:
    """"Google Developer Program premium benefit - CREDIT_TYPE_MONTHLY" ->
    "Google Developer Program premium benefit"."""
    label = (name or "").split(" - CREDIT_TYPE_", 1)[0].strip()
    return label or "Credit"


def parse_credits(payload, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    entries = payload[0] if isinstance(payload, list) and payload and isinstance(payload[0], list) else []
    credits = []
    for entry in entries:
        if not isinstance(entry, list) or len(entry) < 5:
            continue
        name = entry[0] if isinstance(entry[0], str) else ""
        total, used, remaining = _money(entry[2]), _money(entry[3]), _money(entry[4])
        if total is None and remaining is None:
            continue
        if used is None and total is not None and remaining is not None:
            used = round(total - remaining, 6)
        if remaining is None and total is not None and used is not None:
            remaining = round(total - used, 6)
        currency = next(
            (m[0] for m in (entry[2], entry[3], entry[4]) if isinstance(m, list) and m and m[0]),
            "USD",
        )
        monthly = "CREDIT_TYPE_MONTHLY" in name
        period_start = _seconds(entry[7]) if len(entry) > 7 else None
        expires = _seconds(entry[8]) if len(entry) > 8 else None
        credit = {
            "name": _label(name),
            "monthly": monthly,
            "currency": currency,
            "total": total,
            "used": used,
            "remaining": remaining,
            "percent_used": round(used / total * 100, 2) if total and used is not None else None,
            "period_start": _iso(period_start),
            "resets_at": _next_refill(period_start, now) if monthly else None,
            "expires_at": _iso(expires),
        }
        credits.append(credit)

    data = {"credits": credits}
    if credits:
        currency = credits[0]["currency"]
        same = [c for c in credits if c["currency"] == currency]
        total = sum(c["total"] or 0 for c in same)
        used = sum(c["used"] or 0 for c in same)
        data["currency"] = currency
        data["remaining"] = round(sum(c["remaining"] or 0 for c in same), 2)
        data["total"] = round(total, 2)
        data["used"] = round(used, 2)
        if total:
            data["percent_used"] = round(used / total * 100, 2)
        resets = sorted(c["resets_at"] for c in same if c["resets_at"])
        if resets:
            data["resets_at"] = resets[0]
    return data


async def _save_cookies(cookies: dict, saved: dict, on_config_update) -> None:
    """Write the cookie string back to the service config if anything
    changed since `saved` (updated in place to what's now persisted)."""
    if cookies == saved or not on_config_update:
        return
    await on_config_update({"aistudio_cookies": _serialize_cookies(cookies)})
    saved.clear()
    saved.update(cookies)


async def fetch_aistudio(config: dict = None, on_config_update=None) -> dict:
    config = config or {}
    cookies_raw = config.get("aistudio_cookies")
    billing_account = (config.get("aistudio_billing_account") or "").strip()
    if not cookies_raw or not billing_account:
        return {"configured": False, "error": "Not configured"}
    if not billing_account.startswith("billingAccounts/"):
        billing_account = f"billingAccounts/{billing_account}"

    cookies = parse_cookie_string(cookies_raw)
    original = dict(cookies)

    # Same Google account session as Gemini, so the same __Secure-1PSIDTS
    # rotation keeps it alive between imports. A failure here is not fatal:
    # the cookies may still be good.
    renewed = False
    if "__Secure-1PSID" in cookies:
        try:
            rotated = await _rotate_1psidts(cookies) or {}
        except Exception as e:
            logger.warning("AI Studio cookie rotation failed, continuing: %s", type(e).__name__)
            rotated = {}
        renewed = bool(rotated.get("__Secure-1PSIDTS")
                       and rotated["__Secure-1PSIDTS"] != cookies.get("__Secure-1PSIDTS"))
        cookies.update({k: v for k, v in rotated.items() if v})
        # Persist straight away, like Gemini: if the credits call below fails,
        # the freshly issued cookies must not be lost with it.
        await _save_cookies(cookies, original, on_config_update)

    auth = _sapisid_auth(cookies)
    if not auth:
        return {"configured": True, "status": "error",
                "error": "The cookies have no SAPISID — re-import a cURL from AI Studio in Settings"}

    headers = {
        "Authorization": auth,
        "Content-Type": "application/json+protobuf",
        "Accept": "*/*",
        "Origin": ORIGIN,
        "Referer": ORIGIN + "/",
        "User-Agent": USER_AGENT,
        "X-Goog-Api-Key": config.get("aistudio_api_key") or DEFAULT_WEB_API_KEY,
        "X-Goog-AuthUser": str(config.get("aistudio_authuser") or "0"),
        "X-User-Agent": "grpc-web-javascript/0.1",
    }
    body = f'[["{billing_account}"]]'

    try:
        async with httpx.AsyncClient(cookies=_cookie_jar(cookies), timeout=httpx.Timeout(10.0, connect=5.0)) as client:
            r = await client.post(CREDITS_URL, headers=headers, content=body)
            for c in client.cookies.jar:
                cookies[c.name] = c.value
    except Exception as e:
        return {"configured": True, "status": "error", "error": f"Request failed: {type(e).__name__}"}

    await _save_cookies(cookies, original, on_config_update)

    if r.status_code in (401, 403):
        error = SESSION_EXPIRED_MSG
        if not renewed:
            error += (
                ". Google did not renew the session cookie: sessions copied from "
                "Brave, Chrome or Edge are bound to that browser and can't be renewed "
                "here, so import the cURL from Firefox for a session that keeps itself alive"
            )
        return {"configured": True, "status": "error", "error": error}
    if r.status_code >= 400:
        detail = r.text[:200].strip()
        return {"configured": True, "status": "error", "error": f"HTTP {r.status_code}: {detail}"}

    try:
        payload = r.json()
    except ValueError:
        return {"configured": True, "status": "error", "error": "AI Studio returned a non-JSON response"}

    data = parse_credits(payload)
    data["billing_account"] = billing_account.split("/", 1)[1]
    return {"configured": True, "status": "ok", "data": data}
