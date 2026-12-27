import asyncio
import hashlib
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import httpx

from curl_parse import parse_aistudio_curl
from fetchers import aistudio
from fetchers.aistudio import _sapisid_auth, fetch_aistudio, parse_credits
from thresholds import extract_history_metrics, extract_usage_percentages

# Shape of a real BatchGetCredits response (ids replaced).
MONTHLY_CREDIT = [[[
    "Google Developer Program premium benefit - CREDIT_TYPE_MONTHLY",
    "billingAccounts/000000-AAAAAA-BBBBBB",
    ["EUR", "8", 990000000],
    ["EUR", None, 137878000],
    ["EUR", "8", 852122000],
    "credit-id-CREDIT_TYPE_MONTHLY-x",
    [1],
    ["1795766400"],             # 2026-11-27T08:00:00Z, start of this month's grant
    ["1827338141", 346405722],  # 2027-11-27, benefit expiry
]]]

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)

CURL = """curl --url 'https://alkalimakersuite-pa.clients6.google.com/$rpc/google.internal.alkali.applications.makersuite.v1.MakerSuiteService/BatchGetCredits' \\
  -H 'authorization: SAPISIDHASH 1_abc' \\
  -H 'content-type: application/json+protobuf' \\
  -b 'SID=sid; __Secure-1PSID=p1; SAPISID=sap; __Secure-1PAPISID=sap1; __Secure-3PAPISID=sap3' \\
  -H 'origin: https://aistudio.google.com' \\
  -H 'x-goog-api-key: AIzaTestKey' \\
  -H 'x-goog-authuser: 1' \\
  --data-raw '[["billingAccounts/000000-AAAAAA-BBBBBB"]]'"""


class ParseCreditsTests(unittest.TestCase):
    def test_monthly_credit(self):
        data = parse_credits(MONTHLY_CREDIT, now=NOW)
        credit = data["credits"][0]
        self.assertEqual(credit["name"], "Google Developer Program premium benefit")
        self.assertEqual(credit["currency"], "EUR")
        self.assertAlmostEqual(credit["total"], 8.99)
        self.assertAlmostEqual(credit["used"], 0.137878)
        self.assertAlmostEqual(credit["remaining"], 8.852122)
        self.assertEqual(credit["period_start"], "2026-11-27T08:00:00+00:00")
        self.assertEqual(credit["expires_at"], "2027-11-27T17:55:41+00:00")
        self.assertEqual(data["remaining"], 8.85)
        self.assertEqual(data["used"], 0.14)
        self.assertEqual(data["percent_used"], 1.53)
        self.assertNotIn("resets_at", data)

    @staticmethod
    def _grant(total, used, remaining, expires="1900000000"):
        return ["x - CREDIT_TYPE_MONTHLY", "b", ["EUR", total], ["EUR", used], ["EUR", remaining],
                "id", [1], ["1795766400"], [expires]]

    def test_grants_are_summed(self):
        data = parse_credits([[self._grant("9", "8", "1"), self._grant("9", "0", "9")]], now=NOW)
        self.assertEqual((data["remaining"], data["used"], data["total"]), (10, 8, 18))
        self.assertEqual(data["percent_used"], 44.44)

    def test_spent_and_expired_grants_leave_the_total(self):
        data = parse_credits([[
            self._grant("9", "9", "0"),
            self._grant("9", "1", "8", expires="1000"),
            self._grant("9", "0", "9"),
        ]], now=NOW)
        self.assertEqual((data["remaining"], data["total"], data["percent_used"]), (9, 9, 0))
        self.assertEqual(len(data["credits"]), 2)

    def test_all_spent_reads_fully_used(self):
        data = parse_credits([[self._grant("9", "9", "0")]], now=NOW)
        self.assertEqual(data["percent_used"], 100)

    def test_empty_and_garbage(self):
        self.assertEqual(parse_credits([]), {"credits": []})
        self.assertEqual(parse_credits([[]]), {"credits": []})
        self.assertEqual(parse_credits([[["only name"]]]), {"credits": []})

    def test_thresholds(self):
        data = parse_credits(MONTHLY_CREDIT, now=NOW)
        self.assertEqual(extract_usage_percentages("aistudio", data), {"monthly": 1.53})
        metrics = extract_history_metrics("aistudio", data)
        self.assertEqual(metrics["remaining"], {"label": "Credit remaining", "unit": "EUR", "value": 8.85})


class SapisidTests(unittest.TestCase):
    def test_hash_matches_google_scheme(self):
        auth = _sapisid_auth({"SAPISID": "s", "__Secure-1PAPISID": "s1"}, now=100)
        h = hashlib.sha1(b"100 s https://aistudio.google.com").hexdigest()
        h1 = hashlib.sha1(b"100 s1 https://aistudio.google.com").hexdigest()
        self.assertEqual(auth, f"SAPISIDHASH 100_{h} SAPISID1PHASH 100_{h1}")

    def test_no_sapisid(self):
        self.assertIsNone(_sapisid_auth({"SID": "x"}))


class CurlParseTests(unittest.TestCase):
    def test_parse(self):
        out = parse_aistudio_curl(CURL)
        self.assertEqual(out["billing_account"], "000000-AAAAAA-BBBBBB")
        self.assertEqual(out["api_key"], "AIzaTestKey")
        self.assertEqual(out["authuser"], "1")
        self.assertIn("SAPISID=sap", out["cookies"])

    def test_missing_billing_account(self):
        with self.assertRaises(ValueError):
            parse_aistudio_curl(CURL.replace("billingAccounts/000000-AAAAAA-BBBBBB", ""))


class FetchTests(unittest.TestCase):
    CONFIG = {
        "aistudio_cookies": "SID=sid; SAPISID=sap; __Secure-1PAPISID=sap1",
        "aistudio_billing_account": "000000-AAAAAA-BBBBBB",
    }

    def _run(self, handler, config=None, on_config_update=None):
        seen = {}

        def capture(request):
            seen["request"] = request
            return handler(request)

        transport = httpx.MockTransport(capture)
        real_client = httpx.AsyncClient

        def client(*args, **kwargs):
            kwargs["transport"] = transport
            return real_client(*args, **kwargs)

        with patch.object(aistudio.httpx, "AsyncClient", client):
            result = asyncio.run(fetch_aistudio(dict(config or self.CONFIG), on_config_update))
        return result, seen.get("request")

    def test_not_configured(self):
        self.assertFalse(asyncio.run(fetch_aistudio({}))["configured"])

    def test_ok(self):
        result, request = self._run(lambda r: httpx.Response(200, json=MONTHLY_CREDIT))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["data"]["currency"], "EUR")
        self.assertEqual(request.content, b'[["billingAccounts/000000-AAAAAA-BBBBBB"]]')
        self.assertTrue(request.headers["authorization"].startswith("SAPISIDHASH "))
        self.assertEqual(request.headers["x-goog-api-key"], aistudio.DEFAULT_WEB_API_KEY)

    def test_expired_session(self):
        result, _ = self._run(lambda r: httpx.Response(401, json=[16, "Unauthenticated"]))
        self.assertEqual(result["status"], "error")
        self.assertTrue(result["error"].startswith(aistudio.SESSION_EXPIRED_MSG))
        self.assertIn("Firefox", result["error"])

    ROTATING = {**CONFIG, "aistudio_cookies": CONFIG["aistudio_cookies"] + "; __Secure-1PSID=p1; __Secure-1PSIDTS=old"}

    def test_rotated_cookies_saved_even_when_request_fails(self):
        saved = []

        async def save(updates):
            saved.append(updates)

        async def rotate(cookies):
            return {"__Secure-1PSIDTS": "new"}

        def boom(request):
            raise httpx.ConnectError("down")

        with patch.object(aistudio, "_rotate_1psidts", rotate):
            result, _ = self._run(boom, self.ROTATING, save)
        self.assertEqual(result["status"], "error")
        self.assertEqual(len(saved), 1)
        self.assertIn("__Secure-1PSIDTS=new", saved[0]["aistudio_cookies"])

    def test_response_cookies_saved_and_renewed_session_error_is_plain(self):
        saved = []

        async def save(updates):
            saved.append(updates)

        async def rotate(cookies):
            return {"__Secure-1PSIDTS": "new"}

        def expired(request):
            self.assertIn("__Secure-1PSIDTS=new", request.headers["cookie"])
            return httpx.Response(401, headers={"set-cookie": "SIDCC=fresh; Domain=.google.com; Path=/"})

        with patch.object(aistudio, "_rotate_1psidts", rotate):
            result, _ = self._run(expired, self.ROTATING, save)
        self.assertEqual(result["error"], aistudio.SESSION_EXPIRED_MSG)
        self.assertEqual(len(saved), 2)
        self.assertIn("SIDCC=fresh", saved[1]["aistudio_cookies"])


if __name__ == "__main__":
    unittest.main()
