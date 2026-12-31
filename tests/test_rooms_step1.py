# FILE_BUILD: bld-20261231T0910Z-8f4a2c1e | tests/test_rooms_step1.py
import os
import sqlite3
import tempfile
import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ.setdefault("SMART_IC_AUTH_MODE", "none")

from local_storage import SCHEMA_VERSION, StateStore, resolve_calendar_season  # noqa: E402
from runner import dispatch_http_request  # noqa: E402
from storage_helpers import build_ic_profile_description, default_ic_regulation_rule, resolve_seasonal_temp_offset  # noqa: E402


class _FakeGateway:
    def __init__(self, *, with_area: bool = True) -> None:
        self.with_area = with_area

    def list_available_devices(self) -> dict:
        areas = [{"area_id": "area_bed", "name": "Спальня"}] if self.with_area else []
        return {
            "ir_remotes": [
                {
                    "ha_device_id": "rem_dev_1",
                    "name": "Пульт Спальня",
                    "area_id": "area_bed",
                    "area_name": "Спальня",
                    "remote_entities": ["remote.bed"],
                    "default_remote_entity": "remote.bed",
                }
            ],
            "climate_sensors": [
                {
                    "ha_device_id": "sens_dev_1",
                    "name": "Датчик Пульт",
                    "area_id": "area_bed",
                    "area_name": "Спальня",
                    "temperature_entities": ["sensor.bed_t"],
                    "humidity_entities": ["sensor.bed_h"],
                    "default_temperature_sensor": "sensor.bed_t",
                    "default_humidity_sensor": "sensor.bed_h",
                }
            ],
            "room_sensor_candidates": [
                {
                    "entity_id": "sensor.aq_bed_temp",
                    "name": "AirQuality Bedroom Temperature",
                    "device_class": "temperature",
                    "unit": "°C",
                    "ha_device_id": "aq_bed",
                    "area_id": "area_bed",
                    "area_name": "Спальня",
                    "state": "19.5",
                },
                {
                    "entity_id": "sensor.aq_bed_hum",
                    "name": "AirQuality Bedroom Humidity",
                    "device_class": "humidity",
                    "unit": "%",
                    "ha_device_id": "aq_bed",
                    "area_id": "area_bed",
                    "area_name": "Спальня",
                    "state": "45",
                },
                {
                    "entity_id": "sensor.aq_bed_co2",
                    "name": "AirQuality Bedroom CO2",
                    "device_class": "carbon_dioxide",
                    "unit": "ppm",
                    "ha_device_id": "aq_bed",
                    "area_id": "area_bed",
                    "area_name": "Спальня",
                    "state": "780",
                },
                {
                    "entity_id": "sensor.aq_bed_temp_spare",
                    "name": "Spare Bedroom Temp",
                    "device_class": "temperature",
                    "unit": "°C",
                    "ha_device_id": "aq_bed_spare",
                    "area_id": "area_bed",
                    "area_name": "Спальня",
                    "state": "20.1",
                },
                {
                    "entity_id": "sensor.bed_t",
                    "name": "Pair Primary T",
                    "device_class": "temperature",
                    "unit": "°C",
                    "ha_device_id": "sens_dev_1",
                    "area_id": "area_bed",
                    "area_name": "Спальня",
                    "state": "19.3",
                },
            ],
            "areas": areas,
            "remote_states": {"remote.bed": "on"},
            "sensor_states": {"sensor.bed_t": "19.3"},
        }

    def send_ir_command(self, *args, **kwargs):
        return {"ok": True, "status": 200}

    def get_states(self):
        return []

    def resolve_pair_entities(self, rem_ha, sens_ha, entity_mapping=None):
        return entity_mapping or {}


class SmartIcRoomsStep1Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test.db"
        self.store = StateStore(str(self.db_path))
        self.gw = _FakeGateway()

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _req(self, method: str, path: str, query_params=None, body_text: str = ""):
        from config import SETTINGS_COOKIE_NAME
        from local_auth import create_session_token
        return dispatch_http_request(
            self.store,
            self.gw,
            method,
            path,
            query_params=query_params or {},
            body_text=body_text,
            headers={"Cookie": f"{SETTINGS_COOKIE_NAME}={create_session_token()}"},
            client_ip="127.0.0.1",
        )

    def test_v2_to_v3_migration_preserves_pairs_without_auto_rooms(self) -> None:
        v2_path = Path(self._tmp.name) / "v2_legacy.db"
        conn = sqlite3.connect(str(v2_path))
        conn.executescript(
            """
            CREATE TABLE local_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
            CREATE TABLE ic_devices (
                device_id TEXT PRIMARY KEY, device_name TEXT NOT NULL,
                remote_alias TEXT NOT NULL DEFAULT '', ac_alias TEXT NOT NULL DEFAULT '',
                assumed_is_on INTEGER NOT NULL DEFAULT 0, season_mode TEXT NOT NULL DEFAULT 'winter',
                target_temp_c REAL NOT NULL DEFAULT 24.0, vacation_mode INTEGER NOT NULL DEFAULT 0,
                temperature_c REAL, humidity_pct REAL, last_command_at TEXT, updated_at TEXT NOT NULL
            );
            CREATE TABLE ic_room_profiles (profile_id TEXT PRIMARY KEY, profile_name TEXT NOT NULL, params_json TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL);
            CREATE TABLE ic_regulation_rules (device_id TEXT PRIMARY KEY, device_name TEXT NOT NULL DEFAULT '', profile_id TEXT NOT NULL DEFAULT 'custom', auto_enabled INTEGER NOT NULL DEFAULT 1, predictive_enabled INTEGER NOT NULL DEFAULT 1, hysteresis_c REAL NOT NULL DEFAULT 1.0, overshoot_margin_c REAL NOT NULL DEFAULT 2.0, temp_offset_c REAL NOT NULL DEFAULT 0.0, temp_offset_winter_c REAL NOT NULL DEFAULT 0.0, temp_offset_summer_c REAL NOT NULL DEFAULT 0.0, window_start TEXT NOT NULL DEFAULT '22:00', window_end TEXT NOT NULL DEFAULT '10:00', min_hold_minutes INTEGER NOT NULL DEFAULT 15, startup_delay_minutes INTEGER NOT NULL DEFAULT 5, max_on_minutes INTEGER NOT NULL DEFAULT 90, max_off_minutes INTEGER NOT NULL DEFAULT 0, plateau_check_minutes INTEGER NOT NULL DEFAULT 45, plateau_slope_c_h REAL NOT NULL DEFAULT 0.08, plateau_rest_minutes INTEGER NOT NULL DEFAULT 35, ols_window_minutes INTEGER NOT NULL DEFAULT 30, look_ahead_minutes INTEGER NOT NULL DEFAULT 15, min_r2 REAL NOT NULL DEFAULT 0.55, min_slope_c_h REAL NOT NULL DEFAULT 0.15, min_points INTEGER NOT NULL DEFAULT 5, smooth_points INTEGER NOT NULL DEFAULT 3, gradient_check_min_delta_c REAL NOT NULL DEFAULT 0.1, max_retry_count INTEGER NOT NULL DEFAULT 3, updated_at TEXT NOT NULL);
            CREATE TABLE ic_control_state (device_id TEXT PRIMARY KEY, fsm_state TEXT NOT NULL DEFAULT 'IDLE_OFF', hold_until TEXT, hold_started_at TEXT, hold_start_temp_c REAL, retry_count INTEGER NOT NULL DEFAULT 0, command_mismatch INTEGER NOT NULL DEFAULT 0, window_reset_at TEXT, window_override_mode TEXT, window_override_until TEXT, last_slope_c_h REAL, last_r2 REAL, last_predicted_temp_c REAL, last_reason TEXT NOT NULL DEFAULT '', pending_window_off INTEGER NOT NULL DEFAULT 0, remote_unavailable_since TEXT, updated_at TEXT NOT NULL);
            CREATE TABLE ic_telemetry_points (device_id TEXT NOT NULL, ts TEXT NOT NULL, device_name TEXT NOT NULL DEFAULT '', raw_temp_c REAL, temperature_c REAL, humidity_pct REAL, assumed_is_on INTEGER NOT NULL DEFAULT 0, fsm_state TEXT NOT NULL DEFAULT 'IDLE_OFF', season_mode TEXT NOT NULL DEFAULT 'winter', slope_c_h REAL, status TEXT NOT NULL DEFAULT 'ok', expires_at INTEGER NOT NULL, PRIMARY KEY (device_id, ts));
            CREATE TABLE ic_remotes (remote_alias TEXT PRIMARY KEY, remote_name TEXT NOT NULL DEFAULT '', ha_device_id TEXT NOT NULL DEFAULT '', remote_entity TEXT NOT NULL DEFAULT '', sensor_ha_device_id TEXT NOT NULL DEFAULT '', sensor_ha_device_name TEXT NOT NULL DEFAULT '', temperature_sensor TEXT NOT NULL DEFAULT '', humidity_sensor TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL);
            CREATE TABLE ic_air_conditioners (ac_alias TEXT PRIMARY KEY, ac_name TEXT NOT NULL DEFAULT '', ir_vendor TEXT NOT NULL DEFAULT '', ir_pronto_winter TEXT NOT NULL DEFAULT '', ir_pronto_summer TEXT NOT NULL DEFAULT '', ir_pronto_off TEXT NOT NULL DEFAULT '', ir_b64_winter TEXT NOT NULL DEFAULT '', ir_b64_summer TEXT NOT NULL DEFAULT '', ir_b64_off TEXT NOT NULL DEFAULT '', ir_cmd_modes_json TEXT NOT NULL DEFAULT '{}', ir_tested_json TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL);
            INSERT INTO ic_devices (device_id, device_name, remote_alias, ac_alias, updated_at) VALUES ('ac_bed', 'Спальня', 'rem_bed', 'ac_bed', '2026-12-23T10:00:00Z');
            PRAGMA user_version = 2;
            """
        )
        conn.commit()
        conn.close()

        migrated = StateStore(str(v2_path))
        try:
            self.assertEqual(migrated.get_schema_version(), SCHEMA_VERSION)
            self.assertEqual(migrated.list_rooms(), [])
            dev = migrated.get_device_state("ac_bed")
            self.assertIsNotNone(dev)
            self.assertIsNone(dev["room_alias"])
            stypes = [s["type_key"] for s in migrated.list_sensor_types()]
            self.assertEqual(stypes, ["temperature", "humidity", "co2"])
        finally:
            migrated.close()

    def test_rooms_and_independent_sensors_crud_ui_and_backup(self) -> None:
        # 1. Create room via POST
        r1 = self._req(
            "POST",
            "/settings",
            query_params={"tab": "rooms"},
            body_text="action=save_room&room_name=%D0%A1%D0%BF%D0%B0%D0%BB%D1%8C%D0%BD%D1%8F&room_alias=bedroom&ha_area_id=area_bed&ha_area_name=%D0%A1%D0%BF%D0%B0%D0%BB%D1%8C%D0%BD%D1%8F&area_m2=18.5&volume_m3=48.0",
        )
        self.assertEqual(r1["statusCode"], 302)
        rm = self.store.get_room("bedroom")
        self.assertIsNotNone(rm)
        self.assertEqual(rm["area_m2"], 18.5)

        # 2. Add 2 independent sensors (temp + co2)
        r2 = self._req(
            "POST",
            "/settings",
            query_params={"tab": "rooms", "room_alias": "bedroom"},
            body_text="action=add_room_sensor&room_alias=bedroom&sensor_type=temperature&entity_id=sensor.aq_bed_temp&ha_name=AirQuality+Temp&ha_device_id=aq_bed",
        )
        self.assertEqual(r2["statusCode"], 302)
        r3 = self._req(
            "POST",
            "/settings",
            query_params={"tab": "rooms", "room_alias": "bedroom"},
            body_text="action=add_room_sensor&room_alias=bedroom&sensor_type=co2&entity_id=sensor.aq_bed_co2&ha_name=AirQuality+CO2&ha_device_id=aq_bed",
        )
        self.assertEqual(r3["statusCode"], 302)
        sensors = self.store.list_room_sensors("bedroom")
        self.assertEqual(len(sensors), 2)

        # Duplicate entity in same room rejected
        with self.assertRaises(ValueError):
            self.store.upsert_room_sensor({"room_alias": "bedroom", "sensor_type": "humidity", "entity_id": "sensor.aq_bed_temp"})

        # 3. Toggle sensor off
        sid_t = sensors[0]["sensor_id"]
        r_tog = self._req(
            "POST",
            "/settings",
            query_params={"tab": "rooms"},
            body_text=f"action=toggle_room_sensor&room_alias=bedroom&sensor_id={sid_t}&enabled=0",
        )
        self.assertEqual(r_tog["statusCode"], 302)
        self.assertFalse(self.store.get_room_sensor(sid_t)["enabled"])

        # 4. Rooms report endpoint
        rep = self._req("GET", "/api/v1/rooms/report", query_params={"download": "1", "date": "2026-12-24"})
        self.assertEqual(rep["statusCode"], 200)
        self.assertIn("sensor.aq_bed_temp", rep["body"])
        self.assertIn("sensor.aq_bed_co2", rep["body"])

        # 5. Link pair to room (and verify room without ha_area_id does not filter devices)
        self.store.upsert_remote({"remote_alias": "rem_bed", "remote_name": "Пульт", "remote_entity": "remote.bed", "temperature_sensor": "sensor.bed_t"})
        self.store.upsert_air_conditioner({"ac_alias": "ac_bed", "ac_name": "Конд Спальня"})
        r_pair = self._req(
            "POST",
            "/settings",
            query_params={"tab": "settings"},
            body_text="action=save_pair&selected_remote_alias=rem_bed&selected_ac_alias=ac_bed&room_alias=bedroom",
        )
        self.assertEqual(r_pair["statusCode"], 302)
        self.assertEqual(self.store.get_device_state("ac_bed")["room_alias"], "bedroom")

        # Main report mentions linked room
        main_rep = self._req("GET", "/api/v1/report", query_params={"hours": "24"})
        self.assertIn("Комната: **Спальня** (`bedroom`)", main_rep["body"])

        # 6. Backup & restore preserves rooms and room_sensors
        bkp = self.store.export_all_settings_backup()
        self.store.delete_room("bedroom")
        self.assertIsNone(self.store.get_device_state("ac_bed")["room_alias"])
        self.assertEqual(self.store.list_room_sensors("bedroom"), [])
        res = self.store.import_all_settings_backup(bkp)
        self.assertEqual(res["rooms"], 1)
        self.assertEqual(res["room_sensors"], 2)
        self.assertEqual(self.store.get_device_state("ac_bed")["room_alias"], "bedroom")

    def test_cosmetics_month_season_and_single_calibration(self) -> None:
        cfg = self.store.set_season_config({"winter_start": 10, "winter_end": 3, "summer_start": 5, "summer_end": 9})
        self.assertEqual(cfg, {"winter_start": 10, "winter_end": 3, "summer_start": 5, "summer_end": 9})
        self.assertEqual(resolve_calendar_season(datetime(2026, 12, 24, tzinfo=timezone.utc), cfg), "winter")
        self.assertEqual(resolve_calendar_season(datetime(2026, 7, 1, tzinfo=timezone.utc), cfg), "summer")
        self.assertIsNone(resolve_calendar_season(datetime(2026, 4, 15, tzinfo=timezone.utc), cfg))

        rule = default_ic_regulation_rule("ac1", "Спальня")
        self.assertNotIn("temp_offset_winter_c", rule)
        self.assertNotIn("temp_offset_summer_c", rule)
        rule["temp_offset_c"] = 0.5
        self.assertEqual(resolve_seasonal_temp_offset(rule, "winter"), 0.5)
        self.assertEqual(resolve_seasonal_temp_offset(rule, "summer"), 0.5)
        desc = build_ic_profile_description({"season_mode": "winter", "temp_offset_c": 0.5})
        self.assertIn("Калибровка (зима): +0.5°C", desc)



    def test_v3_to_v4_migration_and_unique_ha_area_validation(self) -> None:
        v3_db = Path(self._tmp.name) / "v3_rooms.db"
        conn = sqlite3.connect(str(v3_db))
        conn.executescript(
            """
            CREATE TABLE local_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
            CREATE TABLE ic_devices (device_id TEXT PRIMARY KEY, device_name TEXT NOT NULL, remote_alias TEXT NOT NULL DEFAULT '', ac_alias TEXT NOT NULL DEFAULT '', assumed_is_on INTEGER NOT NULL DEFAULT 0, season_mode TEXT NOT NULL DEFAULT 'winter', target_temp_c REAL NOT NULL DEFAULT 24.0, vacation_mode INTEGER NOT NULL DEFAULT 0, temperature_c REAL, humidity_pct REAL, last_command_at TEXT, updated_at TEXT NOT NULL, room_alias TEXT NOT NULL DEFAULT '');
            CREATE TABLE ic_room_profiles (profile_id TEXT PRIMARY KEY, profile_name TEXT NOT NULL, params_json TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL);
            CREATE TABLE ic_regulation_rules (device_id TEXT PRIMARY KEY, device_name TEXT NOT NULL DEFAULT '', profile_id TEXT NOT NULL DEFAULT 'custom', auto_enabled INTEGER NOT NULL DEFAULT 1, predictive_enabled INTEGER NOT NULL DEFAULT 1, hysteresis_c REAL NOT NULL DEFAULT 1.0, overshoot_margin_c REAL NOT NULL DEFAULT 2.0, temp_offset_c REAL NOT NULL DEFAULT 0.0, temp_offset_winter_c REAL NOT NULL DEFAULT 0.0, temp_offset_summer_c REAL NOT NULL DEFAULT 0.0, window_start TEXT NOT NULL DEFAULT '22:00', window_end TEXT NOT NULL DEFAULT '10:00', min_hold_minutes INTEGER NOT NULL DEFAULT 15, startup_delay_minutes INTEGER NOT NULL DEFAULT 5, max_on_minutes INTEGER NOT NULL DEFAULT 90, max_off_minutes INTEGER NOT NULL DEFAULT 0, plateau_check_minutes INTEGER NOT NULL DEFAULT 45, plateau_slope_c_h REAL NOT NULL DEFAULT 0.08, plateau_rest_minutes INTEGER NOT NULL DEFAULT 35, ols_window_minutes INTEGER NOT NULL DEFAULT 30, look_ahead_minutes INTEGER NOT NULL DEFAULT 15, min_r2 REAL NOT NULL DEFAULT 0.55, min_slope_c_h REAL NOT NULL DEFAULT 0.15, min_points INTEGER NOT NULL DEFAULT 5, smooth_points INTEGER NOT NULL DEFAULT 3, gradient_check_min_delta_c REAL NOT NULL DEFAULT 0.1, max_retry_count INTEGER NOT NULL DEFAULT 3, updated_at TEXT NOT NULL);
            CREATE TABLE ic_control_state (device_id TEXT PRIMARY KEY, fsm_state TEXT NOT NULL DEFAULT 'IDLE_OFF', hold_until TEXT, hold_started_at TEXT, hold_start_temp_c REAL, retry_count INTEGER NOT NULL DEFAULT 0, command_mismatch INTEGER NOT NULL DEFAULT 0, window_reset_at TEXT, window_override_mode TEXT, window_override_until TEXT, last_slope_c_h REAL, last_r2 REAL, last_predicted_temp_c REAL, last_reason TEXT NOT NULL DEFAULT '', pending_window_off INTEGER NOT NULL DEFAULT 0, remote_unavailable_since TEXT, updated_at TEXT NOT NULL);
            CREATE TABLE ic_telemetry_points (device_id TEXT NOT NULL, ts TEXT NOT NULL, device_name TEXT NOT NULL DEFAULT '', raw_temp_c REAL, temperature_c REAL, humidity_pct REAL, assumed_is_on INTEGER NOT NULL DEFAULT 0, fsm_state TEXT NOT NULL DEFAULT 'IDLE_OFF', season_mode TEXT NOT NULL DEFAULT 'winter', slope_c_h REAL, status TEXT NOT NULL DEFAULT 'ok', expires_at INTEGER NOT NULL, PRIMARY KEY (device_id, ts));
            CREATE TABLE ic_remotes (remote_alias TEXT PRIMARY KEY, remote_name TEXT NOT NULL DEFAULT '', ha_device_id TEXT NOT NULL DEFAULT '', remote_entity TEXT NOT NULL DEFAULT '', sensor_ha_device_id TEXT NOT NULL DEFAULT '', sensor_ha_device_name TEXT NOT NULL DEFAULT '', temperature_sensor TEXT NOT NULL DEFAULT '', humidity_sensor TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL);
            CREATE TABLE ic_air_conditioners (ac_alias TEXT PRIMARY KEY, ac_name TEXT NOT NULL DEFAULT '', ir_vendor TEXT NOT NULL DEFAULT '', ir_pronto_winter TEXT NOT NULL DEFAULT '', ir_pronto_summer TEXT NOT NULL DEFAULT '', ir_pronto_off TEXT NOT NULL DEFAULT '', ir_b64_winter TEXT NOT NULL DEFAULT '', ir_b64_summer TEXT NOT NULL DEFAULT '', ir_b64_off TEXT NOT NULL DEFAULT '', ir_cmd_modes_json TEXT NOT NULL DEFAULT '{}', ir_tested_json TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL);
            CREATE TABLE ic_sensor_types (type_key TEXT PRIMARY KEY, label TEXT NOT NULL, unit TEXT NOT NULL DEFAULT '', value_kind TEXT NOT NULL DEFAULT 'float', ha_device_classes_json TEXT NOT NULL DEFAULT '[]', sort_order INTEGER NOT NULL DEFAULT 100);
            CREATE TABLE ic_rooms (room_alias TEXT PRIMARY KEY, room_name TEXT NOT NULL, ha_area_id TEXT NOT NULL DEFAULT '', ha_area_name TEXT NOT NULL DEFAULT '', area_m2 REAL, volume_m3 REAL, meta_json TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL);
            CREATE TABLE ic_room_sensors (sensor_id TEXT PRIMARY KEY, room_alias TEXT NOT NULL, sensor_type TEXT NOT NULL, ha_device_id TEXT NOT NULL DEFAULT '', entity_id TEXT NOT NULL, ha_name TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 1, updated_at TEXT NOT NULL);
            CREATE TABLE ic_room_sensor_telemetry (sensor_id TEXT NOT NULL, room_alias TEXT NOT NULL, sensor_type TEXT NOT NULL, ts TEXT NOT NULL, value_num REAL, value_text TEXT, status TEXT NOT NULL DEFAULT 'ok', expires_at INTEGER NOT NULL, PRIMARY KEY (sensor_id, ts));
            INSERT INTO ic_rooms VALUES ('bedroom', 'Спальня', 'area_bed', 'Спальня', 18.0, 50.0, '{}', '2026-12-24T00:00:00Z');
            PRAGMA user_version = 3;
            """
        )
        conn.commit()
        conn.close()

        migrated = StateStore(str(v3_db))
        try:
            self.assertEqual(migrated.get_schema_version(), SCHEMA_VERSION)
            cols = {str(r["name"]) for r in migrated._conn.execute("PRAGMA table_info(ic_rooms)").fetchall()}
            self.assertIn("height_m", cols)
            self.assertNotIn("volume_m3", cols)
            r_bed = migrated.get_room("bedroom")
            self.assertIsNotNone(r_bed)
            self.assertEqual(r_bed["ha_area_id"], "area_bed")

            # Unique ha_area_id constraint prevents assigning same HA area to another room
            with self.assertRaises(ValueError):
                migrated.upsert_room({"room_name": "Другая", "room_alias": "other", "ha_area_id": "area_bed"})
        finally:
            migrated.close()

    def test_step2_room_sensors_poll_telemetry_ui_and_report(self) -> None:
        from datetime import datetime, timezone
        from automation import poll_room_sensors_cycle

        self.gw.list_available_devices = lambda: {
            "ir_remotes": [],
            "climate_sensors": [],
            "areas": [
                {"area_id": "area_bed", "name": "Спальня"},
                {"area_id": "area_liv", "name": "Гостиная"},
            ],
            "room_sensor_candidates": [
                {
                    "entity_id": "sensor.aq_bed_temp",
                    "name": "AirQuality Bedroom Temp",
                    "device_class": "temperature",
                    "unit": "°C",
                    "ha_device_id": "dev_aq_bed",
                    "area_id": "area_bed",
                    "area_name": "Спальня",
                    "state": "21.4",
                },
                {
                    "entity_id": "sensor.aq_bed_co2",
                    "name": "AirQuality Bedroom CO2",
                    "device_class": "carbon_dioxide",
                    "unit": "ppm",
                    "ha_device_id": "dev_aq_bed",
                    "area_id": "area_bed",
                    "area_name": "Спальня",
                    "state": "unavailable",
                },
                {
                    "entity_id": "sensor.aq_bed_hum_spare",
                    "name": "Spare Bedroom Hum",
                    "device_class": "humidity",
                    "unit": "%",
                    "ha_device_id": "dev_aq_bed_spare",
                    "area_id": "area_bed",
                    "area_name": "Спальня",
                    "state": "45",
                },
            ],
            "sensor_states": {
                "sensor.aq_bed_temp": "21.4",
                "sensor.aq_bed_co2": "unavailable",
            },
        }
        self.gw.get_states = lambda: [
            {"entity_id": "sensor.aq_bed_temp", "state": "0.0"},
            {"entity_id": "sensor.aq_bed_co2", "state": "unavailable"},
        ]

        # Non-existent HA area rejected on save_room
        import urllib.parse
        r_bad = self._req(
            "POST",
            "/settings",
            body_text="action=save_room&room_name=Test&room_alias=test_r&ha_area_id=no_such_area",
            query_params={"tab": "rooms"},
        )
        self.assertEqual(r_bad["statusCode"], 302)
        self.assertIn("не найдена", urllib.parse.unquote_plus(r_bad["headers"]["Location"]))

        # Valid room with height_m
        self.store.upsert_room({
            "room_name": "Спальня",
            "room_alias": "bedroom",
            "ha_area_id": "area_bed",
            "ha_area_name": "Спальня",
            "area_m2": 18.5,
            "height_m": 2.75,
        })
        s1 = self.store.upsert_room_sensor({
            "room_alias": "bedroom",
            "sensor_type": "temperature",
            "entity_id": "sensor.aq_bed_temp",
            "ha_name": "AirQuality Bedroom Temp",
            "enabled": True,
        })
        s2 = self.store.upsert_room_sensor({
            "room_alias": "bedroom",
            "sensor_type": "co2",
            "entity_id": "sensor.aq_bed_co2",
            "ha_name": "AirQuality Bedroom CO2",
            "enabled": True,
        })
        # Disabled sensor must NOT be polled
        self.store.upsert_room_sensor({
            "room_alias": "bedroom",
            "sensor_type": "humidity",
            "entity_id": "sensor.aq_bed_hum",
            "ha_name": "AirQuality Bedroom Hum",
            "enabled": False,
        })

        # Check UI: single-row desc, data-area-id, live value, red N/A, toggle-switch, delete icon
        r_ui = self._req("GET", "/settings", query_params={"tab": "rooms", "room_alias": "bedroom"})
        self.assertEqual(r_ui["statusCode"], 200)
        self.assertIn('class="room-desc-row"', r_ui["body"])
        self.assertIn('data-area-id="area_bed"', r_ui["body"])
        self.assertIn("21.4 °C", r_ui["body"])
        self.assertIn('<span class="na-val">N/A</span>', r_ui["body"])
        self.assertIn('class="toggle-switch"', r_ui["body"])

        # Poll 2 ticks: 0.0 must be preserved as 0.0 (not None), unavailable as None
        t1 = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 12, 24, 10, 5, tzinfo=timezone.utc)
        res1 = poll_room_sensors_cycle(self.store, self.gw, now_utc=t1)
        res2 = poll_room_sensors_cycle(self.store, self.gw, now_utc=t2)
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["polled"], 2)
        self.assertEqual(res1["written"], 2)
        self.assertEqual(res2["written"], 2)

        pts = self.store.query_room_sensor_telemetry_range(
            datetime(2026, 12, 24, 0, 0, tzinfo=timezone.utc),
            datetime(2026, 12, 25, 0, 0, tzinfo=timezone.utc),
            room_alias="bedroom",
        )
        self.assertEqual(len(pts), 4)
        temp_pts = [p for p in pts if p["sensor_id"] == s1["sensor_id"]]
        co2_pts = [p for p in pts if p["sensor_id"] == s2["sensor_id"]]
        self.assertEqual(len(temp_pts), 2)
        self.assertEqual(temp_pts[0]["value_num"], 0.0)
        self.assertEqual(temp_pts[0]["status"], "ok")
        self.assertIsNone(co2_pts[0]["value_num"])
        self.assertEqual(co2_pts[0]["status"], "unavailable")

        # HTTP /api/v1/rooms/report for 2026-12-24
        r_rep = self._req("GET", "/api/v1/rooms/report", query_params={"date": "2026-12-24", "download": "1"})
        self.assertEqual(r_rep["statusCode"], 200)
        self.assertIn("2026-12-24", r_rep["body"])
        self.assertIn("18.5 м²", r_rep["body"])
        self.assertIn("2.75 м", r_rep["body"])
        self.assertIn("0.00 °C", r_rep["body"])
        self.assertIn("N/A", r_rep["body"])
        self.assertIn("### Замеры за сутки", r_rep["body"])

        # HTTP /api/v1/rooms/poll
        r_poll = self._req("POST", "/api/v1/rooms/poll")
        self.assertEqual(r_poll["statusCode"], 200)
        self.assertTrue(json.loads(r_poll["body"])["ok"])

    def test_room_sensor_day_chart_and_history_extra_sensors_overlay(self) -> None:
        self.store.upsert_room({"room_alias": "bed", "room_name": "Спальня", "ha_area_id": "area_bed", "ha_area_name": "Спальня"})
        rs = self.store.upsert_room_sensor({
            "room_alias": "bed",
            "sensor_type": "temperature",
            "entity_id": "sensor.aq_bed_temp",
            "ha_name": "AirQuality Bedroom Temperature",
            "ha_device_id": "aq_bed",
        })
        sid = rs["sensor_id"]

        self.store.upsert_remote({
            "remote_alias": "rem_bed",
            "remote_name": "Пульт Спальня",
            "remote_entity": "remote.bed",
            "temperature_sensor": "sensor.bed_t",
        })
        self.store.upsert_air_conditioner({"ac_alias": "ac_bed", "ac_name": "Конд Спальня", "ir_vendor": "LG"})
        self.store.upsert_device({
            "device_id": "ac_bed",
            "device_name": "Конд Спальня",
            "remote_alias": "rem_bed",
            "ac_alias": "ac_bed",
            "room_alias": "bed",
            "season_mode": "winter",
            "target_temp_c": 20.0,
        })

        now_utc = datetime.now(timezone.utc)
        dt1 = now_utc.replace(hour=2, minute=0, second=0, microsecond=0)
        dt2 = now_utc.replace(hour=3, minute=0, second=0, microsecond=0)
        t1 = dt1.strftime("%Y-%m-%dT%H:%M:%SZ")
        t2 = dt2.strftime("%Y-%m-%dT%H:%M:%SZ")
        self.store.write_telemetry_point_if_needed(
            device_id="ac_bed", device_name="Конд Спальня", raw_temp_c=19.2, t_eff=19.2,
            humidity_pct=42.0, assumed_is_on=False, fsm_state="IDLE_OFF", season_mode="winter",
            slope_c_h=0.0, now_utc=dt1,
        )
        self.store.write_telemetry_point_if_needed(
            device_id="ac_bed", device_name="Конд Спальня", raw_temp_c=19.6, t_eff=19.6,
            humidity_pct=42.0, assumed_is_on=True, fsm_state="ACTIVE_ON", season_mode="winter",
            slope_c_h=0.2, now_utc=dt2,
        )
        self.store.append_room_sensor_telemetry_batch([
            {"sensor_id": sid, "room_alias": "bed", "sensor_type": "temperature", "ts": t1, "value_num": 18.8, "status": "ok"},
            {"sensor_id": sid, "room_alias": "bed", "sensor_type": "temperature", "ts": t2, "value_num": 19.1, "status": "ok"},
        ])

        # 1. Rooms tab has chart icon button
        r_rooms = self._req("GET", "/settings", query_params={"tab": "rooms", "room_alias": "bed"})
        self.assertEqual(r_rooms["statusCode"], 200)
        self.assertIn(f"openRoomSensorChart(&#39;{sid}&#39;)", r_rooms["body"])

        # 2. Sensor telemetry endpoint returns SVG & stats (404 on unknown)
        r_404 = self._req("GET", "/api/v1/rooms/sensor_telemetry", query_params={"sensor_id": "no_such"})
        self.assertEqual(r_404["statusCode"], 404)
        r_api = self._req("GET", "/api/v1/rooms/sensor_telemetry", query_params={"sensor_id": sid})
        self.assertEqual(r_api["statusCode"], 200)
        import json as _json
        payload = _json.loads(r_api["body"])
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["stats"]["count"], "2")
        self.assertIn("<polyline", payload["svg"])

        # 3. History tab checkbox & overlay order (extra sensor drawn after/above main sensor)
        r_hist_off = self._req("GET", "/settings", query_params={"tab": "history", "device_id": "ac_bed"})
        self.assertEqual(r_hist_off["statusCode"], 200)
        self.assertIn('name="extra_sensors"', r_hist_off["body"])
        self.assertNotIn('stroke="#8250df"', r_hist_off["body"])

        r_hist_on = self._req("GET", "/settings", query_params={"tab": "history", "device_id": "ac_bed", "extra_sensors": "1"})
        self.assertEqual(r_hist_on["statusCode"], 200)
        body_on = r_hist_on["body"]
        self.assertIn('stroke="#8250df"', body_on)
        self.assertIn('stroke="#1f6feb"', body_on)
        self.assertIn("AirQuality Bedroom Temperature", body_on)
        self.assertGreater(body_on.index('stroke="#8250df"'), body_on.index('stroke="#1f6feb"'))


    def test_rooms_ui_linked_pair_warning_and_used_sensor_filter(self) -> None:
        self.store.upsert_room({"room_alias": "bed", "room_name": "Спальня", "ha_area_id": "area_bed", "ha_area_name": "Спальня"})
        self.store.upsert_remote({
            "remote_alias": "rem_bed",
            "remote_name": "Пульт Спальня",
            "remote_entity": "remote.bed",
            "temperature_sensor": "sensor.bed_t",
            "humidity_sensor": "sensor.bed_h",
        })
        self.store.upsert_air_conditioner({"ac_alias": "ac_bed", "ac_name": "Конд Спальня", "ir_vendor": "LG"})
        self.store.upsert_device({
            "device_id": "ac_bed",
            "device_name": "Конд Спальня",
            "remote_alias": "rem_bed",
            "ac_alias": "ac_bed",
            "room_alias": "bed",
            "season_mode": "winter",
            "target_temp_c": 20.0,
        })
        self.store.upsert_room_sensor({
            "room_alias": "bed",
            "sensor_type": "temperature",
            "entity_id": "sensor.aq_bed_temp",
            "ha_name": "AirQuality Bedroom Temp",
        })



        res = self._req("GET", "/settings", query_params={"tab": "rooms", "room_alias": "bed"})
        self.assertEqual(res["statusCode"], 200)
        body = res["body"]
        self.assertIn("К комнате привязаны пары: Конд Спальня", body)
        self.assertNotIn('value="sensor.bed_t"', body)
        self.assertNotIn('value="sensor.aq_bed_temp"', body)
        self.assertIn('value="sensor.aq_bed_co2"', body)

    def test_room_sensor_rules_ui_single_fallback_and_automation_guard_fallback(self) -> None:
        from automation import evaluate_and_apply_ic_control

        self.store.upsert_room({"room_alias": "bed", "room_name": "Спальня", "ha_area_id": "area_bed", "ha_area_name": "Спальня"})
        s1 = self.store.upsert_room_sensor({
            "room_alias": "bed",
            "sensor_type": "temperature",
            "entity_id": "sensor.aq_bed_temp",
            "ha_name": "AQ Temp 1",
            "enabled": True,
        })
        s2 = self.store.upsert_room_sensor({
            "room_alias": "bed",
            "sensor_type": "temperature",
            "entity_id": "sensor.aq_bed_temp2",
            "ha_name": "AQ Temp 2",
            "enabled": True,
        })
        s_co2 = self.store.upsert_room_sensor({
            "room_alias": "bed",
            "sensor_type": "co2",
            "entity_id": "sensor.aq_bed_co2",
            "ha_name": "AQ CO2",
            "enabled": True,
        })

        # Gear icon appears only for temperature sensors
        r_list = self._req("GET", "/settings", query_params={"tab": "rooms", "room_alias": "bed"})
        self.assertEqual(r_list["statusCode"], 200)
        self.assertIn(f"sensor_id={s1['sensor_id']}", r_list["body"])
        self.assertIn(f"sensor_id={s2['sensor_id']}", r_list["body"])
        self.assertIn(f"sensor_id={s_co2['sensor_id']}", r_list["body"])

        # Open rules form for s1 and save as fallback
        r_form = self._req("GET", "/settings", query_params={"tab": "rooms", "room_alias": "bed", "sensor_id": s1["sensor_id"]})
        self.assertEqual(r_form["statusCode"], 200)
        self.assertIn("Правила датчика температуры", r_form["body"])
        self.assertNotIn("Назад к комнате", r_form["body"])
        self.assertIn('class="breadcrumbs"', r_form["body"])
        self.assertIn("/settings?tab=settings&amp;section=rooms&amp;room_alias=bed", r_form["body"])
        self.assertIn('class="radio-row"', r_form["body"])
        self.assertIn('class="chk"', r_form["body"])
        self.assertIn('name="failsafe_mode"', r_form["body"])
        self.assertIn('name="fallback_enabled"', r_form["body"])
        self.assertIn('name="smooth_samples"', r_form["body"])
        self.assertIn('data-role="sensor-failsafe-box"', r_form["body"])

        r_save1 = self._req(
            "POST",
            "/settings",
            query_params={"tab": "rooms", "room_alias": "bed"},
            body_text=f"action=save_room_sensor_rules&room_alias=bed&sensor_id={s1['sensor_id']}&mode=fallback&diff_threshold_c=2.5&confirm_minutes=15&confirm_samples=3&emergency_cutoff=1",
        )
        self.assertEqual(r_save1["statusCode"], 302)
        self.assertEqual(self.store.get_room_sensor(s1["sensor_id"])["rules"]["mode"], "fallback")

        # Setting s2 to fallback automatically demotes s1 to guard
        r_save2 = self._req(
            "POST",
            "/settings",
            query_params={"tab": "rooms", "room_alias": "bed"},
            body_text=f"action=save_room_sensor_rules&room_alias=bed&sensor_id={s2['sensor_id']}&mode=fallback&diff_threshold_c=2.0&confirm_minutes=20&confirm_samples=2&emergency_cutoff=1",
        )
        self.assertEqual(r_save2["statusCode"], 302)
        self.assertEqual(self.store.get_room_sensor(s2["sensor_id"])["rules"]["mode"], "fallback")
        self.assertEqual(self.store.get_room_sensor(s1["sensor_id"])["rules"]["mode"], "guard")

        # Pair linked to bed
        self.store.upsert_remote({
            "remote_alias": "rem_bed",
            "remote_name": "Пульт",
            "remote_entity": "remote.bed",
            "temperature_sensor": "sensor.bed_t",
        })
        self.store.upsert_air_conditioner({
            "ac_alias": "ac_bed",
            "ac_name": "Конд Спальня",
            "ir_b64_winter": "b64:AAAA",
            "ir_b64_off": "b64:BBBB",
        })
        self.store.upsert_device({
            "device_id": "ac_bed",
            "device_name": "Конд Спальня",
            "remote_alias": "rem_bed",
            "ac_alias": "ac_bed",
            "room_alias": "bed",
            "season_mode": "winter",
            "target_temp_c": 20.0,
            "assumed_is_on": True,
        })
        dev = self.store.get_device_state("ac_bed")
        rule = self.store.upsert_regulation_rule({
            "device_id": "ac_bed",
            "auto_enabled": True,
            "hysteresis_c": 1.0,
            "overshoot_margin_c": 2.0,
            "window_start": "00:00",
            "window_end": "00:00",
        })

        # 1) Guard emergency cutoff: primary says 19.0 (frozen), s2 (fallback+guard) says 23.5 (>= 20+1+2=23.0) for 2 samples
        now = datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc)
        self.store.append_room_sensor_telemetry_batch([
            {"sensor_id": s2["sensor_id"], "room_alias": "bed", "sensor_type": "temperature", "ts": "2026-12-25T09:50:00Z", "value_num": 23.5, "status": "ok"},
            {"sensor_id": s2["sensor_id"], "room_alias": "bed", "sensor_type": "temperature", "ts": "2026-12-25T09:55:00Z", "value_num": 23.5, "status": "ok"},
        ], now_utc=now)
        res_cut = evaluate_and_apply_ic_control(
            self.store,
            self.gw,
            dev=dev,
            rule=rule,
            ctrl=self.store.get_control_state("ac_bed"),
            raw_temp_c=19.0,
            now_utc=now,
            in_window=True,
            remote_entity="remote.bed",
            remote_available=True,
            states_by_id={"sensor.aq_bed_temp2": {"entity_id": "sensor.aq_bed_temp2", "state": "23.5"}},
        )
        self.assertTrue(res_cut.get("cutoff"))
        self.assertEqual(res_cut.get("reason"), "room_sensor_emergency_cutoff")
        self.assertFalse(res_cut.get("assumed_is_on"))

        # 2) Disabled sensor must be paused (fallback does NOT fire when s2 is disabled)
        self.store.set_room_sensor_enabled(s2["sensor_id"], False)
        self.store.upsert_device({"device_id": "ac_bed", "assumed_is_on": False})
        dev2 = self.store.get_device_state("ac_bed")
        self.store.upsert_control_state("ac_bed", {"fsm_state": "IDLE_OFF", "hold_until": None})
        now2 = datetime(2026, 12, 25, 11, 0, tzinfo=timezone.utc)
        self.store.append_room_sensor_telemetry_batch([
            {"sensor_id": s2["sensor_id"], "room_alias": "bed", "sensor_type": "temperature", "ts": "2026-12-25T10:50:00Z", "value_num": 18.0, "status": "ok"},
            {"sensor_id": s2["sensor_id"], "room_alias": "bed", "sensor_type": "temperature", "ts": "2026-12-25T10:55:00Z", "value_num": 18.0, "status": "ok"},
        ], now_utc=now2)
        res_paused = evaluate_and_apply_ic_control(
            self.store,
            self.gw,
            dev=dev2,
            rule=rule,
            ctrl=self.store.get_control_state("ac_bed"),
            raw_temp_c=None,
            now_utc=now2,
            in_window=True,
            remote_entity="remote.bed",
            remote_available=True,
            states_by_id={"sensor.aq_bed_temp2": {"entity_id": "sensor.aq_bed_temp2", "state": "18.0"}},
        )
        self.assertEqual(res_paused.get("reason"), "no_temp_reading")

        # 3) Enable s2 -> fallback thermostat turns ON at 18.0 <= 20.0 - 1.0
        self.store.set_room_sensor_enabled(s2["sensor_id"], True)
        res_fb = evaluate_and_apply_ic_control(
            self.store,
            self.gw,
            dev=dev2,
            rule=rule,
            ctrl=self.store.get_control_state("ac_bed"),
            raw_temp_c=None,
            now_utc=now2,
            in_window=True,
            remote_entity="remote.bed",
            remote_available=True,
            states_by_id={"sensor.aq_bed_temp2": {"entity_id": "sensor.aq_bed_temp2", "state": "18.0"}},
        )
        self.assertEqual(res_fb.get("reason"), "room_fallback_on")
        self.assertTrue(res_fb.get("assumed_is_on"))

    def test_v241_failsafe_ui_median_smoothing_and_divergence_fallback(self) -> None:
        from automation import evaluate_and_apply_ic_control
        self.store.upsert_room({"room_alias": "bed", "room_name": "Спальня"})
        s1 = self.store.upsert_room_sensor({
            "room_alias": "bed", "sensor_type": "temperature", "entity_id": "sensor.aq_t1", "ha_name": "AQ T1", "enabled": True,
        })
        # Save via new UI fields: failsafe_mode=failsafe + fallback_enabled=1 + smooth_samples=3
        r_fs = self._req(
            "POST",
            "/settings",
            query_params={"tab": "rooms", "room_alias": "bed"},
            body_text=f"action=save_room_sensor_rules&room_alias=bed&sensor_id={s1['sensor_id']}&failsafe_mode=failsafe&fallback_enabled=1&diff_threshold_c=2.0&confirm_minutes=15&confirm_samples=2&smooth_samples=3&emergency_cutoff=1",
        )
        self.assertEqual(r_fs["statusCode"], 302)
        r_obj = self.store.get_room_sensor(s1["sensor_id"])["rules"]
        self.assertEqual(r_obj["mode"], "fallback")
        self.assertEqual(r_obj["smooth_samples"], 3)

        # Pair linked to bed (off, winter, target 20.0, hyst 1.0 -> need_on <= 19.0)
        self.store.upsert_remote({"remote_alias": "rem_bed", "remote_name": "Пульт", "remote_entity": "remote.bed", "temperature_sensor": "sensor.bed_t"})
        self.store.upsert_air_conditioner({"ac_alias": "ac_bed", "ac_name": "Конд Спальня", "ir_b64_winter": "b64:AAAA", "ir_b64_off": "b64:BBBB"})
        self.store.upsert_device({"device_id": "ac_bed", "device_name": "Конд Спальня", "remote_alias": "rem_bed", "ac_alias": "ac_bed", "room_alias": "bed", "season_mode": "winter", "target_temp_c": 20.0, "assumed_is_on": False})
        dev = self.store.get_device_state("ac_bed")
        rule = self.store.upsert_regulation_rule({"device_id": "ac_bed", "auto_enabled": True, "hysteresis_c": 1.0, "overshoot_margin_c": 2.0, "window_start": "00:00", "window_end": "00:00"})

        # Primary frozen at 20.5, aux sensor smoothly dropping [18.3, 18.2, 18.1, 18.0] over 20 min -> diff >= 2.0 confirmed -> triggers fallback ON!
        now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
        self.store.append_room_sensor_telemetry_batch([
            {"sensor_id": s1["sensor_id"], "room_alias": "bed", "sensor_type": "temperature", "ts": "2026-12-25T11:40:00Z", "value_num": 18.3, "status": "ok"},
            {"sensor_id": s1["sensor_id"], "room_alias": "bed", "sensor_type": "temperature", "ts": "2026-12-25T11:45:00Z", "value_num": 18.2, "status": "ok"},
            {"sensor_id": s1["sensor_id"], "room_alias": "bed", "sensor_type": "temperature", "ts": "2026-12-25T11:50:00Z", "value_num": 18.1, "status": "ok"},
            {"sensor_id": s1["sensor_id"], "room_alias": "bed", "sensor_type": "temperature", "ts": "2026-12-25T11:55:00Z", "value_num": 18.0, "status": "ok"},
        ], now_utc=now)
        res_div = evaluate_and_apply_ic_control(
            self.store,
            self.gw,
            dev=dev,
            rule=rule,
            ctrl=self.store.get_control_state("ac_bed"),
            raw_temp_c=20.5,
            now_utc=now,
            in_window=True,
            remote_entity="remote.bed",
            remote_available=True,
            states_by_id={"sensor.aq_t1": {"entity_id": "sensor.aq_t1", "state": "18.0"}},
        )
        self.assertEqual(res_div.get("reason"), "room_fallback_on")
        self.assertTrue(res_div.get("assumed_is_on"))

        # Switch back to monitor via UI form
        r_mon = self._req(
            "POST",
            "/settings",
            query_params={"tab": "rooms", "room_alias": "bed"},
            body_text=f"action=save_room_sensor_rules&room_alias=bed&sensor_id={s1['sensor_id']}&failsafe_mode=monitor&smooth_samples=2",
        )
        self.assertEqual(r_mon["statusCode"], 302)
        self.assertEqual(self.store.get_room_sensor(s1["sensor_id"])["rules"]["mode"], "monitor")
        self.assertEqual(self.store.get_room_sensor(s1["sensor_id"])["rules"]["smooth_samples"], 2)


    def test_v242_co2_and_humidity_rules_telemetry_and_unsafe_logging(self) -> None:
        self.store.upsert_room({"room_alias": "bed", "room_name": "Спальня"})
        s_co2 = self.store.upsert_room_sensor({
            "room_alias": "bed",
            "sensor_type": "co2",
            "entity_id": "sensor.aq_bed_co2",
            "ha_name": "AQ CO2",
            "enabled": True,
        })
        s_hum = self.store.upsert_room_sensor({
            "room_alias": "bed",
            "sensor_type": "humidity",
            "entity_id": "sensor.aq_bed_hum",
            "ha_name": "AQ Hum",
            "enabled": True,
        })

        # Backward-compatible defaults for CO2 and humidity
        self.assertTrue(s_co2["rules"]["record_telemetry"])
        self.assertFalse(s_co2["rules"]["log_unsafe"])
        self.assertIsNone(s_co2["rules"]["safe_min"])
        self.assertEqual(s_co2["rules"]["safe_max"], 1000.0)

        self.assertTrue(s_hum["rules"]["record_telemetry"])
        self.assertFalse(s_hum["rules"]["log_unsafe"])
        self.assertEqual(s_hum["rules"]["safe_min"], 30.0)
        self.assertEqual(s_hum["rules"]["safe_max"], 60.0)

        # Open rules UI for CO2 and humidity
        r_co2 = self._req("GET", "/settings", query_params={"tab": "rooms", "room_alias": "bed", "sensor_id": s_co2["sensor_id"]})
        self.assertEqual(r_co2["statusCode"], 200)
        self.assertIn("Запись телеметрии", r_co2["body"])
        self.assertIn("Логировать опасные значения", r_co2["body"])
        self.assertNotIn("failsafe_mode", r_co2["body"])
        self.assertIn('class="breadcrumbs"', r_co2["body"])

        r_hum = self._req("GET", "/settings", query_params={"tab": "rooms", "room_alias": "bed", "sensor_id": s_hum["sensor_id"]})
        self.assertEqual(r_hum["statusCode"], 200)
        self.assertIn("Нижняя граница safe", r_hum["body"])

        # Save rules: CO2 -> record_telemetry=False, log_unsafe=True, safe_max=900
        res_p1 = self._req(
            "POST",
            "/settings",
            query_params={"tab": "rooms", "room_alias": "bed"},
            body_text=f"action=save_room_sensor_rules&room_alias=bed&sensor_id={s_co2['sensor_id']}&log_unsafe=1&safe_min=&safe_max=900",
        )
        self.assertEqual(res_p1["statusCode"], 302)
        co2_rules = self.store.get_room_sensor(s_co2["sensor_id"])["rules"]
        self.assertFalse(co2_rules["record_telemetry"])
        self.assertTrue(co2_rules["log_unsafe"])
        self.assertIsNone(co2_rules["safe_min"])
        self.assertEqual(co2_rules["safe_max"], 900.0)

        # Save rules: Humidity -> record_telemetry=True, log_unsafe=True, 35..55
        res_p2 = self._req(
            "POST",
            "/settings",
            query_params={"tab": "rooms", "room_alias": "bed"},
            body_text=f"action=save_room_sensor_rules&room_alias=bed&sensor_id={s_hum['sensor_id']}&record_telemetry=1&log_unsafe=1&safe_min=35&safe_max=55",
        )
        self.assertEqual(res_p2["statusCode"], 302)
        hum_rules = self.store.get_room_sensor(s_hum["sensor_id"])["rules"]
        self.assertTrue(hum_rules["record_telemetry"])
        self.assertTrue(hum_rules["log_unsafe"])
        self.assertEqual(hum_rules["safe_min"], 35.0)
        self.assertEqual(hum_rules["safe_max"], 55.0)

        # Poll cycle: CO2=1200 (not recorded, unsafe logged) and Hum=25 (recorded, unsafe logged)
        from unittest.mock import patch
        from automation import poll_room_sensors_cycle
        import local_storage
        with patch.object(local_storage, "LOCAL_LOG_DIR", str(Path(self._tmp.name) / "logs")):
            self.gw.get_states = lambda: [
                {"entity_id": "sensor.aq_bed_co2", "state": "1200"},
                {"entity_id": "sensor.aq_bed_hum", "state": "25"},
            ]
            now = datetime(2026, 12, 25, 12, 30, tzinfo=timezone.utc)
            res_poll = poll_room_sensors_cycle(self.store, self.gw, now_utc=now)
            self.assertTrue(res_poll["ok"])
            self.assertEqual(res_poll["polled"], 2)
            self.assertEqual(res_poll["written"], 1)  # only humidity written

            co2_pts = self.store.query_room_sensor_telemetry_range(now - timedelta(minutes=10), now + timedelta(minutes=1), sensor_id=s_co2["sensor_id"])
            hum_pts = self.store.query_room_sensor_telemetry_range(now - timedelta(minutes=10), now + timedelta(minutes=1), sensor_id=s_hum["sensor_id"])
            self.assertEqual(len(co2_pts), 0)
            self.assertEqual(len(hum_pts), 1)

            events = local_storage.read_recent_logs(tail=50)
            unsafe_ev = [e for e in events if e.get("event") == "ic_room_sensor_unsafe"]
            breaches = {(e["data"]["sensor_type"], e["data"]["breach"]) for e in unsafe_ev}
            self.assertIn(("co2", "above_max"), breaches)
            self.assertIn(("humidity", "below_min"), breaches)

            # Safe values do NOT emit new ic_room_sensor_unsafe
            before_cnt = len(unsafe_ev)
            self.gw.get_states = lambda: [
                {"entity_id": "sensor.aq_bed_co2", "state": "700"},
                {"entity_id": "sensor.aq_bed_hum", "state": "45"},
            ]
            poll_room_sensors_cycle(self.store, self.gw, now_utc=now + timedelta(minutes=5))
            after_cnt = len([e for e in local_storage.read_recent_logs(tail=50) if e.get("event") == "ic_room_sensor_unsafe"])
            self.assertEqual(after_cnt, before_cnt)

        # Backward compatibility: legacy empty rules_json '{}'
        from storage_rooms import normalize_room_sensor_rules
        legacy_co2 = normalize_room_sensor_rules({}, sensor_type="co2")
        self.assertTrue(legacy_co2["record_telemetry"])
        self.assertFalse(legacy_co2["log_unsafe"])
        self.assertIsNone(legacy_co2["safe_min"])
        self.assertEqual(legacy_co2["safe_max"], 1000.0)


    def test_v243_settings_hub_all_sections_and_breadcrumbs(self) -> None:
        self.store.upsert_room({"room_alias": "bed", "room_name": "Спальня"})
        self.store.upsert_remote({"remote_alias": "rem_bed", "remote_name": "Пульт Спальня", "remote_entity": "remote.bed", "temperature_sensor": "sensor.bed_t"})
        self.store.upsert_air_conditioner({"ac_alias": "ac_bed", "ac_name": "Конд Спальня", "ir_vendor": "LG"})
        self.store.upsert_device({"device_id": "ac_bed", "device_name": "Конд Спальня", "remote_alias": "rem_bed", "ac_alias": "ac_bed", "room_alias": "bed"})

        # 1) Hub has 7 menu items + backup/report buttons, top nav has 3 tabs
        r_hub = self._req("GET", "/settings", query_params={"tab": "settings"})
        self.assertEqual(r_hub["statusCode"], 200)
        for sec in ("rooms", "remotes", "acs", "smart_acs", "profiles", "weather", "system"):
            self.assertIn(f"section={sec}", r_hub["body"])
        self.assertIn("Выгрузить все настройки", r_hub["body"])
        self.assertIn("Скачать отчёт телеметрии", r_hub["body"])
        self.assertIn("Загрузить все настройки", r_hub["body"])
        self.assertNotIn("tab=rooms", r_hub["body"].split("</header>")[0])
        self.assertNotIn("tab=weather", r_hub["body"].split("</header>")[0])

        # 2) Each section renders with proper breadcrumbs from Настройки
        for sec, expected_txt in (
            ("rooms", "Описание комнаты"),
            ("remotes", "Пульты управления"),
            ("acs", "Кондиционеры и команды управления"),
            ("smart_acs", "Умные кондиционеры"),
            ("profiles", "Параметры регулирования"),
            ("weather", "Источник данных"),
            ("system", "Часовой пояс"),
        ):
            r_sec = self._req("GET", "/settings", query_params={"tab": "settings", "section": sec})
            self.assertEqual(r_sec["statusCode"], 200, f"section={sec}")
            self.assertIn(expected_txt, r_sec["body"], f"section={sec}")
            self.assertIn("/settings?tab=settings", r_sec["body"], f"section={sec}")

        # 3) Standalone remote edit & validate, and standalone AC edit
        r_rem = self._req("GET", "/settings", query_params={"tab": "settings", "section": "remotes", "remote_alias": "rem_bed"})
        self.assertEqual(r_rem["statusCode"], 200)
        self.assertIn("Пульт: Пульт Спальня", r_rem["body"])
        self.assertIn('name="section" value="remotes"', r_rem["body"])

        r_ac = self._req("GET", "/settings", query_params={"tab": "settings", "section": "acs", "ac_alias": "ac_bed"})
        self.assertEqual(r_ac["statusCode"], 200)
        self.assertIn("Кондиционер: Конд Спальня", r_ac["body"])
        self.assertIn("view=ir", r_ac["body"])


if __name__ == "__main__":
    unittest.main()
# BUILD_END: bld-20261231T0910Z-8f4a2c1e | tests/test_rooms_step1.py | verify extra sensor layer renders above main temperature layer
