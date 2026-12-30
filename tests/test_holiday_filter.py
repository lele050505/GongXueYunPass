import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import gongxueyun_auto
from modules import holiday_filter


class TestHolidayFilter(unittest.TestCase):
    def setUp(self):
        self._env_backup = dict(os.environ)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env_backup)

    def test_normal_sunday_skips(self):
        """普通周日（非调休补班）跳过打卡"""
        should_checkin, reason = holiday_filter.check_workday_status(datetime(2026, 1, 11))
        self.assertFalse(should_checkin)
        self.assertIn("周日", reason)

        # UTC 时间 2026-01-10 18:00 对应北京时间 2026-01-11 02:00（周日），同样跳过
        utc_dt = datetime(2026, 1, 10, 18, 0, tzinfo=timezone.utc)
        should_utc, reason_utc = holiday_filter.check_workday_status(utc_dt)
        self.assertFalse(should_utc)
        self.assertIn("周日", reason_utc)

    def test_new_year_holiday_skips(self):
        """2026 元旦假期（1月1日-3日）及 2027 元旦假期均跳过打卡"""
        for dt in (
            datetime(2026, 1, 1),
            datetime(2026, 1, 2),
            datetime(2026, 1, 3),
            datetime(2027, 1, 1),
        ):
            should_checkin, reason = holiday_filter.check_workday_status(dt)
            self.assertFalse(should_checkin, f"{dt} 应跳过")
            self.assertIn("元旦", reason)

    def test_compensatory_workday_weekend_runs(self):
        """调休补班的周日与周六均正常打卡（补班优先于周日跳过和 WORK_ON_SATURDAY=false）"""
        os.environ["WORK_ON_SATURDAY"] = "false"

        # 2026-01-04 周日（元旦调休补班）
        ok_sun, reason_sun = holiday_filter.check_workday_status(datetime(2026, 1, 4))
        self.assertTrue(ok_sun)
        self.assertIn("补班", reason_sun)

        # 2026-09-20 周日（国庆调休补班）
        ok_sun2, reason_sun2 = holiday_filter.check_workday_status(datetime(2026, 9, 20))
        self.assertTrue(ok_sun2)
        self.assertIn("补班", reason_sun2)

        # 2026-02-14 周六（春节调休补班，即使 WORK_ON_SATURDAY=false 也正常打）
        ok_sat, reason_sat = holiday_filter.check_workday_status(datetime(2026, 2, 14))
        self.assertTrue(ok_sat)
        self.assertIn("补班", reason_sat)

    def test_normal_workday_runs(self):
        """普通工作日正常打卡"""
        should_checkin, reason = holiday_filter.check_workday_status(datetime(2026, 1, 5))
        self.assertTrue(should_checkin)
        self.assertIn("工作日", reason)

    def test_fail_open_when_data_missing_or_corrupt(self):
        """节假日数据缺失、年份未覆盖或 JSON 损坏时 fail-open 正常打卡（宁可打不可漏打）"""
        # 1. 年份未覆盖（如 2030 年，哪怕是周日也 fail-open）
        ok_future_sun, reason_future = holiday_filter.check_workday_status(datetime(2030, 1, 6))
        self.assertTrue(ok_future_sun)
        self.assertIn("fail-open", reason_future)

        # 2. 数据文件不存在
        ok_missing, reason_missing = holiday_filter.check_workday_status(
            datetime(2026, 1, 1),
            data_file="/nonexistent/path/holidays_cn.json",
        )
        self.assertTrue(ok_missing)
        self.assertIn("fail-open", reason_missing)

        # 3. 数据文件 JSON 损坏
        with tempfile.TemporaryDirectory() as tmpdir:
            bad_file = os.path.join(tmpdir, "bad_holidays.json")
            with open(bad_file, "w", encoding="utf-8") as f:
                f.write("{broken json")
            ok_bad, reason_bad = holiday_filter.check_workday_status(
                datetime(2026, 1, 1),
                data_file=bad_file,
            )
            self.assertTrue(ok_bad)
            self.assertIn("fail-open", reason_bad)

    def test_run_task_silent_skip_on_holiday_and_force_checkin_bypass(self):
        """跳过时静默（不打卡、不推 PushPlus/邮件）；FORCE_CHECKIN=true 绕过跳过"""
        user = {
            "phone": "13800138001",
            "password": "pwd",
            "province": "浙江省",
            "city": "杭州市",
            "area": "西湖区",
            "address": "文三路",
            "longitude": "120.155070",
            "latitude": "30.274085",
            "remark": "测试号",
            "enable": True,
        }
        os.environ["USERS_JSON"] = json.dumps([user], ensure_ascii=False)
        os.environ["FORCE_CHECKIN"] = "false"
        os.environ["GITHUB_EVENT_NAME"] = "workflow_dispatch"
        os.environ["SIGN_TYPE"] = "START"

        with tempfile.TemporaryDirectory() as tmpdir:
            os.environ["CHECKIN_STATE_FILE"] = os.path.join(tmpdir, "checkin_state.json")
            with (
                patch("modules.holiday_filter.check_workday_status", return_value=(False, "今日为周日休息日，自动跳过打卡")),
                patch("gongxueyun_auto.send_sign_in_threading") as mock_sign,
                patch("gongxueyun_auto.compat_adapter.notify_all") as mock_notify,
                patch("gongxueyun_auto.send_email") as mock_email,
            ):
                res = gongxueyun_auto.run_task(mode="auto")

            self.assertEqual(res.get("status"), "skipped")
            self.assertIn("周日", res.get("reason", ""))
            mock_sign.assert_not_called()
            mock_notify.assert_not_called()
            mock_email.assert_not_called()

        # FORCE_CHECKIN=true 时绕过休息日跳过
        os.environ["FORCE_CHECKIN"] = "true"
        os.environ["SIGN_TYPE"] = "END"
        with (
            patch("modules.holiday_filter.check_workday_status", return_value=(False, "今日为周日休息日，自动跳过打卡")),
            patch("gongxueyun_auto.setup_proxy"),
            patch("gongxueyun_auto.send_sign_in_threading", return_value=["ok"]) as mock_sign_force,
            patch("gongxueyun_auto._persist_checkin_state_and_check_skip", return_value=False),
            patch("gongxueyun_auto.submit_reports", return_value={"status": "skipped", "message": "ok"}),
            patch("gongxueyun_auto.compat_adapter.notify_all"),
            patch("gongxueyun_auto.send_email"),
        ):
            gongxueyun_auto.run_task(mode="auto")

        mock_sign_force.assert_called_once()


if __name__ == "__main__":
    unittest.main()
