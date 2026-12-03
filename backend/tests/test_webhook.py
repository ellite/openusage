import json
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import db
import push_notifier
import webhook
from tests.test_push_notifications import backend_main

SERVICE = {"id": 7, "name": 'AI "Studio"', "service_type": "aistudio"}


class BuildRequestTests(unittest.TestCase):
    def vars(self, event="exceeded"):
        return webhook.template_vars(SERVICE, event, "monthly", 95, 96.25)

    def test_body_placeholders_are_json_escaped(self):
        req = webhook.build_request({
            "url": "https://hook.example/switch?svc={{service_name}}&e={{event}}",
            "method": "post",
            "body": '{"name": "{{service_name}}", "pct": {{percent_used}}, "at": {{threshold}}, "x": "{{nope}}"}',
        }, self.vars())
        self.assertEqual(req["method"], "POST")
        self.assertEqual(req["url"], "https://hook.example/switch?svc=AI%20%22Studio%22&e=exceeded")
        body = json.loads(req["content"])
        self.assertEqual(body, {"name": 'AI "Studio"', "pct": 96.25, "at": 95, "x": "{{nope}}"})
        self.assertEqual(req["headers"]["Content-Type"], "application/json")

    def test_headers_and_explicit_content_type(self):
        req = webhook.build_request({
            "url": "https://hook.example/",
            "headers": '{"Authorization": "Bearer abc", "content-type": "text/plain", "X-Event": "{{event}}"}',
            "body": "switch",
        }, self.vars())
        self.assertEqual(req["headers"], {"Authorization": "Bearer abc", "content-type": "text/plain", "X-Event": "exceeded"})
        self.assertEqual(req["content"], "switch")

    def test_recover_body_used_only_when_recovering(self):
        cfg = {"url": "https://h.example/", "body": "down", "recover_body": "up"}
        self.assertEqual(webhook.build_request(cfg, self.vars())["content"], "down")
        self.assertEqual(webhook.build_request(cfg, self.vars("recovered"), recovered=True)["content"], "up")
        cfg["recover_body"] = " "
        self.assertEqual(webhook.build_request(cfg, self.vars("recovered"), recovered=True)["content"], "down")

    def test_get_sends_no_body(self):
        req = webhook.build_request({"url": "https://h.example/", "method": "GET", "body": "x"}, self.vars())
        self.assertIsNone(req["content"])

    def test_rejects_bad_config(self):
        for cfg in (
            {"url": "ftp://h.example/"},
            {"url": "https://h.example/", "method": "TRACE"},
            {"url": "https://h.example/", "headers": "[1]"},
            {"url": "https://h.example/", "headers": "{nope"},
        ):
            with self.assertRaises(webhook.WebhookError):
                webhook.build_request(cfg, self.vars())

    def test_get_config(self):
        self.assertIsNone(webhook.get_config({}))
        self.assertIsNone(webhook.get_config({"webhook": {"enabled": False, "url": "https://x"}}))
        self.assertIsNone(webhook.get_config({"webhook": {"enabled": True, "url": " "}}))
        self.assertIsNotNone(webhook.get_config({"webhook": {"enabled": True, "url": "https://x"}}))


class WebhookDeliveryStateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(prefix="openusage-webhook-test-")
        self.original_db_path = db.DB_PATH
        db.DB_PATH = os.path.join(self.temp_dir.name, "test.db")
        await db.init_db()
        self.user_id = await db.create_user("webhook-test-user", "test-password")
        self.thresholds = {
            "monthly_threshold": 95,
            "webhook": {"enabled": True, "url": "https://hook.example/", "body": "{{event}}", "on_recover": True},
        }
        self.service_id = await db.add_user_service(
            self.user_id, "aistudio", "AI Studio", {}, notify_thresholds=self.thresholds,
        )
        self.service = await db.get_user_service(self.service_id, self.user_id)
        # No push devices: push must not interfere with the webhook.
        self.push = patch.object(push_notifier, "send_push",
                                 AsyncMock(side_effect=push_notifier.PushNotifierError("none")))
        self.push.start()

    async def asyncTearDown(self):
        self.push.stop()
        db.DB_PATH = self.original_db_path
        self.temp_dir.cleanup()

    async def check(self, pct):
        await backend_main._check_thresholds_and_notify(self.service, {"percent_used": pct})

    async def test_fires_once_per_crossing_then_recovers(self):
        send = AsyncMock(return_value={"status_code": 200, "body": ""})
        with patch.object(webhook, "send", send):
            await self.check(50)
            send.assert_not_called()
            await self.check(96)
            await self.check(99)
            self.assertEqual(send.await_count, 1)
            self.assertEqual(send.await_args.args[1]["event"], "exceeded")
            await self.check(2)
            self.assertEqual(send.await_count, 2)
            self.assertEqual(send.await_args.args[1]["event"], "recovered")
            self.assertTrue(send.await_args.kwargs["recovered"])
            await self.check(3)
            self.assertEqual(send.await_count, 2)
            await self.check(97)
            self.assertEqual(send.await_count, 3)

    async def test_failed_delivery_retries_next_refresh(self):
        send = AsyncMock(side_effect=[webhook.WebhookError("HTTP 500"), {"status_code": 200, "body": ""}])
        with patch.object(webhook, "send", send):
            await self.check(96)
            await self.check(96)
            await self.check(96)
        self.assertEqual(send.await_count, 2)

    async def test_no_recover_call_without_on_recover(self):
        self.service["notify_thresholds"]["webhook"]["on_recover"] = False
        send = AsyncMock(return_value={"status_code": 200, "body": ""})
        with patch.object(webhook, "send", send):
            await self.check(96)
            await self.check(2)
            await self.check(96)
        self.assertEqual([c.args[1]["event"] for c in send.await_args_list], ["exceeded", "exceeded"])

    async def test_push_state_is_independent(self):
        send = AsyncMock(return_value={"status_code": 200, "body": ""})
        with patch.object(webhook, "send", send):
            await self.check(96)
        self.assertFalse(await db.get_service_notify_armed(self.service_id, "webhook:monthly"))
        # Push had no devices, so its crossing is still armed for a retry.
        self.assertTrue(await db.get_service_notify_armed(self.service_id, "monthly"))


if __name__ == "__main__":
    unittest.main()
