# FILE_BUILD: bld-20261218T1008Z-d7f3a9c4 | tests/test_smoke.py
import ast
import json
import re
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

import automation
import tuya_client  # noqa: E402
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

    def test_all_storage_yql_queries_match_schema(self) -> None:
        schema_txt = (ROOT_DIR / "db" / "schema.yql").read_text(encoding="utf-8")
        schema_cols: dict[str, set[str]] = {}
        for m in re.finditer(
            r"CREATE\s+TABLE\s+([a-zA-Z0-9_]+)\s*\((.*?)\)\s*(?:WITH\s*\(.*?\))?\s*;",
            schema_txt,
            re.DOTALL | re.IGNORECASE,
        ):
            tname = m.group(1)
            cols = {
                ln.strip().split()[0].strip(",")
                for ln in m.group(2).splitlines()
                if ln.strip() and not ln.strip().startswith("--") and not ln.strip().upper().startswith("PRIMARY KEY")
            }
            schema_cols[tname] = cols

        self.assertGreaterEqual(len(schema_cols), 5)

        storage_txt = (SRC_DIR / "storage.py").read_text(encoding="utf-8")
        tree = ast.parse(storage_txt)

        checked_queries = 0
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
                continue
            q = node.value
            q_upper = q.upper()

            for m in re.finditer(r"\bSELECT\s+(.*?)\s+FROM\s+([a-zA-Z0-9_]+)\b", q, re.DOTALL | re.IGNORECASE):
                select_part, tname = m.group(1), m.group(2)
                self.assertIn(tname, schema_cols, f"Unknown table in SELECT (line {node.lineno}): {tname}")
                checked_queries += 1
                if select_part.strip() == "*":
                    continue
                for item in select_part.split(","):
                    expr = re.sub(r"\s+AS\s+[a-zA-Z0-9_]+\s*$", "", item.strip(), flags=re.IGNORECASE).strip()
                    agg = re.match(r"^(?:MIN|MAX|COUNT|SUM|AVG)\s*\(\s*([a-zA-Z0-9_*]+)\s*\)$", expr, re.IGNORECASE)
                    col = agg.group(1) if agg else expr
                    if col == "*":
                        continue
                    self.assertIn(col, schema_cols[tname], f"SELECT column '{col}' missing in {tname} (line {node.lineno})")

            for m in re.finditer(r"\b(?:UPSERT|INSERT)\s+INTO\s+([a-zA-Z0-9_]+)\s*\((.*?)\)", q, re.DOTALL | re.IGNORECASE):
                tname, cols_part = m.group(1), m.group(2)
                self.assertIn(tname, schema_cols, f"Unknown table in UPSERT/INSERT (line {node.lineno}): {tname}")
                checked_queries += 1
                for item in cols_part.split(","):
                    col = item.strip()
                    if col:
                        self.assertIn(col, schema_cols[tname], f"UPSERT column '{col}' missing in {tname} (line {node.lineno})")

            for m in re.finditer(
                r"\bUPDATE\s+([a-zA-Z0-9_]+)\s+SET\s+(.*?)(?:\bWHERE\b|;|$)",
                q,
                re.DOTALL | re.IGNORECASE,
            ):
                tname, set_part = m.group(1), m.group(2)
                self.assertIn(tname, schema_cols, f"Unknown table in UPDATE (line {node.lineno}): {tname}")
                checked_queries += 1
                for assign in set_part.split(","):
                    if "=" not in assign:
                        continue
                    col = assign.split("=", 1)[0].strip()
                    if col:
                        self.assertIn(col, schema_cols[tname], f"UPDATE column '{col}' missing in {tname} (line {node.lineno})")

            if "ALTER TABLE" in q_upper:
                m_alt = re.search(r"ALTER\s+TABLE\s+([a-zA-Z0-9_]+)\s+ADD\s+COLUMN", q, re.IGNORECASE)
                if m_alt:
                    self.assertIn(m_alt.group(1), schema_cols, f"Unknown table in ALTER TABLE (line {node.lineno})")

        for col, _, _, _ in storage._IC_RULE_COMMON_FIELDS:
            self.assertIn(col, schema_cols["ic_regulation_rules"])
            self.assertIn(col, schema_cols["ic_room_profiles"])
            checked_queries += 1
        self.assertGreaterEqual(checked_queries, 18)

        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "ensure_ic_regulation_columns":
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Assign):
                        for tgt in sub.targets:
                            if isinstance(tgt, ast.Name) and tgt.id == "rule_cols" and isinstance(sub.value, ast.Tuple):
                                for elt in sub.value.elts:
                                    if isinstance(elt, ast.Tuple) and elt.elts and isinstance(elt.elts[0], ast.Constant):
                                        col_name = str(elt.elts[0].value)
                                        self.assertIn(
                                            col_name,
                                            schema_cols["ic_regulation_rules"],
                                            f"Auto-migration column '{col_name}' missing in db/schema.yql",
                                        )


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

    def test_cron_telemetry_poll_writes_point_and_isolates_device_error(self) -> None:
        devs = [
            {
                "user_id": "ic-u1",
                "device_id": "dev-err",
                "device_name": "Гостиная",
                "ir_hub_id": "hub-1",
                "sensor_id": "hub-1",
                "assumed_is_on": True,
                "vacation_mode": False,
                "season_mode": "winter",
                "target_temp_c": 20.0,
            },
            {
                "user_id": "ic-u1",
                "device_id": "dev-ok",
                "device_name": "Спальня",
                "ir_hub_id": "hub-2",
                "sensor_id": "hub-2",
                "assumed_is_on": False,
                "vacation_mode": False,
                "season_mode": "winter",
                "target_temp_c": 18.5,
            },
        ]
        rules = {
            ("ic-u1", "dev-err"): {"auto_enabled": True, "window_start": "", "window_end": ""},
            ("ic-u1", "dev-ok"): {"auto_enabled": True, "window_start": "", "window_end": ""},
        }
        written_pts = []
        logged_errors = []

        def fake_eval(dev, **kwargs):
            if dev["device_id"] == "dev-err":
                raise RuntimeError("boom")
            return {"action": "none", "ok": True, "assumed_is_on": False, "fsm_state": "IDLE_OFF", "t_eff": 18.6}

        def fake_append_pt(uid, row, wait_timeout=1.5):
            written_pts.append((uid, row))
            return True

        def fake_log(uid, event, details=None, level="info"):
            if event == "cron_device_poll_error":
                logged_errors.append((uid, details))

        with (
            patch.object(index, "ensure_base_secrets", return_value={}),
            patch.object(index, "load_all_ic_devices", return_value=devs),
            patch.object(index, "load_all_ic_regulation_rules", return_value=rules),
            patch.object(index, "load_all_ic_control_states", return_value={}),
            patch.object(index, "fetch_tuya_hub_climate", return_value={"ok": True, "temperature_c": 18.6, "humidity_pct": 40.0}),
            patch.object(index, "fetch_ir_ac_status", return_value={"ok": True, "is_on": False}),
            patch.object(index, "update_ic_device_telemetry", return_value=True),
            patch.object(index, "evaluate_and_apply_ic_control", side_effect=fake_eval),
            patch.object(index, "load_last_ic_telemetry_point", return_value=None),
            patch.object(index, "append_ic_telemetry_point", side_effect=fake_append_pt),
            patch.object(index, "append_log", side_effect=fake_log),
        ):
            res = index._run_cron_telemetry_poll()

        self.assertTrue(res["ok"])
        self.assertEqual(res["points_written"], 1)
        self.assertEqual(len(written_pts), 1)
        self.assertEqual(written_pts[0][1]["device_id"], "dev-ok")
        self.assertEqual(written_pts[0][1]["temperature_c"], 18.6)
        self.assertEqual(len(logged_errors), 1)
        self.assertEqual(logged_errors[0][1]["device_id"], "dev-err")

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
            "window_start": "22:00",
            "window_end": "09:00",
            "gradient_check_min_delta_c": 0.1,
        }
        now_utc = datetime(2026, 12, 10, 9, 5, tzinfo=timezone.utc)
        now_local_grace = datetime(2026, 12, 10, 9, 5, tzinfo=ZoneInfo("Europe/Podgorica"))
        now_local_morning = datetime(2026, 12, 10, 7, 30, tzinfo=ZoneInfo("Europe/Podgorica"))
        with (
            patch.object(automation, "send_ir_ac_power", return_value={"ok": True}),
            patch.object(automation, "update_ic_device_power", return_value=True),
            patch.object(automation, "upsert_ic_control_state", return_value=True),
            patch.object(automation, "append_log", return_value=None),
        ):
            # Inside close grace [09:00; 09:15) -> one-time forced OFF
            out_win = automation.evaluate_and_apply_ic_control(
                dev=dev,
                rule=rule,
                ctrl={"fsm_state": "ACTIVE_ON"},
                raw_temp_c=17.5,
                now_utc=now_utc,
                in_window=False,
                now_local=now_local_grace,
            )
            self.assertEqual(out_win["action"], "off")
            self.assertEqual(out_win["reason"], "out_of_window_forced_off")

            # Already OUT_OF_WINDOW -> passive (do not turn off manual start again)
            out_win_repeat = automation.evaluate_and_apply_ic_control(
                dev=dev,
                rule=rule,
                ctrl={"fsm_state": "OUT_OF_WINDOW"},
                raw_temp_c=17.5,
                now_utc=now_utc,
                in_window=False,
                now_local=now_local_grace,
            )
            self.assertEqual(out_win_repeat["action"], "none")
            self.assertEqual(out_win_repeat["reason"], "out_of_window_passive")

            # Outside close grace (e.g. 07:30 manual start before window) -> passive
            out_win_passive = automation.evaluate_and_apply_ic_control(
                dev=dev,
                rule=rule,
                ctrl=None,
                raw_temp_c=17.5,
                now_utc=now_utc,
                in_window=False,
                now_local=now_local_morning,
            )
            self.assertEqual(out_win_passive["action"], "none")
            self.assertEqual(out_win_passive["reason"], "out_of_window_passive")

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
    def setUp(self) -> None:
        yandex_oauth._SETTINGS_TABLE_CACHE.clear()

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


    def test_settings_params_tab_render(self) -> None:
        cookie_token = yandex_oauth.pack_token({"user_id": "ic-test-user", "ts": 1700000000})
        headers = {"Cookie": f"smart_ic_settings_auth={cookie_token}"}
        devs = [
            {
                "user_id": "ic-test-user",
                "device_id": "dev-bed-1",
                "device_name": "Спальня",
                "season_mode": "winter",
                "target_temp_c": 18.0,
                "vacation_mode": False,
                "assumed_is_on": True,
                "temperature_c": 17.5,
                "humidity_pct": 52.0,
            }
        ]
        rules = {
            "dev-bed-1": {
                "auto_enabled": True,
                "predictive_enabled": True,
                "hysteresis_c": 0.5,
                "overshoot_margin_c": 2.0,
                "temp_offset_winter_c": 0.4,
                "temp_offset_summer_c": 0.0,
                "window_start": "21:00",
                "window_end": "10:00",
                "min_hold_minutes": 20,
                "startup_delay_minutes": 5,
                "max_on_minutes": 90,
                "max_off_minutes": 120,
                "plateau_check_minutes": 50,
                "plateau_slope_c_h": 0.08,
                "plateau_rest_minutes": 35,
                "ols_window_minutes": 30,
                "look_ahead_minutes": 15,
                "min_r2": 0.55,
                "min_slope_c_h": 0.15,
                "min_points": 5,
                "smooth_points": 3,
                "gradient_check_min_delta_c": 0.1,
                "max_retry_count": 3,
            }
        }
        ctrl = {
            "fsm_state": "ACTIVE_HOLD_ON",
            "hold_until": "2026-12-10T20:25:00Z",
            "last_slope_c_h": 0.32,
            "last_predicted_temp_c": 18.1,
            "last_reason": "relay_on",
        }
        with (
            patch.object(yandex_oauth, "get_active_tz_name", return_value="Europe/Podgorica"),
            patch.object(yandex_oauth, "get_active_tz", return_value=ZoneInfo("Europe/Podgorica")),
            patch.object(yandex_oauth, "load_ic_devices", return_value=devs),
            patch.object(yandex_oauth, "load_ic_regulation_rules", return_value=rules),
            patch.object(yandex_oauth, "load_ic_control_state", return_value=ctrl),
            patch.object(yandex_oauth, "list_tuya_ir_hubs_with_acs", side_effect=AssertionError("should not call Tuya")),
        ):
            res = yandex_oauth.handle_settings({
                "httpMethod": "GET",
                "headers": headers,
                "queryStringParameters": {"tab": "params"},
                "body": "",
            })
        self.assertEqual(res["statusCode"], 200)
        body = res["body"]
        self.assertIn("Спальня", body)
        self.assertIn("dev-bed-1", body)
        self.assertIn("startup_delay_minutes", body)
        self.assertIn("итого ON: 25 мин", body)
        self.assertIn("ACTIVE_HOLD_ON", body)
        self.assertIn("relay_on", body)
        self.assertIn("0 °C", body)

    def test_settings_temp_offset_step_0_1(self) -> None:
        self.assertEqual(yandex_oauth._parse_temp_offset("0.4"), 0.4)
        self.assertEqual(yandex_oauth._parse_temp_offset("-0.7"), -0.7)
        self.assertEqual(yandex_oauth._parse_temp_offset("0.0"), 0.0)
        self.assertEqual(yandex_oauth._parse_temp_offset("12.0"), 10.0)
        self.assertEqual(yandex_oauth._parse_temp_offset("-12.0"), -10.0)
        self.assertEqual(yandex_oauth._parse_temp_offset(float("nan"), fallback=0.2), 0.2)

        cookie_token = yandex_oauth.pack_token({"user_id": "ic-test-user", "ts": 1700000000})
        headers = {"Cookie": f"smart_ic_settings_auth={cookie_token}"}
        hubs = [
            {
                "hub_id": "hub-1",
                "hub_name": "Пульт",
                "acs": [{"device_id": "dev-bed-1", "device_name": "Спальня"}],
            }
        ]
        devs = [
            {
                "user_id": "ic-test-user",
                "device_id": "dev-bed-1",
                "device_name": "Спальня",
                "ir_hub_id": "hub-1",
                "sensor_id": "hub-1",
                "season_mode": "winter",
                "target_temp_c": 18.0,
            }
        ]
        rules = {
            "dev-bed-1": {
                "temp_offset_winter_c": 0.4,
                "temp_offset_summer_c": -0.7,
                "window_start": "21:00",
                "window_end": "10:00",
            }
        }
        captured_rules = []
        captured_devs = []

        def fake_upsert_rule(uid, did, rule_obj, wait_timeout=1.5):
            captured_rules.append(dict(rule_obj))
            return True

        def fake_upsert_dev(uid, dev_obj, wait_timeout=1.5):
            captured_devs.append(dict(dev_obj))
            return True

        with (
            patch.object(yandex_oauth, "get_active_tz_name", return_value="Europe/Podgorica"),
            patch.object(yandex_oauth, "get_active_tz", return_value=ZoneInfo("Europe/Podgorica")),
            patch.object(yandex_oauth, "list_tuya_ir_hubs_with_acs", return_value=hubs),
            patch.object(yandex_oauth, "load_ic_devices", return_value=devs),
            patch.object(yandex_oauth, "load_ic_regulation_rules", return_value=rules),
            patch.object(yandex_oauth, "load_ic_control_state", return_value={}),
            patch.object(yandex_oauth, "sync_ic_devices", return_value=(1, 0)),
            patch.object(yandex_oauth, "upsert_ic_regulation_rule", side_effect=fake_upsert_rule),
            patch.object(yandex_oauth, "upsert_ic_device", side_effect=fake_upsert_dev),
            patch.object(yandex_oauth, "append_log", return_value=None),
        ):
            # Settings tab is now binding-only (no offset/window fields)
            settings_res = yandex_oauth.handle_settings({"httpMethod": "GET", "headers": headers, "body": ""})
            self.assertEqual(settings_res["statusCode"], 200)
            self.assertNotIn("offset_winter_0", settings_res["body"])

            # Profiles tab has step=0.1 offsets & regulation params
            ctrl_res = yandex_oauth.handle_settings({
                "httpMethod": "GET",
                "headers": headers,
                "queryStringParameters": {"tab": "profiles", "device_id": "dev-bed-1"},
            })
            self.assertEqual(ctrl_res["statusCode"], 200)
            self.assertIn('name="offset_winter" min="-10" max="10" step="0.1" value="0.4"', ctrl_res["body"])
            self.assertIn('name="offset_summer" min="-10" max="10" step="0.1" value="-0.7"', ctrl_res["body"])

            post_res = yandex_oauth.handle_settings({
                "httpMethod": "POST",
                "headers": headers,
                "body": (
                    "action=control_params&device_id=dev-bed-1&season_mode=winter&target_temp_c=18.0"
                    "&win_start=21%3A00&win_end=10%3A00&offset_winter=0.4&offset_summer=-0.7&hysteresis_c=0.5"
                ),
            })
            self.assertEqual(post_res["statusCode"], 200)
            self.assertEqual(len(captured_rules), 1)
            self.assertEqual(captured_rules[0]["temp_offset_winter_c"], 0.4)
            self.assertEqual(captured_rules[0]["temp_offset_summer_c"], -0.7)
            self.assertEqual(captured_rules[0]["hysteresis_c"], 0.5)
            self.assertEqual(len(captured_devs), 1)
            self.assertEqual(captured_devs[0]["target_temp_c"], 18.0)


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



class SmokeAdaptiveRegulationTest(unittest.TestCase):
    def setUp(self) -> None:
        yandex_oauth._SETTINGS_TABLE_CACHE.clear()

    def test_rule_defaults_and_row_mapping(self) -> None:
        rule = storage.default_ic_regulation_rule("ic-u1", "dev-1", "Спальня")
        self.assertEqual(rule["startup_delay_minutes"], 5)
        self.assertEqual(rule["max_on_minutes"], 0)
        self.assertEqual(rule["max_off_minutes"], 0)
        self.assertEqual(rule["plateau_check_minutes"], 0)
        self.assertAlmostEqual(rule["plateau_slope_c_h"], 0.08)
        self.assertEqual(rule["plateau_rest_minutes"], 35)

        mapped = storage._row_to_ic_regulation_rule({
            "user_id": "ic-u1",
            "device_id": "dev-1",
            "min_hold_minutes": 20,
            "startup_delay_minutes": 5,
            "max_on_minutes": 90,
            "max_off_minutes": 120,
            "plateau_check_minutes": 50,
            "plateau_slope_c_h": 0.08,
            "plateau_rest_minutes": 35,
        })
        self.assertEqual(mapped["min_hold_minutes"], 20)
        self.assertEqual(mapped["startup_delay_minutes"], 5)
        self.assertEqual(mapped["max_on_minutes"], 90)
        self.assertEqual(mapped["max_off_minutes"], 120)
        self.assertEqual(mapped["plateau_check_minutes"], 50)
        self.assertEqual(mapped["plateau_rest_minutes"], 35)

    def test_asymmetric_hold_on_and_off(self) -> None:
        dev_off = {
            "user_id": "ic-u1",
            "device_id": "dev-1",
            "device_name": "Спальня",
            "ir_hub_id": "hub-1",
            "assumed_is_on": False,
            "vacation_mode": False,
            "season_mode": "winter",
            "target_temp_c": 18.0,
        }
        rule = {
            "auto_enabled": True,
            "predictive_enabled": False,
            "hysteresis_c": 0.5,
            "temp_offset_winter_c": 0.4,
            "min_hold_minutes": 20,
            "startup_delay_minutes": 5,
        }
        now_utc = datetime(2026, 12, 10, 22, 0, tzinfo=timezone.utc)
        captured_states = []

        def fake_upsert(uid, did, state, wait_timeout=1.5):
            captured_states.append(dict(state))
            return True

        with (
            patch.object(automation, "send_ir_ac_power", return_value={"ok": True}),
            patch.object(automation, "update_ic_device_power", return_value=True),
            patch.object(automation, "upsert_ic_control_state", side_effect=fake_upsert),
            patch.object(automation, "append_log", return_value=None),
        ):
            res_on = automation.evaluate_and_apply_ic_control(
                dev=dev_off, rule=rule, ctrl=None, raw_temp_c=17.0, now_utc=now_utc, in_window=True
            )
            self.assertEqual(res_on["action"], "on")
            self.assertEqual(captured_states[-1]["hold_until"], "2026-12-10T22:25:00Z")

            dev_on = {**dev_off, "assumed_is_on": True}
            res_off = automation.evaluate_and_apply_ic_control(
                dev=dev_on, rule=rule, ctrl=None, raw_temp_c=18.2, now_utc=now_utc, in_window=True
            )
            self.assertEqual(res_off["action"], "off")
            self.assertEqual(captured_states[-1]["hold_until"], "2026-12-10T22:20:00Z")

    def test_ols_predictive_off_plateau_and_cycle_limits(self) -> None:
        dev_on = {
            "user_id": "ic-u1",
            "device_id": "dev-1",
            "device_name": "Спальня",
            "ir_hub_id": "hub-1",
            "assumed_is_on": True,
            "vacation_mode": False,
            "season_mode": "winter",
            "target_temp_c": 18.0,
        }
        now_utc = datetime(2026, 12, 10, 23, 0, tzinfo=timezone.utc)
        rule = {
            "auto_enabled": True,
            "predictive_enabled": True,
            "hysteresis_c": 0.5,
            "temp_offset_winter_c": 0.4,
            "min_hold_minutes": 20,
            "startup_delay_minutes": 5,
            "ols_window_minutes": 30,
            "look_ahead_minutes": 15,
            "min_r2": 0.55,
            "min_slope_c_h": 0.15,
            "min_points": 5,
            "smooth_points": 3,
            "max_on_minutes": 90,
            "max_off_minutes": 120,
            "plateau_check_minutes": 50,
            "plateau_slope_c_h": 0.08,
            "plateau_rest_minutes": 35,
        }
        # 1. OLS predictive off: t_eff = 18.4 (< 18.5), slope = +0.8 C/h -> t_pred = 18.6 >= 18.5
        pts_rising = [
            (now_utc - timedelta(minutes=20), 18.13),
            (now_utc - timedelta(minutes=15), 18.20),
            (now_utc - timedelta(minutes=10), 18.27),
            (now_utc - timedelta(minutes=5), 18.33),
        ]
        ctrl_recent = {"fsm_state": "ACTIVE_ON", "window_reset_at": "2026-12-10T22:30:00Z"}
        with (
            patch.object(automation, "load_recent_ic_temp_points", return_value=pts_rising),
            patch.object(automation, "send_ir_ac_power", return_value={"ok": True}),
            patch.object(automation, "update_ic_device_power", return_value=True),
            patch.object(automation, "upsert_ic_control_state", return_value=True),
            patch.object(automation, "append_log", return_value=None),
        ):
            res_pred = automation.evaluate_and_apply_ic_control(
                dev=dev_on, rule=rule, ctrl=ctrl_recent, raw_temp_c=18.0, now_utc=now_utc, in_window=True
            )
            self.assertEqual(res_pred["action"], "off")
            self.assertEqual(res_pred["reason"], "predictive_winter_off")

        # 2. Thermal plateau off: ON 55 min, flat slope = 0.0 C/h, t_eff = 18.2 < 18.5
        pts_flat = [
            (now_utc - timedelta(minutes=20), 18.2),
            (now_utc - timedelta(minutes=15), 18.2),
            (now_utc - timedelta(minutes=10), 18.2),
            (now_utc - timedelta(minutes=5), 18.2),
        ]
        ctrl_plateau = {"fsm_state": "ACTIVE_ON", "window_reset_at": "2026-12-10T22:05:00Z"}
        captured_plateau = []
        with (
            patch.object(automation, "load_recent_ic_temp_points", return_value=pts_flat),
            patch.object(automation, "send_ir_ac_power", return_value={"ok": True}),
            patch.object(automation, "update_ic_device_power", return_value=True),
            patch.object(automation, "upsert_ic_control_state", side_effect=lambda u, d, s, **kw: captured_plateau.append(dict(s)) or True),
            patch.object(automation, "append_log", return_value=None),
        ):
            res_plat = automation.evaluate_and_apply_ic_control(
                dev=dev_on, rule=rule, ctrl=ctrl_plateau, raw_temp_c=17.8, now_utc=now_utc, in_window=True
            )
            self.assertEqual(res_plat["action"], "off")
            self.assertEqual(res_plat["reason"], "thermal_plateau_off")
            self.assertEqual(captured_plateau[-1]["hold_until"], "2026-12-10T23:35:00Z")

        # 3. max_off_minutes keepalive ON: OFF 125 min, t_eff = 17.8 < 18.0
        dev_off = {**dev_on, "assumed_is_on": False}
        ctrl_long_off = {"fsm_state": "IDLE_OFF", "window_reset_at": "2026-12-10T20:55:00Z"}
        with (
            patch.object(automation, "load_recent_ic_temp_points", return_value=[]),
            patch.object(automation, "send_ir_ac_power", return_value={"ok": True}),
            patch.object(automation, "update_ic_device_power", return_value=True),
            patch.object(automation, "upsert_ic_control_state", return_value=True),
            patch.object(automation, "append_log", return_value=None),
        ):
            res_keep = automation.evaluate_and_apply_ic_control(
                dev=dev_off, rule=rule, ctrl=ctrl_long_off, raw_temp_c=17.4, now_utc=now_utc, in_window=True
            )
            self.assertEqual(res_keep["action"], "on")
            self.assertEqual(res_keep["reason"], "max_off_keepalive_on")

    def test_settings_history_tab_render(self) -> None:
        cookie_token = yandex_oauth.pack_token({"user_id": "ic-test-user", "ts": 1700000000})
        headers = {"Cookie": f"smart_ic_settings_auth={cookie_token}"}
        devices = [
            {
                "device_id": "dev-bed",
                "device_name": "Спальня",
                "season_mode": "winter",
                "target_temp_c": 18.0,
                "vacation_mode": False,
                "assumed_is_on": True,
                "temperature_c": 17.8,
                "humidity_pct": 50,
            }
        ]
        rules = {
            "dev-bed": {
                "hysteresis_c": 0.5,
                "temp_offset_winter_c": 0.4,
                "temp_offset_summer_c": 0.0,
                "window_start": "21:00",
                "window_end": "10:00",
            }
        }
        min_ts = datetime(2026, 12, 9, 20, 5, tzinfo=timezone.utc)
        max_ts = datetime(2026, 12, 10, 8, 55, tzinfo=timezone.utc)
        pts = [
            {"ts": datetime(2026, 12, 9, 20, 15, tzinfo=timezone.utc), "temperature_c": 17.6, "assumed_is_on": True},
            {"ts": datetime(2026, 12, 9, 21, 0, tzinfo=timezone.utc), "temperature_c": 17.9, "assumed_is_on": True},
            {"ts": datetime(2026, 12, 9, 22, 0, tzinfo=timezone.utc), "temperature_c": 18.2, "assumed_is_on": False},
        ]

        with (
            patch.object(yandex_oauth, "get_active_tz_name", return_value="Europe/Podgorica"),
            patch.object(yandex_oauth, "get_active_tz", return_value=ZoneInfo("Europe/Podgorica")),
            patch.object(yandex_oauth, "load_ic_devices", return_value=devices),
            patch.object(yandex_oauth, "load_ic_regulation_rules", return_value=rules),
            patch.object(yandex_oauth, "load_ic_telemetry_bounds", return_value=(min_ts, max_ts)),
            patch.object(yandex_oauth, "load_ic_telemetry_range", return_value=pts),
            patch.object(yandex_oauth, "load_ic_control_state", return_value={}),
            patch.object(yandex_oauth, "list_tuya_ir_hubs_with_acs", side_effect=AssertionError("Should not call Tuya")),
        ):
            res = yandex_oauth.handle_settings(
                {"httpMethod": "GET", "headers": headers, "queryStringParameters": {"tab": "history"}}
            )
            self.assertEqual(res["statusCode"], 200)
            body = res["body"]
            self.assertIn('name="device_id"', body)
            self.assertIn('name="interval"', body)
            self.assertIn("09.12 21:00 - 10.12 10:00", body)
            self.assertIn("20:00", body)
            self.assertIn("11:00", body)
            self.assertIn("<svg ", body)
            self.assertIn("<polyline ", body)
            self.assertIn("Работа ON", body)
            self.assertIn("В коридоре", body)

            # Verify temperature_c (17.6..18.2) is NOT double-shifted by temp_offset (+0.4 -> 18.0..18.6)
            self.assertIn("17.6 / 18.2 °C", body)

            res_params = yandex_oauth.handle_settings(
                {"httpMethod": "GET", "headers": headers, "queryStringParameters": {"tab": "params"}}
            )
            self.assertIn("Целевая температура из Алисы", res_params["body"])
            self.assertNotIn("уставка", res_params["body"].lower())

    def test_load_ic_telemetry_range_matches_schema(self) -> None:
        schema_txt = (ROOT_DIR / "db" / "schema.yql").read_text(encoding="utf-8")
        m_tbl = re.search(r"CREATE TABLE ic_telemetry_points \((.*?)\)\s*WITH", schema_txt, re.S)
        self.assertIsNotNone(m_tbl)
        schema_cols = {
            line.strip().split()[0]
            for line in m_tbl.group(1).splitlines()
            if line.strip() and not line.strip().startswith("PRIMARY KEY")
        }

        captured_queries: list[str] = []

        class _FakeResult:
            rows = [
                {
                    "ts": "2026-12-10T07:00:47Z",
                    "raw_temp_c": 19.4,
                    "temperature_c": 18.4,
                    "humidity_pct": 47.0,
                    "assumed_is_on": True,
                    "fsm_state": "ACTIVE_HOLD_ON",
                    "season_mode": "winter",
                    "status": "window_entry",
                }
            ]

        def _fake_ydb_exec(q, params=None, wait_timeout=1.5, read_only=False):
            captured_queries.append(q)
            return [_FakeResult()]

        with patch.object(storage, "_ydb_exec", side_effect=_fake_ydb_exec):
            pts = storage.load_ic_telemetry_range(
                "ic-test",
                "dev-1",
                datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc),
                datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc),
            )
        self.assertEqual(len(pts), 1)
        self.assertEqual(pts[0]["temperature_c"], 18.4)
        self.assertEqual(pts[0]["raw_temp_c"], 19.4)
        m_sel = re.search(r"SELECT\s+(.*?)\s+FROM\s+ic_telemetry_points", captured_queries[0], re.S)
        self.assertIsNotNone(m_sel)
        selected_cols = {c.strip() for c in m_sel.group(1).split(",")}
        self.assertTrue(selected_cols.issubset(schema_cols), f"Unknown cols: {selected_cols - schema_cols}")


    def test_max_on_minutes_corridor_gate(self) -> None:
        now_utc = datetime(2026, 12, 10, 23, 0, tzinfo=timezone.utc)
        dev_on = {
            "user_id": "ic-test",
            "device_id": "dev-bed",
            "device_name": "Bedroom",
            "ir_hub_id": "hub-1",
            "season_mode": "winter",
            "target_temp_c": 18.0,
            "assumed_is_on": True,
        }
        rule = {
            "auto_enabled": True,
            "predictive_enabled": False,
            "hysteresis_c": 0.5,
            "overshoot_margin_c": 2.0,
            "temp_offset_winter_c": 0.0,
            "min_hold_minutes": 20,
            "max_on_minutes": 90,
            "plateau_check_minutes": 0,
        }
        ctrl_long_on = {
            "fsm_state": "ACTIVE_ON",
            "window_reset_at": "2026-12-10T21:00:00Z",
        }
        with (
            patch.object(automation, "send_ir_ac_power", return_value={"ok": True}),
            patch.object(automation, "update_ic_device_power", return_value=True),
            patch.object(automation, "upsert_ic_control_state", return_value=True),
            patch.object(automation, "append_log", return_value=None),
        ):
            # Below corridor (16.5 < 17.5) -> must NOT shut off by max_on_minutes
            res_cold = automation.evaluate_and_apply_ic_control(
                dev=dev_on, rule=rule, ctrl=ctrl_long_on, raw_temp_c=16.5, now_utc=now_utc, in_window=True
            )
            self.assertEqual(res_cold["action"], "none")

            # Inside corridor (17.8 >= 17.5) -> shuts off by max_on_minutes
            res_corr = automation.evaluate_and_apply_ic_control(
                dev=dev_on, rule=rule, ctrl=ctrl_long_on, raw_temp_c=17.8, now_utc=now_utc, in_window=True
            )
            self.assertEqual(res_corr["action"], "off")
            self.assertEqual(res_corr["reason"], "max_on_cycle_off")

    def test_pwa_layout_3_tabs_no_autorotate_and_chart_zoom(self) -> None:
        cookie = yandex_oauth.pack_token({"user_id": "ic-pwa", "ts": 9999999999})
        headers = {"Cookie": f"smart_ic_settings_auth={cookie}"}
        with (
            patch.object(yandex_oauth, "load_ic_devices", return_value=[]),
            patch.object(yandex_oauth, "load_ic_regulation_rules", return_value={}),
            patch.object(yandex_oauth, "load_ic_control_state", return_value={}),
        ):
            res = yandex_oauth.handle_settings({"httpMethod": "GET", "headers": headers, "queryStringParameters": {"tab": "control"}})
        self.assertEqual(res["statusCode"], 200)
        body = res["body"]
        self.assertIn("body.is-pwa", body)
        self.assertIn("histZoomOverlay", body)
        self.assertIn('id="navSpinner"', body)
        self.assertIn("sp.classList.add('show');},180)", body)
        self.assertIn("window.addEventListener('pageshow',stopSpin)", body)
        self.assertEqual(res["headers"].get("Cache-Control"), "no-store")
        self.assertIn("nav.type==='back_forward'", body)
        self.assertIn("if(e.persisted)clearToasts()", body)
        self.assertNotIn("screen.orientation", body)
        self.assertNotIn("pwa-history", body)
        self.assertIn('class="logout-form"', body)
        self.assertIn('class="tab" data-pwa-hide="1" href="/settings?tab=params', body)
        self.assertIn('class="tab" data-pwa-hide="1" href="/settings?tab=profiles', body)
        self.assertNotIn('data-pwa-hide="1" href="/settings?tab=history', body)
        with patch.object(yandex_oauth, "load_ic_devices", return_value=[]):
            for hidden_tab in ("params", "profiles"):
                t_res = yandex_oauth.handle_settings({"httpMethod": "GET", "headers": headers, "queryStringParameters": {"tab": hidden_tab}})
                self.assertEqual(t_res["statusCode"], 200)
                self.assertIn('class="tab active"', t_res["body"])
        yandex_oauth._TUYA_HUBS_CACHE.clear()
        with (
            patch.object(yandex_oauth, "list_tuya_ir_hubs_with_acs", return_value=[]) as mock_hubs,
            patch.object(yandex_oauth, "load_ic_devices", return_value=[]),
        ):
            yandex_oauth.handle_settings({"httpMethod": "GET", "headers": headers, "queryStringParameters": {"tab": "settings"}})
            yandex_oauth.handle_settings({"httpMethod": "GET", "headers": headers, "queryStringParameters": {"tab": "settings"}})
            self.assertEqual(mock_hubs.call_count, 1)
            yandex_oauth.handle_settings({"httpMethod": "GET", "headers": headers, "queryStringParameters": {"tab": "settings", "refresh": "1"}})
            self.assertEqual(mock_hubs.call_count, 2)


    def test_settings_table_cache_and_invalidation(self) -> None:
        cookie = yandex_oauth.pack_token({"user_id": "ic-cache", "ts": 9999999999})
        headers = {"Cookie": f"smart_ic_settings_auth={cookie}"}
        devs = [{"device_id": "ac1", "device_name": "AC1", "assumed_is_on": False, "season_mode": "winter", "target_temp_c": 22.0}]
        with (
            patch.object(yandex_oauth, "load_ic_devices", return_value=devs) as m_dev,
            patch.object(yandex_oauth, "load_ic_regulation_rules", return_value={"ac1": {"device_id": "ac1"}}) as m_rule,
            patch.object(yandex_oauth, "load_ic_control_state", return_value={}) as m_ctrl,
        ):
            r1 = yandex_oauth.handle_settings({"httpMethod": "GET", "headers": headers, "queryStringParameters": {"tab": "control"}})
            r2 = yandex_oauth.handle_settings({"httpMethod": "GET", "headers": headers, "queryStringParameters": {"tab": "control"}})
            self.assertEqual(r1["statusCode"], 200)
            self.assertEqual(r2["statusCode"], 200)
            self.assertEqual(m_dev.call_count, 1)
            self.assertEqual(m_rule.call_count, 1)
            self.assertEqual(m_ctrl.call_count, 1)
            r3 = yandex_oauth.handle_settings({"httpMethod": "GET", "headers": headers, "queryStringParameters": {"tab": "control", "refresh": "1"}})
            self.assertEqual(r3["statusCode"], 200)
            self.assertEqual(m_dev.call_count, 2)
            self.assertEqual(m_rule.call_count, 2)

    def test_control_params_advanced_predictor_fields(self) -> None:
        cookie = yandex_oauth.pack_token({"user_id": "ic-adv", "ts": 9999999999})
        headers = {"Cookie": f"smart_ic_settings_auth={cookie}"}
        dev = {"user_id": "ic-adv", "device_id": "ac1", "device_name": "Гостиная", "season_mode": "winter", "target_temp_c": 20.0}
        rule = storage.default_ic_regulation_rule("ic-adv", "ac1", "Гостиная")
        yandex_oauth._SETTINGS_TABLE_CACHE.clear()
        with (
            patch.object(yandex_oauth, "load_ic_devices", return_value=[dev]),
            patch.object(yandex_oauth, "load_ic_regulation_rules", return_value={"ac1": dict(rule)}),
            patch.object(yandex_oauth, "load_ic_room_profiles", return_value=[]),
        ):
            prof_res = yandex_oauth.handle_settings({"httpMethod": "GET", "headers": headers, "queryStringParameters": {"tab": "profiles", "device_id": "ac1"}})
        self.assertEqual(prof_res["statusCode"], 200)
        self.assertIn("Advanced: предиктор, циклы и плато", prof_res["body"])
        self.assertIn('name="look_ahead_minutes"', prof_res["body"])
        self.assertIn('name="min_hold_minutes"', prof_res["body"])
        self.assertIn("Горизонт прогноза температуры вперёд", prof_res["body"])

        saved_rules = []
        with (
            patch.object(yandex_oauth, "load_ic_devices", return_value=[dev]),
            patch.object(yandex_oauth, "load_ic_regulation_rules", return_value={"ac1": dict(rule)}),
            patch.object(yandex_oauth, "upsert_ic_regulation_rule", side_effect=lambda u, d, r, **kw: saved_rules.append(dict(r)) or True),
            patch.object(yandex_oauth, "upsert_ic_device", return_value=True),
            patch.object(yandex_oauth, "load_ic_room_profiles", return_value=[]),
        ):
            post_res = yandex_oauth.handle_settings({
                "httpMethod": "POST",
                "headers": headers,
                "body": "action=control_params&device_id=ac1&win_start=08%3A00&win_end=22%3A00&season_mode=winter&target_temp_c=20.0&offset_winter=-2.0&offset_summer=0.0&hysteresis_c=1.0&predictive_enabled_present=1&look_ahead_minutes=4&min_hold_minutes=25&min_r2=0.65",
            })
        self.assertEqual(post_res["statusCode"], 200)
        self.assertIn("Параметры контура сохранены.", post_res["body"])
        self.assertEqual(len(saved_rules), 1)
        self.assertIs(saved_rules[0]["predictive_enabled"], False)
        self.assertEqual(saved_rules[0]["look_ahead_minutes"], 4)
        self.assertEqual(saved_rules[0]["min_hold_minutes"], 25)
        self.assertEqual(saved_rules[0]["min_r2"], 0.65)

        with (
            patch.object(yandex_oauth, "load_ic_devices", return_value=[dev]),
            patch.object(yandex_oauth, "load_ic_regulation_rules", return_value={"ac1": dict(rule)}),
            patch.object(yandex_oauth, "load_ic_room_profiles", return_value=[]),
        ):
            bad_res = yandex_oauth.handle_settings({
                "httpMethod": "POST",
                "headers": headers,
                "body": "action=control_params&device_id=ac1&win_start=08%3A00&win_end=22%3A00&look_ahead_minutes=120",
            })
        self.assertIn('data-toast-kind="err"', bad_res["body"])
        self.assertIn("look_ahead_minutes", bad_res["body"])

    def test_pwa_manifest_and_empty_devices_guard(self) -> None:
        m_res = yandex_oauth.handle_settings({"httpMethod": "GET", "queryStringParameters": {"manifest": "1"}})
        self.assertEqual(m_res["statusCode"], 200)
        manifest = json.loads(m_res["body"])
        self.assertEqual(manifest["start_url"], "/settings?tab=control")

        cookie_token = yandex_oauth.pack_token({"user_id": "ic-empty", "ts": 1700000000})
        headers = {"Cookie": f"smart_ic_settings_auth={cookie_token}"}
        with (
            patch.object(yandex_oauth, "get_active_tz_name", return_value="Europe/Podgorica"),
            patch.object(yandex_oauth, "get_active_tz", return_value=ZoneInfo("Europe/Podgorica")),
            patch.object(yandex_oauth, "load_ic_devices", return_value=[]),
            patch.object(yandex_oauth, "load_ic_regulation_rules", side_effect=AssertionError("Should not query rules")),
            patch.object(yandex_oauth, "load_ic_control_state", side_effect=AssertionError("Should not query ctrl")),
            patch.object(yandex_oauth, "load_ic_telemetry_bounds", side_effect=AssertionError("Should not query bounds")),
        ):
            for tab in ("control", "params", "history"):
                res = yandex_oauth.handle_settings({
                    "httpMethod": "GET",
                    "headers": headers,
                    "queryStringParameters": {"tab": tab},
                })
                self.assertEqual(res["statusCode"], 200)
                self.assertIn("Устройства ещё не привязаны", res["body"])

    def test_control_tab_state_highlights_and_dirty_guard(self) -> None:
        cookie_token = yandex_oauth.pack_token({"user_id": "ic-test-user", "ts": 1700000000})
        headers = {"Cookie": f"smart_ic_settings_auth={cookie_token}"}
        devs = [{
            "user_id": "ic-test-user",
            "device_id": "dev-bed",
            "device_name": "Спальня",
            "season_mode": "winter",
            "target_temp_c": 18.5,
            "vacation_mode": True,
            "assumed_is_on": True,
            "temperature_c": 18.0,
            "humidity_pct": 50,
        }]
        rules = {"dev-bed": {"auto_enabled": False, "window_start": "17:00", "window_end": "10:00", "hysteresis_c": 0.5}}
        with (
            patch.object(yandex_oauth, "get_active_tz_name", return_value="Europe/Podgorica"),
            patch.object(yandex_oauth, "get_active_tz", return_value=ZoneInfo("Europe/Podgorica")),
            patch.object(yandex_oauth, "load_ic_devices", return_value=devs),
            patch.object(yandex_oauth, "load_ic_regulation_rules", return_value=rules),
            patch.object(yandex_oauth, "load_ic_control_state", return_value={"fsm_state": "VACATION"}),
        ):
            res = yandex_oauth.handle_settings({"httpMethod": "GET", "headers": headers, "queryStringParameters": {"tab": "control"}})
            self.assertEqual(res["statusCode"], 200)
            body = res["body"]
            self.assertIn('<button type="submit" name="power_cmd" value="on" class="btn-neutral is-active">Включить</button>', body)
            self.assertIn('<button type="submit" name="power_cmd" value="off" class="btn-neutral">Выключить</button>', body)
            self.assertIn('data-dirty-guard="1"', body)
            self.assertIn('<button type="submit" disabled>Применить режим и температуру</button>', body)
            self.assertNotIn("Пауза авто", body)
            self.assertNotIn('value="pause"', body)
            self.assertNotIn('value="resume"', body)
            self.assertIn('<button type="submit" name="mode_cmd" value="vac_off" class="btn-neutral is-active">Отпуск</button>', body)
            self.assertNotIn("Отпуск (Vacation)", body)
            self.assertNotIn("Завершить цикл сейчас", body)
            self.assertNotIn("Начать цикл сейчас", body)
            self.assertTrue(
                'class="btn-neutral">Запустить цикл</button>\n</div>' in body
                or 'class="btn-neutral">Завершить цикл</button>\n</div>' in body
            )
            self.assertNotIn('<button type="submit">Сохранить параметры контура</button>', body)

            res_pause = yandex_oauth.handle_settings({
                "httpMethod": "POST",
                "headers": headers,
                "queryStringParameters": {"tab": "control"},
                "body": "action=control_modes&device_id=dev-bed&mode_cmd=pause",
            })
            self.assertEqual(res_pause["statusCode"], 200)
            self.assertIn("Неизвестная команда режима: pause.", res_pause["body"])
        with (
            patch.object(yandex_oauth, "get_active_tz_name", return_value="Europe/Podgorica"),
            patch.object(yandex_oauth, "get_active_tz", return_value=ZoneInfo("Europe/Podgorica")),
            patch.object(yandex_oauth, "load_ic_devices", return_value=devs),
            patch.object(yandex_oauth, "load_ic_regulation_rules", return_value=rules),
            patch.object(yandex_oauth, "load_ic_room_profiles", return_value=[]),
        ):
            prof_res = yandex_oauth.handle_settings({"httpMethod": "GET", "headers": headers, "queryStringParameters": {"tab": "profiles"}})
            self.assertEqual(prof_res["statusCode"], 200)
            self.assertIn('<button type="submit">Сохранить параметры контура</button>', prof_res["body"])

    def test_top_toast_notifications_and_error_diagnostics(self) -> None:
        cookie_token = yandex_oauth.pack_token({"user_id": "ic-test-user", "ts": 1700000000})
        headers = {"Cookie": f"smart_ic_settings_auth={cookie_token}"}
        devs = [{"user_id": "ic-test-user", "device_id": "dev-1", "device_name": "Спальня", "season_mode": "winter", "target_temp_c": 18.0}]
        err_res = {"payload": {"devices": [{"id": "dev-1", "capabilities": [{"type": "devices.capabilities.on_off", "state": {"instance": "on", "action_result": {"status": "ERROR", "error_code": "DEVICE_UNREACHABLE", "error_message": "Tuya timeout"}}}]}]}}
        ok_res = {"payload": {"devices": [{"id": "dev-1", "capabilities": [{"type": "devices.capabilities.on_off", "state": {"instance": "on", "action_result": {"status": "DONE"}}}]}]}}

        with (
            patch.object(yandex_oauth, "get_active_tz_name", return_value="Europe/Podgorica"),
            patch.object(yandex_oauth, "get_active_tz", return_value=ZoneInfo("Europe/Podgorica")),
            patch.object(yandex_oauth, "load_ic_devices", return_value=devs),
            patch.object(yandex_oauth, "load_ic_regulation_rules", return_value={"dev-1": {"hysteresis_c": 0.5}}),
            patch.object(yandex_oauth, "load_ic_control_state", return_value={}),
            patch.object(yandex_oauth, "uya_handle_action", return_value=err_res),
        ):
            r_err = yandex_oauth.handle_settings({
                "httpMethod": "POST",
                "headers": headers,
                "body": "action=control_cmd&device_id=dev-1&power_cmd=on",
            })
            self.assertEqual(r_err["statusCode"], 200)
            self.assertIn('class="toast err" data-toast-kind="err"', r_err["body"])
            self.assertIn("DEVICE_UNREACHABLE: Tuya timeout", r_err["body"])
            self.assertIn("setTimeout(dismiss,3500)", r_err["body"])

        with (
            patch.object(yandex_oauth, "get_active_tz_name", return_value="Europe/Podgorica"),
            patch.object(yandex_oauth, "get_active_tz", return_value=ZoneInfo("Europe/Podgorica")),
            patch.object(yandex_oauth, "load_ic_devices", return_value=devs),
            patch.object(yandex_oauth, "load_ic_regulation_rules", return_value={"dev-1": {"hysteresis_c": 0.5}}),
            patch.object(yandex_oauth, "load_ic_control_state", return_value={}),
            patch.object(yandex_oauth, "uya_handle_action", return_value=ok_res),
        ):
            r_ok = yandex_oauth.handle_settings({
                "httpMethod": "POST",
                "headers": headers,
                "body": "action=control_cmd&device_id=dev-1&power_cmd=on",
            })
            self.assertIn('class="toast ok" data-toast-kind="ok"', r_ok["body"])
            self.assertIn("Команда выполнена.", r_ok["body"])



class SmokeDualFailsafeTest(unittest.TestCase):
    def setUp(self) -> None:
        yandex_oauth._SETTINGS_TABLE_CACHE.clear()

    def test_fetch_ir_ac_status_parses_string_power(self) -> None:
        with patch.object(tuya_client, "tuya_request", return_value={"success": True, "result": {"power": "0", "temp": "26"}}):
            res_off = tuya_client.fetch_ir_ac_status("hub-1", "rem-1", user_id="ic-u1")
        self.assertTrue(res_off["ok"])
        self.assertIs(res_off["is_on"], False)

        with patch.object(tuya_client, "tuya_request", return_value={"success": True, "result": {"power": "1"}}):
            res_on = tuya_client.fetch_ir_ac_status("hub-1", "rem-1", user_id="ic-u1")
        self.assertTrue(res_on["ok"])
        self.assertIs(res_on["is_on"], True)

        with (
            patch.object(tuya_client, "tuya_request", return_value={"success": False, "code": 500, "msg": "err"}),
            patch.object(tuya_client, "append_log"),
        ):
            res_err = tuya_client.fetch_ir_ac_status("hub-1", "rem-1", user_id="ic-u1")
        self.assertFalse(res_err["ok"])
        self.assertIsNone(res_err["is_on"])

    def test_remote_status_mismatch_triggers_immediate_off_and_respects_retry_limit(self) -> None:
        now_utc = datetime(2026, 12, 12, 1, 6, 0, tzinfo=timezone.utc)
        dev = {
            "user_id": "ic-u1",
            "device_id": "dev-bed",
            "device_name": "Спальня",
            "ir_hub_id": "hub-1",
            "assumed_is_on": False,
            "vacation_mode": False,
            "season_mode": "winter",
            "target_temp_c": 18.5,
        }
        rule = {
            "auto_enabled": True,
            "predictive_enabled": True,
            "hysteresis_c": 0.5,
            "overshoot_margin_c": 2.0,
            "temp_offset_winter_c": 0.4,
            "min_hold_minutes": 20,
            "startup_delay_minutes": 5,
            "max_retry_count": 3,
        }
        ctrl_hold = {
            "fsm_state": "HOLD_OFF",
            "hold_until": "2026-12-12T01:25:00Z",
            "hold_started_at": "2026-12-12T01:05:00Z",
            "hold_start_temp_c": 18.8,
            "retry_count": 0,
            "command_mismatch": False,
        }
        captured = []
        with (
            patch.object(automation, "send_ir_ac_power", return_value={"ok": True}) as mock_send,
            patch.object(automation, "update_ic_device_power", return_value=True),
            patch.object(automation, "upsert_ic_control_state", side_effect=lambda u, d, s, **kw: captured.append(dict(s)) or True),
            patch.object(automation, "append_log", return_value=None),
        ):
            res = automation.evaluate_and_apply_ic_control(
                dev=dev,
                rule=rule,
                ctrl=ctrl_hold,
                raw_temp_c=18.5,
                now_utc=now_utc,
                in_window=True,
                remote_is_on=True,
            )
            self.assertEqual(res["action"], "off")
            self.assertTrue(res.get("remote_mismatch"))
            self.assertEqual(res["reason"], "remote_status_mismatch_off")
            self.assertEqual(mock_send.call_count, 1)
            self.assertEqual(captured[-1]["retry_count"], 1)
            self.assertTrue(captured[-1]["command_mismatch"])

            # At retry limit (3) -> do not spam again during hold
            ctrl_maxed = {**ctrl_hold, "retry_count": 3}
            res_limit = automation.evaluate_and_apply_ic_control(
                dev=dev,
                rule=rule,
                ctrl=ctrl_maxed,
                raw_temp_c=18.5,
                now_utc=now_utc,
                in_window=True,
                remote_is_on=True,
            )
            self.assertEqual(res_limit["action"], "none")
            self.assertEqual(res_limit["reason"], "hold_active")
            self.assertEqual(mock_send.call_count, 1)

    def test_no_reaction_triggers_active_retry_and_unconfirmed_fallback(self) -> None:
        now_utc = datetime(2026, 12, 12, 1, 25, 35, tzinfo=timezone.utc)
        dev = {
            "user_id": "ic-u1",
            "device_id": "dev-bed",
            "device_name": "Спальня",
            "ir_hub_id": "hub-1",
            "assumed_is_on": False,
            "vacation_mode": False,
            "season_mode": "winter",
            "target_temp_c": 18.5,
        }
        rule = {
            "auto_enabled": True,
            "predictive_enabled": True,
            "hysteresis_c": 0.5,
            "overshoot_margin_c": 2.0,
            "temp_offset_winter_c": 0.0,
            "min_hold_minutes": 20,
            "startup_delay_minutes": 5,
            "min_points": 5,
            "smooth_points": 3,
            "min_slope_c_h": 0.15,
            "gradient_check_min_delta_c": 0.1,
            "max_retry_count": 3,
        }
        ctrl_expired = {
            "fsm_state": "HOLD_OFF",
            "hold_until": "2026-12-12T01:25:25Z",
            "hold_started_at": "2026-12-12T01:05:25Z",
            "hold_start_temp_c": 18.8,
            "retry_count": 0,
            "command_mismatch": False,
        }
        captured = []
        with (
            patch.object(automation, "send_ir_ac_power", return_value={"ok": True}) as mock_send,
            patch.object(automation, "update_ic_device_power", return_value=True),
            patch.object(automation, "upsert_ic_control_state", side_effect=lambda u, d, s, **kw: captured.append(dict(s)) or True),
            patch.object(automation, "append_log", return_value=None),
        ):
            # 1) Hold expired and T rose from 18.8 to 19.1 -> immediate active retry OFF
            res_retry = automation.evaluate_and_apply_ic_control(
                dev=dev,
                rule=rule,
                ctrl=ctrl_expired,
                raw_temp_c=19.1,
                now_utc=now_utc,
                in_window=True,
                remote_is_on=False,
            )
            self.assertEqual(res_retry["action"], "off")
            self.assertTrue(res_retry.get("retry"))
            self.assertEqual(res_retry["reason"], "retry_winter_off_still_rising")
            self.assertEqual(mock_send.call_count, 1)
            self.assertEqual(captured[-1]["retry_count"], 1)
            self.assertTrue(captured[-1]["command_mismatch"])

        # 2) Fallback when assumed_is_on=False, no hold, T >= high_thr (19.0) and rising slope
        pts_rising = [
            (now_utc - timedelta(minutes=25), 18.8),
            (now_utc - timedelta(minutes=20), 18.9),
            (now_utc - timedelta(minutes=15), 19.0),
            (now_utc - timedelta(minutes=10), 19.1),
            (now_utc - timedelta(minutes=5), 19.2),
        ]
        ctrl_idle = {"fsm_state": "IDLE_OFF", "retry_count": 3, "command_mismatch": True}
        with (
            patch.object(automation, "load_recent_ic_temp_points", return_value=pts_rising),
            patch.object(automation, "send_ir_ac_power", return_value={"ok": True}) as mock_send2,
            patch.object(automation, "update_ic_device_power", return_value=True),
            patch.object(automation, "upsert_ic_control_state", return_value=True),
            patch.object(automation, "append_log", return_value=None),
        ):
            res_fb = automation.evaluate_and_apply_ic_control(
                dev=dev,
                rule=rule,
                ctrl=ctrl_idle,
                raw_temp_c=19.3,
                now_utc=now_utc,
                in_window=True,
                remote_is_on=False,
            )
            self.assertEqual(res_fb["action"], "off")
            self.assertEqual(res_fb["reason"], "unconfirmed_still_active_off")
            self.assertEqual(mock_send2.call_count, 1)

            # 3) Emergency cutoff when assumed_is_on=False and T >= cutoff (21.0)
            res_cut = automation.evaluate_and_apply_ic_control(
                dev=dev,
                rule=rule,
                ctrl=ctrl_idle,
                raw_temp_c=21.1,
                now_utc=now_utc,
                in_window=True,
                remote_is_on=False,
            )
            self.assertEqual(res_cut["action"], "off")
            self.assertTrue(res_cut.get("cutoff"))
            self.assertEqual(res_cut["reason"], "emergency_cutoff_unconfirmed")


    def test_hub_climate_staleness_offline_and_warn_logging(self) -> None:
        now = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
        stale_ms = int((now - timedelta(minutes=30)).timestamp() * 1000)
        fresh_ms = int((now - timedelta(minutes=2)).timestamp() * 1000)
        warns: list[tuple[str, str]] = []

        def fake_log(uid, ev, details=None, level="info"):
            if level == "warn":
                warns.append((ev, str(uid)))

        with (
            patch.object(tuya_client, "tuya_request", return_value={"success": True, "result": [{"code": "temp_current", "value": 205, "time": fresh_ms}]}),
            patch.object(tuya_client, "append_log", side_effect=fake_log),
        ):
            r_fresh = tuya_client.fetch_tuya_hub_climate("hub-1", user_id="u1", now_utc=now, max_age_sec=1200)
            self.assertTrue(r_fresh["ok"])
            self.assertFalse(r_fresh["is_stale"])
            self.assertEqual(r_fresh["temperature_c"], 20.5)
            self.assertEqual(warns, [])

        with (
            patch.object(tuya_client, "tuya_request", return_value={"success": True, "result": [{"code": "temp_current", "value": 205, "time": stale_ms}]}),
            patch.object(tuya_client, "_fetch_device_detail", return_value={"is_online": True}),
            patch.object(tuya_client, "append_log", side_effect=fake_log),
        ):
            r_stale = tuya_client.fetch_tuya_hub_climate("hub-1", user_id="u1", now_utc=now, max_age_sec=1200)
            self.assertFalse(r_stale["ok"])
            self.assertTrue(r_stale["is_stale"])
            self.assertIsNone(r_stale["temperature_c"])
            self.assertEqual(warns[-1][0], "tuya_hub_sensor_stale")

        with (
            patch.object(tuya_client, "tuya_request", return_value={"success": True, "result": [{"code": "temp_current", "value": 205}]}),
            patch.object(tuya_client, "_fetch_device_detail", return_value={"is_online": False}),
            patch.object(tuya_client, "append_log", side_effect=fake_log),
        ):
            r_off = tuya_client.fetch_tuya_hub_climate("hub-1", user_id="u1", now_utc=now, max_age_sec=1200)
            self.assertFalse(r_off["ok"])
            self.assertIs(r_off["is_online"], False)
            self.assertIsNone(r_off["temperature_c"])
            self.assertEqual(warns[-1][0], "tuya_hub_offline")

        with (
            patch.object(tuya_client, "tuya_request", return_value={"success": False, "code": 1106, "msg": "perm"}),
            patch.object(tuya_client, "append_log", side_effect=fake_log),
        ):
            r_err = tuya_client.fetch_ir_ac_status("hub-1", "rem-1", user_id="u1")
            self.assertFalse(r_err["ok"])
            self.assertEqual(warns[-1][0], "tuya_v2_ir_ac_status_error")

    def test_no_temp_reading_triggers_max_on_off_failsafe(self) -> None:
        now = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
        dev = {
            "user_id": "ic-u1",
            "device_id": "dev-1",
            "device_name": "Living",
            "ir_hub_id": "hub-1",
            "assumed_is_on": True,
            "season_mode": "winter",
            "target_temp_c": 20.0,
            "vacation_mode": False,
            "last_command_at": (now - timedelta(minutes=95)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        rule = {"auto_enabled": True, "max_on_minutes": 90, "min_hold_minutes": 15}
        ctrl = {"fsm_state": "ACTIVE_ON", "window_reset_at": (now - timedelta(minutes=95)).strftime("%Y-%m-%dT%H:%M:%SZ")}
        sent: list[bool] = []
        logs: list[str] = []

        with (
            patch.object(automation, "send_ir_ac_power", side_effect=lambda *a, **kw: sent.append(bool(kw["turn_on"])) or {"ok": True}),
            patch.object(automation, "update_ic_device_power"),
            patch.object(automation, "upsert_ic_control_state"),
            patch.object(automation, "append_log", side_effect=lambda u, ev, *a, **kw: logs.append(ev)),
        ):
            res = automation.evaluate_and_apply_ic_control(
                dev=dev,
                rule=rule,
                ctrl=ctrl,
                raw_temp_c=None,
                now_utc=now,
                in_window=True,
                now_local=now,
                remote_is_on=True,
            )
            self.assertEqual(res["action"], "off")
            self.assertEqual(res["reason"], "no_temp_max_on_off")
            self.assertEqual(sent, [False])
            self.assertIn("ic_no_temp_max_on_off", logs)



    def test_pwa_ico_icon_and_install_ui(self) -> None:
        import base64
        m_res = yandex_oauth.handle_settings({"httpMethod": "GET", "queryStringParameters": {"manifest": "1"}})
        self.assertEqual(m_res["statusCode"], 200)
        manifest = json.loads(m_res["body"])
        self.assertEqual(manifest["icons"][0]["src"], "/settings?icon=192")
        self.assertEqual(manifest["icons"][0]["type"], "image/png")
        self.assertEqual(manifest["icons"][1]["src"], "/settings?icon=512")
        self.assertEqual(manifest["icons"][1]["type"], "image/png")

        ico_res = yandex_oauth.handle_settings({"httpMethod": "GET", "queryStringParameters": {"icon": "ico"}})
        self.assertEqual(ico_res["statusCode"], 200)
        self.assertEqual(ico_res["headers"]["Content-Type"], "image/x-icon")
        self.assertTrue(base64.b64decode(ico_res["body"]).startswith(b"\x00\x00\x01\x00"))

        for icon_param in ("192", "512"):
            i_res = yandex_oauth.handle_settings({"httpMethod": "GET", "queryStringParameters": {"icon": icon_param}})
            self.assertEqual(i_res["statusCode"], 200)
            self.assertEqual(i_res["headers"]["Content-Type"], "image/png")
            self.assertTrue(i_res.get("isBase64Encoded"))
            self.assertTrue(base64.b64decode(i_res["body"]).startswith(b"\x89PNG"))

        page_res = yandex_oauth.handle_settings({"httpMethod": "GET", "queryStringParameters": {}})
        self.assertEqual(page_res["statusCode"], 200)
        self.assertIn('id="pwaInstallBtn"', page_res["body"])
        self.assertIn("beforeinstallprompt", page_res["body"])
        self.assertIn('id="pwaIosHint"', page_res["body"])
        self.assertIn('/settings?icon=ico', page_res["body"])

    def test_retry_backoff_and_logging(self) -> None:
        self.assertEqual(automation._compute_retry_backoff_minutes(1, 5, 60), 5)
        self.assertEqual(automation._compute_retry_backoff_minutes(2, 5, 60), 10)
        self.assertEqual(automation._compute_retry_backoff_minutes(3, 5, 60), 20)
        self.assertEqual(automation._compute_retry_backoff_minutes(5, 5, 60), 60)

        now_utc = datetime(2026, 12, 12, 2, 0, 0, tzinfo=timezone.utc)
        dev = {
            "user_id": "ic-u1",
            "device_id": "dev-bed",
            "device_name": "Спальня",
            "ir_hub_id": "hub-1",
            "assumed_is_on": False,
            "vacation_mode": False,
            "season_mode": "winter",
            "target_temp_c": 18.5,
        }
        rule = {
            "auto_enabled": True,
            "predictive_enabled": True,
            "hysteresis_c": 0.5,
            "overshoot_margin_c": 2.0,
            "temp_offset_winter_c": 0.0,
            "min_hold_minutes": 20,
            "startup_delay_minutes": 5,
            "min_points": 5,
            "smooth_points": 3,
            "min_slope_c_h": 0.15,
            "gradient_check_min_delta_c": 0.1,
            "max_retry_count": 3,
        }
        logs = []
        captured = []
        with (
            patch.object(automation, "send_ir_ac_power", return_value={"ok": False, "code": 504, "msg": "timeout"}),
            patch.object(automation, "upsert_ic_control_state", side_effect=lambda u, d, s, **kw: captured.append(dict(s)) or True),
            patch.object(automation, "append_log", side_effect=lambda u, ev, det, level="info": logs.append((ev, det, level))),
        ):
            res_fail = automation.evaluate_and_apply_ic_control(
                dev=dev,
                rule=rule,
                ctrl={"fsm_state": "IDLE_OFF", "retry_count": 1, "last_reason": ""},
                raw_temp_c=17.5,
                now_utc=now_utc,
                in_window=True,
                remote_is_on=False,
            )
            self.assertEqual(res_fail["action"], "error")
            self.assertEqual(captured[-1]["retry_count"], 2)
            self.assertEqual(captured[-1]["hold_until"], "2026-12-12T02:10:00Z")
            self.assertEqual(captured[-1]["last_reason"], "command_send_failed_backoff")
            self.assertTrue(any(ev == "ic_retry_backoff_applied" and det["backoff_minutes"] == 10 and lvl == "warn" for ev, det, lvl in logs))

            # Next tick 2 minutes later -> stays in backoff hold without sending
            with patch.object(automation, "send_ir_ac_power", side_effect=AssertionError("Must wait during backoff")):
                res_wait = automation.evaluate_and_apply_ic_control(
                    dev=dev,
                    rule=rule,
                    ctrl=captured[-1],
                    raw_temp_c=17.5,
                    now_utc=now_utc + timedelta(minutes=2),
                    in_window=True,
                    remote_is_on=True,
                )
                self.assertEqual(res_wait["action"], "none")
                self.assertEqual(res_wait["reason"], "command_send_failed_backoff")

class SmokeCycleOverrideAndProfilesTest(unittest.TestCase):
    def setUp(self) -> None:
        yandex_oauth._SETTINGS_TABLE_CACHE.clear()

    def test_window_override_force_in_and_force_out_lifecycle(self):
        tz = timezone(timedelta(hours=1))
        now_local = datetime(2026, 12, 13, 20, 15, tzinfo=tz)
        now_utc = now_local.astimezone(timezone.utc)

        end_utc = storage.compute_next_window_boundary_utc(now_local, "21:00", "10:00", "end")
        self.assertIsNotNone(end_utc)
        self.assertEqual(end_utc.astimezone(tz).hour, 10)
        self.assertEqual(end_utc.astimezone(tz).day, 14)

        info_in = storage.resolve_effective_window(
            now_local,
            "21:00",
            "10:00",
            {"window_override_mode": "force_in", "window_override_until": end_utc.strftime("%Y-%m-%dT%H:%M:%SZ")},
            now_utc=now_utc,
        )
        self.assertTrue(info_in["in_window"])
        self.assertTrue(info_in["override_active"])
        self.assertFalse(info_in["override_expired"])

        at_end_local = datetime(2026, 12, 14, 10, 0, tzinfo=tz)
        info_exp = storage.resolve_effective_window(
            at_end_local,
            "21:00",
            "10:00",
            {"window_override_mode": "force_in", "window_override_until": end_utc.strftime("%Y-%m-%dT%H:%M:%SZ")},
            now_utc=at_end_local.astimezone(timezone.utc),
        )
        self.assertFalse(info_exp["in_window"])
        self.assertTrue(info_exp["override_expired"])

        morning_local = datetime(2026, 12, 13, 8, 30, tzinfo=tz)
        start_utc = storage.compute_next_window_boundary_utc(morning_local, "21:00", "10:00", "start")
        self.assertIsNotNone(start_utc)
        self.assertEqual(start_utc.astimezone(tz).hour, 21)
        info_out = storage.resolve_effective_window(
            morning_local,
            "21:00",
            "10:00",
            {"window_override_mode": "force_out", "window_override_until": start_utc.strftime("%Y-%m-%dT%H:%M:%SZ")},
            now_utc=morning_local.astimezone(timezone.utc),
        )
        self.assertFalse(info_out["in_window"])
        self.assertTrue(info_out["override_active"])
        self.assertIsNone(storage.compute_next_window_boundary_utc(now_local, "", "", "end"))

    def test_room_profiles_schema_and_apply(self):
        schema_text = (Path(__file__).resolve().parents[1] / "db" / "schema.yql").read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE ic_room_profiles", schema_text)
        self.assertIn("season_mode Utf8", schema_text)
        self.assertIn("created_at Timestamp", schema_text)
        self.assertIn("window_override_mode Utf8", schema_text)
        self.assertIn("profile_id Utf8", schema_text)

        sample_prof = [{
            "user_id": "ic-u1",
            "profile_id": "bedroom",
            "profile_name": "Спальня",
            "description": "Таргет 18.5",
            "target_temp_c": 18.5,
            "season_mode": "summer",
            "created_at": "2026-12-13T09:00:00Z",
            "window_start": "21:00",
            "window_end": "10:00",
            "hysteresis_c": 0.5,
        }]
        saved_rules = {}
        saved_devs = {}

        def _fake_upsert_rule(uid, dev_id, rule, wait_timeout=1.5):
            saved_rules[(uid, dev_id)] = dict(rule)
            return True

        def _fake_upsert_dev(uid, dev, wait_timeout=1.5):
            saved_devs[(uid, dev["device_id"])] = dict(dev)
            return True

        with unittest.mock.patch.object(storage, "load_ic_room_profiles", return_value=sample_prof), \
             unittest.mock.patch.object(storage, "load_ic_devices", return_value=[{"user_id": "ic-u1", "device_id": "d1", "device_name": "Спальня", "target_temp_c": 20.0, "season_mode": "winter"}]), \
             unittest.mock.patch.object(storage, "load_ic_regulation_rules", return_value={}), \
             unittest.mock.patch.object(storage, "upsert_ic_regulation_rule", side_effect=_fake_upsert_rule), \
             unittest.mock.patch.object(storage, "upsert_ic_device", side_effect=_fake_upsert_dev), \
             unittest.mock.patch.object(storage, "append_log"):
            ok, label = storage.apply_ic_room_profile("ic-u1", "d1", "bedroom")
        self.assertTrue(ok)
        self.assertEqual(label, "Спальня")
        self.assertEqual(saved_rules[("ic-u1", "d1")]["window_start"], "21:00")
        self.assertEqual(saved_rules[("ic-u1", "d1")]["profile_id"], "bedroom")
        self.assertEqual(saved_devs[("ic-u1", "d1")]["target_temp_c"], 18.5)
        self.assertEqual(saved_devs[("ic-u1", "d1")]["season_mode"], "summer")

        captured_calls = []

        def _fake_ydb_exec(q, params=None, wait_timeout=1.5, read_only=False):
            captured_calls.append((q, dict(params or {})))
            return []

        with unittest.mock.patch.object(storage, "load_ic_devices", return_value=[{"user_id": "ic-u1", "device_id": "d1", "device_name": "Спальня", "target_temp_c": 18.5, "season_mode": "winter"}]), \
             unittest.mock.patch.object(storage, "load_ic_regulation_rules", return_value={"d1": {"window_start": "21:00", "window_end": "10:00", "hysteresis_c": 0.5}}), \
             unittest.mock.patch.object(storage, "_ydb_exec", side_effect=_fake_ydb_exec), \
             unittest.mock.patch.object(storage, "append_log"):
            ok_s, lbl_s, pid_s = storage.save_ic_room_profile("ic-u1", "d1", "Мой профиль", "")
        self.assertTrue(ok_s)
        self.assertEqual(lbl_s, "Мой профиль")
        self.assertTrue(len(pid_s) >= 32)
        self.assertEqual(len(captured_calls), 1)
        self.assertEqual(captured_calls[0][1]["$season_mode"], "winter")
        self.assertIn("Таргет: 18.5°C", captured_calls[0][1]["$description"])
        self.assertIn("UPSERT INTO ic_room_profiles", captured_calls[0][0])

        headers = {"Cookie": f"smart_ic_settings_auth={yandex_oauth.pack_token({'user_id': 'ic-u1', 'ts': 9999999999})}"}
        with unittest.mock.patch.object(yandex_oauth, "load_ic_devices", return_value=[{"user_id": "ic-u1", "device_id": "d1", "device_name": "Спальня", "target_temp_c": 18.5, "season_mode": "winter"}]), \
             unittest.mock.patch.object(yandex_oauth, "load_ic_regulation_rules", return_value={}), \
             unittest.mock.patch.object(yandex_oauth, "load_ic_control_state", return_value={}), \
             unittest.mock.patch.object(yandex_oauth, "load_ic_room_profiles", return_value=sample_prof):
            ctrl_res = yandex_oauth.handle_settings({"httpMethod": "GET", "headers": headers, "queryStringParameters": {"tab": "control"}})
            prof_res = yandex_oauth.handle_settings({"httpMethod": "GET", "headers": headers, "queryStringParameters": {"tab": "profiles"}})
        self.assertEqual(ctrl_res["statusCode"], 200)
        self.assertNotIn("control_apply_profile", ctrl_res["body"])
        self.assertNotIn("control_params", ctrl_res["body"])
        self.assertIn("tab=profiles", ctrl_res["body"])
        self.assertEqual(prof_res["statusCode"], 200)
        self.assertIn("control_apply_profile", prof_res["body"])
        self.assertIn("control_params", prof_res["body"])
        self.assertIn("profile_save", prof_res["body"])
        self.assertIn("Лето (охлаждение)", prof_res["body"])
        self.assertIn("2026-12-13", prof_res["body"])
        self.assertIn('<option value="" selected>— Не выбран —</option>', prof_res["body"])

        dev_linked = {"user_id": "ic-u1", "device_id": "d1", "device_name": "Спальня", "target_temp_c": 18.5, "season_mode": "summer"}
        rule_linked = {"device_id": "d1", "profile_id": "bedroom", "window_start": "21:00", "window_end": "10:00", "hysteresis_c": 0.5}
        self.assertTrue(storage.is_rule_matching_profile(dev_linked, rule_linked, sample_prof[0]))
        dev_modified = dict(dev_linked, target_temp_c=19.0)
        self.assertFalse(storage.is_rule_matching_profile(dev_modified, rule_linked, sample_prof[0]))
        yandex_oauth._SETTINGS_TABLE_CACHE.clear()

        with unittest.mock.patch.object(yandex_oauth, "load_ic_devices", return_value=[dev_modified]), \
             unittest.mock.patch.object(yandex_oauth, "load_ic_regulation_rules", return_value={"d1": rule_linked}), \
             unittest.mock.patch.object(yandex_oauth, "load_ic_control_state", return_value={}), \
             unittest.mock.patch.object(yandex_oauth, "load_ic_room_profiles", return_value=sample_prof):
            prof_linked_res = yandex_oauth.handle_settings({"httpMethod": "GET", "headers": headers, "queryStringParameters": {"tab": "profiles"}})
        self.assertEqual(prof_linked_res["statusCode"], 200)
        self.assertIn('<option value="bedroom" selected>Спальня</option>', prof_linked_res["body"])
        self.assertIn("Настройки изменены вручную", prof_linked_res["body"])
        self.assertIn("profDiffPop", prof_linked_res["body"])
        self.assertIn("target_temp_c", prof_linked_res["body"])
        self.assertIn("18.5", prof_linked_res["body"])
        self.assertIn("adv-body", prof_linked_res["body"])

    def test_settings_cycle_start_stop_and_vacation_exit(self) -> None:
        headers = {"Cookie": f"smart_ic_settings_auth={yandex_oauth.pack_token({'user_id': 'ic-u1', 'ts': 9999999999})}"}
        dev = {
            "user_id": "ic-u1",
            "device_id": "d1",
            "device_name": "Спальня",
            "ir_hub_id": "hub-1",
            "assumed_is_on": False,
            "vacation_mode": True,
            "season_mode": "winter",
            "target_temp_c": 18.5,
        }
        rule = {"device_id": "d1", "window_start": "21:00", "window_end": "10:00", "auto_enabled": True}
        saved_states = []
        with (
            patch.object(yandex_oauth, "get_active_tz", return_value=ZoneInfo("Europe/Podgorica")),
            patch.object(yandex_oauth, "get_active_tz_name", return_value="Europe/Podgorica"),
            patch.object(yandex_oauth, "load_ic_devices", return_value=[dev]),
            patch.object(yandex_oauth, "load_ic_regulation_rules", return_value={"d1": rule}),
            patch.object(yandex_oauth, "load_ic_control_state", return_value={}),
            patch.object(yandex_oauth, "upsert_ic_control_state", side_effect=lambda u, d, s, **kw: saved_states.append(dict(s)) or True),
            patch.object(yandex_oauth, "append_log"),
        ):
            r_start = yandex_oauth.handle_settings({
                "httpMethod": "POST",
                "headers": headers,
                "body": "action=control_modes&device_id=d1&mode_cmd=cycle_start",
            })
            self.assertEqual(r_start["statusCode"], 200)
            self.assertIn("Цикл запущен досрочно", r_start["body"])
            self.assertEqual(saved_states[-1]["window_override_mode"], "force_in")

            r_stop = yandex_oauth.handle_settings({
                "httpMethod": "POST",
                "headers": headers,
                "body": "action=control_modes&device_id=d1&mode_cmd=cycle_stop",
            })
            self.assertEqual(r_stop["statusCode"], 200)
            self.assertIn("Цикл завершён досрочно", r_stop["body"])
            self.assertEqual(saved_states[-1]["window_override_mode"], "force_out")

        with (
            patch.object(yandex_ui_api, "load_ic_devices", return_value=[dev]),
            patch.object(yandex_ui_api, "load_ic_regulation_rules", return_value={"d1": rule}),
            patch.object(yandex_ui_api, "load_ic_control_state", return_value={}),
            patch.object(yandex_ui_api, "upsert_ic_control_state", return_value=True),
            patch.object(yandex_ui_api, "upsert_ic_device", return_value=True),
            patch.object(yandex_ui_api, "fetch_tuya_hub_climate", return_value={"temperature_c": 18.0, "humidity_pct": 40}),
            patch.object(yandex_ui_api, "append_log"),
        ):
            vac_res = yandex_ui_api.handle_action(
                user_id="ic-u1",
                request_id="req-vac-exit",
                payload={"payload": {"devices": [{"id": "ic:d1", "capabilities": [{"type": "devices.capabilities.toggle", "state": {"instance": "pause", "value": False}}]}]}},
            )
            self.assertEqual(vac_res["payload"]["devices"][0]["capabilities"][0]["state"]["action_result"]["status"], "DONE")

    def test_hygiene_warn_logs_and_form_validation(self) -> None:
        warns = []
        with patch.object(storage, "_ydb_exec", return_value=None), \
             patch.object(storage, "_to_utc_iso", side_effect=ValueError("bad ts")), \
             patch.object(storage, "append_log", side_effect=lambda u, ev, d=None, level="info": warns.append((ev, level))):
            storage.load_recent_ic_temp_points("ic-u", "dev-1", 30, min_ts="not-a-timestamp")
        self.assertTrue(any(ev == "ydb_recent_ic_min_ts_error" and lvl == "warn" for ev, lvl in warns))

        now_utc = datetime(2026, 12, 14, 1, 0, tzinfo=timezone.utc)
        dev = {"user_id": "ic-u", "device_id": "d-1", "device_name": "Спальня", "ir_hub_id": "h-1", "assumed_is_on": True, "season_mode": "winter", "target_temp_c": 18.5}
        ctrl = {"fsm_state": "ACTIVE_HOLD_ON", "hold_until": "2026-12-14T00:55:00Z", "hold_started_at": "2026-12-14T00:30:00Z", "hold_start_temp_c": "bad-float"}
        auto_warns = []
        with patch.object(automation, "upsert_ic_control_state", return_value=True), \
             patch.object(automation, "append_log", side_effect=lambda u, ev, d=None, level="info": auto_warns.append((ev, level))):
            automation.evaluate_and_apply_ic_control(dev=dev, rule={"auto_enabled": True, "hysteresis_c": 0.5}, ctrl=ctrl, raw_temp_c=18.2, now_utc=now_utc, in_window=True, now_local=now_utc)
        self.assertTrue(any(ev == "ic_hold_start_temp_parse_error" and lvl == "warn" for ev, lvl in auto_warns))

        cookie_token = yandex_oauth.pack_token({"user_id": "ic-test-user", "ts": 1700000000})
        headers = {"Cookie": f"smart_ic_settings_auth={cookie_token}"}
        devs = [{"user_id": "ic-test-user", "device_id": "dev-1", "device_name": "Спальня", "season_mode": "winter", "target_temp_c": 18.0}]
        with patch.object(yandex_oauth, "load_ic_devices", return_value=devs), \
             patch.object(yandex_oauth, "load_ic_regulation_rules", return_value={"dev-1": {"hysteresis_c": 0.5}}), \
             patch.object(yandex_oauth, "upsert_ic_regulation_rule") as mock_up_rule:
            bad_res = yandex_oauth.handle_settings({
                "httpMethod": "POST",
                "headers": headers,
                "body": "action=control_params&device_id=dev-1&win_start=21%3A00&win_end=&offset_winter=abc&target_temp_c=99&hysteresis_c=0.5",
            })
        self.assertEqual(bad_res["statusCode"], 200)
        self.assertIn('data-toast-kind="err"', bad_res["body"])
        self.assertIn("обе границы окна", bad_res["body"])
        self.assertIn("калибровка Зима", bad_res["body"])
        self.assertIn("целевая температура", bad_res["body"])
        mock_up_rule.assert_not_called()

    def test_settings_endpoint_and_all_tabs_availability(self) -> None:
        gw_txt = (SRC_DIR / "smart-ic-api-gw.yaml").read_text(encoding="utf-8")
        self.assertIn("/settings:", gw_txt)

        res_login = index.handler({"httpMethod": "GET", "path": "/settings"})
        self.assertEqual(res_login["statusCode"], 200)
        self.assertIn("text/html", res_login["headers"]["Content-Type"])
        self.assertIn("Настройки smart-ic", res_login["body"])

        res_manifest = index.handler({
            "httpMethod": "GET",
            "path": "/settings",
            "queryStringParameters": {"manifest": "1"},
        })
        self.assertEqual(res_manifest["statusCode"], 200)
        self.assertIn("application/manifest+json", res_manifest["headers"]["Content-Type"])

        cookie_token = yandex_oauth.pack_token({"user_id": "ic-avail", "ts": 1700000000})
        headers = {"Cookie": f"smart_ic_settings_auth={cookie_token}"}
        devs = [{
            "user_id": "ic-avail",
            "device_id": "dev-1",
            "device_name": "Спальня",
            "season_mode": "winter",
            "target_temp_c": 18.5,
            "assumed_is_on": False,
            "vacation_mode": False,
        }]
        rules = {"dev-1": storage.default_ic_regulation_rule("ic-avail", "dev-1", "Спальня")}
        with (
            patch.object(yandex_oauth, "get_active_tz_name", return_value="Europe/Podgorica"),
            patch.object(yandex_oauth, "get_active_tz", return_value=ZoneInfo("Europe/Podgorica")),
            patch.object(yandex_oauth, "load_ic_devices", return_value=devs),
            patch.object(yandex_oauth, "load_ic_regulation_rules", return_value=rules),
            patch.object(yandex_oauth, "load_ic_control_state", return_value={"fsm_state": "IDLE_OFF"}),
            patch.object(yandex_oauth, "load_ic_room_profiles", return_value=[]),
            patch.object(yandex_oauth, "load_ic_telemetry_bounds", return_value=(None, None)),
            patch.object(yandex_oauth, "load_ic_telemetry_range", return_value=[]),
            patch.object(yandex_oauth, "list_tuya_ir_hubs_with_acs", return_value=[]),
        ):
            for tab, marker in (
                ("settings", "Сохранить настройки"),
                ("control", "Оперативные команды (УДЯ)"),
                ("profiles", "Параметры контура регулирования"),
                ("params", "Профиль устройства (ic_devices)"),
                ("history", "Интервал (окно)"),
            ):
                res = index.handler({
                    "httpMethod": "GET",
                    "path": "/settings",
                    "headers": headers,
                    "queryStringParameters": {"tab": tab},
                })
                self.assertEqual(res["statusCode"], 200, f"tab={tab} failed")
                self.assertIn(marker, res["body"], f"tab={tab} missing marker")

    def test_control_telemetry_ts_and_dump_state_profiles(self) -> None:
        sync_txt = (ROOT_DIR / ".github" / "workflows" / "sync-notebook-snapshot.yml").read_text(encoding="utf-8")
        self.assertIn("smart_ic_release_snapshot_${BRANCH_SAFE}.md", sync_txt)
        self.assertIn("smart-ic-release-snapshot-${BRANCH_SAFE}", sync_txt)
        dump_txt = (ROOT_DIR / "dump-state.ps1").read_text(encoding="utf-8")
        self.assertIn("ic_room_profiles", dump_txt)
        self.assertIn("[string]$Branch", dump_txt)
        self.assertIn("${Day}_${BranchSafe}", dump_txt)
        cookie_token = yandex_oauth.pack_token({"user_id": "ic-ctrl-ts", "ts": 1700000000})
        headers = {"Cookie": f"smart_ic_settings_auth={cookie_token}"}
        devs = [{
            "user_id": "ic-ctrl-ts",
            "device_id": "dev-1",
            "device_name": "Спальня",
            "season_mode": "winter",
            "target_temp_c": 18.5,
            "vacation_mode": False,
            "assumed_is_on": True,
            "temperature_c": 18.3,
            "humidity_pct": 45.0,
            "updated_at": "2026-12-14T09:20:22Z",
        }]
        with (
            patch.object(yandex_oauth, "get_active_tz_name", return_value="Europe/Podgorica"),
            patch.object(yandex_oauth, "get_active_tz", return_value=ZoneInfo("Europe/Podgorica")),
            patch.object(yandex_oauth, "load_ic_devices", return_value=devs),
            patch.object(yandex_oauth, "load_ic_regulation_rules", return_value={"dev-1": storage.default_ic_regulation_rule("ic-ctrl-ts", "dev-1", "Спальня")}),
            patch.object(yandex_oauth, "load_ic_control_state", return_value={"fsm_state": "ACTIVE_ON"}),
        ):
            res = yandex_oauth.handle_settings({"httpMethod": "GET", "headers": headers, "queryStringParameters": {"tab": "control"}, "body": ""})
        self.assertEqual(res["statusCode"], 200)
        self.assertIn("Телеметрия: <code>14.12 10:20</code>", res["body"])


    def test_out_of_window_and_vacation_throttle_tuya_10m(self) -> None:
        now_utc = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
        now_local = now_utc
        rule = {
            ("u1", "dev-oow"): {
                "user_id": "u1",
                "device_id": "dev-oow",
                "auto_enabled": True,
                "window_start": "22:00",
                "window_end": "08:00",
            },
            ("u1", "dev-vac"): {
                "user_id": "u1",
                "device_id": "dev-vac",
                "auto_enabled": True,
                "window_start": "08:00",
                "window_end": "22:00",
            },
        }
        ctrls = {
            ("u1", "dev-oow"): {"fsm_state": "OUT_OF_WINDOW", "assumed_is_on": False},
            ("u1", "dev-vac"): {"fsm_state": "VACATION", "assumed_is_on": False},
        }
        dev_recent_oow = {
            "user_id": "u1",
            "device_id": "dev-oow",
            "ir_hub_id": "hub-1",
            "sensor_id": "hub-1",
            "vacation_mode": False,
            "temperature_c": 19.0,
            "humidity_pct": 45.0,
            "updated_at": "2026-12-14T11:55:00Z",
        }
        with (
            patch.object(index, "fetch_tuya_hub_climate", side_effect=AssertionError("Must skip hub poll within 10m")),
            patch.object(index, "fetch_ir_ac_status", side_effect=AssertionError("Must skip IR status out of window")),
            patch.object(index, "evaluate_and_apply_ic_control", return_value={"action": "none", "ok": True, "assumed_is_on": False, "fsm_state": "OUT_OF_WINDOW", "t_eff": None}),
        ):
            res_skip = index._poll_single_ic_device(dev_recent_oow, rule, ctrls, {}, now_utc, now_local)
            self.assertEqual(res_skip["skip"], "window")

        dev_stale_oow = {**dev_recent_oow, "updated_at": "2026-12-14T11:50:00Z"}
        touched = []
        with (
            patch.object(index, "fetch_tuya_hub_climate", return_value={"ok": True, "temperature_c": 19.0, "humidity_pct": 45.0}) as mock_hub,
            patch.object(index, "fetch_ir_ac_status", side_effect=AssertionError("Must skip IR status out of window")),
            patch.object(index, "update_ic_device_telemetry", side_effect=lambda u, d, t, h, wait_timeout=1.5: touched.append((u, d, t, h)) or True),
            patch.object(index, "evaluate_and_apply_ic_control", return_value={"action": "none", "ok": True, "assumed_is_on": False, "fsm_state": "OUT_OF_WINDOW", "t_eff": 19.0}),
        ):
            res_poll = index._poll_single_ic_device(dev_stale_oow, rule, ctrls, {}, now_utc, now_local)
            self.assertEqual(res_poll["skip"], "window")
            mock_hub.assert_called_once()
            self.assertEqual(len(touched), 1)

        dev_vac = {
            "user_id": "u1",
            "device_id": "dev-vac",
            "ir_hub_id": "hub-2",
            "sensor_id": "hub-2",
            "vacation_mode": True,
            "updated_at": "2026-12-14T11:55:00Z",
        }
        with (
            patch.object(index, "fetch_tuya_hub_climate", side_effect=AssertionError("Must skip hub poll in vacation within 10m")),
            patch.object(index, "fetch_ir_ac_status", side_effect=AssertionError("Must skip IR status in vacation")),
            patch.object(index, "evaluate_and_apply_ic_control", return_value={"action": "none", "ok": True, "assumed_is_on": False, "fsm_state": "VACATION", "t_eff": None}),
        ):
            res_vac = index._poll_single_ic_device(dev_vac, rule, ctrls, {}, now_utc, now_local)
            self.assertEqual(res_vac["skip"], "vacation")


    def test_config_constants_utils_dedup_and_deploy_smoke_gate(self) -> None:
        import utils
        cfg_src = (SRC_DIR / "config.py").read_text(encoding="utf-8")
        self.assertNotIn("DefaultFallbackKey", cfg_src)
        self.assertEqual(config.TUYA_IR_HUB_CATEGORY, "wnykq")
        self.assertEqual(config.SECRET_SCOPE, "smart-ic")

        tc_src = (SRC_DIR / "tuya_client.py").read_text(encoding="utf-8")
        self.assertNotIn('"wnykq"', tc_src)
        self.assertNotIn("https://openapi.tuyaeu.com", tc_src)

        self.assertEqual(utils.safe_float(0.0, 99.0), 0.0)
        self.assertEqual(utils.safe_float(float("nan"), 99.0), 99.0)
        self.assertEqual(utils.safe_float(True, 99.0), 99.0)
        self.assertEqual(utils.safe_int("42", 0), 42)
        self.assertEqual(utils.safe_int(False, 7), 7)
        self.assertIsNotNone(utils.parse_utc_dt("2026-12-15T07:00:00Z"))
        self.assertIsNone(utils.parse_utc_dt("invalid"))

        self.assertIs(automation._safe_float, utils.safe_float)
        self.assertIs(yandex_ui_api._safe_float, utils.safe_float)
        self.assertIs(automation._parse_utc_dt, utils.parse_utc_dt)
        self.assertIs(index._parse_utc_iso, utils.parse_utc_dt)

        with patch.object(yandex_oauth, "get_secret", return_value=""), patch.object(yandex_oauth, "SECRET_KEY", ""):
            tok = yandex_oauth.pack_token({"user_id": "u-eph", "ts": 1700000000})
            unpacked = yandex_oauth.unpack_token(tok)
            self.assertEqual(unpacked["user_id"], "u-eph")

        deploy_yml = (ROOT_DIR / ".github/workflows/deploy.yml").read_text(encoding="utf-8")
        self.assertIn("tests/**", deploy_yml)
        self.assertIn("unittest discover -s tests", deploy_yml)
        self.assertIn("Live API Gateway /v1.0 check", deploy_yml)
        self.assertIn("/v1.0/user/devices", deploy_yml)
        self.assertIn("/oauth/authorize", deploy_yml)
        self.assertIn("/oauth/token", deploy_yml)
        self.assertIn("infrared_ac", config.TUYA_AC_REMOTE_CATEGORIES)
        self.assertEqual(config.SETTINGS_COOKIE_NAME, "smart_ic_settings_auth")
        self.assertIn("Live /settings and tabs check", deploy_yml)
        self.assertIn("SETTINGS_TEST_LOGIN", deploy_yml)

if __name__ == "__main__":
    unittest.main()
# BUILD_END: bld-20261218T1008Z-d7f3a9c4 | tests/test_smoke.py | verify branch-suffixed snapshot and dump-state directory names
