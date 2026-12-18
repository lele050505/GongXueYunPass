import os
import json
import time
import tempfile
import importlib
import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch
import requests
import compat_adapter
import gongxueyun_auto
from modules import (
    save_user_info,
    holiday_filter,
    get_login_token,
    checkin_state,
    send_sign_in,
    send_sign_in_threading,
    report_manager,
    check_sign_in,
    get_plan_id,
    msg_pusher,
)

class TestCompatAdapter(unittest.TestCase):
    def setUp(self):
        self.orig_env = os.environ.copy()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)

    def test_json_config_reading(self):
        test_users = [{
            "phone": "13800138000",
            "password": "password123",
            "province": "浙江省",
            "city": "台州市",
            "address": "浙江省台州市",
            "longitude": "121.420654",
            "latitude": "28.656386"
        }]
        os.environ["USER"] = json.dumps(test_users)
        res = compat_adapter.ensure_user_env()
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["phone"], "13800138000")

    def test_legacy_env_conversion(self):
        if "USER" in os.environ:
            del os.environ["USER"]
        os.environ["PHONE"] = "13900139000"
        os.environ["PASSWORD"] = "mypassword"
        os.environ["PROVINCE"] = "浙江省"
        os.environ["CITY"] = "台州市"
        os.environ["ADDRESS"] = "浙江省台州市路桥区"
        os.environ["LONGITUDE"] = "121.420654"
        os.environ["LATITUDE"] = "28.656386"
        os.environ["SENDKEY"] = "SCT123456"

        res = compat_adapter.ensure_user_env()
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["phone"], "13900139000")
        self.assertEqual(res[0]["password"], "mypassword")
        self.assertEqual(res[0]["province"], "浙江省")
        # 不再回写 os.environ["USER"]，避免同进程二次加载触发严格校验分叉
        self.assertIsNone(os.environ.get("USER"))

    def test_empty_config_handling(self):
        if "USER" in os.environ:
            del os.environ["USER"]
        if "PHONE" in os.environ:
            del os.environ["PHONE"]

        res = compat_adapter.ensure_user_env()
        self.assertEqual(res, [])

    def test_coordinate_validation(self):
        self.assertTrue(compat_adapter.validate_coordinates("121.420654", "28.656386"))
        self.assertFalse(compat_adapter.validate_coordinates("invalid", "28.656386"))
        self.assertFalse(compat_adapter.validate_coordinates("200.00", "28.656386"))
        self.assertFalse(compat_adapter.validate_coordinates("121.420654", "100.00"))

    def test_proxy_retry_patch_recovers_from_ssl_and_proxy_errors(self):
        orig_session_request = requests.Session.request
        orig_installed = gongxueyun_auto._PROXY_RETRY_INSTALLED
        try:
            ok_resp = MagicMock(status_code=200, text='{"code":200}')
            fake_base_request = MagicMock(
                side_effect=[
                    requests.exceptions.ProxyError("RemoteDisconnected"),
                    requests.exceptions.SSLError("UNEXPECTED_EOF_WHILE_READING"),
                    ok_resp,
                ]
            )
            requests.Session.request = fake_base_request
            gongxueyun_auto._PROXY_RETRY_INSTALLED = False

            with patch("gongxueyun_auto.time.sleep") as mock_sleep:
                gongxueyun_auto._install_proxy_retry_patch(max_retries=4, backoff_base=0.1)
                sess = requests.Session()
                with patch.object(sess, "close", wraps=sess.close) as mock_close:
                    resp = sess.post("https://api.moguding.net:9000/test")

            self.assertIs(resp, ok_resp)
            self.assertEqual(fake_base_request.call_count, 3)
            self.assertEqual(mock_close.call_count, 2)
            self.assertEqual(mock_sleep.call_count, 2)
        finally:
            requests.Session.request = orig_session_request
            gongxueyun_auto._PROXY_RETRY_INSTALLED = orig_installed

    def test_save_user_info_poll_survives_proxy_disconnect(self):
        resp_304 = MagicMock(
            status_code=200,
            text='{"code":200,"msg":"304","data":"需要支付宝核验"}',
        )
        resp_ticket = MagicMock(
            status_code=200,
            text='{"code":200,"msg":"success","data":{"outRegisterNo":"NO123","registerUrl":"alipays://test"}}',
        )
        resp_ticket.json.return_value = {
            "code": 200,
            "msg": "success",
            "data": {"outRegisterNo": "NO123", "registerUrl": "alipays://test"},
        }
        resp_ok = MagicMock(
            status_code=200,
            text='{"code":200,"msg":"success","data":{"createTime":"2026-11-29 18:00:00"}}',
        )

        mock_session_1 = MagicMock()
        mock_session_1.post.side_effect = [
            resp_304,
            resp_ticket,
            requests.exceptions.ProxyError("RemoteDisconnected"),
        ]
        mock_session_2 = MagicMock()
        mock_session_2.post.side_effect = [resp_ok]

        user = {"phone": "13800138000", "city": "杭州市", "area": "西湖区", "desc": ""}
        with (
            patch("modules.save_user_info.requests.Session", side_effect=[mock_session_1, mock_session_2]),
            patch("modules.save_user_info.time.sleep"),
            patch("modules.save_user_info.persist_out_reg"),
            patch("modules.save_user_info.download_alipay_qr", return_value=None),
            patch("modules.save_user_info.dispatch_cloud_notice", return_value=None),
            patch("modules.save_user_info.popup_windows_notice"),
        ):
            res, res_text, _ = save_user_info.save_user_info(
                user=user,
                userId="1001",
                token="tok",
                planId="plan1",
                province="浙江省",
                address="测试地址",
                signType="END",
                latitude="30.274085",
                longitude="120.155070",
            )

        self.assertIs(res, resp_ok)
        self.assertIn("2026-11-29 18:00:00", res_text)
        mock_session_1.close.assert_called_once()

    def test_send_email_skips_when_unconfigured(self):
        for k in ("SMTP_PASSWORD", "SMTP_USER", "SMTP_RECIPIENT", "SMTP_SERVER", "SMTP_PORT"):
            os.environ[k] = ""
        self.assertFalse(gongxueyun_auto.send_email("subject", "body"))

    def test_encrypted_session_cache_roundtrip_and_password_isolation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = os.path.join(tmpdir, "session_cache.json")
            user_info = {"token": "secret-jwt-token", "userId": "998877"}
            with patch.object(get_login_token, "get_cache_file", return_value=cache_path):
                get_login_token.save_cached_session("13800138000", "Pass123!", user_info)
                with open(cache_path, "r", encoding="utf-8") as f:
                    raw = f.read()
                self.assertNotIn("13800138000", raw)
                self.assertNotIn("secret-jwt-token", raw)

                loaded = get_login_token.load_cached_session("13800138000", "Pass123!")
                self.assertEqual(loaded["token"], "secret-jwt-token")
                self.assertEqual(loaded["userId"], "998877")

                wrong_pwd = get_login_token.load_cached_session("13800138000", "WrongPass")
                self.assertIsNone(wrong_pwd)

    def test_proxy_probe_failure_falls_back_to_direct_with_notice(self):
        os.environ["PROXY_URL"] = "http://user1:Secret999@1.2.3.4:18888"
        os.environ.pop("PROXY_API_URL", None)
        with (
            patch.object(gongxueyun_auto, "_probe_proxy_health", return_value=False),
            patch("modules.network_patch.apply_network_patch"),
        ):
            gongxueyun_auto.setup_proxy()

        self.assertIsNone(os.environ.get("HTTPS_PROXY"))
        self.assertIn("已自动降级直连", gongxueyun_auto.PROXY_FALLBACK_NOTICE)
        self.assertNotIn("Secret999", gongxueyun_auto.PROXY_FALLBACK_NOTICE)

    def test_holiday_filter_saturday_switch_and_cdn_parse(self):
        cdn_payload = json.dumps({
            "days": [
                {"date": "2026-10-01", "name": "国庆节", "isOffDay": True},
                {"date": "2026-10-10", "name": "国庆节", "isOffDay": False},
            ]
        }).encode("utf-8")

        class _FakeResp:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self):
                return cdn_payload

        with patch("urllib.request.urlopen", return_value=_FakeResp()):
            should_off, _ = holiday_filter.check_workday_status(datetime(2026, 10, 1))
            self.assertFalse(should_off)

            os.environ["WORK_ON_SATURDAY"] = "false"
            should_make_up, _ = holiday_filter.check_workday_status(datetime(2026, 10, 10))
            self.assertTrue(should_make_up)

            should_sat_off, _ = holiday_filter.check_workday_status(datetime(2026, 11, 28))
            self.assertFalse(should_sat_off)

            os.environ["WORK_ON_SATURDAY"] = "true"
            should_sat_on, _ = holiday_filter.check_workday_status(datetime(2026, 11, 28))
            self.assertTrue(should_sat_on)

    def test_index_import_has_no_side_effects(self):
        with patch.object(gongxueyun_auto, "run_task") as mock_run:
            import index
            importlib.reload(index)
            mock_run.assert_not_called()

    def test_fallback_gate_skips_after_primary_success_and_runs_for_end(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = os.path.join(tmpdir, "checkin_state.json")
            now = datetime(2026, 12, 1, 9, 30, tzinfo=checkin_state.SHANGHAI_TZ)
            checkin_state.record_checkin_result(
                "START", ok=True, detail="上班打卡成功", run_id="1001", now=now, state_file=state_path
            )

            should_run, is_fb, _ = checkin_state.should_run_fallback(
                "13 3 * * *", "schedule", now=now, state_file=state_path
            )
            self.assertFalse(should_run)
            self.assertTrue(is_fb)

            evening_now = datetime(2026, 12, 1, 18, 30, tzinfo=checkin_state.SHANGHAI_TZ)
            should_end, is_end_fb, _ = checkin_state.should_run_fallback(
                "23 10 * * *", "schedule", now=evening_now, state_file=state_path
            )
            self.assertTrue(should_end)
            self.assertTrue(is_end_fb)

    def test_fallback_gate_runs_when_primary_failed_or_missing(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = os.path.join(tmpdir, "checkin_state.json")
            now = datetime(2026, 12, 1, 11, 13, tzinfo=checkin_state.SHANGHAI_TZ)

            should_missing, is_fb_missing, _ = checkin_state.should_run_fallback(
                "13 3 * * *", "schedule", now=now, state_file=state_path
            )
            self.assertTrue(should_missing)
            self.assertTrue(is_fb_missing)

            checkin_state.record_checkin_result(
                "START", ok=False, detail="304超时", run_id="1002", now=now, state_file=state_path
            )
            should_fail, is_fb_fail, _ = checkin_state.should_run_fallback(
                "13 3 * * *", "schedule", now=now, state_file=state_path
            )
            self.assertTrue(should_fail)
            self.assertTrue(is_fb_fail)

    def test_fallback_gate_always_runs_for_primary_and_manual(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = os.path.join(tmpdir, "checkin_state.json")
            now = datetime(2026, 12, 1, 16, 17, tzinfo=checkin_state.SHANGHAI_TZ)
            checkin_state.record_checkin_result(
                "START", ok=True, detail="成功", now=now, state_file=state_path
            )

            should_primary, is_fb_primary, _ = checkin_state.should_run_fallback(
                "17 8 * * *", "schedule", now=now, state_file=state_path
            )
            self.assertTrue(should_primary)
            self.assertFalse(is_fb_primary)

            should_manual, is_fb_manual, _ = checkin_state.should_run_fallback(
                "13 3 * * *", "workflow_dispatch", now=now, state_file=state_path
            )
            self.assertTrue(should_manual)
            self.assertFalse(is_fb_manual)

    def test_fallback_gate_skips_on_recorded_holiday(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = os.path.join(tmpdir, "checkin_state.json")
            now = datetime(2026, 12, 6, 9, 30, tzinfo=checkin_state.SHANGHAI_TZ)
            checkin_state.record_holiday_skip(reason="周日休息", now=now, state_file=state_path)

            should_run, is_fb, _ = checkin_state.should_run_fallback(
                "13 3 * * *", "schedule", now=now, state_file=state_path
            )
            self.assertFalse(should_run)
            self.assertTrue(is_fb)

    def test_state_retention_and_success_protection(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = os.path.join(tmpdir, "checkin_state.json")
            old_day = datetime(2026, 11, 20, 9, 30, tzinfo=checkin_state.SHANGHAI_TZ)
            today = datetime(2026, 12, 1, 9, 30, tzinfo=checkin_state.SHANGHAI_TZ)

            checkin_state.record_checkin_result("START", ok=True, now=old_day, state_file=state_path)
            checkin_state.record_checkin_result("START", ok=True, detail="首次成功", now=today, state_file=state_path)
            checkin_state.record_checkin_result("START", ok=False, detail="误触发失败", now=today + timedelta(minutes=1), state_file=state_path)

            loaded = checkin_state.load_checkin_state(state_file=state_path)
            self.assertNotIn("2026-11-20", loaded["days"])
            self.assertTrue(loaded["days"]["2026-12-01"]["START"]["ok"])
            self.assertEqual(loaded["days"]["2026-12-01"]["START"]["detail"], "首次成功")

    def test_fallback_already_signed_silently_skips_reports_and_notify(self):
        os.environ["IS_FALLBACK_RUN"] = "true"
        os.environ["SIGN_TYPE"] = "START"
        os.environ.pop("PROXY_URL", None)
        os.environ.pop("PROXY_API_URL", None)

        fake_users = [{"phone": "13800138000", "enable": True}]

        def fake_send_threading(users, invalid_users=None, total_accounts=None):
            send_sign_in.global_sign_outcomes.clear()
            send_sign_in.global_sign_outcomes.append(
                {"sign_type": "START", "status": "already_signed", "detail": "服务端确认今日已打卡"}
            )
            return ["已跳过"]

        with tempfile.TemporaryDirectory() as tmpdir:
            os.environ["CHECKIN_STATE_FILE"] = os.path.join(tmpdir, "checkin_state.json")
            with (
                patch("modules.holiday_filter.check_workday_status", return_value=(True, "工作日")),
                patch("gongxueyun_auto.setup_proxy"),
                patch("gongxueyun_auto.compat_adapter.ensure_user_env", return_value=fake_users),
                patch("gongxueyun_auto.compat_adapter.get_last_invalid_users", return_value=[]),
                patch("gongxueyun_auto.send_sign_in_threading", side_effect=fake_send_threading),
                patch("gongxueyun_auto.submit_reports") as mock_reports,
                patch("gongxueyun_auto.compat_adapter.notify_all") as mock_notify,
                patch("gongxueyun_auto.send_email") as mock_email,
            ):
                res = gongxueyun_auto.run_task(mode="auto")

            mock_reports.assert_not_called()
            mock_notify.assert_not_called()
            mock_email.assert_not_called()
            self.assertEqual(res["report"]["status"], "skipped")
            state_saved = checkin_state.load_checkin_state(state_file=os.environ["CHECKIN_STATE_FILE"])
            today_key = datetime.now(checkin_state.SHANGHAI_TZ).strftime("%Y-%m-%d")
            self.assertTrue(state_saved["days"][today_key]["START"]["ok"])

    def test_report_history_401_and_network_error_do_not_return_empty(self):
        resp_401 = MagicMock()
        resp_401.json.return_value = {"code": 401, "msg": "token失效"}
        with patch("modules.report_manager.requests.post", return_value=resp_401):
            with self.assertRaises(checkin_state.TokenExpiredError):
                report_manager.get_submitted_history("bad_tok", "u1", "p1", "week")

        with patch("modules.report_manager.requests.post", side_effect=requests.exceptions.Timeout("read timeout")):
            with self.assertRaises(RuntimeError):
                report_manager.get_submitted_history("bad_tok", "u1", "p1", "week")

    def test_submit_single_report_stops_immediately_on_401(self):
        resp_401 = MagicMock(status_code=200)
        resp_401.json.return_value = {"code": 401, "msg": "token失效"}
        user = {"address": "测试地址", "latitude": "34.2", "longitude": "108.9"}
        with patch("modules.report_manager.requests.post", return_value=resp_401) as mock_post:
            with self.assertRaises(checkin_state.TokenExpiredError):
                report_manager.submit_single_report(
                    user, "bad_tok", "u1", "p1", "j1", "s1",
                    "month", "12月份实习月报总结", "正文",
                    yearmonth="2026-12",
                    start_time="2026-12-01 00:00:00",
                    end_time="2026-12-31 23:59:59",
                    form_fields=[],
                )
        self.assertEqual(mock_post.call_count, 1)

    def test_submit_reports_auto_refreshes_on_token_expired(self):
        users = [{"phone": "13800138000", "enable": True, "remark": "Test"}]
        with (
            patch("modules.get_login_token.get_token", side_effect=[
                {"token": "expired_tok", "userId": "u1"},
                {"token": "fresh_tok", "userId": "u1"},
            ]) as mock_get_tok,
            patch("modules.report_manager.auto_manage_reports", side_effect=[
                checkin_state.TokenExpiredError("token失效"),
                {"status": "success", "message": "ok"},
            ]) as mock_manage,
        ):
            res = gongxueyun_auto.submit_reports(users)

        self.assertEqual(res["status"], "success")
        self.assertEqual(mock_get_tok.call_count, 2)
        self.assertTrue(mock_get_tok.call_args_list[1].kwargs.get("force_refresh"))
        self.assertEqual(mock_manage.call_args_list[1].args[1], "fresh_tok")

    def test_session_cache_respects_soft_ttl(self):
        os.environ["SESSION_CACHE_TTL"] = "600"
        stale_cached = {"token": "old_tok", "userId": "u1", "cached_at": int(time.time()) - 3600}
        user = {"phone": "13800138000", "password": "pwd"}
        fake_login_json = {"data": "encrypted_payload"}
        decrypted_user = json.dumps({"token": "new_tok", "userId": "u1"})
        with (
            patch("modules.get_login_token.load_cached_session", return_value=stale_cached),
            patch("modules.get_login_token.check_token_alive") as mock_alive,
            patch("modules.get_login_token.pass_captcha", return_value="cap"),
            patch("modules.get_login_token._post_request", return_value=fake_login_json),
            patch("modules.get_login_token.aes_decrypt", return_value=decrypted_user),
            patch("modules.get_login_token.save_cached_session"),
        ):
            res = get_login_token.get_token(user)

        mock_alive.assert_not_called()
        self.assertEqual(res["token"], "new_tok")

    def test_check_sign_401_triggers_send_sign_in_force_refresh(self):
        user = {
            "phone": "13800138000",
            "password": "pwd",
            "remark": "Test",
            "province": "浙江省",
            "address": "测试地址",
            "latitude": "30.274",
            "longitude": "120.155",
        }
        resp_401 = MagicMock()
        resp_401.json.return_value = {"code": 401, "msg": "token失效"}
        today_str = datetime.now(check_sign_in.shanghai_tz).strftime("%Y-%m-%d 09:30:00")
        resp_ok = MagicMock(status_code=200)
        resp_ok.json.return_value = {"code": 200, "data": [{"type": "START", "createTime": today_str}]}

        send_sign_in.global_sign_results.clear()
        send_sign_in.global_sign_outcomes.clear()
        os.environ["SIGN_TYPE"] = "START"
        os.environ["FORCE_CHECKIN"] = "false"
        with (
            patch("modules.send_sign_in.get_token", side_effect=[
                {"token": "expired_tok", "userId": "u1"},
                {"token": "fresh_tok", "userId": "u1"},
            ]) as mock_get_tok,
            patch("modules.send_sign_in.get_plan_id", return_value="plan1"),
            patch("modules.check_sign_in.requests.post", side_effect=[resp_401, resp_ok]),
        ):
            send_sign_in.send_sign_in(user, 10)

        self.assertEqual(mock_get_tok.call_count, 2)
        self.assertTrue(mock_get_tok.call_args_list[1].kwargs.get("force_refresh"))
        self.assertEqual(send_sign_in.global_sign_outcomes[0]["status"], "already_signed")

    def test_week_multidimensional_dedup(self):
        open_w = {
            "startTime": "2026-11-23 00:00:00",
            "endTime": "2026-11-29 23:59:59",
            "weeks": "第20周",
        }
        # 1. 历史 startTime 落在开放周次中间（非周一）
        done1, _ = report_manager._is_week_already_submitted(
            open_w, [{"startTime": "2026-11-25 18:00:00", "weeks": "第20周"}]
        )
        self.assertTrue(done1)

        # 2. 开放周次自身标记 isSubmitted=True
        done2, _ = report_manager._is_week_already_submitted(
            {**open_w, "isSubmitted": True}, []
        )
        self.assertTrue(done2)

        # 3. 本地幂等账本命中
        done3, _ = report_manager._is_week_already_submitted(
            open_w, [], local_week_keys={"2026-11-23"}
        )
        self.assertTrue(done3)

    def test_month_multidimensional_extraction(self):
        self.assertEqual(
            report_manager._extract_report_yearmonth({"yearMonth": "2026-11"}),
            "2026-11",
        )
        self.assertEqual(
            report_manager._extract_report_yearmonth({"yearmonth": "", "startTime": "2026-12-01 00:00:00"}),
            "2026-12",
        )
        self.assertEqual(
            report_manager._extract_report_yearmonth({
                "yearmonth": "",
                "startTime": "",
                "createTime": "2026-12-01 11:24:54",
                "title": "12月份实习月报总结",
            }),
            "2026-12",
        )

    def test_submit_single_report_verifies_on_timeout_and_prevents_duplicate(self):
        user = {"address": "测试地址", "latitude": "30.2", "longitude": "120.1"}
        # 场景 A：超时后服务端复核确认已入库，立即停止且只 POST 1 次
        with (
            patch("modules.report_manager.requests.post", side_effect=requests.exceptions.ReadTimeout("timeout")) as mock_post,
            patch("modules.report_manager.time.sleep"),
        ):
            res = report_manager.submit_single_report(
                user, "tok", "u1", "p1", "j1", "s1",
                "month", "12月份实习月报总结", "正文",
                yearmonth="2026-12",
                start_time="2026-12-01 00:00:00",
                end_time="2026-12-31 23:59:59",
                form_fields=[],
                verify_exists_fn=lambda: True,
            )
        self.assertEqual(mock_post.call_count, 1)
        self.assertEqual(res.get("code"), 200)

        # 场景 B：超时后服务端复核也异常，保守中止，不再盲发其余变体
        def broken_verify():
            raise RuntimeError("verify network failed")

        with (
            patch("modules.report_manager.requests.post", side_effect=requests.exceptions.ReadTimeout("timeout")) as mock_post_b,
            patch("modules.report_manager.time.sleep"),
        ):
            res_b = report_manager.submit_single_report(
                user, "tok", "u1", "p1", "j1", "s1",
                "month", "12月份实习月报总结", "正文",
                yearmonth="2026-12",
                start_time="2026-12-01 00:00:00",
                end_time="2026-12-31 23:59:59",
                form_fields=[],
                verify_exists_fn=broken_verify,
            )
        self.assertEqual(mock_post_b.call_count, 1)
        self.assertNotEqual(res_b.get("code"), 200)

    def test_proxy_retry_patch_skips_non_idempotent_report_save(self):
        orig_session_request = requests.Session.request
        orig_installed = gongxueyun_auto._PROXY_RETRY_INSTALLED
        try:
            fake_base_request = MagicMock(side_effect=requests.exceptions.ReadTimeout("timeout"))
            requests.Session.request = fake_base_request
            gongxueyun_auto._PROXY_RETRY_INSTALLED = False

            with patch("gongxueyun_auto.time.sleep"):
                gongxueyun_auto._install_proxy_retry_patch(max_retries=4, backoff_base=0.1)
                sess = requests.Session()
                with self.assertRaises(requests.exceptions.ReadTimeout):
                    sess.post("https://api.moguding.net:9000/practice/paper/v6/save")
            self.assertEqual(fake_base_request.call_count, 1)
        finally:
            requests.Session.request = orig_session_request
            gongxueyun_auto._PROXY_RETRY_INSTALLED = orig_installed

    def test_report_ledger_isolation_privacy_and_retention(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = os.path.join(tmpdir, "checkin_state.json")
            old_dt = datetime(2026, 7, 1, 10, 0, tzinfo=checkin_state.SHANGHAI_TZ)
            now_dt = datetime(2026, 12, 1, 13, 45, tzinfo=checkin_state.SHANGHAI_TZ)

            checkin_state.record_report_submitted("13800138000", "month", "2026-07", title="7月", now=old_dt, state_file=state_path)
            checkin_state.record_report_submitted("13800138000", "month", "2026-12", title="12月", now=now_dt, state_file=state_path)
            checkin_state.record_report_submitted("13800138000", "week", "2026-11-23", title="第20周", now=now_dt, state_file=state_path)

            with open(state_path, "r", encoding="utf-8") as f:
                raw = f.read()
            self.assertNotIn("13800138000", raw)

            self.assertFalse(checkin_state.is_report_submitted("13800138000", "month", "2026-07", state_file=state_path))
            self.assertTrue(checkin_state.is_report_submitted("13800138000", "month", "2026-12", state_file=state_path))
            self.assertTrue(checkin_state.is_report_submitted("13800138000", "week", "2026-11-23", state_file=state_path))
            self.assertFalse(checkin_state.is_report_submitted("13900139000", "month", "2026-12", state_file=state_path))

    def test_save_user_info_json_parsing_immune_to_uuid_304_and_spaces(self):
        # 正常成功 JSON：带冒号空格，且 attendanceId 巧合包含 "304"
        spaced_ok_json = '{\n  "code": 200,\n  "msg": "success",\n  "data": {"attendanceId": "abc304def999", "createTime": "2026-12-03 09:00:00"}\n}'
        self.assertFalse(save_user_info.is_304_risk_response(spaced_ok_json))
        self.assertTrue(save_user_info.is_clock_save_success(spaced_ok_json))

        # 真实 304 响应仍应被精准识别
        real_304 = '{"code": 200, "msg": "304", "data": "需要安全验证"}'
        self.assertTrue(save_user_info.is_304_risk_response(real_304))
        self.assertFalse(save_user_info.is_clock_save_success(real_304))

    def test_select_active_plan_prefers_current_and_explicit_plan(self):
        plans = [
            {"planId": "old_plan", "state": "END", "startTime": "2026-01-01 00:00:00", "endTime": "2026-06-30 00:00:00"},
            {"planId": "new_plan", "state": None, "startTime": "2026-09-01 00:00:00", "endTime": "2027-05-30 00:00:00"},
        ]
        now = datetime(2026, 12, 3, 9, 0, tzinfo=get_plan_id.SHANGHAI_TZ)
        chosen, _ = get_plan_id.select_active_plan(plans, now=now)
        self.assertEqual(chosen["planId"], "new_plan")

        explicit, _ = get_plan_id.select_active_plan(plans, now=now, preferred_plan_id="old_plan")
        self.assertEqual(explicit["planId"], "old_plan")

    def test_check_sign_raises_on_network_failure_instead_of_fail_open(self):
        with (
            patch("modules.check_sign_in.requests.post", side_effect=requests.exceptions.Timeout("timeout")),
            patch("modules.check_sign_in.time.sleep"),
        ):
            with self.assertRaises(check_sign_in.CheckSignQueryError):
                check_sign_in.check_sign("tok", "START", userId="u1")

        resp_500 = MagicMock()
        resp_500.json.return_value = {"code": 500, "msg": "server error"}
        with patch("modules.check_sign_in.requests.post", return_value=resp_500):
            with self.assertRaises(check_sign_in.CheckSignQueryError):
                check_sign_in.check_sign("tok", "START", userId="u1")

    def test_check_sign_rejects_invalid_history_without_logging_response(self):
        for status, payload in (
            (503, {"code": 200, "data": []}),
            (200, {"code": 200}),
            (200, {"code": 200, "data": None}),
            (200, {"code": 200, "data": {}}),
            (200, {"code": 200, "data": ["synthetic-token"]}),
        ):
            with self.subTest(status=status, payload=payload):
                response = MagicMock(status_code=status)
                response.json.return_value = payload
                with patch("modules.check_sign_in.requests.post", return_value=response):
                    with self.assertRaises(check_sign_in.CheckSignQueryError) as error:
                        check_sign_in.check_sign("synthetic-token", "START")
                self.assertNotIn("synthetic-token", str(error.exception))

    def test_primary_query_failure_without_local_success_does_not_save(self):
        user = {"phone": "13800138000", "password": "dummy", "latitude": "30", "longitude": "120"}
        with (
            patch.dict(os.environ, {"SIGN_TYPE": "START", "IS_FALLBACK_RUN": "false", "FORCE_CHECKIN": "false"}),
            patch("modules.send_sign_in.load_checkin_state", return_value={"days": {}}),
            patch("modules.send_sign_in.get_token", return_value={"token": "dummy-token", "userId": "u1"}),
            patch("modules.send_sign_in.get_plan_id", return_value="plan1"),
            patch("modules.send_sign_in.check_sign", side_effect=check_sign_in.CheckSignQueryError("timeout")),
            patch("modules.send_sign_in.save_user_info") as save,
            patch("modules.send_sign_in._record_outcome") as outcome,
        ):
            send_sign_in.send_sign_in(user)
        save.assert_not_called()
        outcome.assert_called_once()
        self.assertEqual(outcome.call_args.args[2], "failed")

    def test_report_history_rejects_invalid_data(self):
        for payload in ({"code": 200}, {"code": 200, "data": {}}, {"code": 200, "data": [None]}):
            with self.subTest(payload=payload):
                response = MagicMock()
                response.json.return_value = payload
                with patch("modules.report_manager.requests.post", return_value=response):
                    with self.assertRaisesRegex(RuntimeError, "无效列表"):
                        report_manager.get_submitted_history("dummy-token", "u1", "plan1")

    def test_pushplus_debug_does_not_log_response_body(self):
        response = MagicMock(text="synthetic-token 13800138000")
        response.json.return_value = {"code": 200}
        with (
            patch("modules.msg_pusher.requests.post", return_value=response),
            patch.object(msg_pusher.dprint, "DEBUG", True),
            patch("builtins.print") as log,
        ):
            msg_pusher.push_to_pushplus([{"phone": "13800138000"}], "test", "test", "synthetic-token")
        self.assertNotIn("synthetic-token", str(log.call_args_list))
        self.assertNotIn("13800138000", str(log.call_args_list))

    def test_send_sign_in_skips_conservatively_when_check_sign_fails_and_local_ok(self):
        user = {
            "phone": "13800138000",
            "password": "pwd",
            "remark": "Test",
            "province": "浙江省",
            "address": "测试地址",
            "latitude": "30.274",
            "longitude": "120.155",
        }
        send_sign_in.global_sign_results.clear()
        send_sign_in.global_sign_outcomes.clear()
        os.environ["SIGN_TYPE"] = "START"
        os.environ["FORCE_CHECKIN"] = "false"

        with tempfile.TemporaryDirectory() as tmpdir:
            sf = os.path.join(tmpdir, "checkin_state.json")
            os.environ["CHECKIN_STATE_FILE"] = sf
            checkin_state.record_checkin_result("START", True, "上午已成功", state_file=sf)
            with (
                patch("modules.send_sign_in.get_token", return_value={"token": "tok", "userId": "u1"}),
                patch("modules.send_sign_in.get_plan_id", return_value="plan1"),
                patch("modules.send_sign_in.check_sign", side_effect=check_sign_in.CheckSignQueryError("net err")),
                patch("modules.send_sign_in.save_user_info") as mock_save,
            ):
                send_sign_in.send_sign_in(user, 10)

        mock_save.assert_not_called()
        self.assertEqual(send_sign_in.global_sign_outcomes[0]["status"], "already_signed")

    def test_save_user_info_verifies_on_timeout_and_refreshes_401_in_poll(self):
        user = {"phone": "13800138000", "city": "杭州市", "area": "西湖区", "desc": ""}

        # 场景 A：首次提交超时，服务端复核确认已入库，立即返回成功不再重发
        mock_sess_a = MagicMock()
        mock_sess_a.post.side_effect = requests.exceptions.ReadTimeout("timeout")
        with (
            patch("modules.save_user_info.requests.Session", return_value=mock_sess_a),
            patch("modules.save_user_info.time.sleep"),
            patch("modules.save_user_info.clear_out_reg"),
        ):
            res_a, _, _ = save_user_info.save_user_info(
                user, "u1", "tok", "plan1", "浙江省", "测试地址",
                verify_exists_fn=lambda: True,
            )
        self.assertEqual(mock_sess_a.post.call_count, 1)
        self.assertEqual(res_a.json()["code"], 200)

        # 场景 B：30 分钟轮询期间遇 401 token失效，自动调用 refresh_auth_fn 后成功入库
        resp_304 = MagicMock(status_code=200, text='{"code":200,"msg":"304","data":"需核验"}')
        resp_ticket = MagicMock(status_code=200, text='{"code":200,"msg":"success","data":{"outRegisterNo":"NO1","registerUrl":"alipays://1"}}')
        resp_ticket.json.return_value = {"code": 200, "msg": "success", "data": {"outRegisterNo": "NO1", "registerUrl": "alipays://1"}}
        resp_401 = MagicMock(status_code=200, text='{"code":401,"msg":"token失效"}')
        resp_ok = MagicMock(status_code=200, text='{"code":200,"msg":"success","data":{"attendanceId":"att1"}}')

        mock_sess_b = MagicMock()
        mock_sess_b.post.side_effect = [resp_304, resp_ticket, resp_401, resp_ok]
        refresh_mock = MagicMock(return_value={"token": "fresh_tok", "userId": "u1"})
        with (
            patch("modules.save_user_info.requests.Session", return_value=mock_sess_b),
            patch("modules.save_user_info.time.sleep"),
            patch("modules.save_user_info.persist_out_reg"),
            patch("modules.save_user_info.clear_out_reg") as mock_clear,
            patch("modules.save_user_info.download_alipay_qr", return_value=None),
            patch("modules.save_user_info.dispatch_cloud_notice", return_value=None),
            patch("modules.save_user_info.popup_windows_notice"),
            patch("builtins.print") as log,
        ):
            res_b, _, _ = save_user_info.save_user_info(
                user, "u1", "expired_tok", "plan1", "浙江省", "测试地址",
                refresh_auth_fn=refresh_mock,
            )
        refresh_mock.assert_called_once()
        mock_clear.assert_called()
        self.assertIs(res_b, resp_ok)
        self.assertNotIn(resp_304.text, str(log.call_args_list))
        self.assertNotIn(resp_ok.text, str(log.call_args_list))
        self.assertNotIn(resp_ticket.text, str(log.call_args_list))

    def test_proxy_retry_patch_skips_clock_save(self):
        orig_session_request = requests.Session.request
        orig_installed = gongxueyun_auto._PROXY_RETRY_INSTALLED
        try:
            fake_base_request = MagicMock(side_effect=requests.exceptions.ReadTimeout("timeout"))
            requests.Session.request = fake_base_request
            gongxueyun_auto._PROXY_RETRY_INSTALLED = False

            with patch("gongxueyun_auto.time.sleep"):
                gongxueyun_auto._install_proxy_retry_patch(max_retries=4, backoff_base=0.1)
                sess = requests.Session()
                with self.assertRaises(requests.exceptions.ReadTimeout):
                    sess.post("https://api.moguding.net:9000/attendence/clock/v6/save")
            self.assertEqual(fake_base_request.call_count, 1)
        finally:
            requests.Session.request = orig_session_request
            gongxueyun_auto._PROXY_RETRY_INSTALLED = orig_installed

    def test_schedule_sign_type_locks_cron_shift(self):
        self.assertEqual(checkin_state.resolve_schedule_sign_type("30 1 * * *", "schedule"), "START")
        self.assertEqual(checkin_state.resolve_schedule_sign_type("13 3 * * *", "schedule"), "START")
        self.assertEqual(checkin_state.resolve_schedule_sign_type("17 8 * * *", "schedule"), "END")
        self.assertEqual(checkin_state.resolve_schedule_sign_type("23 10 * * *", "schedule"), "END")
        self.assertEqual(checkin_state.resolve_schedule_sign_type("17 1 * * *", "schedule"), "")
        self.assertEqual(checkin_state.resolve_schedule_sign_type("30 1 * * *", "workflow_dispatch"), "")

    def test_send_sign_in_does_not_mutate_user_and_threading_handles_missing_keys(self):
        orig_lat, orig_lng = "30.274085", "120.155070"
        users = [{
            "phone": "13800138000",
            "password": "pwd",
            "remark": "Test",
            "province": "浙江省",
            "address": "测试地址",
            "latitude": orig_lat,
            "longitude": orig_lng,
        }]
        ok_resp = MagicMock(status_code=200, text='{"code":200,"msg":"success","data":{"createTime":"2026-12-08 09:00:00"}}')
        ok_resp.json.return_value = {"code": 200, "msg": "success", "data": {"createTime": "2026-12-08 09:00:00"}}
        os.environ["SIGN_TYPE"] = "START"
        os.environ["FORCE_CHECKIN"] = "false"
        os.environ["IS_FALLBACK_RUN"] = "false"

        with (
            patch("modules.send_sign_in.get_token", return_value={"token": "tok", "userId": "u1"}),
            patch("modules.send_sign_in.get_plan_id", return_value="plan1"),
            patch("modules.send_sign_in.check_sign", return_value=False),
            patch("modules.send_sign_in.save_user_info", return_value=(ok_resp, ok_resp.text, ok_resp)),
        ):
            res = send_sign_in_threading.send_sign_in_threading(users)

        self.assertEqual(users[0]["latitude"], orig_lat)
        self.assertEqual(users[0]["longitude"], orig_lng)
        self.assertEqual(len(res), 1)
        self.assertIn("成功", res[0])

    def test_msg_pusher_dashboard_prioritizes_failure_over_partial_success(self):
        html = msg_pusher.build_dashboard_html(
            "工学云打卡通知[1/2]",
            "[User1]成功！\n[User2]打卡失败, 错误原因: 超时",
        )
        self.assertIn("部分成功(存在异常)", html)
        self.assertNotIn(">打卡成功<", html)

    def test_holiday_filter_offline_fixed_holiday_protection(self):
        with patch("urllib.request.urlopen", side_effect=OSError("all apis down")):
            ok_ny, msg_ny = holiday_filter.check_workday_status(datetime(2027, 1, 1))
            self.assertFalse(ok_ny)
            self.assertIn("元旦", msg_ny)

            ok_nat, msg_nat = holiday_filter.check_workday_status(datetime(2026, 10, 1))
            self.assertFalse(ok_nat)
            self.assertIn("国庆节", msg_nat)

    def test_ticket_invalid_env_detection(self):
        self.assertTrue(
            save_user_info.is_ticket_invalid_env_response(
                '{"code":500,"msg":"验证环境异常，请在签到地重新验证"}'
            )
        )
        self.assertTrue(
            save_user_info.is_ticket_invalid_env_response(
                '{"code":500,"msg":"验证已失效，请重新验证"}'
            )
        )
        self.assertFalse(
            save_user_info.is_ticket_invalid_env_response('{"code":500,"msg":"人脸核验失败"}')
        )
        self.assertFalse(
            save_user_info.is_ticket_invalid_env_response(
                '{"code":200,"msg":"success","data":{"attendanceId":"abc"}}'
            )
        )

    def test_304_poll_immediately_refreshes_on_env_error_without_dead_grace(self):
        fake_clock = {"t": 1000.0}

        def fake_time():
            return fake_clock["t"]

        def fake_sleep(sec):
            fake_clock["t"] += sec

        def mk_resp(payload):
            r = MagicMock(status_code=200, text=json.dumps(payload, ensure_ascii=False))
            r.json.return_value = payload
            return r

        seen_tickets = []
        create_seq = iter([
            mk_resp({"code": 200, "msg": "success", "data": {"outRegisterNo": "T1", "registerUrl": "alipays://t1"}}),
            mk_resp({"code": 200, "msg": "success", "data": {"outRegisterNo": "T2", "registerUrl": "alipays://t2"}}),
        ])

        def fake_post(self_sess, url, **kwargs):
            if "createAxdjk" in url:
                return next(create_seq)
            ticket = (kwargs.get("json") or {}).get("outRegisterNo")
            seen_tickets.append(ticket)
            if ticket is None:
                return mk_resp({"code": 200, "msg": "304", "data": "风险操作"})
            if ticket == "T1":
                if fake_clock["t"] < 1020.0:
                    return mk_resp({"code": 500, "msg": "人脸核验失败"})
                return mk_resp({"code": 500, "msg": "验证环境异常，请在签到地重新验证"})
            if ticket == "T2":
                return mk_resp({"code": 200, "msg": "success", "data": {"attendanceId": "ok-env-refresh"}})
            return mk_resp({"code": 500, "msg": "unexpected"})

        notices = []

        def fake_notice(
            out_no,
            reg_url,
            sign_type="打卡",
            is_refresh=False,
            refresh_reason="",
            account_label="",
            push_key_override=None,
        ):
            notices.append((out_no, is_refresh, refresh_reason))
            return None

        user = {"city": "杭州市", "area": "西湖区", "desc": "测试"}
        with (
            patch.object(save_user_info.requests.Session, "post", fake_post),
            patch("modules.save_user_info.time.time", side_effect=fake_time),
            patch("modules.save_user_info.time.sleep", side_effect=fake_sleep),
            patch("modules.save_user_info.dispatch_cloud_notice", side_effect=fake_notice),
            patch("modules.save_user_info.download_alipay_qr", return_value=None),
            patch("modules.save_user_info.popup_windows_notice"),
            patch("modules.save_user_info.persist_out_reg"),
            patch("modules.save_user_info.clear_out_reg"),
            patch("modules.save_user_info.get_saved_out_reg", return_value=""),
        ):
            _, text, _ = save_user_info.save_user_info(
                user, "u1", "tok", "p1", "浙江省", "测试地址", signType="END"
            )

        self.assertTrue(save_user_info.is_clock_save_success(text))
        # 验证在远小于 280s（约 32s）时就立即完成了换单并打卡成功
        self.assertLess(fake_clock["t"] - 1000.0, 100.0)
        self.assertEqual(len(notices), 2)
        self.assertEqual(notices[1][0], "T2")
        self.assertTrue(notices[1][1])
        self.assertIn("验证环境异常", notices[1][2])
        # T1 因环境异常作废后不应再进入宽限期被轮询
        t2_idx = seen_tickets.index("T2")
        self.assertNotIn("T1", seen_tickets[t2_idx:])

    def test_304_poll_grace_window_accepts_previous_ticket_after_refresh(self):
        fake_clock = {"t": 2000.0}

        def fake_time():
            return fake_clock["t"]

        def fake_sleep(sec):
            # 第 1 次 sleep 直接推进到满 280s 触发定时续期，后续每次推进 8s
            if fake_clock["t"] < 2285.0:
                fake_clock["t"] += 285.0
            else:
                fake_clock["t"] += sec

        def mk_resp(payload):
            r = MagicMock(status_code=200, text=json.dumps(payload, ensure_ascii=False))
            r.json.return_value = payload
            return r

        create_seq = iter([
            mk_resp({"code": 200, "msg": "success", "data": {"outRegisterNo": "OLD_1", "registerUrl": "alipays://old1"}}),
            mk_resp({"code": 200, "msg": "success", "data": {"outRegisterNo": "NEW_2", "registerUrl": "alipays://new2"}}),
        ])
        old_calls = {"n": 0}

        def fake_post(self_sess, url, **kwargs):
            if "createAxdjk" in url:
                return next(create_seq)
            ticket = (kwargs.get("json") or {}).get("outRegisterNo")
            if ticket is None:
                return mk_resp({"code": 200, "msg": "304", "data": "风险操作"})
            if ticket == "OLD_1":
                old_calls["n"] += 1
                if old_calls["n"] == 1:
                    return mk_resp({"code": 500, "msg": "人脸核验失败"})
                # 续期后用户在宽限期内完成了旧单号刷脸
                return mk_resp({"code": 200, "msg": "success", "data": {"attendanceId": "ok-via-grace"}})
            if ticket == "NEW_2":
                return mk_resp({"code": 500, "msg": "人脸核验失败"})
            return mk_resp({"code": 500, "msg": "unexpected"})

        user = {"city": "杭州市", "area": "西湖区", "desc": "测试"}
        with (
            patch.object(save_user_info.requests.Session, "post", fake_post),
            patch("modules.save_user_info.time.time", side_effect=fake_time),
            patch("modules.save_user_info.time.sleep", side_effect=fake_sleep),
            patch("modules.save_user_info.dispatch_cloud_notice", return_value=None),
            patch("modules.save_user_info.download_alipay_qr", return_value=None),
            patch("modules.save_user_info.popup_windows_notice"),
            patch("modules.save_user_info.persist_out_reg"),
            patch("modules.save_user_info.clear_out_reg"),
            patch("modules.save_user_info.get_saved_out_reg", return_value=""),
        ):
            _, text, _ = save_user_info.save_user_info(
                user, "u1", "tok", "p1", "浙江省", "测试地址", signType="END"
            )

        self.assertTrue(save_user_info.is_clock_save_success(text))
        self.assertIn("ok-via-grace", text)
        self.assertEqual(old_calls["n"], 2)

if __name__ == "__main__":
    unittest.main()
