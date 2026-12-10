# FILE_BUILD: bld-20261210T0945Z-8d3e1a42 | tests/test_smoke.py
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

ROOT_DIR = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import automation  # noqa: E402
import config  # noqa: E402
import index  # noqa: E402
import storage  # noqa: E402
import yandex_oauth  # noqa: E402
import yandex_ui_api  # noqa: E402


class SmokeContractsTest(unittest.TestCase):
    def test_v1_ping_and_unauthorized(self) -> None:
        ping = index.handler({"path": "/v1.0", "httpMethod": "GET", "headers": {}, "body": ""})
        self.assertEqual(ping["statusCode"], 200)
        self.assertEqual(json.loads(ping["body"]), {"status": "ok"})

        unauth = index.handler({"path": "/v1.0/user/devices", "httpMethod": "GET", "headers": {}, "body": ""})
        self.assertEqual(unauth["statusCode"], 401)
        self.assertEqual(json.loads(unauth["body"])["error"], "unauthorized")

    def test_uya_discovery_query_action_unlink(self) -> None:
        token = yandex_oauth.pack_token({"user_id": "ic-test-user", "ts": 1700000000})
        headers = {"Authorization": f"Bearer {token}", "X-Request-Id": "req-smoke-1"}

        sample_dev = {
            "user_id": "ic-test-user",
            "device_id": "dev-ac-1",
            "device_name": "Умный кондиционер спальня",
            "ir_hub_id": "hub-1",
            "sensor_id": "hub-1",
            "assumed_is_on": False,
            "season_mode": "winter",
            "vacation_mode": False,
            "target_temp_c": 18.0,
            "temperature_c": 17.5,
            "humidity_pct": 50.0,
        }
        sample_rule = {
            "user_id": "ic-test-user",
            "device_id": "dev-ac-1",
            "auto_enabled": True,
            "hysteresis_c": 0.5,
            "temp_offset_winter_c": 0.4,
            "temp_offset_summer_c": 0.0,
            "temp_offset_c": 0.0,
            "window_start": "21:00",
            "window_end": "10:00",
        }

        with (
            patch.object(storage, "ensure_base_secrets", return_value={}),
            patch.object(index, "ensure_base_secrets", return_value={}),
            patch.object(yandex_ui_api, "load_ic_devices", return_value=[sample_dev]),
            patch.object(yandex_ui_api, "load_ic_regulation_rules", return_value={"dev-ac-1": sample_rule}),
            patch.object(yandex_ui_api, "fetch_tuya_hub_climate", return_value={"ok": True, "temperature_c": 17.1, "humidity_pct": 51.0}),
            patch.object(yandex_ui_api, "upsert_ic_device", return_value=True),
            patch.object(yandex_ui_api, "upsert_ic_control_state", return_value=True),
            patch.object(yandex_ui_api, "send_ir_ac_power", return_value={"ok": True}),
            patch.object(yandex_ui_api, "append_log", return_value=None),
        ):
            disc = index.handler({"path": "/v1.0/user/devices", "httpMethod": "GET", "headers": headers, "body": ""})
            self.assertEqual(disc["statusCode"], 200)
            disc_body = json.loads(disc["body"])
            self.assertEqual(disc_body["request_id"], "req-smoke-1")
            self.assertEqual(disc_body["payload"]["devices"][0]["id"], "ic:dev-ac-1")

            qry = index.handler({
                "path": "/v1.0/user/devices/query",
                "httpMethod": "POST",
                "headers": headers,
                "body": json.dumps({"devices": [{"id": "ic:dev-ac-1"}]}),
            })
            self.assertEqual(qry["statusCode"], 200)
            qry_body = json.loads(qry["body"])
            self.assertEqual(qry_body["payload"]["devices"][0]["id"], "ic:dev-ac-1")

            act = index.handler({
                "path": "/v1.0/user/devices/action",
                "httpMethod": "POST",
                "headers": headers,
                "body": json.dumps({
                    "payload": {
                        "devices": [{
                            "id": "ic:dev-ac-1",
                            "capabilities": [{
                                "type": "devices.capabilities.on_off",
                                "state": {"instance": "on", "value": True},
                            }],
                        }]
                    }
                }),
            })
            self.assertEqual(act["statusCode"], 200)
            act_body = json.loads(act["body"])
            self.assertEqual(act_body["payload"]["devices"][0]["capabilities"][0]["state"]["action_result"]["status"], "DONE")

            unl = index.handler({"path": "/v1.0/user/unlink", "httpMethod": "POST", "headers": headers, "body": "{}"})
            self.assertEqual(unl["statusCode"], 200)
            self.assertEqual(json.loads(unl["body"])["request_id"], "req-smoke-1")


class SmokeTypesAndStorageTest(unittest.TestCase):
    def test_none_vs_zero_and_offsets(self) -> None:
        self.assertFalse(yandex_ui_api._is_valid_number(None))
        self.assertFalse(yandex_ui_api._is_valid_number(True))
        self.assertFalse(yandex_ui_api._is_valid_number(float("nan")))
        self.assertTrue(yandex_ui_api._is_valid_number(0.0))
        self.assertFalse(yandex_ui_api._is_valid_number(0.0, positive_only=True))

        self.assertEqual(
            storage.resolve_seasonal_temp_offset({"temp_offset_winter_c": 0.0, "temp_offset_c": -2.0}, "winter"),
            0.0,
        )
        self.assertEqual(
            storage.resolve_seasonal_temp_offset({"temp_offset_winter_c": None, "temp_offset_c": -1.5}, "winter"),
            -1.5,
        )

    def test_ydb_cold_start_empty_tables(self) -> None:
        with patch.object(storage, "_get_ydb_pool", return_value=None):
            self.assertEqual(storage.load_all_ic_devices(), [])
            self.assertEqual(storage.load_all_ic_regulation_rules(), {})
            self.assertEqual(storage.load_all_ic_control_states(), {})


class SmokeAutomationAndTimezoneTest(unittest.TestCase):
    def test_midnight_window_and_zoneinfo(self) -> None:
        in_night = datetime(2026, 12, 10, 22, 30, tzinfo=ZoneInfo("Europe/Podgorica"))
        out_day = datetime(2026, 12, 10, 14, 0, tzinfo=ZoneInfo("Europe/Podgorica"))
        in_ok, _ = storage.evaluate_regulation_window(in_night, "21:00", "10:00")
        out_ok, _ = storage.evaluate_regulation_window(out_day, "21:00", "10:00")
        self.assertTrue(in_ok)
        self.assertFalse(out_ok)

    def test_cron_calls_ensure_base_secrets_before_timezone_resolution(self) -> None:
        call_order: list[str] = []

        def fake_ensure_secrets(*args, **kwargs):
            call_order.append("ensure_base_secrets")
            return {("smart-ic", "tz_name"): "Europe/Moscow"}

        def fake_load_devices(*args, **kwargs):
            call_order.append("load_all_ic_devices")
            return []

        with (
            patch.object(index, "ensure_base_secrets", side_effect=fake_ensure_secrets),
            patch.object(index, "load_all_ic_devices", side_effect=fake_load_devices),
            patch.object(index, "load_all_ic_regulation_rules", return_value={}),
            patch.object(index, "load_all_ic_control_states", return_value={}),
        ):
            res = index._run_cron_telemetry_poll()
            self.assertIn("points_written", res)
            self.assertGreaterEqual(len(call_order), 2)
            self.assertEqual(call_order[0], "ensure_base_secrets")

    def test_relay_control_window_and_hysteresis(self) -> None:
        dev = {
            "user_id": "ic-u1",
            "device_id": "dev-1",
            "device_name": "Спальня",
            "ir_hub_id": "hub-1",
            "assumed_is_on": True,
            "vacation_mode": False,
            "season_mode": "winter",
            "target_temp_c": 18.0,
        }
        rule = {
            "auto_enabled": True,
            "hysteresis_c": 0.5,
            "overshoot_margin_c": 2.0,
            "temp_offset_winter_c": 0.4,
            "min_hold_minutes": 15,
            "gradient_check_min_delta_c": 0.1,
        }
        now_utc = datetime(2026, 12, 10, 9, 5, tzinfo=timezone.utc)
        with (
            patch.object(automation, "send_ir_ac_power", return_value={"ok": True}),
            patch.object(automation, "update_ic_device_power", return_value=True),
            patch.object(automation, "upsert_ic_control_state", return_value=True),
            patch.object(automation, "append_log", return_value=None),
        ):
            out_win = automation.evaluate_and_apply_ic_control(
                dev=dev,
                rule=rule,
                ctrl=None,
                raw_temp_c=17.5,
                now_utc=now_utc,
                in_window=False,
            )
            self.assertEqual(out_win["action"], "off")
            self.assertEqual(out_win["reason"], "out_of_window_forced_off")

            # Inside window, t_eff = 18.2 + 0.4 = 18.6 >= 18.5 -> turn off
            in_win_off = automation.evaluate_and_apply_ic_control(
                dev=dev,
                rule=rule,
                ctrl=None,
                raw_temp_c=18.2,
                now_utc=now_utc,
                in_window=True,
            )
            self.assertEqual(in_win_off["action"], "off")

            # Inside window, OFF and t_eff = 0.0 + 0.4 = 0.4 <= 17.5 -> turn on (0.0 C must not be treated as None)
            dev_off = {**dev, "assumed_is_on": False}
            in_win_zero = automation.evaluate_and_apply_ic_control(
                dev=dev_off,
                rule=rule,
                ctrl=None,
                raw_temp_c=0.0,
                now_utc=now_utc,
                in_window=True,
            )
            self.assertEqual(in_win_zero["action"], "on")
            self.assertEqual(in_win_zero["t_eff"], 0.4)


class SmokeSettingsTest(unittest.TestCase):
    def test_settings_render_and_save_timezone(self) -> None:
        anon_res = yandex_oauth.handle_settings({"httpMethod": "GET", "headers": {}, "body": ""})
        self.assertEqual(anon_res["statusCode"], 200)
        self.assertIn('name="action" value="login"', anon_res["body"])

        cookie_token = yandex_oauth.pack_token({"user_id": "ic-test-user", "ts": 1700000000})
        headers = {"Cookie": f"smart_ic_settings_auth={cookie_token}"}
        saved_tz: list[tuple[str, str, str]] = []

        def fake_set_secret(scope: str, key: str, val: str, wait_timeout: float = 1.5) -> bool:
            saved_tz.append((scope, key, val))
            return True

        with (
            patch.object(yandex_oauth, "set_secret", side_effect=fake_set_secret),
            patch.object(yandex_oauth, "get_active_tz_name", return_value="Europe/Podgorica"),
            patch.object(yandex_oauth, "get_active_tz", return_value=ZoneInfo("Europe/Podgorica")),
            patch.object(yandex_oauth, "sync_ic_devices", return_value=(1, 0)),
            patch.object(yandex_oauth, "sync_ic_regulation_windows", return_value=1),
            patch.object(yandex_oauth, "list_tuya_ir_hubs_with_acs", return_value=[]),
            patch.object(yandex_oauth, "load_ic_devices", return_value=[]),
            patch.object(yandex_oauth, "load_ic_regulation_rules", return_value={}),
            patch.object(yandex_oauth, "append_log", return_value=None),
        ):
            post_res = yandex_oauth.handle_settings({
                "httpMethod": "POST",
                "headers": headers,
                "body": "action=save&tz_name=Europe%2FBerlin&count=0",
            })
            self.assertEqual(post_res["statusCode"], 200)
            self.assertIn(("smart-ic", "tz_name", "Europe/Berlin"), saved_tz)


class SmokeBuildHygieneTest(unittest.TestCase):
    def test_debug_mode_default_off_and_ps1_tz_default(self) -> None:
        self.assertFalse(config.DEBUG_MODE)
        ps1 = (ROOT_DIR / "dump-state.ps1").read_text(encoding="utf-8")
        self.assertIn("[int]$TzOffsetHours = 1,", ps1)

    def test_file_build_tags_paired(self) -> None:
        checked = 0
        for folder in ("src", "tests", "db"):
            p_dir = ROOT_DIR / folder
            if not p_dir.exists():
                continue
            for fp in p_dir.iterdir():
                if fp.suffix in (".py", ".yaml", ".yql"):
                    lines = fp.read_text(encoding="utf-8").splitlines()
                    if not lines:
                        continue
                    self.assertIn("FILE_BUILD:", lines[0], str(fp))
                    self.assertIn("BUILD_END:", lines[-1], str(fp))
                    checked += 1
        ps1_lines = (ROOT_DIR / "dump-state.ps1").read_text(encoding="utf-8").splitlines()
        self.assertIn("FILE_BUILD:", ps1_lines[0])
        self.assertIn("BUILD_END:", ps1_lines[-1])
        self.assertGreaterEqual(checked, 6)


if __name__ == "__main__":
    unittest.main()
# BUILD_END: bld-20261210T0945Z-8d3e1a42 | tests/test_smoke.py | offline QA smoke suite for smart-ic contracts, ZoneInfo cold-start, relay control and dump-state.ps1
