# FILE_BUILD: bld-20261224T1150Z-9e3c4a7b | tests/test_smoke.py
import json
import sys
import tempfile
import unittest
import unittest.mock
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1] / "smart_ic_local_bridge" / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from automation import evaluate_and_apply_ic_control, run_cron_cycle
from ha_client import DeviceGateway, pronto_to_tuya_b64, resolve_ir_b64
from local_storage import StateStore, default_ic_regulation_rule, device_row_to_ui_dict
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
        return super().list_available_devices(registries=registries or {"devices": [], "entities": [], "areas": []})


class SmartIcLocalSmokeTests(unittest.TestCase):
    def setUp(self) -> None:
        import local_storage
        self.tmp = tempfile.TemporaryDirectory()
        self._log_patcher = unittest.mock.patch.object(
            local_storage, "LOCAL_LOG_DIR", str(Path(self.tmp.name) / "logs")
        )
        self._log_patcher.start()
        self.db_path = str(Path(self.tmp.name) / "test.db")
        self.store = StateStore(self.db_path)
        self.gw = _FakeGateway()


    def _auth_headers(self, extra: dict | None = None) -> dict:
        from config import SETTINGS_COOKIE_NAME
        from local_auth import create_session_token
        hdrs = {"Cookie": f"{SETTINGS_COOKIE_NAME}={create_session_token()}"}
        if extra:
            hdrs.update(extra)
        return hdrs

    def _req(self, method: str, path: str, **kwargs) -> dict:
        kwargs["headers"] = self._auth_headers(kwargs.get("headers"))
        return dispatch_http_request(self.store, self.gw, method, path, **kwargs)

    def tearDown(self) -> None:
        self._log_patcher.stop()
        self.store.close()
        self.tmp.cleanup()

    def _post_follow(
        self,
        body_text: str,
        query_params: dict | None = None,
        headers: dict | None = None,
        *,
        expect_redirect: bool = True,
    ) -> dict:
        hdrs = self._auth_headers(headers)
        res = self._req("POST", "/settings",
            query_params=query_params or {},
            headers=hdrs,
            body_text=body_text,
        )
        if not expect_redirect:
            return res
        self.assertEqual(res["statusCode"], 302, f"Expected 302 PRG redirect, got {res['statusCode']}")
        loc = (res.get("headers") or {}).get("Location", "")
        self.assertTrue(loc, "Missing Location header on 302")
        parsed = urllib.parse.urlparse(loc)
        q_raw = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        q_params = {k: v[0] if v else "" for k, v in q_raw.items()}
        return self._req("GET", parsed.path, query_params=q_params, headers=hdrs)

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
            "ydb_ic_room_profiles_20261220.txt": json.dumps({"user_id": "u1", "profile_id": "bedroom", "profile_name": "РЎРїР°Р»СЊРЅСЏ", "hysteresis_c": 1.0}) + "\n",
            "ydb_ic_devices_20261220.txt": json.dumps({"user_id": "u1", "device_id": "bedroom_ac", "device_name": "РЎРїР°Р»СЊРЅСЏ", "ir_hub_id": "bf123", "sensor_id": "bf456", "season_mode": "winter", "target_temp_c": 23.5}) + "\n",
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
        self.assertEqual(dev["device_name"], "РЎРїР°Р»СЊРЅСЏ")
        self.assertEqual(dev["target_temp_c"], 23.5)
        self.assertNotIn("cloud_ir_hub_id", dev)
        self.assertFalse(self.store.is_empty_setup())

    def test_remote_outage_does_not_corrupt_retry_and_defers_window_off(self) -> None:
        self.store.upsert_device(
            {
                "device_id": "bedroom",
                "device_name": "РЎРїР°Р»СЊРЅСЏ",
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
        r_health = self._req("GET", "/health")
        self.assertEqual(r_health["statusCode"], 200)
        r_empty = self._req("GET", "/settings")
        self.assertIn('<div class="modal-backdrop">', r_empty["body"])
        self.assertIn("Р‘С‹СЃС‚СЂС‹Р№ СЃС‚Р°СЂС‚", r_empty["body"])
        self.assertTrue((Path(__file__).resolve().parent.parent / "smart_ic_local_bridge" / "src" / "assets" / "onboarding.html").exists())
        self.assertIn("РћРљ", r_empty["body"])
        self.assertNotIn("СѓСЃС‚Р°РІРє", r_empty["body"].lower())

        r_dismiss = self._req("POST", "/settings", query_params={"tab": "settings"}, body_text="action=dismiss_onboarding"
        )
        self.assertEqual(r_dismiss["statusCode"], 302)
        r_clean = self._req("GET", "/settings", query_params={"tab": "settings"})
        self.assertNotIn('<div class="modal-backdrop">', r_clean["body"])
        self.assertIn("+ Р”РѕР±Р°РІРёС‚СЊ РїР°СЂСѓ", r_clean["body"])
        self.assertIn('class="btn primary">РЎРѕС…СЂР°РЅРёС‚СЊ', r_clean["body"])

        r_new = self._req("GET", "/settings", query_params={"tab": "settings", "pair_id": "__new__"})
        self.assertIn("РџСѓР»СЊС‚ Рё РґР°С‚С‡РёРєРё", r_new["body"])
        self.assertIn("РљРѕРЅРґРёС†РёРѕРЅРµСЂ", r_new["body"])
        self.assertIn("РђРІС‚Рѕ / РїСѓР»СЊС‚", r_new["body"])
        self.assertNotIn("(slug)", r_new["body"])
        self.assertNotIn("remote.*", r_new["body"])

        self.store.upsert_device(
            {
                "device_id": "living",
                "device_name": "Р“РѕСЃС‚РёРЅР°СЏ",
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
                "profile_name": "РЎРїР°Р»СЊРЅСЏ (Р·РёРјР°)",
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

        backup_res = self._req("GET", "/api/v1/profiles/backup", query_params={"download": "1"})
        self.assertEqual(backup_res["statusCode"], 200)
        self.assertIn("bed_winter", backup_res["body"])

        self.store.upsert_device({"device_id": "cab", "device_name": "РљР°Р±РёРЅРµС‚", "ir_device_name": "lg_cab", "ir_vendor": "LG"})
        self.store.upsert_device({"device_id": "bed", "device_name": "РЎРїР°Р»СЊРЅСЏ", "ir_device_name": "lg_bed", "ir_vendor": "LG"})

        r_ir = self._req("GET", "/settings", query_params={"tab": "settings", "view": "ir", "device_id": "cab"})
        self.assertEqual(r_ir["statusCode"], 200)
        self.assertIn("on_winter", r_ir["body"])
        self.assertIn("on_summer", r_ir["body"])
        self.assertIn("off", r_ir["body"])

        r_preset = self._post_follow(
            "action=apply_ir_preset_button&device_id=cab&cmd_name=on_winter&builtin_preset_select=lg_presets%3Alg_thinq_short%3Aon_winter",
            query_params={"tab": "settings", "view": "ir", "device_id": "cab"},
        )
        self.assertEqual(r_preset["statusCode"], 200)
        cab = device_row_to_ui_dict(self.store.get_device_state("cab"))
        self.assertTrue(str(cab["ir_b64_winter"]).startswith("b64:"))
        self.assertEqual(cab["ir_cmd_modes"]["on_winter"], "manual")
        self.assertEqual(cab["ir_cmd_modes"]["off"], "existing")

        # Clone button with Pronto code succeeds; button without Pronto fails
        self.assertTrue(self.store.clone_ir_button("bed", "on_winter", "cab", "on_winter"))
        self.assertFalse(self.store.clone_ir_button("bed", "off", "cab", "off"))

        r_prof = self._req("GET", "/settings", query_params={"tab": "profiles", "device_id": "cab"})
        self.assertEqual(r_prof["statusCode"], 200)
        self.assertIn("РЎРѕС…СЂР°РЅРёС‚СЊ РІСЃРµ РїСЂРѕС„РёР»Рё РІ С„Р°Р№Р»", r_prof["body"])
        self.assertIn("Р’РѕСЃСЃС‚Р°РЅРѕРІРёС‚СЊ РІСЃРµ РїСЂРѕС„РёР»Рё РёР· С„Р°Р№Р»Р°", r_prof["body"])
        self.assertIn("РЎРѕР·РґР°С‚СЊ РїСЂРѕС„РёР»СЊ", r_prof["body"])
        self.assertNotIn("СѓСЃС‚Р°РІРє", r_prof["body"].lower())

        r_ren = self._post_follow(
            "action=profile_rename&device_id=cab&profile_id=bed_winter&new_profile_name=%D0%9D%D0%BE%D0%B2%D0%BE%D0%B5+%D0%B8%D0%BC%D1%8F",
            query_params={"tab": "profiles", "device_id": "cab"},
        )
        self.assertEqual(r_ren["statusCode"], 200)
        self.assertEqual(self.store.get_room_profile("bed_winter")["profile_name"], "РќРѕРІРѕРµ РёРјСЏ")

        r_del = self._post_follow(
            "action=profile_delete&device_id=cab&profile_id=bed_winter",
            query_params={"tab": "profiles", "device_id": "cab"},
        )
        self.assertEqual(r_del["statusCode"], 200)
        self.assertIsNone(self.store.get_room_profile("bed_winter"))


    def test_pair_alias_key_and_detail_ui_and_profiles_badge(self) -> None:
        r_save = self._post_follow(
            (
                "action=save_pair&device_name=%D0%9A%D0%B0%D0%B1%D0%B8%D0%BD%D0%B5%D1%82"
                "&ir_device_name=lg_cab&ir_vendor=LG"
                "&remote_ha_device_name=SmartIR+Cab&remote_alias=cab_ir"
                "&remote_entity=remote.cab&temperature_sensor=sensor.cab_t"
            ),
            query_params={"tab": "settings"},
        )
        self.assertEqual(r_save["statusCode"], 200)
        dev = self.store.get_device_state("lg_cab")
        self.assertIsNotNone(dev)
        self.assertEqual(dev["remote_alias"], "cab_ir")
        self.assertIn("SmartIR Cab вЂ” РљР°Р±РёРЅРµС‚", r_save["body"])

        # Rename alias
        r_ren = self._post_follow(
            (
                "action=save_pair&orig_device_id=lg_cab&device_name=%D0%9A%D0%B0%D0%B1%D0%B8%D0%BD%D0%B5%D1%82"
                "&ir_device_name=lg_cabinet&ir_vendor=LG"
                "&remote_ha_device_name=SmartIR+Cab&remote_alias=cab_ir"
                "&remote_entity=remote.cab&temperature_sensor=sensor.cab_t"
            ),
            query_params={"tab": "settings"},
        )
        self.assertEqual(r_ren["statusCode"], 200)
        self.assertIsNone(self.store.get_device_state("lg_cab"))
        self.assertIsNotNone(self.store.get_device_state("lg_cabinet"))

        r_ir = self._req("GET", "/settings", query_params={"tab": "settings", "view": "ir", "device_id": "lg_cabinet"}
        )
        self.assertEqual(r_ir["statusCode"], 200)
        self.assertIn("РљРѕРјР°РЅРґР°: РћР±РѕРіСЂРµРІ (Р·РёРјР°) (on_winter)", r_ir["body"])
        self.assertIn("РљР»РѕРЅРёСЂРѕРІР°С‚СЊ", r_ir["body"])

        r_pair_open = self._req("GET", "/settings", query_params={"tab": "settings", "pair_id": "lg_cabinet"}
        )
        self.assertEqual(r_pair_open["statusCode"], 200)
        self.assertIn("pair-selectors", r_pair_open["body"])
        self.assertIn("obj-actions", r_pair_open["body"])
        self.assertIn("rem-status-dot", r_pair_open["body"])
        self.assertNotIn("icon-btn", r_pair_open["body"])
        self.assertIn("id=\"remote-obj-box\" style=\"display:block;", r_pair_open["body"])
        self.assertIn("id=\"ac-obj-box\" style=\"display:block;", r_pair_open["body"])
        import base64 as _b64
        r_js = self._req("GET", "/assets/app.js")
        js_txt = _b64.b64decode(r_js["body"]).decode("utf-8") if r_js.get("isBase64Encoded") else str(r_js["body"])
        self.assertIn("ir-preset-", js_txt)
        self.assertIn("ir-existing-", js_txt)



    def test_three_tier_objects_preserve_ir_and_humidity_validation(self) -> None:
        self.gw.states["remote.smartir_guest"] = {"entity_id": "remote.smartir_guest", "state": "on"}
        self.gw.states["sensor.guest_t"] = {"entity_id": "sensor.guest_t", "state": "23.4"}
        self.gw.states["sensor.guest_h"] = {"entity_id": "sensor.guest_h", "state": "44.0"}

        # 1. Save remote object and validate with humidity readout
        r_rem = self._post_follow(
            "action=save_remote&orig_device_id=__new__&remote_ha_device_id=&remote_ha_device_name=%D0%9F%D1%83%D0%BB%D1%8C%D1%82+%D0%93%D0%BE%D1%81%D1%82%D0%B5%D0%B2%D0%B0%D1%8F&remote_alias=smartir_guest&remote_entity=remote.smartir_guest&temperature_sensor=sensor.guest_t&humidity_sensor=sensor.guest_h",
            query_params={"tab": "settings"},
        )
        self.assertEqual(r_rem["statusCode"], 200)
        self.assertIsNotNone(self.store.get_remote("smartir_guest"))

        r_val = self._req("POST",
            "/settings",
            query_params={"tab": "settings"},
            body_text="action=validate_remote&orig_device_id=__new__&remote_alias=smartir_guest&remote_entity=remote.smartir_guest&temperature_sensor=sensor.guest_t&humidity_sensor=sensor.guest_h",
        )
        self.assertEqual(r_val["statusCode"], 200)
        self.assertIn("23.4", r_val["body"])
        self.assertIn("44.0 %", r_val["body"])

        # 2. Save AC object and save IR code
        r_ac = self._post_follow(
            "action=save_ac&orig_device_id=__new__&device_name=%D0%93%D0%BE%D1%81%D1%82%D0%B5%D0%B2%D0%B0%D1%8F&ir_device_name=lg_guest&ir_vendor=LG",
            query_params={"tab": "settings"},
        )
        self.assertEqual(r_ac["statusCode"], 200)
        self.assertIsNotNone(self.store.get_air_conditioner("lg_guest"))

        r_ir = self._post_follow(
            "action=apply_ir_preset_button&ac_alias=lg_guest&cmd_name=on_winter&builtin_preset_select=lg_presets%3Alg_thinq_short%3Aon_winter",
            query_params={"tab": "settings", "view": "ir", "ac_alias": "lg_guest"},
        )
        self.assertEqual(r_ir["statusCode"], 200)

        # 3. Link into pair
        r_pair = self._post_follow(
            "action=save_pair&orig_device_id=&selected_remote_alias=smartir_guest&selected_ac_alias=lg_guest",
            query_params={"tab": "settings"},
        )
        self.assertEqual(r_pair["statusCode"], 200)
        self.assertIn("pair-row-link", r_pair["body"])
        self.assertIn("РџСѓР»СЊС‚ Р“РѕСЃС‚РµРІР°СЏ вЂ” Р“РѕСЃС‚РµРІР°СЏ", r_pair["body"])
        self.assertNotIn("РџСѓР»СЊС‚ Р“РѕСЃС‚РµРІР°СЏ (smartir_guest)", r_pair["body"])

        # Cannot delete remote or AC while in pair
        ok_r, _ = self.store.delete_remote("smartir_guest")
        ok_a, _ = self.store.delete_air_conditioner("lg_guest")
        self.assertFalse(ok_r)
        self.assertFalse(ok_a)

        # Check readonly remote_alias on pair form
        r_edit = self._req("GET", "/settings", query_params={"tab": "settings", "pair_id": "lg_guest"})
        self.assertEqual(r_edit["statusCode"], 200)
        self.assertIn("readonly", r_edit["body"])
        self.assertIn('class="breadcrumbs"', r_edit["body"])
        self.assertIn("<h3>РџР°СЂР°: РџСѓР»СЊС‚ Р“РѕСЃС‚РµРІР°СЏ вЂ” Р“РѕСЃС‚РµРІР°СЏ</h3>", r_edit["body"])
        self.assertNotIn("Рљ СЃРїРёСЃРєСѓ РїР°СЂ", r_edit["body"])

        r_ir_bc = self._req("GET", "/settings", query_params={"tab": "settings", "view": "ir", "ac_alias": "lg_guest", "pair_id": "lg_guest"})
        self.assertEqual(r_ir_bc["statusCode"], 200)
        self.assertIn('class="breadcrumbs"', r_ir_bc["body"])
        self.assertIn("РРљ-РєРѕРґС‹:", r_ir_bc["body"])
        self.assertNotIn("РќР°Р·Р°Рґ Рє РїР°СЂРµ", r_ir_bc["body"])

        # 4. Delete pair -> pair gone, remote & AC with IR codes preserved!
        r_del = self._post_follow(
            "action=delete_pair&device_id=lg_guest",
            query_params={"tab": "settings"},
        )
        self.assertEqual(r_del["statusCode"], 200)
        self.assertIsNone(self.store.get_device_state("lg_guest"))
        self.assertIsNotNone(self.store.get_remote("smartir_guest"))
        ac_after = self.store.get_air_conditioner("lg_guest")
        self.assertIsNotNone(ac_after)
        self.assertTrue(str(ac_after["ir_b64_winter"]).startswith("b64:"))


    def test_audit_fixes_pin_disabled_overwrite_guard_rename_and_cleanup(self) -> None:

        # Empty device_id guards on manual_control / control_params / control_apply_profile
        for act in ("manual_control", "control_params", "control_apply_profile"):
            r_empty = self._post_follow(
                f"action={act}&device_id=",
                query_params={"tab": "control"},
            )
            self.assertEqual(r_empty["statusCode"], 200)
            self.assertIn("Р’С‹Р±РµСЂРёС‚Рµ РёР»Рё СЃРѕР·РґР°Р№С‚Рµ РїР°СЂСѓ", r_empty["body"])

        # Create remote & AC, then try to overwrite via "new" (empty orig_*_alias)
        self.store.upsert_remote({"remote_alias": "rem_a", "remote_name": "Original Remote", "remote_entity": "remote.a"})
        r_dup_rem = self._req("POST", "/settings",
            query_params={"tab": "settings"},
            body_text="action=save_remote&orig_remote_alias=&remote_alias=rem_a&remote_ha_device_name=Hacked&remote_entity=remote.a",
        )
        self.assertEqual(r_dup_rem["statusCode"], 200)
        self.assertIn("СѓР¶Рµ СЃСѓС‰РµСЃС‚РІСѓРµС‚", r_dup_rem["body"])
        self.assertEqual(self.store.get_remote("rem_a")["remote_name"], "Original Remote")

        self.store.upsert_air_conditioner({"ac_alias": "ac_a", "ac_name": "Original AC", "ir_vendor": "LG"})
        r_dup_ac = self._req("POST", "/settings",
            query_params={"tab": "settings"},
            body_text="action=save_ac&orig_ac_alias=&ir_device_name=ac_a&device_name=Hacked+AC&ir_vendor=Samsung",
        )
        self.assertEqual(r_dup_ac["statusCode"], 200)
        self.assertIn("СѓР¶Рµ СЃСѓС‰РµСЃС‚РІСѓРµС‚", r_dup_ac["body"])
        self.assertEqual(self.store.get_air_conditioner("ac_a")["ac_name"], "Original AC")

        # Link pair, add telemetry, rename AC via upsert_air_conditioner -> device_id & telemetry follow
        self.store.upsert_device({"device_id": "ac_a", "device_name": "Original AC", "ac_alias": "ac_a", "ir_device_name": "ac_a", "remote_alias": "rem_a"})
        self.store.upsert_regulation_rule({"device_id": "ac_a", "device_name": "Original AC"})
        self.store.write_telemetry_point_if_needed(
            device_id="ac_a", device_name="Original AC", raw_temp_c=23.0, t_eff=23.0,
            humidity_pct=45.0, assumed_is_on=False, fsm_state="IDLE_OFF", season_mode="winter", slope_c_h=None,
        )
        self.store.upsert_air_conditioner({"ac_alias": "ac_b", "ac_name": "Renamed AC", "ir_vendor": "LG"}, old_alias="ac_a")
        self.assertIsNone(self.store.get_device_state("ac_a"))
        self.assertIsNotNone(self.store.get_device_state("ac_b"))
        self.assertIsNotNone(self.store.get_regulation_rule("ac_b"))
        self.assertEqual(len(self.store.query_telemetry_history("ac_b", hours=24)), 1)

        # Delete pair -> telemetry is cleaned up too
        self.store.delete_device("ac_b")
        self.assertEqual(len(self.store.query_telemetry_history("ac_b", hours=24)), 0)


    def test_v208_pwa_control_history_and_dropped_params(self) -> None:
        self.gw.states["remote.living"] = {"entity_id": "remote.living", "state": "on"}
        self.gw.states["sensor.living_t"] = {"entity_id": "sensor.living_t", "state": "22.5"}
        self.store.upsert_remote({
            "remote_alias": "rem_living",
            "remote_name": "РџСѓР»СЊС‚ Р“РѕСЃС‚РёРЅР°СЏ",
            "remote_entity": "remote.living",
            "temperature_sensor": "sensor.living_t",
        })
        self.store.upsert_air_conditioner({"ac_alias": "lg_living", "ac_name": "Р“РѕСЃС‚РёРЅР°СЏ", "ir_vendor": "LG"})
        self.store.upsert_device({
            "device_id": "lg_living",
            "device_name": "Р“РѕСЃС‚РёРЅР°СЏ",
            "ac_alias": "lg_living",
            "ir_device_name": "lg_living",
            "remote_alias": "rem_living",
            "remote_ha_device_name": "РџСѓР»СЊС‚ Р“РѕСЃС‚РёРЅР°СЏ",
            "entity_mapping": {"remote_entity": "remote.living", "temperature_sensor": "sensor.living_t"},
            "assumed_is_on": True,
        })
        self.store.upsert_regulation_rule({"device_id": "lg_living", "window_start": "22:00", "window_end": "10:00"})
        now = datetime.now(timezone.utc)
        self.store.write_telemetry_point_if_needed(
            device_id="lg_living", device_name="Р“РѕСЃС‚РёРЅР°СЏ", raw_temp_c=22.5, t_eff=22.5,
            humidity_pct=45.0, assumed_is_on=True, fsm_state="ACTIVE_ON", season_mode="winter",
            slope_c_h=0.2, status="ok", now_utc=now,
        )

        # 1. tab=params redirects/renders profiles, no params tab in nav
        r_par = self._req("GET", "/settings", query_params={"tab": "params", "device_id": "lg_living"})
        self.assertEqual(r_par["statusCode"], 200)
        self.assertNotIn("tab=params", r_par["body"])
        self.assertIn("РџСЂРѕС„РёР»Рё", r_par["body"])

        # 2. Control tab PWA layout & control_modes
        r_ctrl = self._req("GET", "/settings", query_params={"tab": "control", "device_id": "lg_living"})
        self.assertEqual(r_ctrl["statusCode"], 200)
        self.assertIn("btn-grid", r_ctrl["body"])
        self.assertIn("Р РµР¶РёРј:", r_ctrl["body"])
        self.assertIn("Р¦РµР»СЊ, В°C:", r_ctrl["body"])
        self.assertIn("histZoomOverlay", r_ctrl["body"])
        self.assertIn('data-pwa-hide="1" href="/settings?tab=profiles', r_ctrl["body"])

        self.assertIn("РЎРѕС…СЂР°РЅРёС‚СЊ</button>", r_ctrl["body"])
        self.assertNotIn("РџСЂРёРјРµРЅРёС‚СЊ</button>", r_ctrl["body"])

        r_vac = self._post_follow(
            "action=control_modes&device_id=lg_living&mode_cmd=vac_on",
            query_params={"tab": "control"},
        )
        self.assertEqual(r_vac["statusCode"], 200)
        self.assertTrue(bool((self.store.get_device_state("lg_living") or {}).get("vacation_mode")))

        r_stop = self._post_follow(
            "action=control_modes&device_id=lg_living&mode_cmd=cycle_stop",
            query_params={"tab": "control"},
        )
        self.assertEqual(r_stop["statusCode"], 200)
        self.assertEqual((self.store.get_control_state("lg_living") or {}).get("window_override_mode"), "force_out")

        # 3. History tab cloud-style chart & stats
        r_hist = self._req("GET", "/settings", query_params={"tab": "history", "device_id": "lg_living"})
        self.assertEqual(r_hist["statusCode"], 200)
        self.assertIn("hist-chart-wrap", r_hist["body"])
        self.assertIn("hist-stats", r_hist["body"])
        self.assertIn("РРЅС‚РµСЂРІР°Р» (РѕРєРЅРѕ):", r_hist["body"])

        # 4. IR file-pick-btn
        r_ir = self._req("GET", "/settings", query_params={"tab": "settings", "view": "ir", "ac_alias": "lg_living"})
        self.assertEqual(r_ir["statusCode"], 200)
        self.assertIn("file-pick-btn", r_ir["body"])
        self.assertNotIn("max-width:200px", r_ir["body"])


        # 5. History report link includes device_id & report filters by device_id
        self.assertIn("device_id=lg_living", r_hist["body"])
        r_rep = self._req("GET", "/api/v1/report", query_params={"device_id": "lg_living"})
        self.assertEqual(r_rep["statusCode"], 200)
        self.assertIn("lg_living", r_rep["body"])

        # 6. ir_button_test records ir_tested_json & manual_control reads fresh telemetry
        self.gw.states["sensor.living_t"] = {"entity_id": "sensor.living_t", "state": "21.2"}
        r_on = self._post_follow(
            "action=manual_control&device_id=lg_living&power_cmd=on&season_mode=winter&target_temp_c=23.5",
            query_params={"tab": "control"},
        )
        self.assertEqual(r_on["statusCode"], 200)
        self.assertAlmostEqual((self.store.get_control_state("lg_living") or {}).get("hold_start_temp_c"), 21.2, places=1)

        r_test = self._post_follow(
            "action=ir_button_test&ac_alias=lg_living&pair_id=lg_living&cmd_name=on_winter",
            query_params={"tab": "settings", "view": "ir"},
        )
        self.assertEqual(r_test["statusCode"], 200)
        tested_json = json.loads((self.store.get_air_conditioner("lg_living") or {}).get("ir_tested_json") or "{}")
        self.assertTrue(tested_json.get("on_winter", {}).get("ok"))

        # 7. Renaming AC alias via save_ac inside pair editor keeps pair_id synced (no 'РџР°СЂР° РЅРµ РЅР°Р№РґРµРЅР°')
        r_ren_ac = self._post_follow(
            "action=save_ac&orig_device_id=lg_living&orig_ac_alias=lg_living&ir_device_name=lg_hall&device_name=%D0%93%D0%BE%D1%81%D1%82%D0%B8%D0%BD%D0%B0%D1%8F&ir_vendor=LG",
            query_params={"tab": "settings"},
        )
        self.assertEqual(r_ren_ac["statusCode"], 200)
        self.assertNotIn("РџР°СЂР° РЅРµ РЅР°Р№РґРµРЅР°", r_ren_ac["body"])
        self.assertIn("lg_hall", r_ren_ac["body"])



    def test_v209_narrow_layout_short_selector_and_3state_dots(self) -> None:
        from settings_ui import _compute_ac_dot_status, _compute_remote_dot_status

        self.gw.states["infrared.bed_ir"] = {"entity_id": "infrared.bed_ir", "state": "unknown"}
        self.gw.states["remote.bed_ir"] = {"entity_id": "remote.bed_ir", "state": "on"}
        self.gw.states["sensor.bed_t"] = {"entity_id": "sensor.bed_t", "state": "20.1"}

        self.store.upsert_remote({
            "remote_alias": "rem_bed",
            "remote_name": "РџСѓР»СЊС‚ РЎРїР°Р»СЊРЅСЏ",
            "remote_entity": "infrared.bed_ir",
            "temperature_sensor": "sensor.bed_t",
        })
        self.store.upsert_air_conditioner({"ac_alias": "lg_bed", "ac_name": "РЎРїР°Р»СЊРЅСЏ", "ir_vendor": "LG"})
        self.store.upsert_device({
            "device_id": "lg_bed",
            "device_name": "РЎРїР°Р»СЊРЅСЏ",
            "ac_alias": "lg_bed",
            "ir_device_name": "lg_bed",
            "remote_alias": "rem_bed",
            "remote_ha_device_name": "РџСѓР»СЊС‚ РЎРїР°Р»СЊРЅСЏ",
            "entity_mapping": {"remote_entity": "infrared.bed_ir", "temperature_sensor": "sensor.bed_t"},
        })

        # 1. Narrow wrap on control & history, standard wrap on profiles & settings
        r_ctrl = self._req("GET", "/settings", query_params={"tab": "control", "device_id": "lg_bed"})
        self.assertEqual(r_ctrl["statusCode"], 200)
        self.assertIn("wrap wrap-narrow", r_ctrl["body"])
        self.assertIn("grid2-ctrl", r_ctrl["body"])
        self.assertIn(">РџСѓР»СЊС‚ РЎРїР°Р»СЊРЅСЏ вЂ” РЎРїР°Р»СЊРЅСЏ</option>", r_ctrl["body"])
        self.assertNotIn("РџСѓР»СЊС‚ РЎРїР°Р»СЊРЅСЏ (rem_bed) вЂ” РЎРїР°Р»СЊРЅСЏ (lg_bed)", r_ctrl["body"])

        r_hist = self._req("GET", "/settings", query_params={"tab": "history", "device_id": "lg_bed"})
        self.assertEqual(r_hist["statusCode"], 200)
        self.assertIn("wrap wrap-narrow", r_hist["body"])

        r_prof = self._req("GET", "/settings", query_params={"tab": "profiles", "device_id": "lg_bed"})
        self.assertEqual(r_prof["statusCode"], 200)
        self.assertNotIn("wrap wrap-narrow", r_prof["body"])
        self.assertIn(">РџСѓР»СЊС‚ РЎРїР°Р»СЊРЅСЏ вЂ” РЎРїР°Р»СЊРЅСЏ</option>", r_prof["body"])

        # 2. 3-state remote dot (remote.* on -> on, infrared.* -> warn, unavailable -> warn, missing field -> off)
        r_states = {"infrared.bed_ir": "unknown", "remote.bed_ir": "on"}
        s_states = {"sensor.bed_t": "20.1"}
        self.assertEqual(_compute_remote_dot_status("remote.bed_ir", "sensor.bed_t", r_states, s_states, True)[0], "on")
        self.assertEqual(_compute_remote_dot_status("infrared.bed_ir", "sensor.bed_t", r_states, s_states, True)[0], "warn")
        self.assertEqual(_compute_remote_dot_status("remote.bed_ir", "sensor.bed_t", {"remote.bed_ir": "unavailable"}, s_states, True)[0], "warn")
        self.assertEqual(_compute_remote_dot_status("remote.bed_ir", "", r_states, s_states, True)[0], "off")
        self.assertEqual(_compute_remote_dot_status("", "", r_states, s_states, True, is_new=True)[0], "off")

        # 3. 3-state AC dot (all ready -> on, missing manual -> off, invalid manual -> warn)
        ac_ok = self.store.get_air_conditioner("lg_bed")
        self.assertEqual(_compute_ac_dot_status(ac_ok)[0], "on")
        ac_missing = {**ac_ok, "ir_cmd_modes_json": json.dumps({"on_winter": "manual"})}
        self.assertEqual(_compute_ac_dot_status(ac_missing)[0], "off")
        ac_bad = {**ac_ok, "ir_cmd_modes_json": json.dumps({"on_winter": "manual"}), "ir_pronto_winter": "BAD_HEX"}
        self.assertEqual(_compute_ac_dot_status(ac_bad)[0], "warn")

        # 4. Prioritization of remote.* over infrared.* in list_available_devices
        from ha_client import DeviceGateway
        gw_real = DeviceGateway(ha_url="http://localhost:8123", ha_token="t")
        gw_real.get_states = lambda: [
            {"entity_id": "infrared.bed_ir", "state": "unknown", "attributes": {}},
            {"entity_id": "remote.bed_ir", "state": "on", "attributes": {}},
            {"entity_id": "sensor.bed_t", "state": "20.1", "attributes": {"device_class": "temperature"}},
        ]
        cat = gw_real.list_available_devices(registries={
            "areas": [],
            "devices": [{"id": "dev1", "name": "SmartIR Bedroom"}],
            "entities": [
                {"entity_id": "infrared.bed_ir", "device_id": "dev1"},
                {"entity_id": "remote.bed_ir", "device_id": "dev1"},
                {"entity_id": "sensor.bed_t", "device_id": "dev1"},
            ],
        })
        self.assertEqual(cat["ir_remotes"][0]["default_remote_entity"], "remote.bed_ir")
        self.assertEqual(cat["ir_remotes"][0]["remote_entities"], ["remote.bed_ir"])
        self.assertNotIn("infrared.bed_ir", cat["remote_states"])
        self.assertEqual(cat["sensor_states"].get("sensor.bed_t"), "20.1")

        # 5. Pair editor renders ac-status-dot
        r_pair = self._req("GET", "/settings", query_params={"tab": "settings", "pair_id": "lg_bed"})
        self.assertEqual(r_pair["statusCode"], 200)
        self.assertIn("ac-status-dot", r_pair["body"])
        self.assertIn("rem-status-dot", r_pair["body"])


    def test_v210_ui_fixes_backup_desc_dirty_guard_and_tabs(self) -> None:
        from runner import dispatch_http_request
        self.store.upsert_remote({"remote_alias": "rem_bed", "remote_name": "РџСѓР»СЊС‚ РЎРїР°Р»СЊРЅСЏ", "remote_entity": "remote.bed_ir", "temperature_sensor": "sensor.bed_t"})
        self.store.upsert_air_conditioner({"ac_alias": "lg_bed", "ac_name": "РЎРїР°Р»СЊРЅСЏ", "ir_vendor": "LG"})
        self.store.upsert_device({"device_id": "lg_bed", "device_name": "РЎРїР°Р»СЊРЅСЏ", "remote_alias": "rem_bed", "ac_alias": "lg_bed", "remote_entity": "remote.bed_ir", "temperature_sensor": "sensor.bed_t", "season_mode": "winter", "target_temp_c": 20.0})

        # 1. Control tab: aligned 1fr 1fr grid, tab order, scroll-restore, zoom fix
        r_ctrl = self._req("GET", "/settings", query_params={"tab": "control", "device_id": "lg_bed"})
        self.assertEqual(r_ctrl["statusCode"], 200)
        b_ctrl = r_ctrl["body"]
        import base64 as _b64_css
        r_css = self._req("GET", "/assets/app.css")
        css_txt = _b64_css.b64decode(r_css["body"]).decode("utf-8") if r_css.get("isBase64Encoded") else str(r_css["body"])
        self.assertIn("grid-template-columns:1fr 1fr", css_txt)
        r_js2 = self._req("GET", "/assets/app.js")
        js_txt2 = _b64_css.b64decode(r_js2["body"]).decode("utf-8") if r_js2.get("isBase64Encoded") else str(r_js2["body"])
        self.assertIn("smart_ic_scroll_post", js_txt2)
        self.assertIn("applyZoomLayout", js_txt2)
        # Tab order: РЈРїСЂР°РІР»РµРЅРёРµ -> РСЃС‚РѕСЂРёСЏ -> РџСЂРѕС„РёР»Рё -> РќР°СЃС‚СЂРѕР№РєРё
        i_ctrl = b_ctrl.index(">РЈРїСЂР°РІР»РµРЅРёРµ</a>")
        i_hist = b_ctrl.index(">РСЃС‚РѕСЂРёСЏ</a>")
        i_prof = b_ctrl.index(">РџСЂРѕС„РёР»Рё</a>")
        i_sett = b_ctrl.index(">РќР°СЃС‚СЂРѕР№РєРё</a>")
        self.assertTrue(i_ctrl < i_hist < i_prof < i_sett)

        # 2. Profiles tab: edit description icon & POST action
        self.store.upsert_room_profile("prof1", "РќРѕС‡СЊ", {"target_temp_c": 20.0, "description": "РЎС‚Р°СЂРѕРµ"})
        r_prof = self._req("GET", "/settings", query_params={"tab": "profiles", "device_id": "lg_bed"})
        self.assertIn("prof-desc-view", r_prof["body"])
        self.assertIn("prof-desc-plate", r_prof["body"])
        self.assertIn("prof-desc-edit-box", r_prof["body"])
        self.assertIn("btn-prof-edit-desc", r_prof["body"])
        self.assertIn("toggleProfileDescEdit", r_prof["body"])
        self.assertIn('<textarea id="inp-prof-desc"', r_prof["body"])
        self.assertIn("width:34px;height:34px", r_prof["body"])
        self.assertIn("align-items:flex-start", r_prof["body"])
        r_desc = self._req("POST",
            "/settings", query_params={"tab": "profiles", "device_id": "lg_bed"},
            body_text="action=profile_update_desc&profile_id=prof1&new_profile_description=%D0%9D%D0%BE%D0%B2%D0%BE%D0%B5+%D0%BE%D0%BF%D0%B8%D1%81%D0%B0%D0%BD%D0%B8%D0%B5",
        )
        self.assertEqual(r_desc["statusCode"], 302)
        self.assertEqual(self.store.get_room_profile("prof1")["params"]["description"], "РќРѕРІРѕРµ РѕРїРёСЃР°РЅРёРµ")

        # 3. IR editor: dirty-guard modal & Save/Discard buttons
        r_ir = self._req("GET", "/settings", query_params={"tab": "settings", "view": "ir", "ac_alias": "lg_bed", "pair_id": "lg_bed"})
        self.assertEqual(r_ir["statusCode"], 200)
        self.assertIn("irDirtyModal", r_ir["body"])
        self.assertIn("irDirtySaveBtn", r_ir["body"])
        self.assertIn("irDirtyDiscardBtn", r_ir["body"])

        # 4. Full settings backup & hard restore with orphan telemetry cleanup
        with self.store._lock:
            self.store._conn.execute("INSERT INTO ic_telemetry_points(device_id, ts, temperature_c, expires_at) VALUES ('lg_bed', '2026-12-22T01:00:00Z', 20.0, 9999999999)")
            self.store._conn.execute("INSERT INTO ic_telemetry_points(device_id, ts, temperature_c, expires_at) VALUES ('orphan_dev', '2026-12-22T01:00:00Z', 18.0, 9999999999)")
            self.store._conn.commit()
        self.store.upsert_control_state("orphan_dev", {"assumed_is_on": False, "fsm_state": "IDLE_OFF"})

        r_bkp = self._req("GET", "/api/v1/settings/backup", query_params={"download": "1"})
        self.assertEqual(r_bkp["statusCode"], 200)
        bkp_json = json.loads(r_bkp["body"])
        self.assertEqual(bkp_json["schema"], "smart-ic-settings-v1")

        # Add extra profile after backup, then restore backup -> extra profile must be gone, orphan telemetry cleaned
        self.store.upsert_room_profile("extra_prof", "Р›РёС€РЅРёР№", {"target_temp_c": 25.0})
        from urllib.parse import urlencode
        r_rest = self._req("POST",
            "/settings", query_params={"tab": "settings"},
            body_text=urlencode({"action": "restore_all_settings", "settings_backup_text": r_bkp["body"]}),
        )
        self.assertEqual(r_rest["statusCode"], 302)
        self.assertIsNone(self.store.get_room_profile("extra_prof"))
        self.assertIsNotNone(self.store.get_room_profile("prof1"))
        with self.store._lock:
            orphan_pts = self.store._conn.execute("SELECT COUNT(*) FROM ic_telemetry_points WHERE device_id='orphan_dev'").fetchone()[0]
            orphan_st = self.store._conn.execute("SELECT COUNT(*) FROM ic_control_state WHERE device_id='orphan_dev'").fetchone()[0]
            kept_pts = self.store._conn.execute("SELECT COUNT(*) FROM ic_telemetry_points WHERE device_id='lg_bed'").fetchone()[0]
        self.assertEqual(orphan_pts, 0)
        self.assertEqual(orphan_st, 0)
        self.assertEqual(kept_pts, 1)


    def test_v213_sqlite_migration_engine_v0_to_v1(self) -> None:
        import sqlite3
        from local_storage import SCHEMA_VERSION

        # 1. Fresh DB gets SCHEMA_VERSION immediately and no backups directory
        self.assertEqual(self.store.get_schema_version(), SCHEMA_VERSION)
        bak_dir = Path(self.db_path).parent / "backups"
        self.assertFalse(bak_dir.exists())

        # 2. Legacy v0 DB without ir_vendor/remote_alias/ac_alias and user_version=0
        legacy_db = Path(self.tmp.name) / "legacy_v0.db"
        conn = sqlite3.connect(str(legacy_db))
        conn.executescript(
            """
            CREATE TABLE ic_devices (
                device_id TEXT PRIMARY KEY,
                device_name TEXT NOT NULL,
                remote_ha_device_id TEXT NOT NULL DEFAULT '',
                remote_ha_device_name TEXT NOT NULL DEFAULT '',
                sensor_ha_device_id TEXT NOT NULL DEFAULT '',
                sensor_ha_device_name TEXT NOT NULL DEFAULT '',
                entity_mapping_json TEXT NOT NULL DEFAULT '{}',
                ir_mode TEXT NOT NULL DEFAULT 'learn',
                ir_device_name TEXT NOT NULL DEFAULT '',
                ir_pronto_winter TEXT NOT NULL DEFAULT '',
                ir_pronto_summer TEXT NOT NULL DEFAULT '',
                ir_pronto_off TEXT NOT NULL DEFAULT '',
                ir_b64_winter TEXT NOT NULL DEFAULT '',
                ir_b64_summer TEXT NOT NULL DEFAULT '',
                ir_b64_off TEXT NOT NULL DEFAULT '',
                ir_tested_json TEXT NOT NULL DEFAULT '{}',
                cloud_ir_hub_id TEXT NOT NULL DEFAULT '',
                cloud_sensor_id TEXT NOT NULL DEFAULT '',
                assumed_is_on INTEGER NOT NULL DEFAULT 0,
                season_mode TEXT NOT NULL DEFAULT 'winter',
                target_temp_c REAL NOT NULL DEFAULT 24.0,
                vacation_mode INTEGER NOT NULL DEFAULT 0,
                temperature_c REAL,
                humidity_pct REAL,
                last_command_at TEXT,
                updated_at TEXT NOT NULL
            );
            INSERT INTO ic_devices (
                device_id, device_name, remote_ha_device_id, remote_ha_device_name,
                entity_mapping_json, ir_device_name, ir_pronto_winter, updated_at
            ) VALUES (
                'living_ac', 'Р“РѕСЃС‚РёРЅР°СЏ', 'ha_rem_1', 'РџСѓР»СЊС‚ Р“РѕСЃС‚РёРЅР°СЏ',
                '{"remote_entity": "remote.living_ir", "temperature_sensor": "sensor.living_t"}',
                'lg_living', '0000 006D 0002 0000 0014 0014 0014 003C', '2026-12-20T10:00:00Z'
            );
            PRAGMA user_version = 0;
            """
        )
        conn.commit()
        conn.close()

        migrated = StateStore(str(legacy_db))
        try:
            self.assertEqual(migrated.get_schema_version(), SCHEMA_VERSION)
            # Backup file must exist
            baks = list((legacy_db.parent / "backups").glob("legacy_v0_pre_v*_from_v0_*.db"))
            self.assertEqual(len(baks), 1)
            # Legacy columns dropped in v2 & split objects populated
            cols = {str(r["name"]) for r in migrated._conn.execute("PRAGMA table_info(ic_devices)").fetchall()}
            for c in ("device_id", "device_name", "remote_alias", "ac_alias", "room_alias", "assumed_is_on", "season_mode", "target_temp_c"):
                self.assertIn(c, cols)
            for leg in ("ir_vendor", "ir_cmd_modes_json", "entity_mapping_json", "ir_pronto_winter", "cloud_ir_hub_id"):
                self.assertNotIn(leg, cols)
            self.assertIsNotNone(migrated.get_air_conditioner("lg_living"))
            self.assertIsNotNone(migrated.get_remote("living_ir"))
            dev = migrated.get_device_state("living_ac")
            self.assertIsNotNone(dev)
            self.assertEqual(dev["ac_alias"], "lg_living")
            self.assertEqual(dev["remote_alias"], "living_ir")
        finally:
            migrated.close()

        # 3. Reopening already-migrated DB is idempotent and does not create extra backups
        reopened = StateStore(str(legacy_db))
        try:
            self.assertEqual(reopened.get_schema_version(), SCHEMA_VERSION)
            baks2 = list((legacy_db.parent / "backups").glob("legacy_v0_pre_v*_from_v0_*.db"))
            self.assertEqual(len(baks2), 1)
        finally:
            reopened.close()

    def test_v213_audit_fixes_js_acdot_and_manual_telemetry_warn(self) -> None:
        from runner import dispatch_http_request
        from automation import apply_manual_command
        from local_storage import read_recent_logs

        self.store.upsert_remote({"remote_alias": "rem_bed", "remote_name": "РџСѓР»СЊС‚ РЎРїР°Р»СЊРЅСЏ", "remote_entity": "remote.bed_ir", "temperature_sensor": "sensor.bed_t"})
        self.store.upsert_air_conditioner({"ac_alias": "lg_bed", "ac_name": "РЎРїР°Р»СЊРЅСЏ", "ir_vendor": "LG"})
        self.store.upsert_device({"device_id": "lg_bed", "device_name": "РЎРїР°Р»СЊРЅСЏ", "remote_alias": "rem_bed", "ac_alias": "lg_bed", "remote_entity": "remote.bed_ir", "temperature_sensor": "sensor.bed_t", "season_mode": "winter", "target_temp_c": 20.0})

        r_pair = self._req("GET", "/settings", query_params={"tab": "settings", "pair_id": "lg_bed"})
        self.assertEqual(r_pair["statusCode"], 200)
        import base64 as _b64
        body = r_pair["body"]
        from config import ADDON_VERSION
        self.assertNotEqual(ADDON_VERSION, 'dev')
        self.assertIn(f'/assets/app.css?v={ADDON_VERSION}', body)
        css_txt = (SRC_DIR / "assets" / "app.css").read_text(encoding="utf-8")
        self.assertTrue(css_txt.lstrip().startswith("/* FILE_BUILD:"))
        self.assertIn("/* BUILD_END:", css_txt)

        self.assertIn(f'/assets/app.js?v={ADDON_VERSION}', body)
        r_css = self._req("GET", "/assets/app.css")
        self.assertEqual(r_css["statusCode"], 200)
        r_js = self._req("GET", "/assets/app.js")
        self.assertEqual(r_js["statusCode"], 200)
        js_body = _b64.b64decode(r_js["body"]).decode("utf-8") if r_js.get("isBase64Encoded") else str(r_js["body"])
        fn_rem = js_body.split("function onPairRemoteSelectChange()", 1)[1].split("function onPairAcSelectChange()", 1)[0]
        fn_ac = js_body.split("function onPairAcSelectChange()", 1)[1].split("function onRemoteDeviceChanged()", 1)[0]
        self.assertNotIn("acDot", fn_rem)
        self.assertIn("acDot.className = 'rem-status-dot st-' + aCls;", fn_ac)

        def _boom(_em):
            raise RuntimeError("sensor timeout")

        self.gw.states["remote.bed_ir"] = {"entity_id": "remote.bed_ir", "state": "on", "attributes": {}}
        self.gw.read_pair_telemetry = _boom
        res = apply_manual_command(self.store, self.gw, "lg_bed", turn_on=True)
        self.assertTrue(res["ok"])
        logs = read_recent_logs(20)
        self.assertTrue(any(e.get("event") == "ic_manual_telemetry_read_failed" and e.get("level") == "warn" for e in logs))


    def test_v214_sqlite_migration_v1_to_v2_drops_legacy_columns(self) -> None:
        import sqlite3
        from local_storage import SCHEMA_VERSION

        self.assertEqual(SCHEMA_VERSION, 4)
        v1_db = Path(self.tmp.name) / "v1_db.db"
        conn = sqlite3.connect(str(v1_db))
        conn.executescript(
            """
            CREATE TABLE local_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
            CREATE TABLE ic_devices (
                device_id TEXT PRIMARY KEY,
                device_name TEXT NOT NULL,
                remote_ha_device_id TEXT NOT NULL DEFAULT '',
                remote_ha_device_name TEXT NOT NULL DEFAULT '',
                remote_alias TEXT NOT NULL DEFAULT '',
                ac_alias TEXT NOT NULL DEFAULT '',
                sensor_ha_device_id TEXT NOT NULL DEFAULT '',
                sensor_ha_device_name TEXT NOT NULL DEFAULT '',
                entity_mapping_json TEXT NOT NULL DEFAULT '{}',
                ir_mode TEXT NOT NULL DEFAULT 'learn',
                ir_device_name TEXT NOT NULL DEFAULT '',
                ir_pronto_winter TEXT NOT NULL DEFAULT '',
                ir_pronto_summer TEXT NOT NULL DEFAULT '',
                ir_pronto_off TEXT NOT NULL DEFAULT '',
                ir_b64_winter TEXT NOT NULL DEFAULT '',
                ir_b64_summer TEXT NOT NULL DEFAULT '',
                ir_b64_off TEXT NOT NULL DEFAULT '',
                ir_vendor TEXT NOT NULL DEFAULT '',
                ir_cmd_modes_json TEXT NOT NULL DEFAULT '{}',
                ir_tested_json TEXT NOT NULL DEFAULT '{}',
                cloud_ir_hub_id TEXT NOT NULL DEFAULT '',
                cloud_sensor_id TEXT NOT NULL DEFAULT '',
                assumed_is_on INTEGER NOT NULL DEFAULT 0,
                season_mode TEXT NOT NULL DEFAULT 'winter',
                target_temp_c REAL NOT NULL DEFAULT 24.0,
                vacation_mode INTEGER NOT NULL DEFAULT 0,
                temperature_c REAL,
                humidity_pct REAL,
                last_command_at TEXT,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE ic_remotes (
                remote_alias TEXT PRIMARY KEY,
                remote_name TEXT NOT NULL DEFAULT '',
                ha_device_id TEXT NOT NULL DEFAULT '',
                remote_entity TEXT NOT NULL DEFAULT '',
                sensor_ha_device_id TEXT NOT NULL DEFAULT '',
                sensor_ha_device_name TEXT NOT NULL DEFAULT '',
                temperature_sensor TEXT NOT NULL DEFAULT '',
                humidity_sensor TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );
            CREATE TABLE ic_air_conditioners (
                ac_alias TEXT PRIMARY KEY,
                ac_name TEXT NOT NULL DEFAULT '',
                ir_vendor TEXT NOT NULL DEFAULT '',
                ir_pronto_winter TEXT NOT NULL DEFAULT '',
                ir_pronto_summer TEXT NOT NULL DEFAULT '',
                ir_pronto_off TEXT NOT NULL DEFAULT '',
                ir_b64_winter TEXT NOT NULL DEFAULT '',
                ir_b64_summer TEXT NOT NULL DEFAULT '',
                ir_b64_off TEXT NOT NULL DEFAULT '',
                ir_cmd_modes_json TEXT NOT NULL DEFAULT '{}',
                ir_tested_json TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL
            );
            CREATE TABLE ic_room_profiles (profile_id TEXT PRIMARY KEY, profile_name TEXT NOT NULL, params_json TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL);
            CREATE TABLE ic_regulation_rules (device_id TEXT PRIMARY KEY, device_name TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL);
            CREATE TABLE ic_control_state (device_id TEXT PRIMARY KEY, fsm_state TEXT NOT NULL DEFAULT 'IDLE_OFF', updated_at TEXT NOT NULL);
            CREATE TABLE ic_telemetry_points (device_id TEXT NOT NULL, ts TEXT NOT NULL, expires_at INTEGER NOT NULL, PRIMARY KEY (device_id, ts));
            INSERT INTO ic_remotes VALUES ('rem_liv', 'РџСѓР»СЊС‚ Р“РѕСЃС‚РёРЅР°СЏ', 'ha_r1', 'remote.living_ir', 'ha_s1', 'Р”Р°С‚С‡РёРє', 'sensor.living_t', 'sensor.living_h', '2026-12-22T00:00:00Z');
            INSERT INTO ic_air_conditioners VALUES ('ac_liv', 'Р“РѕСЃС‚РёРЅР°СЏ', 'LG', '0000 006D', '', '', '', '', '', '{}', '{}', '2026-12-22T00:00:00Z');
            INSERT INTO ic_devices (
                device_id, device_name, remote_alias, ac_alias, assumed_is_on, season_mode, target_temp_c, updated_at
            ) VALUES ('ac_liv', 'Р“РѕСЃС‚РёРЅР°СЏ', 'rem_liv', 'ac_liv', 1, 'winter', 20.0, '2026-12-22T00:00:00Z');
            PRAGMA user_version = 1;
            """
        )
        conn.commit()
        conn.close()

        migrated = StateStore(str(v1_db))
        try:
            self.assertEqual(migrated.get_schema_version(), SCHEMA_VERSION)
            baks = list((v1_db.parent / "backups").glob("v1_db_pre_v*_from_v1_*.db"))
            self.assertEqual(len(baks), 1)
            cols = [str(r["name"]) for r in migrated._conn.execute("PRAGMA table_info(ic_devices)").fetchall()]
            self.assertEqual(
                set(cols),
                {
                    "device_id",
                    "device_name",
                    "remote_alias",
                    "ac_alias",
                    "room_alias",
                    "assumed_is_on",
                    "season_mode",
                    "target_temp_c",
                    "vacation_mode",
                    "temperature_c",
                    "humidity_pct",
                    "last_command_at",
                    "updated_at",
                },
            )
            dev = migrated.get_device_state("ac_liv")
            self.assertIsNotNone(dev)
            self.assertTrue(dev["assumed_is_on"])
            self.assertEqual(dev["target_temp_c"], 20.0)
            self.assertEqual(dev["ir_pronto_winter"], "0000 006D")
            self.assertEqual(json.loads(dev["entity_mapping_json"])["temperature_sensor"], "sensor.living_t")
        finally:
            migrated.close()

    def test_v214_post_migration_fixes_rename_backup_and_clone(self) -> None:
        # 1. Rename remote in v2 (must not reference dropped remote_ha_device_name)
        self.store.upsert_remote({"remote_alias": "rem_old", "remote_name": "РџСѓР»СЊС‚ 1", "remote_entity": "remote.r1", "temperature_sensor": "sensor.t1"})
        self.store.upsert_air_conditioner({"ac_alias": "ac_1", "ac_name": "РљРѕРјРЅР°С‚Р° 1", "ir_vendor": "LG", "ir_pronto_winter": "0000 006D 0002 0000 0010 0010"})
        self.store.upsert_air_conditioner({"ac_alias": "ac_2", "ac_name": "РљРѕРјРЅР°С‚Р° 2", "ir_vendor": "LG"})
        self.store.upsert_device({"device_id": "ac_1", "device_name": "РљРѕРјРЅР°С‚Р° 1", "remote_alias": "rem_old", "ac_alias": "ac_1"})
        self.store.upsert_device({"device_id": "ac_2", "device_name": "РљРѕРјРЅР°С‚Р° 2", "remote_alias": "rem_old", "ac_alias": "ac_2"})

        self.store.upsert_remote({"remote_alias": "rem_new", "remote_name": "РџСѓР»СЊС‚ 1 РќРѕРІ", "remote_entity": "remote.r1", "temperature_sensor": "sensor.t1"}, old_alias="rem_old")
        d1 = self.store.get_device_state("ac_1")
        self.assertEqual(d1["remote_alias"], "rem_new")
        self.assertEqual(d1["remote_ha_device_name"], "РџСѓР»СЊС‚ 1 РќРѕРІ")

        # 2. clone_ir_button and clone_ir_settings update ic_air_conditioners in v2
        self.assertTrue(self.store.clone_ir_button("ac_2", "on_winter", "ac_1", "on_winter"))
        d2 = self.store.get_device_state("ac_2")
        self.assertEqual(d2["ir_pronto_winter"], "0000 006D 0002 0000 0010 0010")
        self.assertTrue(self.store.clone_ir_settings("ac_2", "ac_1"))
        self.assertEqual(self.store.get_air_conditioner("ac_2")["ir_pronto_winter"], "0000 006D 0002 0000 0010 0010")

        # 3. import_all_settings_backup with non-empty local_settings (updated_at NOT NULL)
        self.store.set_setting("tz_name", "Europe/Podgorica")
        self.store.set_setting("onboarding_dismissed", "1")
        bkp = self.store.export_all_settings_backup()
        self.store.set_setting("tz_name", "UTC")
        cnts = self.store.import_all_settings_backup(bkp)
        self.assertEqual(cnts["devices"], 2)
        self.assertEqual(self.store.get_setting("tz_name"), "Europe/Podgorica")
        self.assertEqual(self.store.get_setting("onboarding_dismissed"), "1")

        # 4. upsert_device with legacy entity_mapping creates ic_remotes row
        self.store.upsert_device({
            "device_id": "leg_room",
            "device_name": "Р›РµРіР°СЃРё",
            "ac_alias": "ac_1",
            "entity_mapping": {"remote_entity": "remote.leg", "temperature_sensor": "sensor.leg_t"},
        })
        leg_dev = self.store.get_device_state("leg_room")
        self.assertEqual(leg_dev["remote_alias"], "rem_leg_room")
        self.assertIsNotNone(self.store.get_remote("rem_leg_room"))
        self.assertEqual(json.loads(leg_dev["entity_mapping_json"])["temperature_sensor"], "sensor.leg_t")



    def test_v221_report_metrics_and_no_reaction_events(self) -> None:
        from local_storage import append_log
        from report import _compute_device_metrics, build_markdown_report

        self.store.upsert_remote({"remote_alias": "rem_liv", "remote_name": "РџСѓР»СЊС‚ Р“РѕСЃС‚РёРЅР°СЏ", "remote_entity": "remote.liv", "temperature_sensor": "sensor.liv_t"})
        self.store.upsert_air_conditioner({"ac_alias": "ac_liv", "ac_name": "Р“РѕСЃС‚РёРЅР°СЏ", "ir_vendor": "LG"})
        self.store.upsert_device({
            "device_id": "ac_liv",
            "device_name": "Р“РѕСЃС‚РёРЅР°СЏ",
            "remote_alias": "rem_liv",
            "ac_alias": "ac_liv",
            "season_mode": "winter",
            "target_temp_c": 20.0,
        })
        self.store.upsert_regulation_rule({"device_id": "ac_liv", "hysteresis_c": 1.0, "overshoot_margin_c": 2.0})

        t0 = datetime.now(timezone.utc) - timedelta(hours=2)
        sample = [
            (0, 18.5, False, "OUT_OF_WINDOW", -0.2),
            (5, 18.8, True, "ACTIVE_HOLD_ON", 1.2),
            (10, 19.6, True, "ACTIVE_ON", 2.0),
            (15, 20.5, True, "ACTIVE_ON", 1.5),
            (20, 21.2, False, "HOLD_OFF", 0.3),
            (25, 20.6, False, "IDLE_OFF", -0.4),
        ]
        for mins, temp, is_on, fsm, slope in sample:
            self.store.write_telemetry_point_if_needed(
                device_id="ac_liv",
                device_name="Р“РѕСЃС‚РёРЅР°СЏ",
                raw_temp_c=temp,
                t_eff=temp,
                humidity_pct=55.0,
                assumed_is_on=is_on,
                fsm_state=fsm,
                season_mode="winter",
                slope_c_h=slope,
                now_utc=t0 + timedelta(minutes=mins),
            )

        append_log("ic_command_no_reaction", {"device_id": "ac_liv", "reason": "winter_on_no_rise"}, level="warn")
        append_log("ic_predictive_decision", {"device_id": "ac_liv", "action": "off"}, level="info")

        pts = self.store.query_telemetry_history("ac_liv", hours=24)
        m = _compute_device_metrics(pts, target_temp_c=20.0, hysteresis_c=1.0, overshoot_margin_c=2.0, season_mode="winter")
        self.assertEqual(m["cycles_on"], 1)
        self.assertEqual(m["avg_cycle_on_min"], 15.0)
        self.assertAlmostEqual(m["max_overshoot_c"], 0.2, places=2)
        self.assertEqual(m["cutoff_points"], 0)
        self.assertGreater(m["comfort_pct"], 0.0)
        self.assertGreater(m["discomfort_pct"], 0.0)

        md = build_markdown_report(self.store, hours=24, device_id="ac_liv")
        self.assertIn("## 2. РЎРІРѕРґРЅС‹Рµ РјРµС‚СЂРёРєРё РєР°С‡РµСЃС‚РІР° СЂРµРіСѓР»РёСЂРѕРІР°РЅРёСЏ", md)
        self.assertIn("РљРѕСЂРёРґРѕСЂ РєРѕРјС„РѕСЂС‚Р° (`19.0вЂ“21.0 В°C`)", md)
        self.assertIn("С†РёРєР»РѕРІ ON **1**", md)
        self.assertIn("РїСЂРµРґРёРєС‚РѕСЂ `1`", md)
        self.assertIn("РЅРµС‚ СЂРµР°РєС†РёРё `1`", md)
    def test_profile_delete_report_and_rename_uniqueness(self) -> None:
        self.store.upsert_room_profile("p1", "Р“РѕСЃС‚РёРЅР°СЏ", {"target_temp_c": 20.0})
        self.store.upsert_room_profile("p2", "РЎРїР°Р»СЊРЅСЏ", {"target_temp_c": 18.5})
        rule = {**default_ic_regulation_rule("liv", "Р“РѕСЃС‚РёРЅР°СЏ"), "profile_id": "p1"}
        self.store.upsert_regulation_rule(rule)

        # Duplicate rename blocked (case-insensitive)
        r_dup = self._post_follow(
            "action=profile_rename&device_id=liv&profile_id=p1&new_profile_name=%D1%81%D0%BF%D0%B0%D0%BB%D1%8C%D0%BD%D1%8F",
            query_params={"tab": "profiles", "device_id": "liv"},
        )
        self.assertIn("СѓР¶Рµ СЃСѓС‰РµСЃС‚РІСѓРµС‚", r_dup["body"])
        self.assertEqual(self.store.get_room_profile("p1")["profile_name"], "Р“РѕСЃС‚РёРЅР°СЏ")

        # Delete active profile resets rule to custom and reports room name
        r_del = self._post_follow(
            "action=profile_delete&device_id=liv&profile_id=p1",
            query_params={"tab": "profiles", "device_id": "liv"},
        )
        self.assertIn("РїРµСЂРµРІРµРґРµРЅС‹ РІ custom: Р“РѕСЃС‚РёРЅР°СЏ", r_del["body"])
        self.assertIsNone(self.store.get_room_profile("p1"))
        self.assertEqual(self.store.get_regulation_rule("liv")["profile_id"], "custom")


    def test_v224_profile_auto_description_and_inpage_confirm_modal(self) -> None:
        self.store.upsert_device({"device_id": "bed", "device_name": "РЎРїР°Р»СЊРЅСЏ", "season_mode": "winter", "target_temp_c": 18.5})
        r_create = self._post_follow(
            "action=control_params&sub_action=create_profile&device_id=bed&season_mode=winter&target_temp_c=18.5"
            "&hysteresis_c=0.5&offset_winter=0.0&win_start=21%3A00&win_end=10%3A00&auto_enabled=1&predictive_enabled=1"
            "&new_profile_name=%D0%A1%D0%BF%D0%B0%D0%BB%D1%8C%D0%BD%D1%8F+%D0%B0%D0%B2%D1%82%D0%BE&new_profile_description=",
            query_params={"tab": "profiles", "device_id": "bed"},
        )
        self.assertIn("СЃРѕР·РґР°РЅ Рё РїСЂРёРІСЏР·Р°РЅ Рє РїР°СЂРµ", r_create["body"])
        profs = self.store.list_room_profiles()
        created = next((p for p in profs if p["profile_name"] == "РЎРїР°Р»СЊРЅСЏ Р°РІС‚Рѕ"), None)
        self.assertIsNotNone(created)
        desc = created["description"]
        self.assertIn("РўР°СЂРіРµС‚: 18.5В°C", desc)
        self.assertIn("РћРєРЅРѕ: 21:00вЂ“10:00", desc)
        self.assertIn("РљР°Р»РёР±СЂРѕРІРєР°", desc)
        self.assertIn("OLS:", desc)
        self.assertLessEqual(len(desc), 400)

        # In-page modal present and native confirm() not used on delete buttons
        self.assertIn('id="appConfirmModal"', r_create["body"])
        src_dir = Path(__file__).resolve().parents[1] / "smart_ic_local_bridge" / "src"
        settings_py = (src_dir / "settings_ui.py").read_text(encoding="utf-8")
        self.assertNotIn("!confirm(", settings_py)
        self.assertNotIn("window.confirm(", settings_py)


    def test_v225_asset_version_fallback_and_no_cache_headers(self) -> None:
        import config as cfg_mod
        from unittest.mock import patch
        with patch.object(Path, "read_text", side_effect=OSError("missing config.yaml")):
            v = cfg_mod._read_addon_version()
        self.assertTrue(v.startswith("h-"), f"Unexpected fallback version: {v}")
        self.assertNotEqual(v, "dev")

        r_js = self._req("GET", "/assets/app.js")
        r_css = self._req("GET", "/assets/app.css")
        self.assertEqual(r_js["statusCode"], 200)
        self.assertEqual(r_css["statusCode"], 200)
        self.assertEqual(r_js["headers"].get("Cache-Control"), "no-cache")
        self.assertEqual(r_css["headers"].get("Cache-Control"), "no-cache")



    def test_v226_html_js_cross_check_and_ui_contract(self) -> None:
        import re as _re

        self.store.upsert_remote(
            {
                "remote_alias": "rem_c",
                "remote_name": "РџСѓР»СЊС‚ РљРѕРЅС‚СЂР°РєС‚",
                "remote_entity": "remote.c1",
                "temperature_sensor": "sensor.t1",
            }
        )
        self.store.upsert_air_conditioner({"ac_alias": "ac_c", "ac_name": "РљРѕРЅРґ РљРѕРЅС‚СЂР°РєС‚", "ir_vendor": "LG"})
        self.store.upsert_device(
            {
                "device_id": "dev_c",
                "device_name": "Р“РѕСЃС‚РёРЅР°СЏ",
                "remote_alias": "rem_c",
                "ac_alias": "ac_c",
                "season_mode": "winter",
                "target_temp_c": 20.0,
            }
        )
        self.store.upsert_room_profile("p_c", "РџСЂРѕС„РёР»СЊ РљРѕРЅС‚СЂР°РєС‚", {"target_temp_c": 20.0, "description": "desc"})
        self.store.upsert_regulation_rule({**default_ic_regulation_rule("dev_c", "Р“РѕСЃС‚РёРЅР°СЏ"), "profile_id": "p_c"})

        pages: dict[str, str] = {}
        self.store.upsert_room({"room_name": "Р“РѕСЃС‚РёРЅР°СЏ", "room_alias": "living"})
        for tab in ("control", "history", "rooms", "profiles", "weather", "settings"):
            pages[tab] = self._req(
                "GET", "/settings", query_params={"tab": tab, "device_id": "dev_c"}
            )["body"]
        pages["pair"] = self._req("GET", "/settings", query_params={"tab": "settings", "pair_id": "dev_c"}
        )["body"]
        pages["ir"] = self._req("GET", "/settings", query_params={"tab": "settings", "view": "ir", "ac_alias": "ac_c", "pair_id": "dev_c"}
        )["body"]

        src_dir = Path(__file__).resolve().parents[1] / "smart_ic_local_bridge" / "src"
        js_txt = (src_dir / "assets" / "app.js").read_text(encoding="utf-8")
        js_funcs = set(_re.findall(r"(?m)^(?:async\s+)?function\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(", js_txt))

        all_html = "\n".join(pages.values())
        dom_methods = {"if", "return", "function", "document", "getElementById", "Boolean", "String", "submit", "click", "focus", "select"}
        called_funcs: set[str] = set()
        for attr in ("onclick", "onchange", "onsubmit"):
            for m in _re.finditer(rf'{attr}="([^"]*)"', all_html):
                for fm in _re.finditer(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(", m.group(1)):
                    fn = fm.group(1)
                    if fn not in dom_methods:
                        called_funcs.add(fn)
        self.assertEqual(sorted(called_funcs - js_funcs), [], f"Missing JS handlers: {sorted(called_funcs - js_funcs)}")

        html_ids = set(_re.findall(r'id="([^"]+)"', all_html))
        js_ids = set(_re.findall(r"document\.getElementById\('([^']+)'\)", js_txt))
        self.assertEqual(sorted(js_ids - html_ids), [], f"JS getElementById targets missing in HTML: {sorted(js_ids - html_ids)}")

        # Structural UI contract across tabs
        self.assertIn('id="appConfirmModal"', pages["profiles"])
        self.assertIn('id="prof-manage-form"', pages["profiles"])
        self.assertIn('id="params-form"', pages["profiles"])
        for btn_id in ("btn-prof-apply", "btn-prof-rename", "btn-prof-delete", "btn-prof-edit-desc"):
            self.assertIn(f'id="{btn_id}"', pages["profiles"])
        self.assertIn('onclick="confirmDeleteProfile();"', pages["profiles"])
        self.assertIn('id="pair-form"', pages["pair"])
        self.assertIn('id="btn-ac-detail"', pages["pair"])
        self.assertIn('id="irDirtyModal"', pages["ir"])

        # No native confirm()/prompt() in settings_ui.py or outside fallback in app.js
        settings_py = (src_dir / "settings_ui.py").read_text(encoding="utf-8")
        self.assertIsNone(_re.search(r"(?m)^[^#\n]*\bconfirm\s*\(", settings_py))
        self.assertIsNone(_re.search(r"(?m)^[^#\n]*\bprompt\s*\(", settings_py))
        self.assertLessEqual(js_txt.count("confirm("), 1)



    def test_v228_save_pair_remote_entity_ir_preset_single_select_and_update_profile(self) -> None:
        import re
        # 1) save_pair updates remote_entity on existing remote
        self.store.upsert_remote({
            "remote_alias": "rem_bed",
            "remote_name": "РџСѓР»СЊС‚ РЎРїР°Р»СЊРЅСЏ",
            "ha_device_id": "ha_bed_1",
            "remote_entity": "infrared.bedroom_smartir",
            "temperature_sensor": "sensor.bed_t",
            "humidity_sensor": "sensor.bed_h",
        })
        self.store.upsert_air_conditioner({"ac_alias": "AC_Bed", "ac_name": "РЎРїР°Р»СЊРЅСЏ", "ir_vendor": "LG"})
        self.store.upsert_device({
            "device_id": "AC_Bed",
            "device_name": "РЎРїР°Р»СЊРЅСЏ",
            "remote_alias": "rem_bed",
            "ac_alias": "AC_Bed",
        })
        r_pair = self._post_follow(
            "action=save_pair&orig_device_id=AC_Bed&device_id=AC_Bed"
            "&selected_remote_alias=rem_bed&orig_remote_alias=rem_bed"
            "&remote_ha_device_id=ha_bed_1&remote_ha_device_name=%D0%9F%D1%83%D0%BB%D1%8C%D1%82+%D0%A1%D0%BF%D0%B0%D0%BB%D1%8C%D0%BD%D1%8F"
            "&remote_alias=rem_bed&remote_entity=remote.bedroom_smartir"
            "&temperature_sensor=sensor.bed_t&humidity_sensor=sensor.bed_h"
            "&selected_ac_alias=AC_Bed&orig_ac_alias=AC_Bed&device_name=%D0%A1%D0%BF%D0%B0%D0%BB%D1%8C%D0%BD%D1%8F&ir_device_name=AC_Bed&ir_vendor=LG",
            query_params={"tab": "settings"},
        )
        self.assertEqual(r_pair["statusCode"], 200)
        self.assertEqual((self.store.get_remote("rem_bed") or {}).get("remote_entity"), "remote.bedroom_smartir")

        # 2) IR view has at most 1 selected option per builtin_preset_select, save_ir_button in preset mode applies code, bulk apply works
        r_ir = self._req("GET", "/settings",
            query_params={"tab": "settings", "view": "ir", "ac_alias": "AC_Bed", "pair_id": "AC_Bed"},
        )
        self.assertEqual(r_ir["statusCode"], 200)
        selects = re.findall(r'<select name="builtin_preset_select"[^>]*>(.*?)</select>', r_ir["body"], flags=re.DOTALL)
        self.assertEqual(len(selects), 3)
        for sel_html in selects:
            sel_cnt = len(re.findall(r'<option[^>]*\bselected\b', sel_html))
            self.assertLessEqual(sel_cnt, 1, f"Multiple selected options in builtin_preset_select: {sel_html}")

        r_save_preset = self._post_follow(
            "action=save_ir_button&ac_alias=AC_Bed&pair_id=AC_Bed&cmd_name=off&btn_mode=preset"
            "&builtin_preset_select=lg_presets%3Alg_thinq_short%3Aoff",
            query_params={"tab": "settings", "view": "ir", "ac_alias": "AC_Bed", "pair_id": "AC_Bed"},
        )
        self.assertEqual(r_save_preset["statusCode"], 200)
        ac_after_one = self.store.get_air_conditioner("AC_Bed") or {}
        self.assertIn("0075 0177", ac_after_one.get("ir_pronto_off") or "")

        r_bulk = self._post_follow(
            "action=apply_ir_preset_all&ac_alias=AC_Bed&pair_id=AC_Bed&builtin_preset_profile=lg_presets%3Alg_thinq_short",
            query_params={"tab": "settings", "view": "ir", "ac_alias": "AC_Bed", "pair_id": "AC_Bed"},
        )
        self.assertEqual(r_bulk["statusCode"], 200)
        ac_after_bulk = self.store.get_air_conditioner("AC_Bed") or {}
        self.assertIn("0080 0177", ac_after_bulk.get("ir_pronto_winter") or "")
        self.assertIn("0080 0177", ac_after_bulk.get("ir_pronto_summer") or "")
        self.assertIn("0075 0177", ac_after_bulk.get("ir_pronto_off") or "")

        # 3) update_profile updates existing bound profile without creating a duplicate
        self._post_follow(
            "action=control_params&sub_action=create_profile&device_id=AC_Bed&season_mode=winter&target_temp_c=18.5"
            "&hysteresis_c=0.5&offset_winter=0.0&win_start=21%3A00&win_end=10%3A00&auto_enabled=1&predictive_enabled=1"
            "&new_profile_name=%D0%A1%D0%BF%D0%B0%D0%BB%D1%8C%D0%BD%D1%8F+%D0%B7%D0%B8%D0%BC%D0%B0&new_profile_description=",
            query_params={"tab": "profiles", "device_id": "AC_Bed"},
        )
        profs_before = self.store.list_room_profiles()
        self.assertEqual(len(profs_before), 1)
        pid = profs_before[0]["profile_id"]
        r_upd = self._post_follow(
            f"action=control_params&sub_action=update_profile&target_profile_id={pid}&device_id=AC_Bed&season_mode=winter&target_temp_c=19.5"
            "&hysteresis_c=0.5&offset_winter=0.0&win_start=21%3A00&win_end=10%3A00&auto_enabled=1&predictive_enabled=1",
            query_params={"tab": "profiles", "device_id": "AC_Bed"},
        )
        self.assertEqual(r_upd["statusCode"], 200)
        profs_after = self.store.list_room_profiles()
        self.assertEqual(len(profs_after), 1)
        self.assertEqual(profs_after[0]["target_temp_c"], 19.5)
        self.assertIn("РўР°СЂРіРµС‚: 19.5В°C", profs_after[0]["description"])



    def test_v229_remote_only_filter_strict_validation_and_auto_alias(self) -> None:
        from validator import validate_remote_object

        # 1) validate_remote_object fails on infrared.* and on missing/unavailable remote in HA
        v_inf = validate_remote_object(self.gw, {
            "remote_alias": "infrared.bed_ir",
            "remote_entity": "infrared.bed_ir",
            "temperature_sensor": "sensor.bed_t",
        })
        self.assertFalse(v_inf["ok"])
        self.assertTrue(any("remote.*" in e for e in v_inf["errors"]))

        v_missing = validate_remote_object(self.gw, {
            "remote_alias": "missing_ir",
            "remote_entity": "remote.not_in_ha",
            "temperature_sensor": "sensor.bed_t",
        })
        self.assertFalse(v_missing["ok"])
        self.assertTrue(any("РЅРµ РЅР°Р№РґРµРЅ" in e for e in v_missing["errors"]))

        # 2) Legacy infrared.* remote is shown in #sel-remote-ent with warning and #wrap-remote-ent visible
        self.store.upsert_remote({
            "remote_alias": "infrared.bed_smartir",
            "remote_name": "РџСѓР»СЊС‚ РЎРїР°Р»СЊРЅСЏ",
            "ha_device_id": "ha_bed_1",
            "remote_entity": "infrared.bed_smartir",
            "temperature_sensor": "sensor.bed_t",
        })
        self.store.upsert_air_conditioner({"ac_alias": "AC_Bed2", "ac_name": "РЎРїР°Р»СЊРЅСЏ", "ir_vendor": "LG"})
        self.store.upsert_device({
            "device_id": "AC_Bed2",
            "device_name": "РЎРїР°Р»СЊРЅСЏ",
            "remote_alias": "infrared.bed_smartir",
            "ac_alias": "AC_Bed2",
        })
        r_edit = self._req("GET", "/settings", query_params={"tab": "settings", "pair_id": "AC_Bed2"})
        self.assertEqual(r_edit["statusCode"], 200)
        self.assertIn("РЅРµ РїРѕРґРґРµСЂР¶РёРІР°РµС‚СЃСЏ вЂ” РІС‹Р±РµСЂРёС‚Рµ remote.*", r_edit["body"])
        self.assertIn('id="wrap-remote-ent" style="display:flex;"', r_edit["body"])
        self.assertIn('onchange="onRemoteEntityChanged();"', r_edit["body"])

        # 3) Switching from infrared.* to remote.* auto-updates readonly remote_alias and rebinds pair
        r_save = self._post_follow(
            "action=save_pair&orig_device_id=AC_Bed2&device_id=AC_Bed2"
            "&selected_remote_alias=infrared.bed_smartir&orig_remote_alias=infrared.bed_smartir"
            "&remote_ha_device_id=ha_bed_1&remote_ha_device_name=%D0%9F%D1%83%D0%BB%D1%8C%D1%82+%D0%A1%D0%BF%D0%B0%D0%BB%D1%8C%D0%BD%D1%8F"
            "&remote_alias=infrared.bed_smartir&remote_entity=remote.bed_smartir"
            "&temperature_sensor=sensor.bed_t&humidity_sensor="
            "&selected_ac_alias=AC_Bed2&orig_ac_alias=AC_Bed2&device_name=%D0%A1%D0%BF%D0%B0%D0%BB%D1%8C%D0%BD%D1%8F&ir_device_name=AC_Bed2&ir_vendor=LG",
            query_params={"tab": "settings"},
        )
        self.assertEqual(r_save["statusCode"], 200)
        self.assertIsNone(self.store.get_remote("infrared.bed_smartir"))
        new_rem = self.store.get_remote("bed_smartir")
        self.assertIsNotNone(new_rem)
        self.assertEqual(new_rem["remote_entity"], "remote.bed_smartir")
        self.assertEqual((self.store.get_device_state("AC_Bed2") or {}).get("remote_alias"), "bed_smartir")


    def test_v230_pair_cards_preset_mode_last24h_and_cron_refresh(self) -> None:
        from datetime import datetime, timezone
        from settings_ui import _build_available_intervals

        self.store.upsert_remote({"remote_alias": "rem_cab", "remote_name": "РџСѓР»СЊС‚ РљР°Р±РёРЅРµС‚", "remote_entity": "remote.cab_ir", "temperature_sensor": "sensor.cab_t"})
        self.store.upsert_air_conditioner({"ac_alias": "AC_Cab", "ac_name": "РљРѕРЅРґРёС†РёРѕРЅРµСЂ РљР°Р±РёРЅРµС‚", "ir_vendor": "LG"})
        self.store.upsert_device({
            "device_id": "AC_Cab",
            "device_name": "РљРѕРЅРґРёС†РёРѕРЅРµСЂ РљР°Р±РёРЅРµС‚",
            "remote_alias": "rem_cab",
            "ac_alias": "AC_Cab",
        })

        # 1) Pair list renders cards without aliases, edit/delete buttons, and pair form has no delete_pair button
        r_list = self._req("GET", "/settings", query_params={"tab": "settings"})
        self.assertEqual(r_list["statusCode"], 200)
        self.assertIn('class="pair-item"', r_list["body"])
        self.assertIn("РџСѓР»СЊС‚ РљР°Р±РёРЅРµС‚ вЂ” РљРѕРЅРґРёС†РёРѕРЅРµСЂ РљР°Р±РёРЅРµС‚", r_list["body"])
        self.assertNotIn("(rem_cab) вЂ” РљРѕРЅРґРёС†РёРѕРЅРµСЂ РљР°Р±РёРЅРµС‚ (AC_Cab)", r_list["body"])
        self.assertIn("Р РµРґР°РєС‚РёСЂРѕРІР°С‚СЊ", r_list["body"])
        self.assertIn("confirmDeletePair(", r_list["body"])

        r_edit = self._req("GET", "/settings", query_params={"tab": "settings", "pair_id": "AC_Cab"})
        self.assertEqual(r_edit["statusCode"], 200)
        self.assertNotIn("value=\'delete_pair\'", r_edit["body"])
        self.assertNotIn("РЈРґР°Р»РёС‚СЊ СЌС‚Сѓ РїР°СЂСѓ?", r_edit["body"])

        # 2) Applying IR preset keeps btn_mode as 'preset' (single & bulk)
        self._post_follow(
            "action=apply_ir_preset_button&ac_alias=AC_Cab&pair_id=AC_Cab&cmd_name=on_winter&builtin_preset_select=lg_presets%3Alg_thinq_short%3Aon_winter",
            query_params={"tab": "settings", "view": "ir", "ac_alias": "AC_Cab", "pair_id": "AC_Cab"},
        )
        ac_one = self.store.get_air_conditioner("AC_Cab") or {}
        self.assertEqual(json.loads(ac_one.get("ir_cmd_modes_json") or "{}").get("on_winter"), "preset")

        self._post_follow(
            "action=apply_ir_preset_all&ac_alias=AC_Cab&pair_id=AC_Cab&builtin_preset_profile=lg_presets%3Alg_thinq_short",
            query_params={"tab": "settings", "view": "ir", "ac_alias": "AC_Cab", "pair_id": "AC_Cab"},
        )
        ac_all = self.store.get_air_conditioner("AC_Cab") or {}
        modes_all = json.loads(ac_all.get("ir_cmd_modes_json") or "{}")
        self.assertEqual(modes_all.get("on_winter"), "preset")
        self.assertEqual(modes_all.get("on_summer"), "preset")
        self.assertEqual(modes_all.get("off"), "preset")

        # 3) History tab includes 'last24h' interval and renders it cleanly
        ivs = _build_available_intervals(datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc), datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc), "09:00", "22:00", self.store.get_active_tz())
        self.assertEqual(ivs[0]["key"], "last24h")
        self.assertTrue(ivs[0]["is_rolling"])
        r_hist = self._req("GET", "/settings",
            query_params={"tab": "history", "device_id": "AC_Cab", "interval": "last24h"},
            cron_status={"last_cron_at": "2026-12-22T10:00:00Z", "last_cron_ok": True},
        )
        self.assertEqual(r_hist["statusCode"], 200)
        self.assertIn("РџРѕСЃР»РµРґРЅРёРµ 24 С‡Р°СЃР°", r_hist["body"])
        self.assertIn('data-active-tab="history"', r_hist["body"])
        self.assertIn('data-last-cron-at="2026-12-22T10:00:00Z"', r_hist["body"])


    def test_v231_ha_auth_ingress_oauth_and_report_moved(self) -> None:
        from unittest.mock import patch
        from urllib.parse import parse_qs, urlparse
        import local_auth

        # 1. External IP without cookie -> 302 to HA /auth/authorize on /settings, 401 on /api/v1/*
        r_ext = dispatch_http_request(self.store, self.gw, "GET", "/settings",
            query_params={"tab": "control"},
            headers={"Host": "bridge.example.com", "X-Forwarded-Proto": "https"},
            client_ip="192.168.1.50",
        )
        self.assertEqual(r_ext["statusCode"], 302)
        loc = r_ext["headers"]["Location"]
        self.assertIn("/auth/authorize?", loc)
        qs = parse_qs(urlparse(loc).query)
        self.assertEqual(qs["client_id"][0], "https://bridge.example.com/")
        self.assertEqual(qs["redirect_uri"][0], "https://bridge.example.com/auth/callback")
        state = qs["state"][0]

        r_api_unauth = dispatch_http_request(self.store, self.gw, "GET", "/api/v1/rooms", client_ip="192.168.1.50"
        )
        self.assertEqual(r_api_unauth["statusCode"], 401)

        # 2. Spoofed Ingress headers from external IP -> blocked
        r_spoof = dispatch_http_request(self.store, self.gw, "GET", "/api/v1/rooms",
            headers={"X-Ingress-Path": "/api/hassio_ingress/fake", "X-Remote-User-Id": "admin"},
            client_ip="192.168.1.50",
        )
        self.assertEqual(r_spoof["statusCode"], 401)

        # 3. Trusted Ingress IP (172.30.32.2) with Ingress header -> allowed
        r_ing = dispatch_http_request(self.store, self.gw, "GET", "/api/v1/rooms",
            headers={"X-Ingress-Path": "/api/hassio_ingress/tok123", "X-Remote-User-Id": "u1"},
            client_ip="172.30.32.2",
        )
        self.assertEqual(r_ing["statusCode"], 200)

        # 4. OAuth callback exchanges code and sets HttpOnly cookie
        with patch("runner.exchange_ha_auth_code", return_value=True) as ex_mock:
            r_cb = dispatch_http_request(self.store, self.gw, "GET", "/auth/callback",
                query_params={"code": "ha_code_123", "state": state},
                headers={"Host": "bridge.example.com", "X-Forwarded-Proto": "https"},
                client_ip="192.168.1.50",
            )
            self.assertEqual(r_cb["statusCode"], 302)
            self.assertEqual(r_cb["headers"]["Location"], "/settings?tab=control")
            set_cookie = r_cb["headers"]["Set-Cookie"]
            self.assertIn("HttpOnly", set_cookie)
            ex_mock.assert_called_once()

        cookie_pair = set_cookie.split(";", 1)[0]
        r_authed = dispatch_http_request(self.store, self.gw, "GET", "/api/v1/rooms",
            headers={"Cookie": cookie_pair},
            client_ip="192.168.1.50",
        )
        self.assertEqual(r_authed["statusCode"], 200)

        # 5. Report download button moved from History tab to Settings tab, CSS uses @media (max-width: 768px)
        self.store.upsert_device({"device_id": "d_rep", "device_name": "РљРѕРјРЅР°С‚Р°", "season_mode": "winter", "target_temp_c": 20.0})
        r_hist = self._req("GET", "/settings", query_params={"tab": "history", "device_id": "d_rep"})
        self.assertNotIn("/api/v1/report?download=1", r_hist["body"])
        r_sett = self._req("GET", "/settings", query_params={"tab": "settings"})
        self.assertIn("/api/v1/report?download=1&hours=24", r_sett["body"])
        css_txt = (Path(__file__).resolve().parents[1] / "smart_ic_local_bridge" / "src" / "assets" / "app.css").read_text(encoding="utf-8")
        self.assertIn("@media (max-width: 768px)", css_txt)


    def test_v232_lg_living_long_winter_preset_synthesized(self) -> None:
        from settings_ui import load_builtin_ir_presets_grouped

        grouped = load_builtin_ir_presets_grouped()
        profs = grouped["lg_presets"]["profiles"]
        for pkey in ("lg_thinq_short", "lg_living_long"):
            cmds = profs[pkey]["commands"]
            for cmd in ("on_winter", "on_summer", "off"):
                pronto = str(cmds[cmd]["pronto"] or "").strip()
                self.assertTrue(pronto, f"Empty pronto for {pkey}:{cmd}")
                b64 = resolve_ir_b64(pronto_hex=pronto)
                self.assertTrue(b64.startswith("b64:"), f"Invalid b64 for {pkey}:{cmd}")

        self.store.upsert_air_conditioner({"ac_alias": "lg_living", "ac_name": "Р“РѕСЃС‚РёРЅР°СЏ", "ir_vendor": "LG"})
        r_all = self._post_follow(
            "action=apply_ir_preset_all&ac_alias=lg_living&builtin_preset_profile=lg_presets%3Alg_living_long",
            query_params={"tab": "settings", "view": "ir", "ac_alias": "lg_living"},
        )
        self.assertEqual(r_all["statusCode"], 200)
        self.assertNotIn("РџСЂРѕРїСѓС‰РµРЅС‹", r_all["body"])
        ac = self.store.get_air_conditioner("lg_living")
        self.assertTrue(str(ac["ir_b64_winter"]).startswith("b64:"))
        self.assertTrue(str(ac["ir_b64_summer"]).startswith("b64:"))
        self.assertTrue(str(ac["ir_b64_off"]).startswith("b64:"))


    def test_v232_weather_tab_and_max_off_blocking(self) -> None:
        self.gw.states["remote.w_ir"] = {"entity_id": "remote.w_ir", "state": "on"}
        self.gw.states["sensor.w_room_t"] = {"entity_id": "sensor.w_room_t", "state": "19.5", "attributes": {"device_class": "temperature"}}
        self.gw.states["sensor.outdoor_aqara"] = {
            "entity_id": "sensor.outdoor_aqara",
            "state": "16.5",
            "attributes": {"device_class": "temperature", "friendly_name": "Aqara Street"},
        }
        self.gw.states["weather.forecast_home"] = {
            "entity_id": "weather.forecast_home",
            "state": "partlycloudy",
            "attributes": {
                "temperature": 17.0,
                "humidity": 62,
                "pressure": 1015,
                "pressure_unit": "hPa",
                "wind_speed": 3.4,
                "wind_speed_unit": "Рј/СЃ",
                "friendly_name": "Home Weather",
            },
        }

        self.store.upsert_remote({
            "remote_alias": "rem_w",
            "remote_name": "РџСѓР»СЊС‚",
            "remote_entity": "remote.w_ir",
            "temperature_sensor": "sensor.w_room_t",
        })
        self.store.upsert_air_conditioner({
            "ac_alias": "ac_w",
            "ac_name": "Р“РѕСЃС‚РёРЅР°СЏ",
            "ir_vendor": "LG",
        })
        self.store.upsert_device({
            "device_id": "ac_w",
            "device_name": "Р“РѕСЃС‚РёРЅР°СЏ",
            "remote_alias": "rem_w",
            "ac_alias": "ac_w",
            "season_mode": "winter",
            "target_temp_c": 20.0,
            "assumed_is_on": False,
        })
        rule = {
            **default_ic_regulation_rule("ac_w", "Р“РѕСЃС‚РёРЅР°СЏ"),
            "window_start": "00:00",
            "window_end": "00:00",
            "hysteresis_c": 1.0,
            "max_off_minutes": 60,
        }
        self.store.upsert_regulation_rule(rule)

        # 1. Weather tab nav is after History, has data-pwa-hide="1", disabled fieldset when ignored
        r_w = self._req("GET", "/settings", query_params={"tab": "weather"})
        self.assertEqual(r_w["statusCode"], 200)
        self.assertIn('data-pwa-hide="1" href="/settings?tab=weather', r_w["body"])
        b_w = r_w["body"]
        self.assertLess(b_w.index(">РСЃС‚РѕСЂРёСЏ<"), b_w.index(">РџРѕРіРѕРґР°<"))
        self.assertLess(b_w.index(">РџРѕРіРѕРґР°<"), b_w.index(">РџСЂРѕС„РёР»Рё<"))
        self.assertIn("<h3>РџРѕРіРѕРґР°</h3>", b_w)
        self.assertIn("РСЃС‚РѕС‡РЅРёРє РґР°РЅРЅС‹С…", b_w)
        self.assertIn("РљСЂРёС‚РµСЂРёРё Р±Р»РѕРєРёСЂРѕРІРєРё РїСЂРёРЅСѓРґРёС‚РµР»СЊРЅРѕРіРѕ РІРєР»СЋС‡РµРЅРёСЏ", b_w)
        self.assertIn('id="chk-weather-ignore"', b_w)
        self.assertIn('id="weather-fields-wrap" class="weather-fieldset" disabled', b_w)
        self.assertNotIn("РџСЂРѕРіРЅРѕР· РІ HA", b_w)
        self.assertIn("sensor.outdoor_aqara", b_w)
        self.assertIn("weather.forecast_home", b_w)

        # 2. Save weather.* source with winter_warm_c=15.0, summer_cool_c=22.0
        r_save = self._post_follow(
            "action=save_weather&weather_source=weather&weather_forecast_entity=weather.forecast_home&weather_manual_temp_c=18.0&weather_winter_warm_c=15.0&weather_summer_cool_c=22.0",
            query_params={"tab": "weather"},
        )
        self.assertEqual(r_save["statusCode"], 200)
        self.assertIn("17.0 В°C", r_save["body"])
        self.assertIn("РџРµСЂРµРјРµРЅРЅР°СЏ РѕР±Р»Р°С‡РЅРѕСЃС‚СЊ", r_save["body"])
        self.assertIn("Р’Р»Р°Р¶РЅРѕСЃС‚СЊ: 62%", r_save["body"])
        self.assertIn("Р±Р»РѕРєРёСЂСѓРµС‚СЃСЏ", r_save["body"])
        self.assertNotIn('id="weather-fields-wrap" class="weather-fieldset" disabled', r_save["body"])
        self.assertNotIn("РџСЂРѕРіРЅРѕР· РІ HA", r_save["body"])

        # 2b. Toggle weather_ignore=1 preserves saved entity_id and thresholds
        r_ign = self._post_follow(
            "action=save_weather&weather_ignore=1",
            query_params={"tab": "weather"},
        )
        self.assertEqual(r_ign["statusCode"], 200)
        self.assertIn('id="weather-fields-wrap" class="weather-fieldset" disabled', r_ign["body"])
        cfg_ign = self.store.get_weather_config()
        self.assertEqual(cfg_ign["source"], "none")
        self.assertEqual(cfg_ign["last_source"], "weather")
        self.assertEqual(cfg_ign["entity_id"], "weather.forecast_home")
        self.assertEqual(cfg_ign["winter_warm_c"], 15.0)

        # Re-enable weather.* for subsequent automation checks
        self._post_follow(
            "action=save_weather&weather_source=weather&weather_forecast_entity=weather.forecast_home&weather_manual_temp_c=18.0&weather_winter_warm_c=15.0&weather_summer_cool_c=22.0",
            query_params={"tab": "weather"},
        )

        # 3. Winter: outdoor 17.0 >= 15.0 -> max_off blocked
        now_utc = datetime.now(timezone.utc)
        self.store.upsert_control_state("ac_w", {
            "fsm_state": "IDLE_OFF",
            "window_reset_at": (now_utc - timedelta(minutes=90)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "last_reason": "in_deadband",
        })
        self.gw.calls.clear()
        cron_res = run_cron_cycle(self.store, self.gw, now_utc=now_utc)
        self.assertEqual(cron_res["results"][0]["reason"], "max_off_blocked_weather")
        self.assertEqual(len(self.gw.calls), 0)

        # 4. If weather entity becomes unavailable -> fail-open, max_off fires normally
        self.gw.states["weather.forecast_home"]["state"] = "unavailable"
        cron_res2 = run_cron_cycle(self.store, self.gw, now_utc=now_utc + timedelta(minutes=5))
        self.assertEqual(cron_res2["results"][0]["reason"], "max_off_keepalive_on")
        self.assertEqual(len(self.gw.calls), 1)

        # 5. Summer + manual source: outdoor 19.0 <= 22.0 -> max_off blocked; 25.0 -> max_off fires
        self.store.upsert_device({"device_id": "ac_w", "season_mode": "summer", "target_temp_c": 24.0, "assumed_is_on": False})
        self.gw.states["sensor.w_room_t"]["state"] = "24.5"
        self.store.upsert_control_state("ac_w", {
            "fsm_state": "IDLE_OFF",
            "window_reset_at": (now_utc - timedelta(minutes=90)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "last_reason": "in_deadband",
        })
        self.store.set_weather_config({
            "source": "manual",
            "entity_id": "",
            "manual_temp_c": 19.0,
            "winter_warm_c": 15.0,
            "summer_cool_c": 22.0,
        })
        self.gw.calls.clear()
        cron_res3 = run_cron_cycle(self.store, self.gw, now_utc=now_utc)
        self.assertEqual(cron_res3["results"][0]["reason"], "max_off_blocked_weather")
        self.assertEqual(len(self.gw.calls), 0)

        self.store.set_weather_config({
            "source": "manual",
            "entity_id": "",
            "manual_temp_c": 25.0,
            "winter_warm_c": 15.0,
            "summer_cool_c": 22.0,
        })
        cron_res4 = run_cron_cycle(self.store, self.gw, now_utc=now_utc + timedelta(minutes=5))
        self.assertEqual(cron_res4["results"][0]["reason"], "max_off_keepalive_on")
        self.assertEqual(len(self.gw.calls), 1)

        # 6. Backup and restore preserves weather settings
        bkp = self.store.export_all_settings_backup()
        self.store.set_weather_config({"source": "none", "entity_id": "", "manual_temp_c": 10.0, "winter_warm_c": 10.0, "summer_cool_c": 20.0})
        self.store.import_all_settings_backup(bkp)
        restored = self.store.get_weather_config()
        self.assertEqual(restored["source"], "manual")
        self.assertEqual(restored["manual_temp_c"], 25.0)


    def test_v234_weather_safety_compressor_blocking(self) -> None:
        self.gw.states["remote.ws_ir"] = {"entity_id": "remote.ws_ir", "state": "on"}
        self.gw.states["sensor.ws_room_t"] = {"entity_id": "sensor.ws_room_t", "state": "17.0", "attributes": {"device_class": "temperature"}}
        self.gw.states["sensor.ws_out_t"] = {
            "entity_id": "sensor.ws_out_t",
            "state": "-16.0",
            "attributes": {"device_class": "temperature", "friendly_name": "Outdoor"},
        }
        self.store.upsert_remote({
            "remote_alias": "rem_ws",
            "remote_name": "РџСѓР»СЊС‚",
            "remote_entity": "remote.ws_ir",
            "temperature_sensor": "sensor.ws_room_t",
        })
        self.store.upsert_air_conditioner({"ac_alias": "ac_ws", "ac_name": "РЎРїР°Р»СЊРЅСЏ", "ir_vendor": "LG"})
        self.store.upsert_device({
            "device_id": "ac_ws",
            "device_name": "РЎРїР°Р»СЊРЅСЏ",
            "remote_alias": "rem_ws",
            "ac_alias": "ac_ws",
            "season_mode": "winter",
            "target_temp_c": 21.0,
            "assumed_is_on": False,
        })
        self.store.upsert_regulation_rule({
            **default_ic_regulation_rule("ac_ws", "РЎРїР°Р»СЊРЅСЏ"),
            "window_start": "00:00",
            "window_end": "00:00",
            "hysteresis_c": 1.0,
            "max_off_minutes": 60,
        })

        # 1. UI renders Safety section and POST saves safety settings
        r_get = self._req("GET", "/settings", query_params={"tab": "weather"})
        self.assertEqual(r_get["statusCode"], 200)
        self.assertIn("Р‘РµР·РѕРїР°СЃРЅРѕСЃС‚СЊ", r_get["body"])
        self.assertIn("chk-weather-safety", r_get["body"])
        self.assertIn("weather_safety_hyst_c", r_get["body"])

        r_post = self._post_follow(
            "action=save_weather&weather_source=sensor&weather_sensor_entity=sensor.ws_out_t"
            "&weather_winter_warm_c=15.0&weather_summer_cool_c=22.0"
            "&weather_safety_enabled=1&weather_safety_min_temp_c=-15.0&weather_safety_max_temp_c=43.0&weather_safety_hyst_c=2.0",
            query_params={"tab": "weather"},
        )
        self.assertEqual(r_post["statusCode"], 200)
        self.assertIn("РїСѓСЃРєРё РєРѕРјРїСЂРµСЃСЃРѕСЂР°", r_post["body"])
        self.assertIn("Р·Р°Р±Р»РѕРєРёСЂРѕРІР°РЅС‹", r_post["body"])

        # 2. Outdoor -16.0 <= -15.0 -> relay ON blocked
        now_utc = datetime.now(timezone.utc)
        self.gw.calls.clear()
        res1 = run_cron_cycle(self.store, self.gw, now_utc=now_utc)
        self.assertEqual(res1["results"][0]["reason"], "compressor_blocked_weather")
        self.assertEqual(len(self.gw.calls), 0)

        # 3. Hysteresis 2.0 C: -14.0 is still blocked (> -15.0, < -13.0)
        self.gw.states["sensor.ws_out_t"]["state"] = "-14.0"
        res2 = run_cron_cycle(self.store, self.gw, now_utc=now_utc + timedelta(minutes=5))
        self.assertEqual(res2["results"][0]["reason"], "compressor_blocked_weather")
        self.assertEqual(len(self.gw.calls), 0)

        # 4. Outdoor -12.5 >= -13.0 -> unblocked, relay ON fires
        self.gw.states["sensor.ws_out_t"]["state"] = "-12.5"
        res3 = run_cron_cycle(self.store, self.gw, now_utc=now_utc + timedelta(minutes=10))
        self.assertEqual(res3["results"][0]["reason"], "relay_winter_on")
        self.assertEqual(len(self.gw.calls), 1)

        # 5. Already running compressor (assumed_is_on=True) is NOT force-stopped when outdoor drops to -18.0
        self.gw.states["sensor.ws_room_t"]["state"] = "21.0"
        self.gw.states["sensor.ws_out_t"]["state"] = "-18.0"
        self.gw.calls.clear()
        res4 = run_cron_cycle(self.store, self.gw, now_utc=now_utc + timedelta(minutes=30))
        self.assertEqual(res4["results"][0]["reason"], "in_deadband")
        self.assertEqual(len(self.gw.calls), 0)

        # 6. Global across seasons: summer +44.0 >= 43.0 blocks relay ON; unavailable -> fail-open
        self.store.upsert_device({"device_id": "ac_ws", "season_mode": "summer", "target_temp_c": 23.0, "assumed_is_on": False})
        self.store.upsert_control_state("ac_ws", {"fsm_state": "IDLE_OFF", "hold_until": None, "last_reason": "in_deadband"})
        self.gw.states["sensor.ws_room_t"]["state"] = "25.0"
        self.gw.states["sensor.ws_out_t"]["state"] = "44.0"
        res5 = run_cron_cycle(self.store, self.gw, now_utc=now_utc + timedelta(minutes=35))
        self.assertEqual(res5["results"][0]["reason"], "compressor_blocked_weather")
        self.assertEqual(len(self.gw.calls), 0)

        self.gw.states["sensor.ws_out_t"]["state"] = "unavailable"
        res6 = run_cron_cycle(self.store, self.gw, now_utc=now_utc + timedelta(minutes=40))
        self.assertEqual(res6["results"][0]["reason"], "relay_summer_on")
        self.assertEqual(len(self.gw.calls), 1)


    def test_v234_season_section_badge_and_sensor_filter(self) -> None:
        self.gw.states["sensor.outdoor_ok"] = {
            "entity_id": "sensor.outdoor_ok",
            "state": "12.0",
            "attributes": {"device_class": "temperature", "unit_of_measurement": "В°C", "friendly_name": "Outdoor OK"},
        }
        self.gw.states["sensor.cpu_temperature"] = {
            "entity_id": "sensor.cpu_temperature",
            "state": "55.0",
            "attributes": {"device_class": "temperature", "unit_of_measurement": "В°C"},
        }
        self.gw.states["sensor.diag_temp"] = {
            "entity_id": "sensor.diag_temp",
            "state": "40.0",
            "attributes": {"device_class": "temperature", "unit_of_measurement": "В°C", "entity_category": "diagnostic"},
        }
        self.gw.states["sensor.bad_unit_temperature"] = {
            "entity_id": "sensor.bad_unit_temperature",
            "state": "15.0",
            "attributes": {"device_class": "temperature", "unit_of_measurement": "%"},
        }
        self.gw.states["sensor.prana_inside_temperature"] = {
            "entity_id": "sensor.prana_inside_temperature",
            "state": "22.0",
            "attributes": {"device_class": "temperature", "unit_of_measurement": "В°C"},
        }
        self.store.upsert_remote({
            "remote_alias": "rem_s",
            "remote_name": "РџСѓР»СЊС‚",
            "remote_entity": "remote.s_ir",
            "temperature_sensor": "sensor.outdoor_ok",
        })
        self.store.upsert_air_conditioner({"ac_alias": "ac_s", "ac_name": "РљР°Р±РёРЅРµС‚", "ir_vendor": "LG"})
        self.store.upsert_device({
            "device_id": "ac_s",
            "device_name": "РљР°Р±РёРЅРµС‚",
            "remote_alias": "rem_s",
            "ac_alias": "ac_s",
            "season_mode": "winter",
            "target_temp_c": 22.0,
        })

        # 1. Sensor filter in weather tab
        r_w = self._req("GET", "/settings", query_params={"tab": "weather"})
        self.assertEqual(r_w["statusCode"], 200)
        self.assertIn("sensor.outdoor_ok", r_w["body"])
        self.assertNotIn("sensor.cpu_temperature", r_w["body"])
        self.assertNotIn("sensor.diag_temp", r_w["body"])
        self.assertNotIn("sensor.bad_unit_temperature", r_w["body"])
        self.assertNotIn("sensor.prana_inside_temperature", r_w["body"])

        # 2. Control badge shows "РЎРµР·РѕРЅ: РЅРµ Р·Р°РґР°РЅ" initially, Settings has "РЎРµР·РѕРЅ"
        r_c0 = self._req("GET", "/settings", query_params={"tab": "control", "device_id": "ac_s"})
        self.assertIn("РЎРµР·РѕРЅ: РЅРµ Р·Р°РґР°РЅ", r_c0["body"])
        r_set = self._req("GET", "/settings", query_params={"tab": "settings"})
        self.assertIn("<h3>РЎРµР·РѕРЅ</h3>", r_set["body"])

        # 3. Save full-year winter range -> Control badge shows "РЎРµР·РѕРЅ: Р—РёРјР°"
        r_save = self._post_follow(
            "action=save_season_dates&winter_start=1&winter_end=12&summer_start=&summer_end=",
            query_params={"tab": "settings"},
        )
        self.assertEqual(r_save["statusCode"], 200)
        r_c1 = self._req("GET", "/settings", query_params={"tab": "control", "device_id": "ac_s"})
        self.assertIn("РЎРµР·РѕРЅ: Р—РёРјР°", r_c1["body"])

if __name__ == "__main__":
    unittest.main()
# BUILD_END: bld-20261224T1150Z-9e3c4a7b | tests/test_smoke.py | update migration test for SCHEMA_VERSION=4
