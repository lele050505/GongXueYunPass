import io
import json
import os
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import compat_adapter
import gongxueyun_auto
from modules import (
    account_config,
    checkin_state,
    load_config,
    msg_pusher,
    save_user_info,
    send_sign_in,
    send_sign_in_threading,
)


def _mk_user(
    phone="13800138001",
    remark="同学A",
    password="secret_pwd_a",
    push_key="pk_secret_a",
    enable=True,
    report_enabled=True,
    lon="120.155070",
    lat="30.274085",
):
    return {
        "remark": remark,
        "phone": phone,
        "password": password,
        "province": "浙江省",
        "city": "杭州市",
        "area": "西湖区",
        "address": "浙江省杭州市西湖区测试园",
        "longitude": lon,
        "latitude": lat,
        "randomLocation": True,
        "enable": enable,
        "reportEnabled": report_enabled,
        "desc": "测试打卡",
        "pushKey": push_key,
    }


class TestMultiAccountUpgrade(unittest.TestCase):
    def setUp(self):
        self.orig_env = os.environ.copy()
        for key in (
            "USERS_JSON",
            "USER",
            "PHONE",
            "PASSWORD",
            "PROVINCE",
            "CITY",
            "AREA",
            "ADDRESS",
            "LONGITUDE",
            "LATITUDE",
            "DESCRIPTION",
            "PUSHPLUS_TOKEN",
            "SECRET",
            "SENDKEY",
            "IS_FALLBACK_RUN",
            "PENDING_ACCOUNTS",
            "SIGN_TYPE",
            "FORCE_CHECKIN",
            "MAX_WORKERS",
            "ACCOUNT_STAGGER_MIN",
            "ACCOUNT_STAGGER_MAX",
            "ACCOUNT_STAGGER_SECONDS",
            "REPORT_ENABLED",
            "GITHUB_ACTIONS",
            "GITHUB_OUTPUT",
            "CHECKIN_STATE_FILE",
            "PROXY_URL",
            "PROXY_API_URL",
        ):
            os.environ.pop(key, None)
        save_user_info.clear_all_auth_infos()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_env)
        save_user_info.clear_all_auth_infos()

    def test_config_priority_users_json_over_user_and_phone_and_single_dict(self):
        u_json = [_mk_user(phone="13800138001", remark="来自USERS_JSON")]
        u_user = _mk_user(phone="13800138002", remark="来自USER单对象")

        os.environ["USERS_JSON"] = json.dumps(u_json, ensure_ascii=False)
        os.environ["USER"] = json.dumps(u_user, ensure_ascii=False)
        os.environ["PHONE"] = "13800138003"
        os.environ["PASSWORD"] = "legacy_pwd"
        os.environ["PROVINCE"] = "浙江省"
        os.environ["ADDRESS"] = "旧地址"
        os.environ["LONGITUDE"] = "120.1"
        os.environ["LATITUDE"] = "30.2"

        res1 = compat_adapter.ensure_user_env(config_path="__nonexistent__.json")
        self.assertEqual(len(res1), 1)
        self.assertEqual(res1[0]["phone"], "13800138001")
        self.assertEqual(res1[0]["remark"], "来自USERS_JSON")

        # 去掉 USERS_JSON 后命中 USER（单 dict 也能正确解析）
        os.environ.pop("USERS_JSON", None)
        res2 = compat_adapter.ensure_user_env(config_path="__nonexistent__.json")
        self.assertEqual(len(res2), 1)
        self.assertEqual(res2[0]["phone"], "13800138002")
        self.assertEqual(res2[0]["remark"], "来自USER单对象")

        # 再去掉 USER 后命中 legacy PHONE 单账户
        os.environ.pop("USER", None)
        res3 = compat_adapter.ensure_user_env(config_path="__nonexistent__.json")
        self.assertEqual(len(res3), 1)
        self.assertEqual(res3[0]["phone"], "13800138003")

    def test_config_parse_error_fails_fast_without_falling_back_to_phone(self):
        os.environ["PHONE"] = "13800138009"
        os.environ["PASSWORD"] = "legacy_pwd"
        os.environ["PROVINCE"] = "浙江省"
        os.environ["ADDRESS"] = "旧地址"
        os.environ["LONGITUDE"] = "120.1"
        os.environ["LATITUDE"] = "30.2"

        # USERS_JSON 非法 JSON 必须明确报错，绝不静默退回 PHONE
        os.environ["USERS_JSON"] = "{broken_json"
        with self.assertRaises(compat_adapter.ConfigError):
            compat_adapter.ensure_user_env(config_path="__nonexistent__.json")

        # USERS_JSON 为空数组也必须报错
        os.environ["USERS_JSON"] = "[]"
        with self.assertRaises(compat_adapter.ConfigError):
            compat_adapter.ensure_user_env(config_path="__nonexistent__.json")

        # USER 非法 JSON 同样必须报错，且 run_task 会发告警并抛出异常
        os.environ.pop("USERS_JSON", None)
        os.environ["USER"] = "[bad"
        with (
            patch("modules.holiday_filter.check_workday_status", return_value=(True, "工作日")),
            patch("gongxueyun_auto.setup_proxy"),
            patch("gongxueyun_auto.compat_adapter.notify_all") as mock_notify,
            patch("gongxueyun_auto.send_email") as mock_email,
        ):
            with self.assertRaises(compat_adapter.ConfigError):
                gongxueyun_auto.run_task(mode="clock")
        mock_notify.assert_called_once()
        mock_email.assert_called_once()

    def test_per_account_validation_duplicate_and_all_bad_failure(self):
        mixed = [
            _mk_user(phone="13800138001", remark="正常A"),
            _mk_user(phone="13800138001", remark="重复A"),  # 重复 phone
            _mk_user(phone="13800138002", remark="缺密码", password=""),  # 缺必填
            _mk_user(phone="13800138003", remark="坏坐标", lon="999", lat="30.2"),  # 坐标非法
            _mk_user(phone="13800138004", remark="已禁用", enable=False),  # 禁用跳过
            _mk_user(phone="13800138005", remark="正常B"),
        ]
        os.environ["USERS_JSON"] = json.dumps(mixed, ensure_ascii=False)
        loaded = compat_adapter.load_users_with_validation(config_path="__nonexistent__.json")

        self.assertEqual([u["phone"] for u in loaded["valid"]], ["13800138001", "13800138005"])
        self.assertEqual([u["phone"] for u in loaded["disabled"]], ["13800138004"])
        self.assertEqual(len(loaded["invalid"]), 3)
        reasons = " | ".join(b["reason"] for b in loaded["invalid"])
        self.assertIn("重复手机号", reasons)
        self.assertIn("缺少必填字段", reasons)
        self.assertIn("经纬度", reasons)
        # 脱敏检查：invalid 列表不出现明文手机号
        invalid_dump = json.dumps(loaded["invalid"], ensure_ascii=False)
        self.assertNotIn("13800138001", invalid_dump)
        self.assertNotIn("13800138002", invalid_dump)
        self.assertNotIn("13800138003", invalid_dump)

        # 全部启用账号都坏 -> 整体抛 ConfigError
        all_bad = [
            _mk_user(phone="13800138010", password=""),
            _mk_user(phone="13800138011", lon="invalid"),
        ]
        os.environ["USERS_JSON"] = json.dumps(all_bad, ensure_ascii=False)
        with self.assertRaises(compat_adapter.ConfigError):
            compat_adapter.load_users_with_validation(config_path="__nonexistent__.json")

    def test_phone_and_secret_masking_in_logs_outcomes_state_and_summary(self):
        u = _mk_user(
            phone="13812345678",
            remark="王同学",
            password="MySuperSecretPassword99",
            push_key="PushKeySecretTokenXYZ",
        )
        os.environ["SIGN_TYPE"] = "START"
        os.environ["ACCOUNT_STAGGER_MAX"] = "0"
        ok_resp = MagicMock(status_code=200, text='{"code":200,"msg":"success","data":{"attendanceId":"att999"}}')
        ok_resp.json.return_value = {"code": 200, "msg": "success", "data": {"attendanceId": "att999"}}

        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as tmpdir:
            sf = os.path.join(tmpdir, "checkin_state.json")
            os.environ["CHECKIN_STATE_FILE"] = sf
            with (
                redirect_stdout(buf),
                patch("modules.send_sign_in.get_token", return_value={"token": "AuthTokSecret777", "userId": "u1"}),
                patch("modules.send_sign_in.get_plan_id", return_value="plan1"),
                patch("modules.send_sign_in.check_sign", return_value=False),
                patch("modules.send_sign_in.save_user_info", return_value=(ok_resp, ok_resp.text, ok_resp)),
                patch("modules.send_sign_in_threading.push_to_pushplus") as mock_pp,
            ):
                results = send_sign_in_threading.send_sign_in_threading([u])
                gongxueyun_auto._persist_checkin_state_and_check_skip([u], all_enabled_users=[u])

            with open(sf, "r", encoding="utf-8") as f:
                state_text = f.read()
            _, summary = gongxueyun_auto.format_summary_text(
                mode="clock",
                outcomes=list(send_sign_in.global_sign_outcomes),
                report_res={"status": "skipped", "message": "Clock only"},
            )

        log_text = buf.getvalue()
        push_content = mock_pp.call_args.args[2]
        combined = "\n".join([log_text, "".join(results), state_text, summary, push_content])

        self.assertIn("138****5678", "".join(results))
        self.assertIn("138****5678", summary)
        for secret_val in ("13812345678", "MySuperSecretPassword99", "PushKeySecretTokenXYZ", "AuthTokSecret777"):
            self.assertNotIn(secret_val, combined)

    def test_checkin_state_v1_to_v2_compat_and_multi_account_isolation(self):
        now = datetime(2026, 12, 13, 11, 13, tzinfo=checkin_state.SHANGHAI_TZ)
        today_key = "2026-12-13"
        h_a = checkin_state.get_account_hash("13800138001")
        h_b = checkin_state.get_account_hash("13800138002")

        with tempfile.TemporaryDirectory() as tmpdir:
            sf = os.path.join(tmpdir, "checkin_state.json")
            # 写入 v1 旧格式（仅全局 ok=True，无 accounts）
            v1_data = {
                "version": 1,
                "days": {
                    "2026-12-01": {"START": {"ok": True, "at": "2026-12-01 09:20:00", "detail": "旧记录"}},
                    today_key: {"START": {"ok": True, "at": "2026-12-13 09:20:00", "detail": "旧单账号完成"}},
                },
                "reports": {},
            }
            with open(sf, "w", encoding="utf-8") as f:
                json.dump(v1_data, f)

            # 单账号下，v1 旧全局 ok 兼容跳过
            gate_single = checkin_state.evaluate_fallback_gate(
                "13 3 * * *", "schedule", now=now, state_file=sf, account_hashes=[h_a]
            )
            self.assertFalse(gate_single["should_run"])

            # 多账号（新增账号 B）下，v1 旧全局 ok 绝不能误跳过新加账号
            gate_multi = checkin_state.evaluate_fallback_gate(
                "13 3 * * *", "schedule", now=now, state_file=sf, account_hashes=[h_a, h_b]
            )
            self.assertTrue(gate_multi["should_run"])
            self.assertEqual(set(gate_multi["pending_hashes"]), {h_a, h_b})

            # 写入 v2 按账号记录（A 成功、B 失败），并顺带验证 7 天清理与单账号成功防覆盖
            checkin_state.record_batch_checkin_results(
                "START",
                [
                    {"account_hash": h_a, "ok": True, "status": "success", "detail": "A成功"},
                    {"account_hash": h_b, "ok": False, "status": "failed", "detail": "B超时"},
                ],
                run_id="r1",
                now=now,
                state_file=sf,
                expected_hashes=[h_a, h_b],
            )
            # A 再次写入失败不能覆盖其已成功态
            checkin_state.record_account_checkin_result(
                "13800138001", "START", ok=False, status="failed", detail="误覆盖", now=now, state_file=sf
            )

            loaded = checkin_state.load_checkin_state(state_file=sf)
            self.assertEqual(loaded["version"], 2)
            self.assertNotIn("2026-12-01", loaded["days"])
            self.assertFalse(loaded["days"][today_key]["START"]["ok"])
            self.assertTrue(loaded["days"][today_key]["START"]["accounts"][h_a]["ok"])
            self.assertEqual(loaded["days"][today_key]["START"]["accounts"][h_a]["detail"], "A成功")
            self.assertFalse(loaded["days"][today_key]["START"]["accounts"][h_b]["ok"])

            # 兜底门禁此时只返回未成功的 B
            gate_partial = checkin_state.evaluate_fallback_gate(
                "13 3 * * *", "schedule", now=now, state_file=sf, account_hashes=[h_a, h_b]
            )
            self.assertTrue(gate_partial["should_run"])
            self.assertEqual(gate_partial["pending_hashes"], [h_b])
            self.assertEqual(gate_partial["completed_hashes"], [h_a])

    def test_fallback_runtime_only_retries_failed_account_and_skips_completed(self):
        u_a = _mk_user(phone="13800138001", remark="成功A", push_key="pk_a")
        u_b = _mk_user(phone="13800138002", remark="失败B", push_key="pk_b")
        h_a = checkin_state.get_account_hash("13800138001")
        h_b = checkin_state.get_account_hash("13800138002")

        os.environ["USERS_JSON"] = json.dumps([u_a, u_b], ensure_ascii=False)
        os.environ["IS_FALLBACK_RUN"] = "true"
        os.environ["SIGN_TYPE"] = "START"
        os.environ["ACCOUNT_STAGGER_MAX"] = "0"

        with tempfile.TemporaryDirectory() as tmpdir:
            sf = os.path.join(tmpdir, "checkin_state.json")
            gh_out = os.path.join(tmpdir, "gh_output.txt")
            os.environ["CHECKIN_STATE_FILE"] = sf
            os.environ["GITHUB_OUTPUT"] = gh_out

            # 主打卡后状态：A 已成功，B 失败
            checkin_state.record_batch_checkin_results(
                "START",
                [
                    {"account_hash": h_a, "ok": True, "status": "success", "detail": "A主打卡成功"},
                    {"account_hash": h_b, "ok": False, "status": "failed", "detail": "B主打卡超时"},
                ],
                state_file=sf,
                expected_hashes=[h_a, h_b],
            )

            # 1) 验证 CLI 门禁输出仅含 B 的哈希，且绝不输出明文手机号（固定在上班兜底合法窗口 11:13）
            cli_buf = io.StringIO()
            fixed_morning = datetime(2026, 12, 14, 11, 13, tzinfo=checkin_state.SHANGHAI_TZ)
            checkin_state.record_batch_checkin_results(
                "START",
                [
                    {"account_hash": h_a, "ok": True, "status": "success", "detail": "A主打卡成功"},
                    {"account_hash": h_b, "ok": False, "status": "failed", "detail": "B主打卡超时"},
                ],
                now=fixed_morning,
                state_file=sf,
                expected_hashes=[h_a, h_b],
            )
            with (
                redirect_stdout(cli_buf),
                patch("modules.checkin_state._now_shanghai", return_value=fixed_morning),
                patch("sys.argv", ["checkin_state", "check", "--schedule", "13 3 * * *", "--event", "schedule", "--state-file", sf]),
            ):
                checkin_state.main()
            with open(gh_out, "r", encoding="utf-8") as f:
                out_txt = f.read()
            self.assertIn("should_run=true", out_txt)
            self.assertIn(f"pending_accounts={h_b}", out_txt)
            self.assertNotIn("13800138001", cli_buf.getvalue() + out_txt)
            self.assertNotIn("13800138002", cli_buf.getvalue() + out_txt)

            # 2) 运行兜底主流程，验证仅对 B 打卡、推送、提交周月报；A 完全不重跑
            os.environ["PENDING_ACCOUNTS"] = h_b
            clocked_phones = []
            reported_phones = []
            pushed_keys = []

            ok_resp = MagicMock(status_code=200, text='{"code":200,"msg":"success","data":{"attendanceId":"att_b"}}')
            ok_resp.json.return_value = {"code": 200, "msg": "success", "data": {"attendanceId": "att_b"}}

            def fake_get_token(u, force_refresh=False):
                clocked_phones.append(u["phone"])
                return {"token": f"tok_{u['phone']}", "userId": f"uid_{u['phone']}"}

            def fake_reports(target_users):
                reported_phones.extend(u["phone"] for u in target_users)
                return {"status": "success", "message": "B周月报完成"}

            def fake_pp(users_group, title, content, token, sign_type="打卡"):
                pushed_keys.append(token)

            with (
                patch("modules.holiday_filter.check_workday_status", return_value=(True, "工作日")),
                patch("gongxueyun_auto.setup_proxy"),
                patch("modules.send_sign_in.get_token", side_effect=fake_get_token),
                patch("modules.send_sign_in.get_plan_id", return_value="plan_b"),
                patch("modules.send_sign_in.check_sign", return_value=False),
                patch("modules.send_sign_in.save_user_info", return_value=(ok_resp, ok_resp.text, ok_resp)),
                patch("modules.send_sign_in_threading.push_to_pushplus", side_effect=fake_pp),
                patch("gongxueyun_auto.submit_reports", side_effect=fake_reports),
                patch("gongxueyun_auto.compat_adapter.notify_all"),
                patch("gongxueyun_auto.send_email"),
                patch("modules.clean_issues.clean_old_issues"),
            ):
                gongxueyun_auto.run_task(mode="auto")

            self.assertEqual(clocked_phones, ["13800138002"])
            self.assertEqual(reported_phones, ["13800138002"])
            self.assertEqual(pushed_keys, ["pk_b"])

            # 3) B 补打成功后，再次走门禁全部成功 -> 秒跳过
            gate_after = checkin_state.evaluate_fallback_gate(
                "13 3 * * *", "schedule", now=datetime.now(checkin_state.SHANGHAI_TZ).replace(hour=11, minute=15), state_file=sf, account_hashes=[h_a, h_b]
            )
            self.assertFalse(gate_after["should_run"])
            self.assertEqual(gate_after["pending_hashes"], [])

    def test_concurrency_cap_stagger_and_single_account_exception_isolation(self):
        users = [_mk_user(phone=f"1380013800{i}", remark=f"U{i}", push_key="") for i in range(1, 6)]
        os.environ["MAX_WORKERS"] = "2"
        os.environ["ACCOUNT_STAGGER_MIN"] = "2"
        os.environ["ACCOUNT_STAGGER_MAX"] = "4"
        os.environ["SIGN_TYPE"] = "START"

        lock = threading.Lock()
        active = {"cur": 0, "peak": 0}
        sleep_calls = []
        real_sleep = time.sleep

        def fake_send_sign_in(user, timeout=10):
            with lock:
                active["cur"] += 1
                if active["cur"] > active["peak"]:
                    active["peak"] = active["cur"]
            try:
                real_sleep(0.03)
                if user["phone"] == "13800138002":
                    raise RuntimeError("模拟单账号未捕获崩溃")
                send_sign_in._record_outcome(
                    f"[{user['remark']}/***]成功\n",
                    "START",
                    "success",
                    "打卡成功",
                    account_hash=checkin_state.get_account_hash(user["phone"]),
                    label=checkin_state.format_account_label(user["remark"], user["phone"]),
                    remark=user["remark"],
                    push_key="",
                )
            finally:
                with lock:
                    active["cur"] -= 1

        with (
            patch("modules.send_sign_in_threading.send_sign_in", side_effect=fake_send_sign_in),
            patch("modules.send_sign_in_threading.time.sleep", side_effect=lambda s: sleep_calls.append(s)),
        ):
            send_sign_in_threading.send_sign_in_threading(users)

        # 并发峰值受 MAX_WORKERS=2 严格封顶
        self.assertLessEqual(active["peak"], 2)
        self.assertGreaterEqual(active["peak"], 1)
        # 5 个账号产生 4 次错峰 sleep，且都在 [2, 4] 范围内
        self.assertEqual(len(sleep_calls), 4)
        for s in sleep_calls:
            self.assertGreaterEqual(s, 2.0)
            self.assertLessEqual(s, 4.0)
        # 单账号崩溃被隔离：4 个成功、1 个失败，全部 5 个均有结果
        statuses = [o["status"] for o in send_sign_in.global_sign_outcomes]
        self.assertEqual(statuses.count("success"), 4)
        self.assertEqual(statuses.count("failed"), 1)

        # 关闭错峰（ACCOUNT_STAGGER_MAX=0）时不再 sleep
        sleep_calls.clear()
        os.environ["ACCOUNT_STAGGER_MAX"] = "0"
        with (
            patch("modules.send_sign_in_threading.send_sign_in", side_effect=fake_send_sign_in),
            patch("modules.send_sign_in_threading.time.sleep", side_effect=lambda s: sleep_calls.append(s)),
        ):
            send_sign_in_threading.send_sign_in_threading(users[:3])
        self.assertEqual(sleep_calls, [])

    def test_multi_account_304_attribution_and_no_overwrite(self):
        u_a = _mk_user(phone="13800138001", remark="甲方", push_key="pk_a")
        u_b = _mk_user(phone="13800138002", remark="乙方", push_key="pk_b")

        # 确认 out_register_no 路径按账号严格隔离
        path_a = save_user_info._resolve_out_reg_path(u_a)
        path_b = save_user_info._resolve_out_reg_path(u_b)
        self.assertNotEqual(path_a, path_b)

        def mk_resp(payload):
            r = MagicMock(status_code=200, text=json.dumps(payload, ensure_ascii=False))
            r.json.return_value = payload
            return r

        def run_304_timeout_for(user, ticket_no, reg_url):
            clock = {"t": 0.0}

            def fake_time():
                return clock["t"]

            def fake_sleep(sec):
                # 直接推进到超时，保持 304 未完成态以验证多账号 304 信息留存与互不覆盖
                clock["t"] += 2000.0

            def fake_post(self_sess, url, **kwargs):
                if "createAxdjk" in url:
                    return mk_resp({"code": 200, "msg": "success", "data": {"outRegisterNo": ticket_no, "registerUrl": reg_url}})
                return mk_resp({"code": 200, "msg": "304", "data": "需要验证"})

            captured_notices = []

            def fake_notice(out_no, url_val, sign_type="打卡", is_refresh=False, refresh_reason="", account_label="", push_key_override=""):
                captured_notices.append((out_no, account_label, push_key_override))
                return None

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
                save_user_info.save_user_info(user, "uid", "tok", "plan", "浙江省", "地址", signType="END")
            return captured_notices

        notices_a = run_304_timeout_for(u_a, "TICKET_A", "alipays://verify_a")
        notices_b = run_304_timeout_for(u_b, "TICKET_B", "alipays://verify_b")

        self.assertEqual(notices_a[0], ("TICKET_A", "[甲方/138****8001]", "pk_a"))
        self.assertEqual(notices_b[0], ("TICKET_B", "[乙方/138****8002]", "pk_b"))

        all_auth = save_user_info.get_all_auth_infos()
        self.assertEqual(len(all_auth), 2)
        tickets = {item["account_label"]: item["outRegisterNo"] for item in all_auth}
        self.assertEqual(tickets["[甲方/138****8001]"], "TICKET_A")
        self.assertEqual(tickets["[乙方/138****8002]"], "TICKET_B")

        tag, summary = gongxueyun_auto.format_summary_text(
            mode="clock", outcomes=[], report_res={}, auth_infos=all_auth
        )
        self.assertEqual(tag, "需安全验证")
        self.assertIn("[甲方/138****8001]", summary)
        self.assertIn("[乙方/138****8002]", summary)
        self.assertIn("TICKET_A", summary)
        self.assertIn("TICKET_B", summary)
        self.assertNotIn("13800138001", summary)
        self.assertNotIn("13800138002", summary)

    def test_pushplus_grouping_partial_success_and_readable_email_summary(self):
        u_a = _mk_user(phone="13800138001", remark="甲", push_key="pk_group1")
        u_b = _mk_user(phone="13800138002", remark="乙", push_key="pk_group1")
        u_c = _mk_user(phone="13800138003", remark="丙", push_key="pk_group2")
        bad_d = {"label": "[丁/138****8004]", "pushKey": "pk_group2", "reason": "缺少必填字段: password"}

        os.environ["ACCOUNT_STAGGER_MAX"] = "0"
        os.environ["SIGN_TYPE"] = "START"

        def fake_send(user, timeout=10):
            label = checkin_state.format_account_label(user["remark"], user["phone"])
            h = checkin_state.get_account_hash(user["phone"])
            if user["phone"] == "13800138002":
                send_sign_in._record_outcome(
                    f"{label}打卡失败, 错误原因: 网络超时\n",
                    "START", "failed", "网络超时",
                    account_hash=h, label=label, remark=user["remark"], push_key=user["pushKey"],
                )
            else:
                send_sign_in._record_outcome(
                    f"{label}工学云上班打卡成功！\n",
                    "START", "success", "工学云上班打卡成功！",
                    account_hash=h, label=label, remark=user["remark"], push_key=user["pushKey"],
                )

        pushed = {}

        def fake_pp(users_group, title, content, token, sign_type="打卡"):
            pushed[token] = (title, content, msg_pusher.build_dashboard_html(title, content))

        with (
            patch("modules.send_sign_in_threading.send_sign_in", side_effect=fake_send),
            patch("modules.send_sign_in_threading.push_to_pushplus", side_effect=fake_pp),
        ):
            send_sign_in_threading.send_sign_in_threading([u_a, u_b, u_c], invalid_users=[bad_d])

        self.assertEqual(set(pushed.keys()), {"pk_group1", "pk_group2"})
        # pk_group1: 甲成功 + 乙失败 -> 部分成功
        self.assertIn("1/2", pushed["pk_group1"][0])
        self.assertIn("部分成功", pushed["pk_group1"][0])
        self.assertIn("部分成功(存在异常)", pushed["pk_group1"][2])
        # pk_group2: 丙成功 + 丁配置无效 -> 部分成功
        self.assertIn("1/2", pushed["pk_group2"][0])
        self.assertIn("配置无效", pushed["pk_group2"][1])
        self.assertIn("部分成功(存在异常)", pushed["pk_group2"][2])

        # 验证可读邮件/Server酱汇总（不 dump 原始 JSON）
        tag, body = gongxueyun_auto.format_summary_text(
            mode="auto",
            outcomes=list(send_sign_in.global_sign_outcomes),
            report_res={
                "status": "partial_success",
                "details": [
                    {"user": "[甲/138****8001]", "status": "success", "message": "已提交第22周"},
                    {"user": "[丙/138****8003]", "status": "skipped", "message": "已关闭周月报(reportEnabled=false)"},
                ],
            },
            invalid_users=[bad_d],
        )
        self.assertEqual(tag, "部分成功")
        self.assertIn("【打卡明细】", body)
        self.assertIn("【配置异常账号（已跳过）】", body)
        self.assertIn("【周月报明细】", body)
        self.assertNotIn('{"status":', body)

    def test_reports_per_account_switch_error_isolation_and_ledger_isolation(self):
        u_a = _mk_user(phone="13800138001", remark="开报告A", report_enabled=True)
        u_b = _mk_user(phone="13800138002", remark="关报告B", report_enabled=False)
        u_c = _mk_user(phone="13800138003", remark="异常C", report_enabled=True)

        login_phones = []

        def fake_get_token(u, force_refresh=False):
            login_phones.append(u["phone"])
            if u["phone"] == "13800138003":
                raise RuntimeError("C账号网络超时")
            return {"token": "tok_a", "userId": "uid_a"}

        with (
            patch("modules.get_login_token.get_token", side_effect=fake_get_token),
            patch("modules.report_manager.auto_manage_reports", return_value={"status": "success", "message": "全部最新"}),
        ):
            res = gongxueyun_auto.submit_reports([u_a, u_b, u_c])

        # B 关闭了 reportEnabled，绝不应触发登录
        self.assertEqual(login_phones, ["13800138001", "13800138003"])
        self.assertEqual(res["status"], "partial_success")
        statuses = {d["user"]: d["status"] for d in res["details"]}
        self.assertEqual(statuses["[开报告A/138****8001]"], "success")
        self.assertEqual(statuses["[关报告B/138****8002]"], "skipped")
        self.assertEqual(statuses["[异常C/138****8003]"], "error")

        # 验证本地报告幂等账本按账号严格隔离
        with tempfile.TemporaryDirectory() as tmpdir:
            sf = os.path.join(tmpdir, "checkin_state.json")
            checkin_state.record_report_submitted("13800138001", "week", "2026-W50", "第22周", state_file=sf)
            self.assertTrue(checkin_state.is_report_submitted("13800138001", "week", "2026-W50", state_file=sf))
            self.assertFalse(checkin_state.is_report_submitted("13800138002", "week", "2026-W50", state_file=sf))

    def test_clock_yml_preserves_crons_and_injects_multi_account_secrets(self):
        base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        wf_path = os.path.join(base_dir, ".github", "workflows", "clock.yml")
        with open(wf_path, "r", encoding="utf-8") as f:
            txt = f.read()
        for expected in (
            'cron: "30 1 * * *"',
            'cron: "13 3 * * *"',
            'cron: "17 8 * * *"',
            'cron: "23 10 * * *"',
            "USERS_JSON: ${{ secrets.USERS_JSON }}",
            "USER: ${{ secrets.USER }}",
            "PENDING_ACCOUNTS: ${{ steps.fallback_gate.outputs.pending_accounts }}",
            "MAX_WORKERS: ${{ vars.MAX_WORKERS || secrets.MAX_WORKERS }}",
            "ACCOUNT_STAGGER_MIN: ${{ vars.ACCOUNT_STAGGER_MIN || secrets.ACCOUNT_STAGGER_MIN }}",
            "ACCOUNT_STAGGER_MAX: ${{ vars.ACCOUNT_STAGGER_MAX || secrets.ACCOUNT_STAGGER_MAX }}",
            "REPORT_ENABLED: ${{ vars.REPORT_ENABLED || secrets.REPORT_ENABLED }}",
            "PHONE: ${{ secrets.PHONE }}",
        ):
            self.assertIn(expected, txt)
        self.assertNotIn('cron: "17 1 * * *"', txt)

    def test_run_task_does_not_retry_on_internal_typeerror(self):
        """P1-1: send_sign_in_threading 内部抛真实 TypeError 时绝不捕获重跑，只调用一次"""
        u = _mk_user(phone="13800138001", remark="A")
        os.environ["USERS_JSON"] = json.dumps([u], ensure_ascii=False)
        with (
            patch("modules.holiday_filter.check_workday_status", return_value=(True, "工作日")),
            patch("gongxueyun_auto.setup_proxy"),
            patch("gongxueyun_auto.send_sign_in_threading", side_effect=TypeError("internal bug")) as mock_thread,
        ):
            with self.assertRaises(TypeError):
                gongxueyun_auto.run_task(mode="clock")
        self.assertEqual(mock_thread.call_count, 1)

    def test_worker_exception_after_success_keeps_single_outcome(self):
        """P1-2: send_sign_in 已记录 success 后再抛异常，最终只保留 1 条 success 不重复记账"""
        u = _mk_user(phone="13800138001", remark="甲", push_key="pk1")
        h = account_config.get_account_hash(u["phone"])
        label = account_config.format_account_label(u["remark"], u["phone"])
        os.environ["ACCOUNT_STAGGER_MAX"] = "0"
        os.environ["SIGN_TYPE"] = "START"

        def fake_send_then_crash(user, timeout=10):
            send_sign_in._record_outcome(
                f"{label}工学云上班打卡成功！\n",
                "START", "success", "工学云上班打卡成功！",
                account_hash=h, label=label, remark=u["remark"], push_key="pk1",
            )
            raise RuntimeError("尾部清理异常")

        with (
            patch("modules.send_sign_in_threading.send_sign_in", side_effect=fake_send_then_crash),
            patch("modules.send_sign_in_threading.push_to_pushplus") as mock_pp,
        ):
            send_sign_in_threading.send_sign_in_threading([u])

        self.assertEqual(len(send_sign_in.global_sign_outcomes), 1)
        self.assertEqual(send_sign_in.global_sign_outcomes[0]["status"], "success")
        self.assertIn("1/1", mock_pp.call_args.args[1])

    def test_single_source_of_truth_gate_and_load_config_consistency(self):
        """P1-3: gate 只把校验通过的启用账号算进 pending，坏账号单独计数；load_config 解析失败抛 ConfigError"""
        good = _mk_user(phone="13800138001", remark="正常")
        bad_no_pwd = _mk_user(phone="13800138002", remark="缺密码", password="")
        bad_enable = dict(_mk_user(phone="13800138003", remark="坏enable"), enable="not_a_bool")
        os.environ["USERS_JSON"] = json.dumps([good, bad_no_pwd, bad_enable], ensure_ascii=False)

        hashes, err, invalid_cnt = checkin_state.extract_enabled_account_hashes_from_env(config_path="__none__.json")
        self.assertEqual(err, "")
        self.assertEqual(hashes, [account_config.get_account_hash("13800138001")])
        self.assertEqual(invalid_cnt, 2)

        # load_config 遇到坏 USERS_JSON 必须抛 ConfigError，不许静默返回 {}
        os.environ["USERS_JSON"] = "{invalid_json"
        with patch.object(load_config, "config_path", "__none__.json"):
            with self.assertRaises(account_config.ConfigError):
                load_config.load_config()

    def test_phone_normalization_and_plus86_dedup(self):
        """P1-4: 手机号归一化去除空格/连字符/+86/86 前缀，并据此去重、算 hash 与登录"""
        self.assertEqual(account_config.normalize_phone("+86 138-0013-8001"), "13800138001")
        self.assertEqual(account_config.normalize_phone("8613800138001"), "13800138001")
        self.assertEqual(
            account_config.get_account_hash("+8613800138001"),
            account_config.get_account_hash("13800138001"),
        )
        users = [
            _mk_user(phone="+86 138-0013-8001", remark="首次带+86"),
            _mk_user(phone="13800138001", remark="重复纯11位"),
            _mk_user(phone="8613800138001", remark="重复带86"),
        ]
        os.environ["USERS_JSON"] = json.dumps(users, ensure_ascii=False)
        loaded = compat_adapter.load_users_with_validation(config_path="__none__.json")
        self.assertEqual(len(loaded["valid"]), 1)
        self.assertEqual(loaded["valid"][0]["phone"], "13800138001")
        self.assertEqual(len(loaded["invalid"]), 2)
        self.assertTrue(all("重复手机号" in b["reason"] for b in loaded["invalid"]))

    def test_out_register_no_env_not_shared_across_multi_accounts(self):
        """P1-5: 全局 OUT_REGISTER_NO 仅单账户/旧调用有效，多账户下绝不串单"""
        os.environ["OUT_REGISTER_NO"] = "GLOBAL_SINGLE_TICKET"
        single_user = {"phone": "13800138001", "_total_accounts": 1}
        multi_user = {"phone": "13800138002", "_total_accounts": 2}
        multi_user_own = {"phone": "13800138003", "_total_accounts": 2, "outRegisterNo": "OWN_TICKET"}

        self.assertEqual(save_user_info.get_saved_out_reg(None), "GLOBAL_SINGLE_TICKET")
        self.assertEqual(save_user_info.get_saved_out_reg(single_user), "GLOBAL_SINGLE_TICKET")
        self.assertEqual(save_user_info.get_saved_out_reg(multi_user), "")
        self.assertEqual(save_user_info.get_saved_out_reg(multi_user_own), "OWN_TICKET")

    def test_explicit_empty_push_key_disables_push_unlike_missing_field(self):
        """P1-6: 显式 pushKey="" 不继承全局 PUSHPLUS_TOKEN；仅字段缺失时继承全局默认"""
        os.environ["PUSHPLUS_TOKEN"] = "GLOBAL_PP_TOKEN"
        u_explicit_empty = _mk_user(phone="13800138001", remark="关闭推送", push_key="")
        u_missing_field = _mk_user(phone="13800138002", remark="继承默认")
        del u_missing_field["pushKey"]

        os.environ["USERS_JSON"] = json.dumps([u_explicit_empty, u_missing_field], ensure_ascii=False)
        loaded = compat_adapter.load_users_with_validation(config_path="__none__.json")
        by_phone = {u["phone"]: u for u in loaded["valid"]}
        self.assertEqual(by_phone["13800138001"]["pushKey"], "")
        self.assertEqual(by_phone["13800138002"]["pushKey"], "GLOBAL_PP_TOKEN")

        # dispatch_cloud_notice 同样区分 "" 与 None
        with patch("modules.save_user_info.requests.post") as mock_post:
            save_user_info.dispatch_cloud_notice("NO1", "alipays://1", push_key_override="")
            mock_post.assert_not_called()

            mock_post.return_value = MagicMock(status_code=200, text="ok")
            save_user_info.dispatch_cloud_notice("NO2", "alipays://2", push_key_override=None)
            self.assertEqual(mock_post.call_count, 1)
            self.assertEqual(mock_post.call_args.kwargs["json"]["token"], "GLOBAL_PP_TOKEN")

    def test_fallback_pending_accounts_env_intersects_with_local_state(self):
        """P1-7: PENDING_ACCOUNTS 与本地 state 取交集，已完成账号即使在 env 中也坚决跳过"""
        u_a = _mk_user(phone="13800138001", remark="已完成A")
        u_b = _mk_user(phone="13800138002", remark="未完成B")
        h_a = account_config.get_account_hash(u_a["phone"])
        h_b = account_config.get_account_hash(u_b["phone"])
        os.environ["IS_FALLBACK_RUN"] = "true"
        os.environ["PENDING_ACCOUNTS"] = f"{h_a},{h_b}"  # 故意把已完成的 A 也塞进 env

        with tempfile.TemporaryDirectory() as tmpdir:
            sf = os.path.join(tmpdir, "checkin_state.json")
            os.environ["CHECKIN_STATE_FILE"] = sf
            checkin_state.record_account_checkin_result("13800138001", "START", ok=True, status="success", state_file=sf)

            targets, skipped = gongxueyun_auto._filter_fallback_target_users([u_a, u_b], "START", force_checkin=False)
            self.assertEqual([u["phone"] for u in targets], ["13800138002"])
            self.assertEqual([u["phone"] for u in skipped], ["13800138001"])

    def test_bad_config_fails_before_holiday_skip_and_jitter(self):
        """P2-8: 节假日遇到坏 USERS_JSON 仍应立即报错告警，不走节假日跳过也不 sleep jitter"""
        os.environ["USERS_JSON"] = "{bad_json"
        os.environ["GITHUB_ACTIONS"] = "true"

        with (
            patch("modules.holiday_filter.check_workday_status", return_value=(False, "法定节假日")) as mock_holiday,
            patch("gongxueyun_auto.time.sleep") as mock_sleep,
            patch("gongxueyun_auto.compat_adapter.notify_all") as mock_notify,
            patch("gongxueyun_auto.send_email") as mock_email,
        ):
            with self.assertRaises(account_config.ConfigError):
                gongxueyun_auto.run_task(mode="auto")

        mock_holiday.assert_not_called()
        mock_sleep.assert_not_called()
        mock_notify.assert_called_once()
        mock_email.assert_called_once()

    def test_legacy_single_account_allows_missing_province_or_address_with_warning(self):
        """P2-9: legacy 单账户缺 province/address 仅告警继续；USERS_JSON 多账户则严格校验拒绝"""
        os.environ["PHONE"] = "13800138001"
        os.environ["PASSWORD"] = "legacy_pwd"
        os.environ["LONGITUDE"] = "120.155070"
        os.environ["LATITUDE"] = "30.274085"
        # 不设置 PROVINCE 和 ADDRESS

        loaded = compat_adapter.load_users_with_validation(config_path="__none__.json")
        self.assertEqual(len(loaded["valid"]), 1)
        self.assertEqual(len(loaded["invalid"]), 0)
        self.assertEqual(len(loaded["warnings"]), 1)
        self.assertIn("province", loaded["warnings"][0])

        # 同样的缺失在 USERS_JSON 中必须严格拒绝
        os.environ["USERS_JSON"] = json.dumps(
            [{"phone": "13800138001", "password": "p", "longitude": "120.1", "latitude": "30.2"}]
        )
        with self.assertRaises(account_config.ConfigError):
            compat_adapter.load_users_with_validation(config_path="__none__.json")

    def test_run_task_clears_stale_auth_info_in_report_mode(self):
        """P2-10: report 模式入口也清空上轮 304 残留，不串入本轮通知"""
        save_user_info.set_account_auth_info(
            "stale_hash",
            {"account_label": "[旧账号/138****0000]", "outRegisterNo": "STALE_NO", "registerUrl": "alipays://stale"},
        )
        u = _mk_user(phone="13800138001", remark="当前账号")
        os.environ["USERS_JSON"] = json.dumps([u], ensure_ascii=False)

        with (
            patch("gongxueyun_auto.setup_proxy"),
            patch("gongxueyun_auto.submit_reports", return_value={"user": "[当前账号/138****8001]", "status": "success", "message": "ok"}),
            patch("gongxueyun_auto.compat_adapter.notify_all") as mock_notify,
            patch("gongxueyun_auto.send_email"),
            patch("modules.clean_issues.clean_old_issues"),
        ):
            gongxueyun_auto.run_task(mode="report")

        self.assertEqual(save_user_info.get_all_auth_infos(), [])
        notify_body = mock_notify.call_args.args[1]
        self.assertNotIn("STALE_NO", notify_body)
        self.assertNotIn("304", notify_body)

    def test_checkin_state_empty_accounts_fallback_empty_batch_noop_and_single_detail(self):
        """P2-11: 空 accounts 回退 v1 判定、空 batch 不覆写已有汇总、单账号 detail 精准取 expected_hashes[0]"""
        today_key = "2026-12-13"
        now = datetime(2026, 12, 13, 10, 0, tzinfo=checkin_state.SHANGHAI_TZ)
        h_a = account_config.get_account_hash("13800138001")
        h_b = account_config.get_account_hash("13800138002")

        # 1) accounts 为空 dict 时回退 v1 全局 ok 判断
        state_empty_acc = {"version": 2, "days": {today_key: {"START": {"ok": True, "accounts": {}}}}, "reports": {}}
        self.assertTrue(checkin_state.is_account_checked_in(state_empty_acc, today_key, "START", h_a, total_accounts=1, is_hash=True))
        self.assertFalse(checkin_state.is_account_checked_in(state_empty_acc, today_key, "START", h_a, total_accounts=2, is_hash=True))

        with tempfile.TemporaryDirectory() as tmpdir:
            sf = os.path.join(tmpdir, "checkin_state.json")
            checkin_state.record_checkin_result("START", ok=True, detail="原有汇总", now=now, state_file=sf)

            # 2) record_batch_checkin_results 无有效记录时，不建空 accounts 且不覆写已有汇总
            checkin_state.record_batch_checkin_results("START", [], now=now, state_file=sf)
            loaded = checkin_state.load_checkin_state(state_file=sf)
            self.assertNotIn("accounts", loaded["days"][today_key]["START"])
            self.assertEqual(loaded["days"][today_key]["START"]["detail"], "原有汇总")

            # 3) _recompute_shift_summary 单账号 detail 精准取 expected_hashes[0] 对应记录而非 accounts 第一个
            checkin_state.record_batch_checkin_results(
                "END",
                [
                    {"account_hash": h_a, "ok": True, "status": "success", "detail": "A的详情"},
                    {"account_hash": h_b, "ok": False, "status": "failed", "detail": "B的专属详情"},
                ],
                now=now,
                state_file=sf,
                expected_hashes=[h_b],
            )
            loaded2 = checkin_state.load_checkin_state(state_file=sf)
            self.assertFalse(loaded2["days"][today_key]["END"]["ok"])
            self.assertEqual(loaded2["days"][today_key]["END"]["detail"], "B的专属详情")

    def test_max_workers_and_stagger_upper_bound_clamping(self):
        """P2-12: MAX_WORKERS 钳制 <=10，ACCOUNT_STAGGER_MAX / SECONDS 钳制 <=60s"""
        os.environ["MAX_WORKERS"] = "999"
        self.assertEqual(send_sign_in_threading._get_max_workers(50), 10)

        os.environ["ACCOUNT_STAGGER_MIN"] = "80"
        os.environ["ACCOUNT_STAGGER_MAX"] = "120"
        self.assertEqual(send_sign_in_threading._get_stagger_range(), (60.0, 60.0))

        os.environ["ACCOUNT_STAGGER_SECONDS"] = "300"
        self.assertEqual(send_sign_in_threading._get_stagger_range(), (60.0, 60.0))

    def test_single_account_report_summary_includes_masked_account_label(self):
        """P2-13: 单账号周月报结果与可读汇总均保留脱敏账号标签，单多账号一致"""
        u = _mk_user(phone="13800138001", remark="单号王")
        with (
            patch("modules.get_login_token.get_token", return_value={"token": "tok", "userId": "u1"}),
            patch("modules.report_manager.auto_manage_reports", return_value={"status": "success", "message": "最新完整"}),
        ):
            rep = gongxueyun_auto.submit_reports([u])

        self.assertEqual(rep["status"], "success")
        self.assertEqual(rep["user"], "[单号王/138****8001]")
        _, body = gongxueyun_auto.format_summary_text(mode="report", outcomes=[], report_res=rep)
        self.assertIn("[单号王/138****8001]", body)
        self.assertNotIn("13800138001", body)

    def test_save_user_info_no_typeerror_retry_on_dispatch_or_persist(self):
        """第3轮-1: dispatch_cloud_notice 抛 TypeError 只调一次；persist_out_reg 抛 TypeError 不写全局文件"""
        def mk_resp(payload):
            r = MagicMock(status_code=200, text=json.dumps(payload, ensure_ascii=False))
            r.json.return_value = payload
            return r

        def fake_post(self_sess, url, **kwargs):
            if "createAxdjk" in url:
                return mk_resp({"code": 200, "msg": "success", "data": {"outRegisterNo": "TK1", "registerUrl": "alipays://tk1"}})
            return mk_resp({"code": 200, "msg": "304", "data": "风险操作"})

        user = _mk_user(phone="13800138001", remark="甲")

        # 1) dispatch_cloud_notice 抛 TypeError 只调用一次
        with (
            patch.object(save_user_info.requests.Session, "post", fake_post),
            patch("modules.save_user_info.dispatch_cloud_notice", side_effect=TypeError("dispatch bug")) as mock_disp,
            patch("modules.save_user_info.download_alipay_qr", return_value=None),
            patch("modules.save_user_info.popup_windows_notice"),
            patch("modules.save_user_info.persist_out_reg"),
            patch("modules.save_user_info.clear_out_reg"),
            patch("modules.save_user_info.get_saved_out_reg", return_value=""),
        ):
            save_user_info.save_user_info(user, "u1", "tok", "p1", "浙江省", "地址", signType="END")
        self.assertEqual(mock_disp.call_count, 1)

        # 2) persist_out_reg 抛 TypeError 只调用一次且绝不写全局 out_register_no.txt
        global_txt = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "out_register_no.txt",
        )
        if os.path.exists(global_txt):
            os.remove(global_txt)
        with (
            patch.object(save_user_info.requests.Session, "post", fake_post),
            patch("modules.save_user_info.persist_out_reg", side_effect=TypeError("persist bug")) as mock_persist,
            patch("modules.save_user_info.download_alipay_qr", return_value=None),
            patch("modules.save_user_info.dispatch_cloud_notice", return_value=None),
            patch("modules.save_user_info.popup_windows_notice"),
            patch("modules.save_user_info.clear_out_reg"),
            patch("modules.save_user_info.get_saved_out_reg", return_value=""),
        ):
            save_user_info.save_user_info(user, "u1", "tok", "p1", "浙江省", "地址", signType="END")
        self.assertEqual(mock_persist.call_count, 1)
        self.assertFalse(os.path.exists(global_txt))

    def test_legacy_missing_province_twice_succeeds_without_mutating_user_env(self):
        """第3轮-2: legacy 缺 province/address 连续加载两次均成功，且 USER 环境变量不被改写"""
        os.environ["PHONE"] = "13800138001"
        os.environ["PASSWORD"] = "legacy_pwd"
        os.environ["LONGITUDE"] = "120.155070"
        os.environ["LATITUDE"] = "30.274085"
        os.environ.pop("USER", None)

        r1 = compat_adapter.load_users_with_validation(config_path="__none__.json")
        self.assertEqual(r1["source"], "PHONE")
        self.assertEqual(len(r1["valid"]), 1)
        self.assertIsNone(os.environ.get("USER"))

        r2 = compat_adapter.load_users_with_validation(config_path="__none__.json")
        self.assertEqual(r2["source"], "PHONE")
        self.assertEqual(len(r2["valid"]), 1)
        self.assertIsNone(os.environ.get("USER"))

    def test_redact_sensitive_text_handles_plus86_and_separated_phones(self):
        """第3轮-3: redact_sensitive_text 脱敏 +86/86 前缀及带空格/连字符的手机号"""
        raw = "错误: +8613800138001 与 86 138-0013-8002 以及 139 0013 9003 登录失败，单号 1796813429407"
        masked = account_config.redact_sensitive_text(raw)
        self.assertNotIn("13800138001", masked)
        self.assertNotIn("0013-8002", masked)
        self.assertNotIn("0013 9003", masked)
        self.assertIn("138****8001", masked)
        self.assertIn("138****8002", masked)
        self.assertIn("139****9003", masked)
        # 13 位时间戳不被误脱敏
        self.assertIn("1796813429407", masked)

    def test_legacy_warnings_exposed_in_summary_notification(self):
        """第3轮-4: legacy 降级警告可通过 get_last_warnings() 获取并出现在汇总通知中"""
        os.environ["PHONE"] = "13800138001"
        os.environ["PASSWORD"] = "legacy_pwd"
        os.environ["LONGITUDE"] = "120.155070"
        os.environ["LATITUDE"] = "30.274085"

        compat_adapter.ensure_user_env(config_path="__none__.json")
        warns = compat_adapter.get_last_warnings()
        self.assertEqual(len(warns), 1)
        _, summary = gongxueyun_auto.format_summary_text(
            mode="clock",
            outcomes=[],
            report_res={"status": "skipped", "message": "Clock only"},
            warnings=warns,
        )
        self.assertIn("【配置警告】", summary)
        self.assertIn("province", summary)
        self.assertNotIn("13800138001", summary)

    def test_threading_preserves_config_order_when_first_account_finishes_slowly(self):
        """第3轮-5: 第一个账号故意慢完成，最终 outcomes/results 与 PushPlus 顺序仍与配置一致"""
        u1 = _mk_user(phone="13800138001", remark="第一号", push_key="pk_same")
        u2 = _mk_user(phone="13800138002", remark="第二号", push_key="pk_same")
        u3 = _mk_user(phone="13800138003", remark="第三号", push_key="pk_same")
        os.environ["MAX_WORKERS"] = "3"
        os.environ["ACCOUNT_STAGGER_MAX"] = "0"
        real_sleep = time.sleep

        def fake_send(user, timeout=10):
            if user["phone"] == "13800138001":
                real_sleep(0.06)
            elif user["phone"] == "13800138002":
                real_sleep(0.02)
            label = account_config.format_account_label(user["remark"], user["phone"])
            h = account_config.get_account_hash(user["phone"])
            send_sign_in._record_outcome(
                f"{label}工学云上班打卡成功！\n",
                "START", "success", "工学云上班打卡成功！",
                account_hash=h, label=label, remark=user["remark"], push_key=user["pushKey"],
            )

        pushed_contents = []
        with (
            patch("modules.send_sign_in_threading.send_sign_in", side_effect=fake_send),
            patch("modules.send_sign_in_threading.push_to_pushplus", side_effect=lambda u, t, c, k: pushed_contents.append(c)),
        ):
            results = send_sign_in_threading.send_sign_in_threading([u1, u2, u3])

        self.assertEqual([o["remark"] for o in send_sign_in.global_sign_outcomes], ["第一号", "第二号", "第三号"])
        self.assertIn("第一号", results[0])
        self.assertIn("第二号", results[1])
        self.assertIn("第三号", results[2])
        c = pushed_contents[0]
        self.assertLess(c.index("第一号"), c.index("第二号"))
        self.assertLess(c.index("第二号"), c.index("第三号"))

    def test_persist_checkin_state_groups_by_each_outcome_sign_type(self):
        """第3轮-6: START/END 混合 outcomes 各自落盘到对应班次，绝不按 outcomes[0] 混记"""
        u_a = _mk_user(phone="13800138001", remark="上班A")
        u_b = _mk_user(phone="13800138002", remark="下班B")
        h_a = account_config.get_account_hash(u_a["phone"])
        h_b = account_config.get_account_hash(u_b["phone"])

        send_sign_in.global_sign_outcomes.clear()
        send_sign_in.global_sign_outcomes.extend([
            {"account_hash": h_a, "sign_type": "START", "status": "success", "detail": "A上班成功"},
            {"account_hash": h_b, "sign_type": "END", "status": "success", "detail": "B下班成功"},
        ])

        with tempfile.TemporaryDirectory() as tmpdir:
            sf = os.path.join(tmpdir, "checkin_state.json")
            os.environ["CHECKIN_STATE_FILE"] = sf
            gongxueyun_auto._persist_checkin_state_and_check_skip([u_a, u_b], all_enabled_users=[u_a, u_b])
            state = checkin_state.load_checkin_state(state_file=sf)
            today_key = datetime.now(checkin_state.SHANGHAI_TZ).strftime("%Y-%m-%d")

            start_accounts = state["days"][today_key]["START"]["accounts"]
            end_accounts = state["days"][today_key]["END"]["accounts"]
            self.assertIn(h_a, start_accounts)
            self.assertNotIn(h_b, start_accounts)
            self.assertIn(h_b, end_accounts)
            self.assertNotIn(h_a, end_accounts)

    def test_invalid_phone_format_rejected_in_validation(self):
        """第3轮-7: 归一化后不匹配 ^1[3-9]\\d{9}$ 的短号/非法手机号记为 invalid"""
        users = [
            _mk_user(phone="12345", remark="短号"),
            _mk_user(phone="12800138001", remark="非13-19号段"),
            _mk_user(phone="13800138001", remark="合法号"),
        ]
        os.environ["USERS_JSON"] = json.dumps(users, ensure_ascii=False)
        loaded = compat_adapter.load_users_with_validation(config_path="__none__.json")
        self.assertEqual([u["phone"] for u in loaded["valid"]], ["13800138001"])
        self.assertEqual(len(loaded["invalid"]), 2)
        self.assertTrue(all("手机号格式无效" in b["reason"] for b in loaded["invalid"]))

    def test_empty_string_enable_and_report_enabled_default_true(self):
        """第3轮-8: enable/reportEnabled 写空字符串 "" 等同缺失走默认 True，不判 invalid"""
        u = _mk_user(phone="13800138001", remark="空开关")
        u["enable"] = ""
        u["reportEnabled"] = "   "
        os.environ["USERS_JSON"] = json.dumps([u], ensure_ascii=False)
        loaded = compat_adapter.load_users_with_validation(config_path="__none__.json")
        self.assertEqual(len(loaded["invalid"]), 0)
        self.assertEqual(len(loaded["valid"]), 1)
        self.assertTrue(loaded["valid"][0]["enable"])
        self.assertTrue(loaded["valid"][0]["reportEnabled"])

    def test_invalid_concurrency_and_stagger_env_logs_config_warn(self):
        """第3轮-9: MAX_WORKERS / ACCOUNT_STAGGER_* 填非法值（abc/0/负数）打 [CONFIG_WARN] 并回退默认"""
        buf = io.StringIO()
        with redirect_stdout(buf):
            os.environ["MAX_WORKERS"] = "abc"
            self.assertEqual(send_sign_in_threading._get_max_workers(5), 3)
            os.environ["MAX_WORKERS"] = "0"
            self.assertEqual(send_sign_in_threading._get_max_workers(5), 3)
            os.environ["MAX_WORKERS"] = "-2"
            self.assertEqual(send_sign_in_threading._get_max_workers(5), 3)

            os.environ["ACCOUNT_STAGGER_MIN"] = "-1"
            os.environ["ACCOUNT_STAGGER_MAX"] = "xyz"
            self.assertEqual(send_sign_in_threading._get_stagger_range(), (3.0, 8.0))

            os.environ["ACCOUNT_STAGGER_SECONDS"] = "-5"
            self.assertEqual(send_sign_in_threading._get_stagger_range(), (3.0, 8.0))

        out = buf.getvalue()
        self.assertGreaterEqual(out.count("[CONFIG_WARN]"), 5)
        self.assertIn("MAX_WORKERS='abc'", out)
        self.assertIn("MAX_WORKERS=0", out)
        self.assertIn("ACCOUNT_STAGGER_MAX='xyz'", out)
        self.assertIn("ACCOUNT_STAGGER_SECONDS=-5", out)

    def test_runtime_gate_blocks_delayed_and_unknown_schedules(self):
        for cron, expected in (("30 1 * * *", "14:31"), ("17 1 * * *", "Unknown schedule")):
            with (
                self.subTest(cron=cron),
                patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule", "GITHUB_EVENT_SCHEDULE": cron}),
                patch("compat_adapter.ensure_user_env", return_value=[{"enable": True}]),
                patch("compat_adapter.get_last_invalid_users", return_value=[]),
                patch("modules.holiday_filter.check_workday_status", return_value=(True, "workday")),
                patch("gongxueyun_auto.time.sleep"),
                patch("gongxueyun_auto.setup_proxy"),
                patch("modules.checkin_state._now_shanghai", return_value=datetime(
                    2026, 12, 14, 14, 31, tzinfo=checkin_state.SHANGHAI_TZ
                )),
                patch("gongxueyun_auto.send_sign_in_threading") as worker,
                patch("gongxueyun_auto.submit_reports") as reports,
                patch("compat_adapter.notify_all") as notify,
            ):
                result = gongxueyun_auto.run_task()
                self.assertEqual(result["status"], "skipped")
                self.assertIn(expected, result["reason"])
                worker.assert_not_called()
                reports.assert_not_called()
                notify.assert_not_called()

    def test_start_window_boundaries_convert_from_utc(self):
        for hour, minute, second, expected in (
            (1, 29, 59, False),
            (1, 30, 0, True),
            (6, 30, 0, True),
            (6, 31, 0, False),
        ):
            with self.subTest(hour=hour, minute=minute, second=second):
                now = datetime.fromisoformat(f"2026-12-14T{hour:02d}:{minute:02d}:{second:02d}+00:00")
                result = checkin_state.evaluate_fallback_gate("30 1 * * *", "schedule", now=now)
                self.assertEqual(result["should_run"], expected)

    def test_schedule_window_guard_blocks_severely_delayed_cron(self):
        """时段窗口门禁：拦截早于 09:30 或延迟跨日/跨班次漂移的 schedule/dispatch 触发，旧 cron fail-closed"""
        # 1) 上班兜底漂到次日凌晨 01:30 -> 必须拦截
        midnight = datetime(2026, 12, 14, 1, 30, tzinfo=checkin_state.SHANGHAI_TZ)
        g1 = checkin_state.evaluate_fallback_gate("13 3 * * *", "schedule", now=midnight)
        self.assertFalse(g1["should_run"])
        self.assertIn("SCHEDULE_WINDOW_GUARD", g1["reason"])

        # 2) 下班主打卡漂到次日早上 07:54 -> 必须拦截
        morning = datetime(2026, 12, 14, 7, 54, tzinfo=checkin_state.SHANGHAI_TZ)
        g2 = checkin_state.evaluate_fallback_gate("17 8 * * *", "schedule", now=morning)
        self.assertFalse(g2["should_run"])
        self.assertIn("SCHEDULE_WINDOW_GUARD", g2["reason"])

        # 3) 下班兜底漂到次日上午 10:00 -> 必须拦截
        late_morning = datetime(2026, 12, 14, 10, 0, tzinfo=checkin_state.SHANGHAI_TZ)
        g3 = checkin_state.evaluate_fallback_gate("23 10 * * *", "schedule", now=late_morning)
        self.assertFalse(g3["should_run"])
        self.assertIn("SCHEDULE_WINDOW_GUARD", g3["reason"])

        # 4) 早上提前打卡拦截：START 06:57 schedule -> 跳过；START 09:29 dispatch -> 跳过
        early_sched = datetime(2026, 12, 14, 6, 57, tzinfo=checkin_state.SHANGHAI_TZ)
        g_early_sched = checkin_state.evaluate_fallback_gate("30 1 * * *", "schedule", now=early_sched)
        self.assertFalse(g_early_sched["should_run"])
        self.assertIn("SCHEDULE_WINDOW_GUARD", g_early_sched["reason"])

        before_open = datetime(2026, 12, 14, 9, 29, tzinfo=checkin_state.SHANGHAI_TZ)
        g_early_dispatch = checkin_state.evaluate_fallback_gate(
            "", "workflow_dispatch", now=before_open, dispatch_sign_type="START", dispatch_force=False
        )
        self.assertFalse(g_early_dispatch["should_run"])
        self.assertIn("WINDOW_GUARD", g_early_dispatch["reason"])

        # 5) 合法时段窗口边界 09:30 schedule/dispatch -> 放行；END 窗口不变
        ok_start = datetime(2026, 12, 14, 9, 30, tzinfo=checkin_state.SHANGHAI_TZ)
        ok_end = datetime(2026, 12, 14, 17, 25, tzinfo=checkin_state.SHANGHAI_TZ)
        g_ok_sched = checkin_state.evaluate_fallback_gate("30 1 * * *", "schedule", now=ok_start)
        self.assertTrue(g_ok_sched["should_run"])
        self.assertEqual(g_ok_sched["sign_type"], "START")
        g_ok_dispatch = checkin_state.evaluate_fallback_gate(
            "", "workflow_dispatch", now=ok_start, dispatch_sign_type="START", dispatch_force=False
        )
        self.assertTrue(g_ok_dispatch["should_run"])
        self.assertEqual(g_ok_dispatch["sign_type"], "START")
        self.assertTrue(checkin_state.evaluate_fallback_gate("17 8 * * *", "schedule", now=ok_end)["should_run"])

        # 6) 旧 cron "17 1 * * *" 不再识别，即使在 09:30 也 fail-closed 跳过
        g_old_cron = checkin_state.evaluate_fallback_gate("17 1 * * *", "schedule", now=ok_start)
        self.assertFalse(g_old_cron["should_run"])
        self.assertEqual(g_old_cron["sign_type"], "")
        self.assertIn("SCHEDULE_UNKNOWN_GUARD", g_old_cron["reason"])

        # 7) workflow_dispatch 非窗口内仅 END 的 force_checkin=true 手动测试豁免
        self.assertFalse(
            checkin_state.evaluate_fallback_gate(
                "", "workflow_dispatch", now=midnight, dispatch_sign_type="END", dispatch_force=False
            )["should_run"]
        )
        self.assertTrue(
            checkin_state.evaluate_fallback_gate(
                "", "workflow_dispatch", now=midnight, dispatch_sign_type="END", dispatch_force=True
            )["should_run"]
        )
        self.assertFalse(
            checkin_state.evaluate_fallback_gate(
                "", "workflow_dispatch", now=before_open, dispatch_sign_type="START", dispatch_force=True
            )["should_run"]
        )

    def test_workflow_dispatch_fallback_gate_for_ecs_cron(self):
        """ECS crontab 触发 workflow_dispatch(is_fallback=true) 时同样支持首次成功后秒跳过与仅补失败账号"""
        now = datetime(2026, 12, 14, 19, 23, tzinfo=checkin_state.SHANGHAI_TZ)
        h_a = account_config.get_account_hash("13800138001")
        h_b = account_config.get_account_hash("13800138002")

        with tempfile.TemporaryDirectory() as tmpdir:
            sf = os.path.join(tmpdir, "checkin_state.json")
            # 仅 A 成功、B 失败 -> ECS 兜底应放行且只补 B
            checkin_state.record_batch_checkin_results(
                "END",
                [
                    {"account_hash": h_a, "ok": True, "status": "success", "detail": "A成功"},
                    {"account_hash": h_b, "ok": False, "status": "failed", "detail": "B失败"},
                ],
                now=now,
                state_file=sf,
                expected_hashes=[h_a, h_b],
            )
            g_partial = checkin_state.evaluate_fallback_gate(
                "", "workflow_dispatch", now=now, state_file=sf,
                account_hashes=[h_a, h_b], dispatch_is_fallback=True, dispatch_sign_type="END",
            )
            self.assertTrue(g_partial["should_run"])
            self.assertTrue(g_partial["is_fallback"])
            self.assertEqual(g_partial["pending_hashes"], [h_b])

            # B 也成功后 -> ECS 兜底直接秒跳过
            checkin_state.record_account_checkin_result("13800138002", "END", ok=True, status="success", now=now, state_file=sf)
            g_done = checkin_state.evaluate_fallback_gate(
                "", "workflow_dispatch", now=now, state_file=sf,
                account_hashes=[h_a, h_b], dispatch_is_fallback=True, dispatch_sign_type="END",
            )
            self.assertFalse(g_done["should_run"])
            self.assertTrue(g_done["is_fallback"])

    def test_cli_gate_morning_window_and_old_cron_fail_closed(self):
        """CLI 门禁 (python -m modules.checkin_state check)：验证 06:57/09:29 拦截、09:30 放行、force START 也拦截与旧 cron fail-closed"""
        u_a = _mk_user(phone="13800138001", remark="测试A")

        def run_cli_case(now_dt, event_name, schedule_expr="", sign_type="", force="false"):
            with tempfile.TemporaryDirectory() as tmpdir:
                out_file = os.path.join(tmpdir, "github_output.txt")
                state_file = os.path.join(tmpdir, "checkin_state.json")
                env_patch = {
                    "GITHUB_OUTPUT": out_file,
                    "GITHUB_EVENT_NAME": event_name,
                    "GITHUB_EVENT_SCHEDULE": schedule_expr,
                    "INPUT_SIGN_TYPE": sign_type,
                    "INPUT_IS_FALLBACK": "false",
                    "INPUT_FORCE_CHECKIN": force,
                    "USERS_JSON": json.dumps([u_a], ensure_ascii=False),
                }
                with (
                    patch.dict(os.environ, env_patch, clear=False),
                    patch("sys.argv", ["checkin_state.py", "check", "--state-file", state_file]),
                    patch("modules.checkin_state._now_shanghai", return_value=now_dt),
                    redirect_stdout(io.StringIO()) as buf,
                ):
                    checkin_state.main()
                outputs = {}
                with open(out_file, "r", encoding="utf-8") as f:
                    for line in f:
                        if "=" in line:
                            k, v = line.rstrip("\n").split("=", 1)
                            outputs[k] = v
                return outputs, buf.getvalue()

        dt_0657 = datetime(2026, 12, 16, 6, 57, tzinfo=checkin_state.SHANGHAI_TZ)
        dt_0929 = datetime(2026, 12, 16, 9, 29, tzinfo=checkin_state.SHANGHAI_TZ)
        dt_0930 = datetime(2026, 12, 16, 9, 30, tzinfo=checkin_state.SHANGHAI_TZ)

        # 1) START 06:57 schedule -> 跳过
        out, log = run_cli_case(dt_0657, "schedule", schedule_expr="30 1 * * *")
        self.assertEqual(out["should_run"], "false")
        self.assertEqual(out["sign_type"], "START")
        self.assertIn("WINDOW_GUARD", log)

        # 2) START 09:29 dispatch -> 跳过
        out, log = run_cli_case(dt_0929, "workflow_dispatch", sign_type="START", force="false")
        self.assertEqual(out["should_run"], "false")
        self.assertEqual(out["sign_type"], "START")
        self.assertIn("WINDOW_GUARD", log)

        # 3) START 09:29 dispatch with force_checkin=true -> 跳过
        out, _ = run_cli_case(dt_0929, "workflow_dispatch", sign_type="START", force="true")
        self.assertEqual(out["should_run"], "false")
        self.assertEqual(out["sign_type"], "START")

        # 4) START 09:30 schedule -> 放行
        out, _ = run_cli_case(dt_0930, "schedule", schedule_expr="30 1 * * *")
        self.assertEqual(out["should_run"], "true")
        self.assertEqual(out["sign_type"], "START")

        # 5) START 09:30 dispatch -> 放行
        out, _ = run_cli_case(dt_0930, "workflow_dispatch", sign_type="START", force="false")
        self.assertEqual(out["should_run"], "true")
        self.assertEqual(out["sign_type"], "START")

        # 6) 旧 cron "17 1 * * *" 不再识别 -> fail-closed 跳过
        out, log = run_cli_case(dt_0930, "schedule", schedule_expr="17 1 * * *")
        self.assertEqual(out["should_run"], "false")
        self.assertEqual(out["sign_type"], "")
        self.assertIn("SCHEDULE_UNKNOWN_GUARD", log)

    def test_primary_all_already_signed_silently_skips_push_reports_and_notify(self):
        """主任务（非兜底）全部 already_signed 且无坏账号 -> 不推 PushPlus、不跑周月报、不发汇总通知"""
        u_a = _mk_user(phone="13800138001", remark="甲", push_key="pk_a")
        u_b = _mk_user(phone="13800138002", remark="乙", push_key="pk_b")
        os.environ["USERS_JSON"] = json.dumps([u_a, u_b], ensure_ascii=False)
        os.environ["IS_FALLBACK_RUN"] = "false"
        os.environ["FORCE_CHECKIN"] = "false"
        os.environ["SIGN_TYPE"] = "START"
        os.environ["ACCOUNT_STAGGER_MAX"] = "0"

        def fake_send_already(user, timeout=10):
            label = account_config.format_account_label(user["remark"], user["phone"])
            h = account_config.get_account_hash(user["phone"])
            send_sign_in._record_outcome(
                f"{label} 已打过上班卡, 任务跳过。\n",
                "START", "already_signed", "今日已打卡（跳过）",
                account_hash=h, label=label, remark=user["remark"], push_key=user["pushKey"],
            )

        with tempfile.TemporaryDirectory() as tmpdir:
            sf = os.path.join(tmpdir, "checkin_state.json")
            os.environ["CHECKIN_STATE_FILE"] = sf
            with (
                patch("modules.holiday_filter.check_workday_status", return_value=(True, "工作日")),
                patch("gongxueyun_auto.setup_proxy"),
                patch("modules.send_sign_in_threading.send_sign_in", side_effect=fake_send_already),
                patch("modules.send_sign_in_threading.push_to_pushplus") as mock_pp,
                patch("gongxueyun_auto.submit_reports") as mock_reports,
                patch("gongxueyun_auto.compat_adapter.notify_all") as mock_notify,
                patch("gongxueyun_auto.send_email") as mock_email,
            ):
                res = gongxueyun_auto.run_task(mode="auto")

            mock_pp.assert_not_called()
            mock_reports.assert_not_called()
            mock_notify.assert_not_called()
            mock_email.assert_not_called()
            self.assertEqual(res["report"]["status"], "skipped")
            state_saved = checkin_state.load_checkin_state(state_file=sf)
            today_key = datetime.now(checkin_state.SHANGHAI_TZ).strftime("%Y-%m-%d")
            self.assertTrue(state_saved["days"][today_key]["START"]["ok"])

    def test_primary_force_checkin_all_already_signed_still_pushes_and_notifies(self):
        """主任务 FORCE_CHECKIN=true 全部 already_signed -> 照常推送 PushPlus、跑周月报与汇总通知"""
        u_a = _mk_user(phone="13800138001", remark="甲", push_key="pk_a")
        os.environ["USERS_JSON"] = json.dumps([u_a], ensure_ascii=False)
        os.environ["IS_FALLBACK_RUN"] = "false"
        os.environ["FORCE_CHECKIN"] = "true"
        os.environ["SIGN_TYPE"] = "START"
        os.environ["ACCOUNT_STAGGER_MAX"] = "0"

        def fake_send_already(user, timeout=10):
            label = account_config.format_account_label(user["remark"], user["phone"])
            h = account_config.get_account_hash(user["phone"])
            send_sign_in._record_outcome(
                f"{label} 已打过上班卡, 任务跳过。\n",
                "START", "already_signed", "今日已打卡（跳过）",
                account_hash=h, label=label, remark=user["remark"], push_key=user["pushKey"],
            )

        with tempfile.TemporaryDirectory() as tmpdir:
            sf = os.path.join(tmpdir, "checkin_state.json")
            os.environ["CHECKIN_STATE_FILE"] = sf
            with (
                patch("modules.holiday_filter.check_workday_status", return_value=(True, "工作日")),
                patch("gongxueyun_auto.setup_proxy"),
                patch("modules.send_sign_in_threading.send_sign_in", side_effect=fake_send_already),
                patch("modules.send_sign_in_threading.push_to_pushplus") as mock_pp,
                patch("gongxueyun_auto.submit_reports", return_value={"status": "success", "message": "ok"}) as mock_reports,
                patch("gongxueyun_auto.compat_adapter.notify_all") as mock_notify,
                patch("gongxueyun_auto.send_email") as mock_email,
                patch("modules.clean_issues.clean_old_issues"),
            ):
                gongxueyun_auto.run_task(mode="auto")

            mock_pp.assert_called_once()
            mock_reports.assert_called_once()
            mock_notify.assert_called_once()
            mock_email.assert_called_once()

    def test_primary_with_success_pushes_and_skips_already_signed_bucket(self):
        """主任务有 success -> 照常推；其中仅含 already_signed 的独立 pushKey 分组仍静默跳过"""
        u_a = _mk_user(phone="13800138001", remark="新成功A", push_key="pk_active")
        u_b = _mk_user(phone="13800138002", remark="已打卡B", push_key="pk_done")
        os.environ["IS_FALLBACK_RUN"] = "false"
        os.environ["FORCE_CHECKIN"] = "false"
        os.environ["SIGN_TYPE"] = "START"
        os.environ["ACCOUNT_STAGGER_MAX"] = "0"

        def fake_send_mixed(user, timeout=10):
            label = account_config.format_account_label(user["remark"], user["phone"])
            h = account_config.get_account_hash(user["phone"])
            if user["phone"] == "13800138001":
                send_sign_in._record_outcome(
                    f"{label}工学云上班打卡成功！\n",
                    "START", "success", "工学云上班打卡成功！",
                    account_hash=h, label=label, remark=user["remark"], push_key=user["pushKey"],
                )
            else:
                send_sign_in._record_outcome(
                    f"{label} 已打过上班卡, 任务跳过。\n",
                    "START", "already_signed", "今日已打卡（跳过）",
                    account_hash=h, label=label, remark=user["remark"], push_key=user["pushKey"],
                )

        pushed_tokens = []
        with tempfile.TemporaryDirectory() as tmpdir:
            os.environ["CHECKIN_STATE_FILE"] = os.path.join(tmpdir, "checkin_state.json")
            with (
                patch("modules.send_sign_in_threading.send_sign_in", side_effect=fake_send_mixed),
                patch("modules.send_sign_in_threading.push_to_pushplus", side_effect=lambda u, t, c, k: pushed_tokens.append(k)),
            ):
                send_sign_in_threading.send_sign_in_threading([u_a, u_b])
                silent = gongxueyun_auto._persist_checkin_state_and_check_skip([u_a, u_b], all_enabled_users=[u_a, u_b])

        self.assertEqual(pushed_tokens, ["pk_active"])
        self.assertFalse(silent)

    def test_primary_already_signed_with_invalid_users_still_pushes_and_does_not_skip(self):
        """主任务全部已打卡但存在 invalid_users -> 不静默，照常推 PushPlus 且不跳过后续通知"""
        u_a = _mk_user(phone="13800138001", remark="甲", push_key="pk_a")
        bad_b = {"label": "[坏账号/138****8002]", "pushKey": "pk_a", "reason": "缺少必填字段: password"}
        os.environ["IS_FALLBACK_RUN"] = "false"
        os.environ["FORCE_CHECKIN"] = "false"
        os.environ["SIGN_TYPE"] = "START"
        os.environ["ACCOUNT_STAGGER_MAX"] = "0"

        def fake_send_already(user, timeout=10):
            label = account_config.format_account_label(user["remark"], user["phone"])
            h = account_config.get_account_hash(user["phone"])
            send_sign_in._record_outcome(
                f"{label} 已打过上班卡, 任务跳过。\n",
                "START", "already_signed", "今日已打卡（跳过）",
                account_hash=h, label=label, remark=user["remark"], push_key=user["pushKey"],
            )

        with tempfile.TemporaryDirectory() as tmpdir:
            os.environ["CHECKIN_STATE_FILE"] = os.path.join(tmpdir, "checkin_state.json")
            with (
                patch("modules.send_sign_in_threading.send_sign_in", side_effect=fake_send_already),
                patch("modules.send_sign_in_threading.push_to_pushplus") as mock_pp,
            ):
                send_sign_in_threading.send_sign_in_threading([u_a], invalid_users=[bad_b])
                silent = gongxueyun_auto._persist_checkin_state_and_check_skip(
                    [u_a], all_enabled_users=[u_a], invalid_users=[bad_b]
                )

        mock_pp.assert_called_once()
        self.assertIn("配置无效", mock_pp.call_args.args[2])
        self.assertFalse(silent)

    def test_fallback_all_already_signed_still_silently_skips_push(self):
        """兜底任务全部 already_signed 且无坏账号 -> 保持原行为，不推 PushPlus 且返回 silent_skip=True"""
        u_a = _mk_user(phone="13800138001", remark="甲", push_key="pk_a")
        os.environ["IS_FALLBACK_RUN"] = "true"
        os.environ["FORCE_CHECKIN"] = "false"
        os.environ["SIGN_TYPE"] = "START"
        os.environ["ACCOUNT_STAGGER_MAX"] = "0"

        def fake_send_already(user, timeout=10):
            label = account_config.format_account_label(user["remark"], user["phone"])
            h = account_config.get_account_hash(user["phone"])
            send_sign_in._record_outcome(
                f"{label} 已打过上班卡, 任务跳过。\n",
                "START", "already_signed", "今日已打卡（跳过）",
                account_hash=h, label=label, remark=user["remark"], push_key=user["pushKey"],
            )

        with tempfile.TemporaryDirectory() as tmpdir:
            os.environ["CHECKIN_STATE_FILE"] = os.path.join(tmpdir, "checkin_state.json")
            with (
                patch("modules.send_sign_in_threading.send_sign_in", side_effect=fake_send_already),
                patch("modules.send_sign_in_threading.push_to_pushplus") as mock_pp,
            ):
                send_sign_in_threading.send_sign_in_threading([u_a])
                silent = gongxueyun_auto._persist_checkin_state_and_check_skip([u_a], all_enabled_users=[u_a])

        mock_pp.assert_not_called()
        self.assertTrue(silent)


if __name__ == "__main__":
    unittest.main()
