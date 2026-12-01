import httpx

USAGE_URL = "https://opencode.ai/inference/go/v1/usage"

# Go's meters as named in the /usage response -> the keys the OpenCode card uses.
GO_METERS = (("rolling", "five_hour"), ("weekly", "week"), ("monthly", "month"))


def parse_usage(payload) -> dict:
    """`usage.{rolling,weekly,monthly}` each carry an integer `percent` (0-100)
    and an ISO `resetsAt`; there are no dollar figures on this endpoint."""
    usage = payload.get("usage") if isinstance(payload, dict) else None
    if not isinstance(usage, dict):
        return {}
    out = {}
    for api_key, key in GO_METERS:
        m = usage.get(api_key)
        if not isinstance(m, dict) or isinstance(m.get("percent"), bool):
            continue
        pct = m.get("percent")
        if not isinstance(pct, (int, float)):
            continue
        out[key] = {
            "percent_used": float(pct),
            "resets_at": m.get("resetsAt"),
            "rate_limited": m.get("status") == "rate-limited",
        }
    return out


async def fetch_opencode_api(config: dict = None) -> dict:
    if config is None:
        config = {}
    api_key = (config.get("opencode_api_key") or "").strip()
    if not api_key:
        return {"configured": False, "error": "Not configured"}

    async with httpx.AsyncClient() as client:
        try:
            r = await client.get(
                USAGE_URL,
                headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
                timeout=15,
            )
            if r.status_code == 401:
                return {"configured": True, "status": "error", "error": "Invalid API key"}
            if r.status_code == 403:
                return {"configured": True, "status": "error", "error": "No active OpenCode Go subscription for this key"}
            r.raise_for_status()
            data = parse_usage(r.json())
        except httpx.HTTPStatusError as e:
            return {"configured": True, "status": "error", "error": f"HTTP {e.response.status_code}"}
        except Exception as e:
            return {"configured": True, "status": "error", "error": str(e)}

    if not data:
        return {"configured": True, "status": "error", "error": "Unexpected response from OpenCode Go usage API"}
    data["plan"] = "Go"
    return {"configured": True, "status": "ok", "data": data}
