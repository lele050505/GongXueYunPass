import os
import json
import unittest
from unittest.mock import MagicMock, patch
import requests
import compat_adapter
import gongxueyun_auto
from modules import save_user_info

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

        user_env_str = os.environ.get("USER")
        self.assertIsNotNone(user_env_str)
        loaded = json.loads(user_env_str)
        self.assertEqual(loaded[0]["phone"], "13900139000")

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

if __name__ == "__main__":
    unittest.main()
