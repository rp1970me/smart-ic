# FILE_BUILD: bld-20261221T1050Z-a2c4e8f1 | tests/test_smoke.py
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1] / "smart_ic_local_bridge" / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from automation import evaluate_and_apply_ic_control, run_cron_cycle
from ha_client import DeviceGateway, pronto_to_tuya_b64, resolve_ir_b64
from local_storage import StateStore, device_row_to_ui_dict
from runner import dispatch_http_request
from validator import validate_room_settings


class _FakeGateway(DeviceGateway):
    def __init__(self) -> None:
        super().__init__(ha_url="http://localhost:8123", ha_token="test-token")
        self.states: dict[str, dict] = {}
        self.calls: list[tuple[str, str, dict]] = []

    def ping(self) -> bool:
        return True

    def get_states(self) -> list[dict]:
        return list(self.states.values())

    def get_state(self, entity_id: str) -> dict | None:
        return self.states.get(entity_id)

    def call_service(self, domain: str, service: str, data: dict) -> tuple[bool, dict]:
        self.calls.append((domain, service, data))
        return True, {"status": 200, "elapsed_ms": 5.0, "resp": {}}

    def list_available_devices(self, registries=None) -> dict:
        return {"ir_remotes": [], "climate_sensors": [], "areas": []}


class SmartIcLocalSmokeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "test.db")
        self.store = StateStore(self.db_path)
        self.gw = _FakeGateway()

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def test_pronto_to_b64_on_the_fly(self) -> None:
        pronto = (
            "0000 006D 001E 0000 0080 0177 0014 003C 0014 0014 0014 0014 "
            "0014 0014 0014 003C 0014 0014 0014 0014 0014 0014 0014 0014 "
            "0014 0014 0014 0014 0014 0014 0014 0014 0014 0014 0014 0014 "
            "0014 0014 0014 0014 0014 0014 0014 003C 0014 003C 0014 0014 "
            "0014 0014 0014 003C 0014 0014 0014 0014 0014 003C 0014 0014 "
            "0014 003C 0014 076D"
        )
        b64 = pronto_to_tuya_b64(pronto)
        self.assertTrue(b64.startswith("b64:"))
        self.assertEqual(b64, resolve_ir_b64(pronto_hex=pronto, b64_code=""))

    def test_cloud_dump_import_without_hardcode(self) -> None:
        files_map = {
            "ydb_ic_room_profiles_20261220.txt": json.dumps({"user_id": "u1", "profile_id": "bedroom", "profile_name": "Спальня", "hysteresis_c": 1.0}) + "\n",
            "ydb_ic_devices_20261220.txt": json.dumps({"user_id": "u1", "device_id": "bedroom_ac", "device_name": "Спальня", "ir_hub_id": "bf123", "sensor_id": "bf456", "season_mode": "winter", "target_temp_c": 23.5}) + "\n",
            "ydb_ic_regulation_rules_20261220.txt": json.dumps({"user_id": "u1", "device_id": "bedroom_ac", "profile_id": "bedroom", "window_start": "22:00", "window_end": "10:00", "hysteresis_c": 1.0}) + "\n",
            "ydb_ic_control_state_20261220.txt": json.dumps({"user_id": "u1", "device_id": "bedroom_ac", "fsm_state": "IDLE_OFF"}) + "\n",
            "ydb_ic_telemetry_points_20261220.txt": json.dumps({"user_id": "u1", "device_id": "bedroom_ac", "ts": "2026-12-20T05:00:00Z", "temperature_c": 22.1, "assumed_is_on": False, "fsm_state": "IDLE_OFF"}) + "\n",
        }
        res = self.store.import_cloud_dump(files_map)
        self.assertEqual(res["profiles"], 1)
        self.assertEqual(res["devices"], 1)
        self.assertEqual(res["rules"], 1)
        self.assertEqual(res["control_states"], 1)
        self.assertEqual(res["telemetry_points"], 1)
        dev = self.store.get_device_state("bedroom_ac")
        self.assertIsNotNone(dev)
        self.assertEqual(dev["cloud_ir_hub_id"], "bf123")
        self.assertFalse(self.store.is_empty_setup())

    def test_remote_outage_does_not_corrupt_retry_and_defers_window_off(self) -> None:
        self.store.upsert_device(
            {
                "device_id": "bedroom",
                "device_name": "Спальня",
                "ir_mode": "existing",
                "ir_device_name": "lg_bedroom",
                "entity_mapping": {"remote_entity": "remote.bedroom", "temperature_sensor": "sensor.bedroom_t"},
                "assumed_is_on": True,
                "season_mode": "winter",
                "target_temp_c": 24.0,
            }
        )
        self.store.upsert_regulation_rule({"device_id": "bedroom", "window_start": "22:00", "window_end": "10:00", "min_hold_minutes": 15})
        dev = self.store.get_device_state("bedroom")
        rule = self.store.get_regulation_rule("bedroom")
        now_utc = datetime(2026, 12, 20, 9, 5, 0, tzinfo=timezone.utc)  # 10:05 local (close_grace)
        res = evaluate_and_apply_ic_control(
            self.store,
            self.gw,
            dev=dev,
            rule=rule,
            ctrl=None,
            raw_temp_c=23.5,
            now_utc=now_utc,
            in_window=False,
            now_local=now_utc + timedelta(hours=1),
            remote_entity="remote.bedroom",
            remote_available=False,
        )
        self.assertEqual(res["action"], "deferred")
        ctrl = self.store.get_control_state("bedroom")
        self.assertTrue(ctrl["pending_window_off"])
        self.assertEqual(ctrl["retry_count"], 0)
        self.assertFalse(ctrl["command_mismatch"])

        # Recovery 15 min later -> immediate OFF
        self.gw.states["remote.bedroom"] = {"entity_id": "remote.bedroom", "state": "on"}
        res2 = evaluate_and_apply_ic_control(
            self.store,
            self.gw,
            dev=self.store.get_device_state("bedroom"),
            rule=rule,
            ctrl=ctrl,
            raw_temp_c=23.5,
            now_utc=now_utc + timedelta(minutes=20),
            in_window=False,
            now_local=now_utc + timedelta(hours=1, minutes=20),
            remote_entity="remote.bedroom",
            remote_available=True,
            states_by_id=self.gw.states,
        )
        self.assertEqual(res2["action"], "off")
        self.assertTrue(res2["ok"])
        ctrl2 = self.store.get_control_state("bedroom")
        self.assertFalse(ctrl2["pending_window_off"])
        self.assertEqual(len(self.gw.calls), 1)

    def test_validator_and_http_onboarding(self) -> None:
        r_health = dispatch_http_request(self.store, self.gw, "GET", "/health")
        self.assertEqual(r_health["statusCode"], 200)
        r_empty = dispatch_http_request(self.store, self.gw, "GET", "/settings")
        self.assertIn('<div class="modal-backdrop">', r_empty["body"])
        self.assertIn("Быстрый старт", r_empty["body"])
        self.assertTrue((Path(__file__).resolve().parent.parent / "smart_ic_local_bridge" / "src" / "assets" / "onboarding.html").exists())
        self.assertIn("ОК", r_empty["body"])
        self.assertNotIn("уставк", r_empty["body"].lower())

        r_dismiss = dispatch_http_request(
            self.store, self.gw, "POST", "/settings", query_params={"tab": "settings"}, body_text="action=dismiss_onboarding"
        )
        self.assertEqual(r_dismiss["statusCode"], 302)
        r_clean = dispatch_http_request(self.store, self.gw, "GET", "/settings", query_params={"tab": "settings"})
        self.assertNotIn('<div class="modal-backdrop">', r_clean["body"])
        self.assertIn("+ Добавить пару", r_clean["body"])
        self.assertIn('class="btn primary">Сохранить', r_clean["body"])

        r_new = dispatch_http_request(self.store, self.gw, "GET", "/settings", query_params={"tab": "settings", "pair_id": "__new__"})
        self.assertIn("Пульт и датчики", r_new["body"])
        self.assertIn("Кондиционер", r_new["body"])
        self.assertIn("Авто / пульт", r_new["body"])
        self.assertNotIn("(slug)", r_new["body"])
        self.assertNotIn("remote.*", r_new["body"])

        self.store.upsert_device(
            {
                "device_id": "living",
                "device_name": "Гостиная",
                "ir_device_name": "",
                "entity_mapping": {"remote_entity": "remote.living", "temperature_sensor": "sensor.living_t"},
            }
        )
        v = validate_room_settings(self.store, self.gw, "living")
        self.assertFalse(v["ok"])
        self.assertTrue(any("ir_device_name" in e for e in v["errors"]))

        self.gw.states["remote.living"] = {"entity_id": "remote.living", "state": "on"}
        self.gw.states["sensor.living_t"] = {"entity_id": "sensor.living_t", "state": "22.5"}
        cron_res = run_cron_cycle(self.store, self.gw)
        self.assertTrue(cron_res["ok"])
        self.assertEqual(cron_res["processed"], 1)

    def test_profile_append_restore_rename_delete_and_ir_buttons(self) -> None:
        cloud_prof_txt = json.dumps(
            {
                "user_id": "cloud_u1",
                "profile_id": "bed_winter",
                "profile_name": "Спальня (зима)",
                "hysteresis_c": 0.8,
                "target_temp_c": 23.0,
                "season_mode": "winter",
                "device_id": "ignored_cloud_dev",
            }
        )
        cnt1 = self.store.restore_room_profiles(cloud_prof_txt)
        self.assertEqual(cnt1, 1)
        # Second restore must append and add GUID suffix to duplicate name
        cnt2 = self.store.restore_room_profiles(cloud_prof_txt)
        self.assertEqual(cnt2, 1)
        profs = self.store.list_room_profiles()
        self.assertEqual(len(profs), 2)
        self.assertTrue(any("(" in p["profile_name"] and ")" in p["profile_name"] and p["profile_id"] in p["profile_name"] for p in profs))

        backup_res = dispatch_http_request(self.store, self.gw, "GET", "/api/v1/profiles/backup", query_params={"download": "1"})
        self.assertEqual(backup_res["statusCode"], 200)
        self.assertIn("bed_winter", backup_res["body"])

        self.store.upsert_device({"device_id": "cab", "device_name": "Кабинет", "ir_device_name": "lg_cab", "ir_vendor": "LG"})
        self.store.upsert_device({"device_id": "bed", "device_name": "Спальня", "ir_device_name": "lg_bed", "ir_vendor": "LG"})

        r_ir = dispatch_http_request(self.store, self.gw, "GET", "/settings", query_params={"tab": "settings", "view": "ir", "device_id": "cab"})
        self.assertEqual(r_ir["statusCode"], 200)
        self.assertIn("on_winter", r_ir["body"])
        self.assertIn("on_summer", r_ir["body"])
        self.assertIn("off", r_ir["body"])

        r_preset = dispatch_http_request(
            self.store,
            self.gw,
            "POST",
            "/settings",
            query_params={"tab": "settings", "view": "ir", "device_id": "cab"},
            body_text="action=apply_ir_preset_button&device_id=cab&cmd_name=on_winter&builtin_preset_select=lg_presets%3Alg_thinq_short%3Aon_winter",
        )
        self.assertEqual(r_preset["statusCode"], 200)
        cab = device_row_to_ui_dict(self.store.get_device_state("cab"))
        self.assertTrue(str(cab["ir_b64_winter"]).startswith("b64:"))
        self.assertEqual(cab["ir_cmd_modes"]["on_winter"], "manual")
        self.assertEqual(cab["ir_cmd_modes"]["off"], "existing")

        # Clone button with Pronto code succeeds; button without Pronto fails
        self.assertTrue(self.store.clone_ir_button("bed", "on_winter", "cab", "on_winter"))
        self.assertFalse(self.store.clone_ir_button("bed", "off", "cab", "off"))

        r_prof = dispatch_http_request(self.store, self.gw, "GET", "/settings", query_params={"tab": "profiles", "device_id": "cab"})
        self.assertEqual(r_prof["statusCode"], 200)
        self.assertIn("Сохранить все профили в файл", r_prof["body"])
        self.assertIn("Восстановить все профили из файла", r_prof["body"])
        self.assertIn("Создать профиль", r_prof["body"])
        self.assertNotIn("уставк", r_prof["body"].lower())

        r_ren = dispatch_http_request(
            self.store,
            self.gw,
            "POST",
            "/settings",
            query_params={"tab": "profiles", "device_id": "cab"},
            body_text="action=profile_rename&device_id=cab&profile_id=bed_winter&new_profile_name=%D0%9D%D0%BE%D0%B2%D0%BE%D0%B5+%D0%B8%D0%BC%D1%8F",
        )
        self.assertEqual(r_ren["statusCode"], 200)
        self.assertEqual(self.store.get_room_profile("bed_winter")["profile_name"], "Новое имя")

        r_del = dispatch_http_request(
            self.store,
            self.gw,
            "POST",
            "/settings",
            query_params={"tab": "profiles", "device_id": "cab"},
            body_text="action=profile_delete&device_id=cab&profile_id=bed_winter",
        )
        self.assertEqual(r_del["statusCode"], 200)
        self.assertIsNone(self.store.get_room_profile("bed_winter"))


    def test_pair_alias_key_and_detail_ui_and_profiles_badge(self) -> None:
        r_save = dispatch_http_request(
            self.store,
            self.gw,
            "POST",
            "/settings",
            query_params={"tab": "settings"},
            body_text=(
                "action=save_pair&device_name=%D0%9A%D0%B0%D0%B1%D0%B8%D0%BD%D0%B5%D1%82"
                "&ir_device_name=lg_cab&ir_vendor=LG"
                "&remote_ha_device_name=SmartIR+Cab&remote_alias=cab_ir"
                "&remote_entity=remote.cab&temperature_sensor=sensor.cab_t"
            ),
        )
        self.assertEqual(r_save["statusCode"], 200)
        dev = self.store.get_device_state("lg_cab")
        self.assertIsNotNone(dev)
        self.assertEqual(dev["remote_alias"], "cab_ir")
        self.assertIn("SmartIR Cab (cab_ir) — Кабинет (lg_cab)", r_save["body"])

        # Rename alias
        r_ren = dispatch_http_request(
            self.store,
            self.gw,
            "POST",
            "/settings",
            query_params={"tab": "settings"},
            body_text=(
                "action=save_pair&orig_device_id=lg_cab&device_name=%D0%9A%D0%B0%D0%B1%D0%B8%D0%BD%D0%B5%D1%82"
                "&ir_device_name=lg_cabinet&ir_vendor=LG"
                "&remote_ha_device_name=SmartIR+Cab&remote_alias=cab_ir"
                "&remote_entity=remote.cab&temperature_sensor=sensor.cab_t"
            ),
        )
        self.assertEqual(r_ren["statusCode"], 200)
        self.assertIsNone(self.store.get_device_state("lg_cab"))
        self.assertIsNotNone(self.store.get_device_state("lg_cabinet"))

        r_ir = dispatch_http_request(
            self.store, self.gw, "GET", "/settings", query_params={"tab": "settings", "view": "ir", "device_id": "lg_cabinet"}
        )
        self.assertEqual(r_ir["statusCode"], 200)
        self.assertIn("Команда: Обогрев (зима) (on_winter)", r_ir["body"])
        self.assertIn("Клонировать", r_ir["body"])

if __name__ == "__main__":
    unittest.main()
# BUILD_END: bld-20261221T1050Z-a2c4e8f1 | tests/test_smoke.py | smoke tests for pair UI, per-button IR, append-only profiles, and no forbidden terms
