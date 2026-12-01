import unittest
from unittest.mock import patch

import httpx

from fetchers import opencode_api
from fetchers.opencode_api import fetch_opencode_api, parse_usage
from thresholds import extract_usage_percentages

PAYLOAD = {
    "usage": {
        "rolling": {"status": "ok", "percent": 30, "resetsAt": "2026-11-21T15:00:00.000Z"},
        "weekly": {"status": "rate-limited", "percent": 100, "resetsAt": "2026-11-23T00:00:00.000Z"},
        "monthly": {"status": "ok", "percent": 50, "resetsAt": "2026-12-01T00:00:00.000Z"},
    }
}


def _client(status, body=None):
    real = httpx.AsyncClient
    transport = httpx.MockTransport(lambda req: httpx.Response(status, json=body))
    return lambda *a, **kw: real(*a, transport=transport, **kw)


class OpenCodeApiTests(unittest.IsolatedAsyncioTestCase):
    def test_parse(self):
        d = parse_usage(PAYLOAD)
        self.assertEqual(d["five_hour"]["percent_used"], 30.0)
        self.assertTrue(d["week"]["rate_limited"])
        self.assertEqual(d["month"]["resets_at"], "2026-12-01T00:00:00.000Z")

    def test_thresholds(self):
        data = parse_usage(PAYLOAD)
        self.assertEqual(
            extract_usage_percentages("opencode_api", data),
            {"session": 30.0, "weekly": 100.0, "monthly": 50.0},
        )

    async def test_not_configured(self):
        self.assertFalse((await fetch_opencode_api({}))["configured"])

    async def test_ok(self):
        with patch.object(opencode_api.httpx, "AsyncClient", _client(200, PAYLOAD)):
            r = await fetch_opencode_api({"opencode_api_key": "k"})
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["data"]["plan"], "Go")

    async def test_errors(self):
        for code, text in ((401, "Invalid"), (403, "subscription")):
            with patch.object(opencode_api.httpx, "AsyncClient", _client(code, {})):
                r = await fetch_opencode_api({"opencode_api_key": "k"})
            self.assertEqual(r["status"], "error")
            self.assertIn(text, r["error"])
