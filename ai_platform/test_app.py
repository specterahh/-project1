import os
import sys
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(__file__))
import app as platform


class FakeResponse:
    def __init__(self, payload, status=200, headers=None):
        self._payload = payload
        self.status_code = status
        self.headers = headers or {}
        self.raw = None
        self.cookies = {}

    def json(self):
        return self._payload


class PageTest(unittest.TestCase):
    def test_alert_rules_are_collapsed_by_default(self):
        path = os.path.join(os.path.dirname(__file__), "static", "index.html")
        with open(path, encoding="utf-8") as handle:
            html = handle.read()
        start = html.index('<details id="alertRules"')
        tag_end = html.index(">", start)
        tag = html[start:tag_end]
        self.assertNotIn(" open", tag)
        self.assertIn("<summary>警告规则</summary>", html)
        self.assertLess(html.index('id="alertBox"'), start)
        self.assertIn("hints.textContent = (data.threshold_notes || []).join", html)
        self.assertIn('data-tab="chat" onclick="switchTab(\'chat\', this)">HOME</div>', html)
        self.assertIn("<h2>HOME</h2>", html)
        self.assertNotIn("测试调用", html)

    def test_windows_starter_waits_for_new_api(self):
        path = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "启动管理平台.bat"))
        with open(path, encoding="utf-8") as handle:
            text = handle.read().replace("\r\n", "\n")
        run_at = text.index('"%PY%" app.py')
        self.assertLess(text.index("wslc start new-api"), run_at)
        self.assertLess(text.index("call :wait_port 3000"), run_at)
        self.assertIn(
            "wslc run -d --name new-api -p 3000:3000 -v new-api-data:/data calciumion/new-api:latest",
            text,
        )
        self.assertIn(r".venv\Scripts\python.exe", text)
        self.assertIn("http://127.0.0.1:5000", text)
        self.assertIn("启动失败", text)
        self.assertNotIn("Docker Desktop", text)
        self.assertNotIn("启动成功", text)


class PlatformTest(unittest.TestCase):
    def setUp(self):
        platform.credentials.clear()
        platform.cred_locks.clear()
        platform.rate_limit_store.clear()
        platform.local_limit_hits.clear()
        platform.upstream_limit_hits.clear()
        self.client = platform.app.test_client()

    def seed(self, role, username="ada"):
        platform.credentials["cid"] = {
            "access_token": "tok",
            "refresh_token": None,
            "access_expires_at": int(time.time()) + 3600,
            "user_id": 7,
            "username": username,
            "role": role,
            "session_sid": "sid",
        }
        with self.client.session_transaction() as sess:
            sess["credential_id"] = "cid"
            sess["logged_in"] = True
            sess["username"] = username
            sess["role"] = platform.ROLE_ROOT

    def test_login_keeps_real_role_and_refresh_cookie(self):
        def fake(method, url, **kwargs):
            self.assertEqual(url, platform.NEW_API_BASE + "/api/user/login")
            return FakeResponse(
                {
                    "success": True,
                    "data": {
                        "access_token": "jwt",
                        "access_expires_at": int(time.time()) + 900,
                        "user": {"id": 3, "username": "sam", "role": platform.ROLE_COMMON},
                        "session": {"sid": "sess"},
                    },
                },
                headers={"Set-Cookie": "new_api_refresh=sid.secret; Path=/api/user/auth; HttpOnly"},
            )

        with patch.object(platform, "http_request", side_effect=fake):
            res = self.client.post("/api/login", json={"username": "sam", "password": "pw"})
        body = res.get_json()
        self.assertTrue(body["success"])
        self.assertEqual(body["role"], platform.ROLE_COMMON)
        self.assertFalse(body["is_admin"])
        self.assertNotIn("access_token", body)
        stored = next(iter(platform.credentials.values()))
        self.assertEqual(stored["refresh_token"], "sid.secret")
        self.assertEqual(stored["role"], platform.ROLE_COMMON)
        status = self.client.get("/api/status").get_json()
        self.assertEqual(status["role"], platform.ROLE_COMMON)
        self.assertNotIn("access_token", status)

    def test_missing_role_is_read_from_self_not_guessed(self):
        calls = []

        def fake(method, url, **kwargs):
            calls.append(url)
            if url.endswith("/login"):
                return FakeResponse({
                    "success": True,
                    "data": {
                        "access_token": "jwt",
                        "user": {"id": 4, "username": "root"},
                    },
                })
            return FakeResponse({"success": True, "data": {"id": 4, "username": "root", "role": 100}})

        with patch.object(platform, "http_request", side_effect=fake):
            res = self.client.post("/api/login", json={"username": "root", "password": "pw"})
        self.assertEqual(res.get_json()["role"], 100)
        self.assertTrue(any(url.endswith("/api/user/self") for url in calls))

    def test_cookie_parser_reads_path_scoped_refresh_cookie(self):
        resp = FakeResponse({}, headers={
            "Set-Cookie": "new_api_refresh=abc.def; Path=/api/user/auth; HttpOnly",
        })
        self.assertEqual(platform.refresh_cookie_from_response(resp), "abc.def")

    def test_common_user_cannot_manage_channels_logs_or_limits(self):
        self.seed(platform.ROLE_COMMON)

        def boom(*args, **kwargs):
            raise AssertionError("普通用户的拒绝不应继续请求 New API")

        with patch.object(platform, "http_request", side_effect=boom):
            channel = self.client.get("/api/channels")
            add = self.client.post("/api/channel", json={"name": "x", "key": "k", "models": "m"})
            logs = self.client.get("/api/logs?scope=all")
            stats = self.client.get("/api/stats?scope=all&start_timestamp=10&end_timestamp=20")
            limit = self.client.get("/api/rate-limit")
        self.assertEqual(channel.status_code, 403)
        self.assertIn("渠道管理", channel.get_json()["message"])
        self.assertEqual(add.status_code, 403)
        self.assertEqual(logs.status_code, 403)
        self.assertIn("全站", logs.get_json()["message"])
        self.assertEqual(stats.status_code, 403)
        self.assertEqual(limit.status_code, 403)
        self.assertIn("超级管理员", limit.get_json()["message"])

    def test_session_role_cannot_upgrade_a_common_credential(self):
        self.seed(platform.ROLE_COMMON)
        with patch.object(platform, "http_request", side_effect=AssertionError("no")):
            res = self.client.get("/api/channels")
        self.assertEqual(res.status_code, 403)

    def test_admin_can_read_channels_but_not_options(self):
        self.seed(platform.ROLE_ADMIN)
        seen = []

        def fake(method, url, **kwargs):
            seen.append((method, url))
            return FakeResponse({"success": True, "data": {"items": [
                {"id": 1, "name": "DeepSeek", "type": 1, "models": "deepseek-chat", "status": 1}
            ]}})

        with patch.object(platform, "http_request", side_effect=fake):
            ok = self.client.get("/api/channels")
            denied = self.client.post("/api/rate-limit", json={"enabled": True})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(seen, [("GET", platform.NEW_API_BASE + "/api/channel/")])
        self.assertEqual(denied.status_code, 403)

    def test_token_status_and_delete_use_real_routes(self):
        self.seed(platform.ROLE_COMMON)
        seen = []

        def fake(method, url, **kwargs):
            seen.append((method, url, kwargs.get("params"), kwargs.get("json")))
            return FakeResponse({"success": True, "message": ""})

        with patch.object(platform, "http_request", side_effect=fake):
            off = self.client.put("/api/token/9/status", json={"status": 2})
            bad = self.client.put("/api/token/9/status", json={"status": 3})
            deleted = self.client.delete("/api/token/9")
            key = self.client.post("/api/token/9/key")
        self.assertEqual(off.status_code, 200)
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(seen[0][0], "PUT")
        self.assertTrue(seen[0][1].endswith("/api/token/"))
        self.assertEqual(seen[0][2], {"status_only": "true"})
        self.assertEqual(seen[0][3], {"id": 9, "status": 2})
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(seen[1][0], "DELETE")
        self.assertTrue(seen[1][1].endswith("/api/token/9"))
        self.assertEqual(key.status_code, 200)
        self.assertEqual(seen[2][0], "POST")
        self.assertTrue(seen[2][1].endswith("/api/token/9/key"))

    def test_stats_numbers_come_from_self_endpoints(self):
        self.seed(platform.ROLE_COMMON)
        seen = []

        def fake(method, url, **kwargs):
            seen.append(url)
            params = kwargs.get("params") or {}
            if url.endswith("/api/status"):
                return FakeResponse({"success": True, "data": {"quota_per_unit": 500000}})
            if url.endswith("/api/data/self"):
                return FakeResponse({"success": True, "data": [
                    {"model_name": "a", "count": 2, "token_used": 10, "quota": 100},
                    {"model_name": "a", "count": 1, "token_used": 5, "quota": 50},
                    {"model_name": "b", "count": 3, "token_used": 7, "quota": 20},
                ]})
            if url.endswith("/api/log/self/stat"):
                return FakeResponse({"success": True, "data": {"quota": 180, "rpm": 4, "tpm": 30}})
            if url.endswith("/api/log/self"):
                total = 8 if int(params.get("type")) == platform.LOG_TYPE_CONSUME else 2
                return FakeResponse({"success": True, "data": {"items": [], "total": total}})
            raise AssertionError(url)

        with patch.object(platform, "http_request", side_effect=fake):
            res = self.client.get("/api/stats?start_timestamp=100&end_timestamp=200")
        body = res.get_json()
        self.assertEqual(body["scope"], "self")
        self.assertEqual(body["call_count"], 10)
        self.assertEqual(body["success_count"], 8)
        self.assertEqual(body["error_count"], 2)
        self.assertAlmostEqual(body["success_rate"], 0.8)
        self.assertEqual(body["token_used"], 22)
        self.assertEqual(body["quota_data_count"], 6)
        self.assertEqual(body["quota_used"], 180)
        self.assertAlmostEqual(body["approx_currency"], 180 / 500000)
        self.assertEqual(body["by_model"][0]["model_name"], "a")
        self.assertEqual(body["by_model"][0]["quota"], 150)
        self.assertFalse(any(url.rstrip("/").endswith("/api/data") for url in seen))
        self.assertFalse(any(url.endswith("/api/log/stat") and "/self/" not in url for url in seen))

    def test_missing_log_totals_are_not_replaced(self):
        payload = platform.assemble_stats(
            scope="self",
            start=1,
            end=2,
            quota_rows=[{"model_name": "a", "count": 4, "token_used": 9, "quota": 12}],
            quota_error=None,
            stat={"quota": 12, "rpm": 0, "tpm": 0},
            stat_error=None,
            success_count=None,
            success_error="日志接口失败",
            error_count=None,
            error_error=None,
            quota_per_unit=None,
        )
        self.assertIsNone(payload["call_count"])
        self.assertIsNone(payload["success_rate"])
        self.assertEqual(payload["token_used"], 9)
        self.assertNotEqual(payload["call_count"], payload["quota_data_count"])

    def test_alert_thresholds(self):
        low = platform.assemble_alerts(
            tokens=[
                {"name": "low", "remain_quota": 1000, "used_quota": 9000, "status": 1},
                {"name": "full", "remain_quota": 600000, "used_quota": 0, "status": 1},
                {"name": "free", "remain_quota": 0, "used_quota": 0, "unlimited_quota": True, "status": 1},
                {"name": "tiny", "remain_quota": 10000, "used_quota": 0, "status": 1},
            ],
            token_error=None,
            user_quota=600000,
            user_used=0,
            user_error=None,
            success_count=8,
            error_count=2,
            count_error=None,
            local_hits=5,
            upstream_hits=0,
            log_hits=1,
            log_scanned=10,
            log_total=10,
            log_error=None,
        )
        kinds = [item["kind"] for item in low["alerts"]]
        self.assertIn("low_quota", kinds)
        self.assertIn("failure_rate", kinds)
        self.assertIn("rate_limit", kinds)
        self.assertNotIn("low_user_quota", kinds)
        quiet = platform.assemble_alerts(
            tokens=[{"name": "full", "remain_quota": 600000, "used_quota": 0, "status": 1}],
            token_error=None,
            user_quota=600000,
            user_used=0,
            user_error=None,
            success_count=9,
            error_count=1,
            count_error=None,
            local_hits=3,
            upstream_hits=3,
            log_hits=3,
            log_scanned=20,
            log_total=20,
            log_error=None,
        )
        self.assertEqual(quiet["alerts"], [])
        too_small = platform.assemble_alerts(
            tokens=[],
            token_error=None,
            user_quota=None,
            user_used=None,
            user_error="没有账户额度",
            success_count=1,
            error_count=4,
            count_error=None,
            local_hits=0,
            upstream_hits=0,
            log_hits=0,
            log_scanned=0,
            log_total=0,
            log_error=None,
        )
        self.assertEqual(too_small["alerts"], [])
        self.assertTrue(platform.text_is_rate_limit("您已达到请求数限制：1分钟内最多请求1次"))
        self.assertFalse(platform.text_is_rate_limit("模型不存在"))

    def test_group_limit_merge_keeps_other_groups(self):
        merged = platform.merge_group_rate_limit('{"vip": [0, 1000]}', "default", 60, 30)
        self.assertIn('"vip": [0, 1000]', merged)
        self.assertIn('"default": [60, 30]', merged)
        with self.assertRaises(ValueError):
            platform.merge_group_rate_limit("{}", "default", 60, 0)

    def test_root_saves_group_limit_without_dropping_existing(self):
        self.seed(platform.ROLE_ROOT)
        saved = []

        def fake(method, url, **kwargs):
            if method == "GET":
                return FakeResponse({"success": True, "data": [
                    {"key": "ModelRequestRateLimitGroup", "value": '{"vip": [0, 1000]}'},
                    {"key": "ModelRequestRateLimitEnabled", "value": "true"},
                    {"key": "ModelRequestRateLimitCount", "value": "0"},
                    {"key": "ModelRequestRateLimitSuccessCount", "value": "1000"},
                    {"key": "ModelRequestRateLimitDurationMinutes", "value": "1"},
                ]})
            saved.append(kwargs.get("json"))
            return FakeResponse({"success": True, "message": ""})

        with patch.object(platform, "http_request", side_effect=fake):
            res = self.client.post("/api/rate-limit", json={
                "enabled": True,
                "group": "default",
                "group_total": 60,
                "group_success": 30,
            })
        self.assertTrue(res.get_json()["success"])
        group_write = [item for item in saved if item and item.get("key") == "ModelRequestRateLimitGroup"]
        self.assertEqual(len(group_write), 1)
        self.assertIn("vip", group_write[0]["value"])
        self.assertIn("default", group_write[0]["value"])

    def test_chat_records_upstream_rate_limit(self):
        def fake(method, url, **kwargs):
            return FakeResponse(
                {"error": {"message": "您已达到请求数限制：1分钟内最多请求1次"}},
                status=429,
            )

        with patch.object(platform, "http_request", side_effect=fake):
            res = self.client.post("/api/chat", json={
                "api_key": "sk-test",
                "model": "testmodel",
                "messages": [{"role": "user", "content": "hi"}],
            })
        self.assertEqual(res.status_code, 429)
        self.assertEqual(platform.count_recent(platform.upstream_limit_hits), 1)

    def test_span_over_30_days_is_rejected(self):
        self.seed(platform.ROLE_ADMIN)
        with patch.object(platform, "http_request", side_effect=AssertionError("no")):
            res = self.client.get("/api/stats?start_timestamp=1&end_timestamp=3000000")
        self.assertEqual(res.status_code, 400)
        self.assertIn("30 天", res.get_json()["message"])


if __name__ == "__main__":
    unittest.main()
