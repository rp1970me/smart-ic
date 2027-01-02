# FILE_BUILD: bld-20270102T1022Z-5c7e1a9d | tests/test_smoke.py
import json
import re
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
        return {"ir_remotes": [], "climate_sensors": [], "areas": []}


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
        res = self._req(
            "POST",
            "/settings",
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
        self.assertEqual(dev["device_name"], "Спальня")
        self.assertEqual(dev["target_temp_c"], 23.5)
        self.assertNotIn("cloud_ir_hub_id", dev)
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


    def test_v257_controller_pair_code_and_cidr_flash_messages(self) -> None:
        import urllib.parse

        res_gen = self._req(
            "POST",
            "/settings",
            query_params={"tab": "settings", "section": "system"},
            headers=self._auth_headers(),
            body_text="action=gen_pair_code",
        )
        self.assertEqual(res_gen["statusCode"], 302)
        loc_gen = res_gen["headers"]["Location"]
        q_gen = urllib.parse.parse_qs(urllib.parse.urlparse(loc_gen).query)
        self.assertIn("pair_code", q_gen)
        pair_code_v = q_gen["pair_code"][0]

        page_gen = self._req(
            "GET",
            "/settings",
            query_params={"tab": "settings", "section": "system", "pair_code": pair_code_v},
            headers=self._auth_headers(),
        )
        self.assertEqual(page_gen["statusCode"], 200)
        self.assertIn('id="pairCodeModal"', page_gen["body"])
        self.assertIn(pair_code_v, page_gen["body"])
        self.assertIn("Скопировать", page_gen["body"])

        res_rev = self._req(
            "POST",
            "/settings",
            query_params={"tab": "settings", "section": "system"},
            headers=self._auth_headers(),
            body_text="action=revoke_controller&kid=missing_kid",
        )
        self.assertEqual(res_rev["statusCode"], 302)
        q_rev = urllib.parse.parse_qs(urllib.parse.urlparse(res_rev["headers"]["Location"]).query)
        self.assertEqual(q_rev.get("lvl"), ["err"])
        self.assertIn("не найден", q_rev.get("msg", [""])[0])

        self.store.upsert_trusted_controller(kid="kid-v257", pubkey_b64="pub-b64", allowed_cidrs=[{"cidr": "172.18.0.0/16", "enabled": True}], label="Test")
        res_bad_cidr = self._req(
            "POST",
            "/settings",
            query_params={"tab": "settings", "section": "system"},
            headers=self._auth_headers(),
            body_text="action=save_controller_cidrs&kid=kid-v257&new_cidr=bad_cidr",
        )
        self.assertEqual(res_bad_cidr["statusCode"], 302)
        q_bad = urllib.parse.parse_qs(urllib.parse.urlparse(res_bad_cidr["headers"]["Location"]).query)
        self.assertEqual(q_bad.get("lvl"), ["err"])
        self.assertIn("Некорректный CIDR", q_bad.get("msg", [""])[0])


    def test_v260_controller_can_download_report(self) -> None:
        import base64
        import time as _t
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        import local_storage

        def _b64u(raw: bytes) -> str:
            return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

        priv = Ed25519PrivateKey.generate()
        pub_raw = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        code, _ = self.store.create_pair_code(ttl_sec=120)
        p_res = self._req(
            "POST",
            "/api/v1/auth/pair",
            body_text=json.dumps({"code": code, "kid": "sa-ic-rep", "pubkey_b64": _b64u(pub_raw), "allowed_cidrs": []}),
            client_ip="172.19.0.1",
        )
        self.assertEqual(p_res["statusCode"], 200)
        inst_uuid = json.loads(p_res["body"])["instance_uuid"]
        now_i = int(_t.time())
        hb = _b64u(json.dumps({"alg": "EdDSA", "typ": "JWT", "kid": "sa-ic-rep"}).encode("utf-8"))
        pb = _b64u(json.dumps({"iat": now_i, "exp": now_i + 60, "aud": inst_uuid, "jti": "jti-ic-rep-1"}).encode("utf-8"))
        tok = f"{hb}.{pb}.{_b64u(priv.sign(f'{hb}.{pb}'.encode('ascii')))}"

        rep = self._req(
            "GET",
            "/api/v1/report",
            query_params={"download": "1", "hours": "24"},
            headers={"Authorization": f"Bearer {tok}"},
            client_ip="172.19.0.1",
        )
        self.assertEqual(rep["statusCode"], 200)
        self.assertIn("text/markdown", rep["headers"].get("Content-Type", ""))
        self.assertIn("attachment; filename=", rep["headers"].get("Content-Disposition", ""))
        self.assertIn("Smart-IC Local Bridge", rep["body"])

    def test_validator_and_http_onboarding(self) -> None:
        r_health = self._req("GET", "/health")
        self.assertEqual(r_health["statusCode"], 200)
        r_empty = self._req("GET", "/settings")
        self.assertIn('<div class="modal-backdrop">', r_empty["body"])
        self.assertIn("Быстрый старт", r_empty["body"])
        self.assertTrue((Path(__file__).resolve().parent.parent / "smart_ic_local_bridge" / "src" / "assets" / "onboarding.html").exists())
        self.assertIn("ОК", r_empty["body"])
        self.assertNotIn("уставк", r_empty["body"].lower())

        r_dismiss = self._req("POST", "/settings", query_params={"tab": "settings"}, body_text="action=dismiss_onboarding"
        )
        self.assertEqual(r_dismiss["statusCode"], 302)
        r_clean = self._req("GET", "/settings", query_params={"tab": "settings"})
        self.assertNotIn('<div class="modal-backdrop">', r_clean["body"])
        self.assertIn("Умные кондиционеры", r_clean["body"])
        self.assertIn("Выгрузить все настройки", r_clean["body"])

        r_new = self._req("GET", "/settings", query_params={"tab": "settings", "pair_id": "__new__"})
        self.assertNotIn("Текущий состав пары", r_new["body"])
        self.assertIn('id="smart-ac-summary"', r_new["body"])
        self.assertIn("Пульт управления", r_new["body"])
        self.assertIn("Кондиционер", r_new["body"])
        self.assertNotIn("remote-obj-box", r_new["body"])
        r_rem_new = self._req("GET", "/settings", query_params={"tab": "settings", "section": "remotes", "remote_alias": "__new__"})
        self.assertIn("Пульт и датчики", r_rem_new["body"])
        self.assertIn("Авто / пульт", r_rem_new["body"])
        self.assertNotIn("(slug)", r_rem_new["body"])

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

        backup_res = self._req("GET", "/api/v1/profiles/backup", query_params={"download": "1"})
        self.assertEqual(backup_res["statusCode"], 200)
        self.assertIn("bed_winter", backup_res["body"])

        self.store.upsert_device({"device_id": "cab", "device_name": "Кабинет", "ir_device_name": "lg_cab", "ir_vendor": "LG"})
        self.store.upsert_device({"device_id": "bed", "device_name": "Спальня", "ir_device_name": "lg_bed", "ir_vendor": "LG"})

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
        self.assertIn("Сохранить все профили в файл", r_prof["body"])
        self.assertIn("Восстановить все профили из файла", r_prof["body"])
        self.assertIn("Создать профиль", r_prof["body"])
        self.assertNotIn("уставк", r_prof["body"].lower())

        r_ren = self._post_follow(
            "action=profile_rename&device_id=cab&profile_id=bed_winter&new_profile_name=%D0%9D%D0%BE%D0%B2%D0%BE%D0%B5+%D0%B8%D0%BC%D1%8F",
            query_params={"tab": "profiles", "device_id": "cab"},
        )
        self.assertEqual(r_ren["statusCode"], 200)
        self.assertEqual(self.store.get_room_profile("bed_winter")["profile_name"], "Новое имя")

        r_del = self._post_follow(
            "action=profile_delete&device_id=cab&profile_id=bed_winter",
            query_params={"tab": "profiles", "device_id": "cab"},
        )
        self.assertEqual(r_del["statusCode"], 200)
        self.assertIsNone(self.store.get_room_profile("bed_winter"))


    def test_pair_alias_key_and_detail_ui_and_profiles_badge(self) -> None:
        self._post_follow(
            "action=save_remote&section=remotes&remote_ha_device_name=SmartIR+Cab&remote_alias=cab_ir&remote_entity=remote.cab&temperature_sensor=sensor.cab_t",
            query_params={"tab": "settings", "section": "remotes"},
        )
        self._post_follow(
            "action=save_ac&section=acs&device_name=%D0%9A%D0%B0%D0%B1%D0%B8%D0%BD%D0%B5%D1%82&ir_device_name=lg_cab&ir_vendor=LG",
            query_params={"tab": "settings", "section": "acs"},
        )
        r_save = self._post_follow(
            "action=save_pair&selected_remote_alias=cab_ir&selected_ac_alias=lg_cab",
            query_params={"tab": "settings", "section": "smart_acs"},
        )
        self.assertEqual(r_save["statusCode"], 200)
        dev = self.store.get_device_state("lg_cab")
        self.assertIsNotNone(dev)
        self.assertEqual(dev["remote_alias"], "cab_ir")
        self.assertIn("SmartIR Cab — Кабинет", r_save["body"])

        # Rename AC alias via standalone AC section and re-link
        self._post_follow(
            "action=save_ac&section=acs&orig_ac_alias=lg_cab&device_name=%D0%9A%D0%B0%D0%B1%D0%B8%D0%BD%D0%B5%D1%82&ir_device_name=lg_cabinet&ir_vendor=LG",
            query_params={"tab": "settings", "section": "acs"},
        )
        self.assertIsNone(self.store.get_device_state("lg_cab"))
        self.assertIsNotNone(self.store.get_device_state("lg_cabinet"))

        r_ir = self._req("GET", "/settings", query_params={"tab": "settings", "view": "ir", "device_id": "lg_cabinet"}
        )
        self.assertEqual(r_ir["statusCode"], 200)
        self.assertIn("Команда: Обогрев (зима) (on_winter)", r_ir["body"])
        self.assertIn("Клонировать", r_ir["body"])

        r_pair_open = self._req("GET", "/settings", query_params={"tab": "settings", "pair_id": "lg_cabinet"}
        )
        self.assertEqual(r_pair_open["statusCode"], 200)
        self.assertIn("smart-ac-summary", r_pair_open["body"])
        self.assertNotIn("obj-actions", r_pair_open["body"])
        self.assertIn("rem-status-dot", r_pair_open["body"])
        self.assertNotIn("icon-btn", r_pair_open["body"])
        self.assertNotIn("id=\"remote-obj-box\"", r_pair_open["body"])
        self.assertNotIn("id=\"ac-obj-box\"", r_pair_open["body"])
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
            query_params={"tab": "settings", "section": "remotes"},
            body_text="action=validate_remote&section=remotes&orig_remote_alias=smartir_guest&remote_alias=smartir_guest&remote_entity=remote.smartir_guest&temperature_sensor=sensor.guest_t&humidity_sensor=sensor.guest_h",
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
        self.assertIn("Пульт Гостевая — Гостевая", r_pair["body"])
        self.assertNotIn("Пульт Гостевая (smartir_guest)", r_pair["body"])

        # Cannot delete remote or AC while in pair
        ok_r, _ = self.store.delete_remote("smartir_guest")
        ok_a, _ = self.store.delete_air_conditioner("lg_guest")
        self.assertFalse(ok_r)
        self.assertFalse(ok_a)

        # Check read-only summary on smart_ac form (no nested remote/ac edit boxes)
        r_edit = self._req("GET", "/settings", query_params={"tab": "settings", "pair_id": "lg_guest"})
        self.assertEqual(r_edit["statusCode"], 200)
        self.assertIn('id="smart-ac-summary"', r_edit["body"])
        self.assertIn("Пульт управления", r_edit["body"])
        self.assertNotIn("remote-obj-box", r_edit["body"])
        self.assertNotIn("ac-obj-box", r_edit["body"])
        self.assertIn('class="breadcrumbs"', r_edit["body"])
        self.assertIn("<h3>Умный кондиционер: Пульт Гостевая — Гостевая</h3>", r_edit["body"])
        self.assertNotIn("К списку пар", r_edit["body"])

        r_ir_bc = self._req("GET", "/settings", query_params={"tab": "settings", "view": "ir", "ac_alias": "lg_guest", "pair_id": "lg_guest"})
        self.assertEqual(r_ir_bc["statusCode"], 200)
        self.assertIn('class="breadcrumbs"', r_ir_bc["body"])
        self.assertIn("ИК-коды:", r_ir_bc["body"])
        self.assertNotIn("Назад к паре", r_ir_bc["body"])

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
        from local_auth import is_request_authenticated
        self.assertTrue(is_request_authenticated(self._auth_headers()))

        # Empty device_id guards on manual_control / control_params / control_apply_profile
        for act in ("manual_control", "control_params", "control_apply_profile"):
            r_empty = self._post_follow(
                f"action={act}&device_id=",
                query_params={"tab": "control"},
            )
            self.assertEqual(r_empty["statusCode"], 200)
            self.assertIn("Выберите или создайте пару", r_empty["body"])

        # Create remote & AC, then try to overwrite via "new" (empty orig_*_alias)
        self.store.upsert_remote({"remote_alias": "rem_a", "remote_name": "Original Remote", "remote_entity": "remote.a"})
        r_dup_rem = self._req("POST", "/settings",
            query_params={"tab": "settings"},
            body_text="action=save_remote&orig_remote_alias=&remote_alias=rem_a&remote_ha_device_name=Hacked&remote_entity=remote.a",
        )
        self.assertEqual(r_dup_rem["statusCode"], 200)
        self.assertIn("уже существует", r_dup_rem["body"])
        self.assertEqual(self.store.get_remote("rem_a")["remote_name"], "Original Remote")

        self.store.upsert_air_conditioner({"ac_alias": "ac_a", "ac_name": "Original AC", "ir_vendor": "LG"})
        r_dup_ac = self._req("POST", "/settings",
            query_params={"tab": "settings"},
            body_text="action=save_ac&orig_ac_alias=&ir_device_name=ac_a&device_name=Hacked+AC&ir_vendor=Samsung",
        )
        self.assertEqual(r_dup_ac["statusCode"], 200)
        self.assertIn("уже существует", r_dup_ac["body"])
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
            "remote_name": "Пульт Гостиная",
            "remote_entity": "remote.living",
            "temperature_sensor": "sensor.living_t",
        })
        self.store.upsert_air_conditioner({"ac_alias": "lg_living", "ac_name": "Гостиная", "ir_vendor": "LG"})
        self.store.upsert_device({
            "device_id": "lg_living",
            "device_name": "Гостиная",
            "ac_alias": "lg_living",
            "ir_device_name": "lg_living",
            "remote_alias": "rem_living",
            "remote_ha_device_name": "Пульт Гостиная",
            "entity_mapping": {"remote_entity": "remote.living", "temperature_sensor": "sensor.living_t"},
            "assumed_is_on": True,
        })
        self.store.upsert_regulation_rule({"device_id": "lg_living", "window_start": "22:00", "window_end": "10:00"})
        now = datetime.now(timezone.utc)
        self.store.write_telemetry_point_if_needed(
            device_id="lg_living", device_name="Гостиная", raw_temp_c=22.5, t_eff=22.5,
            humidity_pct=45.0, assumed_is_on=True, fsm_state="ACTIVE_ON", season_mode="winter",
            slope_c_h=0.2, status="ok", now_utc=now,
        )

        # 1. tab=params redirects/renders profiles, no params tab in nav
        r_par = self._req("GET", "/settings", query_params={"tab": "params", "device_id": "lg_living"})
        self.assertEqual(r_par["statusCode"], 200)
        self.assertNotIn("tab=params", r_par["body"])
        self.assertIn("Профили", r_par["body"])

        # 2. Control tab PWA layout & control_modes
        r_ctrl = self._req("GET", "/settings", query_params={"tab": "control", "device_id": "lg_living"})
        self.assertEqual(r_ctrl["statusCode"], 200)
        self.assertIn("btn-grid", r_ctrl["body"])
        self.assertIn("Режим:", r_ctrl["body"])
        self.assertIn("Цель, °C:", r_ctrl["body"])
        self.assertIn("histZoomOverlay", r_ctrl["body"])
        self.assertIn('data-pwa-hide="1" href="/settings?tab=settings', r_ctrl["body"])

        self.assertIn("Сохранить</button>", r_ctrl["body"])
        self.assertNotIn("Применить</button>", r_ctrl["body"])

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
        self.assertIn("Интервал (окно):", r_hist["body"])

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

        # 7. Renaming AC alias via save_ac inside pair editor keeps pair_id synced (no 'Пара не найдена')
        r_ren_ac = self._post_follow(
            "action=save_ac&orig_device_id=lg_living&orig_ac_alias=lg_living&ir_device_name=lg_hall&device_name=%D0%93%D0%BE%D1%81%D1%82%D0%B8%D0%BD%D0%B0%D1%8F&ir_vendor=LG",
            query_params={"tab": "settings"},
        )
        self.assertEqual(r_ren_ac["statusCode"], 200)
        self.assertNotIn("Пара не найдена", r_ren_ac["body"])
        self.assertIn("lg_hall", r_ren_ac["body"])



    def test_v209_narrow_layout_short_selector_and_3state_dots(self) -> None:
        from settings_ui import _compute_ac_dot_status, _compute_remote_dot_status

        self.gw.states["infrared.bed_ir"] = {"entity_id": "infrared.bed_ir", "state": "unknown"}
        self.gw.states["remote.bed_ir"] = {"entity_id": "remote.bed_ir", "state": "on"}
        self.gw.states["sensor.bed_t"] = {"entity_id": "sensor.bed_t", "state": "20.1"}

        self.store.upsert_remote({
            "remote_alias": "rem_bed",
            "remote_name": "Пульт Спальня",
            "remote_entity": "infrared.bed_ir",
            "temperature_sensor": "sensor.bed_t",
        })
        self.store.upsert_air_conditioner({"ac_alias": "lg_bed", "ac_name": "Спальня", "ir_vendor": "LG"})
        self.store.upsert_device({
            "device_id": "lg_bed",
            "device_name": "Спальня",
            "ac_alias": "lg_bed",
            "ir_device_name": "lg_bed",
            "remote_alias": "rem_bed",
            "remote_ha_device_name": "Пульт Спальня",
            "entity_mapping": {"remote_entity": "infrared.bed_ir", "temperature_sensor": "sensor.bed_t"},
        })

        # 1. Narrow wrap on control & history, standard wrap on profiles & settings
        r_ctrl = self._req("GET", "/settings", query_params={"tab": "control", "device_id": "lg_bed"})
        self.assertEqual(r_ctrl["statusCode"], 200)
        self.assertIn("wrap wrap-narrow", r_ctrl["body"])
        self.assertIn("grid2-ctrl", r_ctrl["body"])
        self.assertIn(">Пульт Спальня — Спальня</option>", r_ctrl["body"])
        self.assertNotIn("Пульт Спальня (rem_bed) — Спальня (lg_bed)", r_ctrl["body"])

        r_hist = self._req("GET", "/settings", query_params={"tab": "history", "device_id": "lg_bed"})
        self.assertEqual(r_hist["statusCode"], 200)
        self.assertIn("wrap wrap-narrow", r_hist["body"])

        r_prof = self._req("GET", "/settings", query_params={"tab": "profiles", "device_id": "lg_bed"})
        self.assertEqual(r_prof["statusCode"], 200)
        self.assertNotIn("wrap wrap-narrow", r_prof["body"])
        self.assertIn(">Пульт Спальня — Спальня</option>", r_prof["body"])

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

        # 5. Pair editor renders smart-ac status dots
        r_pair = self._req("GET", "/settings", query_params={"tab": "settings", "pair_id": "lg_bed"})
        self.assertEqual(r_pair["statusCode"], 200)
        self.assertIn("smart-ac-ac-dot", r_pair["body"])
        self.assertIn("smart-ac-rem-dot", r_pair["body"])


    def test_v210_ui_fixes_backup_desc_dirty_guard_and_tabs(self) -> None:
        from runner import dispatch_http_request
        self.store.upsert_remote({"remote_alias": "rem_bed", "remote_name": "Пульт Спальня", "remote_entity": "remote.bed_ir", "temperature_sensor": "sensor.bed_t"})
        self.store.upsert_air_conditioner({"ac_alias": "lg_bed", "ac_name": "Спальня", "ir_vendor": "LG"})
        self.store.upsert_device({"device_id": "lg_bed", "device_name": "Спальня", "remote_alias": "rem_bed", "ac_alias": "lg_bed", "remote_entity": "remote.bed_ir", "temperature_sensor": "sensor.bed_t", "season_mode": "winter", "target_temp_c": 20.0})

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
        # Tab order: Управление -> История -> Профили -> Настройки
        i_ctrl = b_ctrl.index(">Управление</a>")
        i_hist = b_ctrl.index(">История</a>")
        i_sett = b_ctrl.index(">Настройки</a>")
        self.assertTrue(i_ctrl < i_hist < i_sett)
        self.assertNotIn(">Профили</a>", b_ctrl)

        # 2. Profiles tab: edit description icon & POST action
        self.store.upsert_room_profile("prof1", "Ночь", {"target_temp_c": 20.0, "description": "Старое"})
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
        self.assertEqual(self.store.get_room_profile("prof1")["params"]["description"], "Новое описание")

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
        self.store.upsert_room_profile("extra_prof", "Лишний", {"target_temp_c": 25.0})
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
                'living_ac', 'Гостиная', 'ha_rem_1', 'Пульт Гостиная',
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
            for c in ("device_id", "device_name", "remote_alias", "ac_alias", "assumed_is_on", "season_mode", "target_temp_c"):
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

        self.store.upsert_remote({"remote_alias": "rem_bed", "remote_name": "Пульт Спальня", "remote_entity": "remote.bed_ir", "temperature_sensor": "sensor.bed_t"})
        self.store.upsert_air_conditioner({"ac_alias": "lg_bed", "ac_name": "Спальня", "ir_vendor": "LG"})
        self.store.upsert_device({"device_id": "lg_bed", "device_name": "Спальня", "remote_alias": "rem_bed", "ac_alias": "lg_bed", "remote_entity": "remote.bed_ir", "temperature_sensor": "sensor.bed_t", "season_mode": "winter", "target_temp_c": 20.0})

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
        fn_rem = js_body.split("function onSmartAcRemoteChange()", 1)[1].split("function onSmartAcAcChange()", 1)[0]
        fn_ac = js_body.split("function onSmartAcAcChange()", 1)[1].split("function onRemoteDeviceChanged()", 1)[0]
        self.assertNotIn("smart-ac-ac-dot", fn_rem)
        self.assertIn("smart-ac-ac-dot", fn_ac)
        self.assertIn("dot.className = 'rem-status-dot st-' + (saved._dot_cls || 'off');", fn_ac)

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

        self.assertEqual(SCHEMA_VERSION, 7)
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
            INSERT INTO ic_remotes VALUES ('rem_liv', 'Пульт Гостиная', 'ha_r1', 'remote.living_ir', 'ha_s1', 'Датчик', 'sensor.living_t', 'sensor.living_h', '2026-12-22T00:00:00Z');
            INSERT INTO ic_air_conditioners VALUES ('ac_liv', 'Гостиная', 'LG', '0000 006D', '', '', '', '', '', '{}', '{}', '2026-12-22T00:00:00Z');
            INSERT INTO ic_devices (
                device_id, device_name, remote_alias, ac_alias, assumed_is_on, season_mode, target_temp_c, updated_at
            ) VALUES ('ac_liv', 'Гостиная', 'rem_liv', 'ac_liv', 1, 'winter', 20.0, '2026-12-22T00:00:00Z');
            PRAGMA user_version = 1;
            """
        )
        conn.commit()
        conn.close()

        migrated = StateStore(str(v1_db))
        try:
            self.assertEqual(migrated.get_schema_version(), 7)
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
        self.store.upsert_remote({"remote_alias": "rem_old", "remote_name": "Пульт 1", "remote_entity": "remote.r1", "temperature_sensor": "sensor.t1"})
        self.store.upsert_air_conditioner({"ac_alias": "ac_1", "ac_name": "Комната 1", "ir_vendor": "LG", "ir_pronto_winter": "0000 006D 0002 0000 0010 0010"})
        self.store.upsert_air_conditioner({"ac_alias": "ac_2", "ac_name": "Комната 2", "ir_vendor": "LG"})
        self.store.upsert_device({"device_id": "ac_1", "device_name": "Комната 1", "remote_alias": "rem_old", "ac_alias": "ac_1"})
        self.store.upsert_device({"device_id": "ac_2", "device_name": "Комната 2", "remote_alias": "rem_old", "ac_alias": "ac_2"})

        self.store.upsert_remote({"remote_alias": "rem_new", "remote_name": "Пульт 1 Нов", "remote_entity": "remote.r1", "temperature_sensor": "sensor.t1"}, old_alias="rem_old")
        d1 = self.store.get_device_state("ac_1")
        self.assertEqual(d1["remote_alias"], "rem_new")
        self.assertEqual(d1["remote_ha_device_name"], "Пульт 1 Нов")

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
            "device_name": "Легаси",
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

        self.store.upsert_remote({"remote_alias": "rem_liv", "remote_name": "Пульт Гостиная", "remote_entity": "remote.liv", "temperature_sensor": "sensor.liv_t"})
        self.store.upsert_air_conditioner({"ac_alias": "ac_liv", "ac_name": "Гостиная", "ir_vendor": "LG"})
        self.store.upsert_device({
            "device_id": "ac_liv",
            "device_name": "Гостиная",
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
                device_name="Гостиная",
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
        self.assertIn("## 2. Сводные метрики качества регулирования", md)
        self.assertIn("Коридор комфорта (`19.0–21.0 °C`)", md)
        self.assertIn("циклов ON **1**", md)
        self.assertIn("предиктор `1`", md)
        self.assertIn("нет реакции `1`", md)
    def test_profile_delete_report_and_rename_uniqueness(self) -> None:
        self.store.upsert_room_profile("p1", "Гостиная", {"target_temp_c": 20.0})
        self.store.upsert_room_profile("p2", "Спальня", {"target_temp_c": 18.5})
        rule = {**default_ic_regulation_rule("liv", "Гостиная"), "profile_id": "p1"}
        self.store.upsert_regulation_rule(rule)

        # Duplicate rename blocked (case-insensitive)
        r_dup = self._post_follow(
            "action=profile_rename&device_id=liv&profile_id=p1&new_profile_name=%D1%81%D0%BF%D0%B0%D0%BB%D1%8C%D0%BD%D1%8F",
            query_params={"tab": "profiles", "device_id": "liv"},
        )
        self.assertIn("уже существует", r_dup["body"])
        self.assertEqual(self.store.get_room_profile("p1")["profile_name"], "Гостиная")

        # Delete active profile resets rule to custom and reports room name
        r_del = self._post_follow(
            "action=profile_delete&device_id=liv&profile_id=p1",
            query_params={"tab": "profiles", "device_id": "liv"},
        )
        self.assertIn("переведены в custom: Гостиная", r_del["body"])
        self.assertIsNone(self.store.get_room_profile("p1"))
        self.assertEqual(self.store.get_regulation_rule("liv")["profile_id"], "custom")


    def test_v224_profile_auto_description_and_inpage_confirm_modal(self) -> None:
        self.store.upsert_device({"device_id": "bed", "device_name": "Спальня", "season_mode": "winter", "target_temp_c": 18.5})
        r_create = self._post_follow(
            "action=control_params&sub_action=create_profile&device_id=bed&season_mode=winter&target_temp_c=18.5"
            "&hysteresis_c=0.5&offset_winter=0.0&win_start=21%3A00&win_end=10%3A00&auto_enabled=1&predictive_enabled=1"
            "&new_profile_name=%D0%A1%D0%BF%D0%B0%D0%BB%D1%8C%D0%BD%D1%8F+%D0%B0%D0%B2%D1%82%D0%BE&new_profile_description=",
            query_params={"tab": "profiles", "device_id": "bed"},
        )
        self.assertIn("создан и привязан к паре", r_create["body"])
        profs = self.store.list_room_profiles()
        created = next((p for p in profs if p["profile_name"] == "Спальня авто"), None)
        self.assertIsNotNone(created)
        desc = created["description"]
        self.assertIn("Таргет: 18.5°C", desc)
        self.assertIn("Окно: 21:00–10:00", desc)
        self.assertIn("Калибровка", desc)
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
                "remote_name": "Пульт Контракт",
                "remote_entity": "remote.c1",
                "temperature_sensor": "sensor.t1",
            }
        )
        self.store.upsert_air_conditioner({"ac_alias": "ac_c", "ac_name": "Конд Контракт", "ir_vendor": "LG"})
        self.store.upsert_device(
            {
                "device_id": "dev_c",
                "device_name": "Гостиная",
                "remote_alias": "rem_c",
                "ac_alias": "ac_c",
                "season_mode": "winter",
                "target_temp_c": 20.0,
            }
        )
        self.store.upsert_room({"room_name": "Комната Контракт", "room_alias": "room_c"})
        self.store.upsert_room_profile("p_c", "Профиль Контракт", {"target_temp_c": 20.0, "description": "desc"})
        self.store.upsert_regulation_rule({**default_ic_regulation_rule("dev_c", "Гостиная"), "profile_id": "p_c"})

        pages: dict[str, str] = {}
        for tab in ("control", "history", "rooms", "weather", "profiles", "settings"):
            pages[tab] = self._req("GET", "/settings", query_params={"tab": tab, "device_id": "dev_c"}
            )["body"]
        pages["smart_acs"] = self._req("GET", "/settings", query_params={"tab": "settings", "section": "smart_acs"}
        )["body"]
        pages["remotes"] = self._req("GET", "/settings", query_params={"tab": "settings", "section": "remotes", "remote_alias": "rem_c"}
        )["body"]
        pages["acs"] = self._req("GET", "/settings", query_params={"tab": "settings", "section": "acs", "ac_alias": "ac_c"}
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
        self.assertIn('id="smart-ac-summary"', pages["pair"])
        self.assertNotIn('id="btn-ac-detail"', pages["pair"])
        self.assertIn('id="btn-ac-detail"', pages["acs"])
        self.assertIn('id="irDirtyModal"', pages["ir"])

        # No native confirm()/prompt() in settings_ui.py or outside fallback in app.js
        settings_py = (src_dir / "settings_ui.py").read_text(encoding="utf-8")
        self.assertIsNone(_re.search(r"(?m)^[^#\n]*\bconfirm\s*\(", settings_py))
        self.assertIsNone(_re.search(r"(?m)^[^#\n]*\bprompt\s*\(", settings_py))
        self.assertLessEqual(js_txt.count("confirm("), 1)



    def test_v266_ir_codes_pair_link_top_remote_prefill_and_validation(self) -> None:
        self.gw.states["remote.test_room"] = {"entity_id": "remote.test_room", "state": "on"}
        self.store.upsert_air_conditioner({"ac_alias": "ac_test", "ac_name": "AC Test", "ir_vendor": "LG"})
        self.store.upsert_remote({
            "remote_alias": "rem_test",
            "remote_name": "Remote Test",
            "remote_entity": "remote.test_room",
        })

        # 1. Without pair: top remote selector shown, no remote prefilled, test without remote returns err
        r_no_pair = self._req("GET", "/settings", query_params={"tab": "settings", "section": "acs", "view": "ir", "ac_alias": "ac_test"})
        self.assertEqual(r_no_pair["statusCode"], 200)
        self.assertIn('id="ir-top-remote-select"', r_no_pair["body"])
        self.assertIn("— выберите пульт —", r_no_pair["body"])

        r_fail = self._req(
            "POST",
            "/settings",
            query_params={"tab": "settings", "view": "ir", "ac_alias": "ac_test"},
            body_text="action=ir_button_test&ac_alias=ac_test&cmd_name=on_winter&learn_remote_entity=",
        )
        self.assertEqual(r_fail["statusCode"], 302)
        self.assertIn("lvl=err", r_fail["headers"]["Location"])
        self.assertEqual(self.gw.calls, [])

        # 2. After creating a single pair with ac_test: pair card has IR codes link, and AC view prefills remote
        self.store.upsert_device({
            "device_id": "pair_test",
            "device_name": "AC Test",
            "remote_alias": "rem_test",
            "ac_alias": "ac_test",
        })
        r_pair = self._req("GET", "/settings", query_params={"tab": "settings", "section": "smart_acs", "pair_id": "pair_test"})
        self.assertEqual(r_pair["statusCode"], 200)
        self.assertIn('id="btn-pair-ir-codes"', r_pair["body"])
        self.assertIn("pair_id=pair_test", r_pair["body"])

        r_prefill = self._req("GET", "/settings", query_params={"tab": "settings", "section": "acs", "view": "ir", "ac_alias": "ac_test"})
        self.assertEqual(r_prefill["statusCode"], 200)
        self.assertIn('id="ir-top-remote-select"', r_prefill["body"])
        self.assertIn('<option value="remote.test_room" selected>', r_prefill["body"])

        # 3. Opened from pair (with pair_id): top selector shown as disabled with pair remote, test uses pair remote
        r_from_pair = self._req("GET", "/settings", query_params={"tab": "settings", "section": "smart_acs", "view": "ir", "ac_alias": "ac_test", "pair_id": "pair_test"})
        self.assertEqual(r_from_pair["statusCode"], 200)
        self.assertIn('id="ir-top-remote-select"', r_from_pair["body"])
        self.assertIn('disabled><option value="remote.test_room" selected>', r_from_pair["body"])

        r_ok = self._req(
            "POST",
            "/settings",
            query_params={"tab": "settings", "view": "ir", "ac_alias": "ac_test", "pair_id": "pair_test"},
            body_text="action=ir_button_test&ac_alias=ac_test&pair_id=pair_test&cmd_name=on_winter",
        )
        self.assertEqual(r_ok["statusCode"], 302)
        self.assertIn("lvl=ok", r_ok["headers"]["Location"])
        self.assertEqual(self.gw.calls[-1][2]["entity_id"], "remote.test_room")

    def test_v268_manual_run_window_end_forced_off_and_profile(self) -> None:
        from zoneinfo import ZoneInfo
        from storage_helpers import build_ic_profile_description, diff_rule_from_profile, resolve_effective_window

        self.gw.states["remote.cab_ir"] = {"entity_id": "remote.cab_ir", "state": "on"}
        self.gw.states["sensor.cab_t"] = {"entity_id": "sensor.cab_t", "state": "17.5"}
        self.store.upsert_remote({
            "remote_alias": "rem_cab",
            "remote_name": "Пульт Кабинет",
            "remote_entity": "remote.cab_ir",
            "temperature_sensor": "sensor.cab_t",
        })
        self.store.upsert_air_conditioner({"ac_alias": "ac_cab", "ac_name": "Кабинет", "ir_vendor": "LG"})
        self.store.upsert_device({
            "device_id": "cab_dev",
            "device_name": "Кабинет",
            "remote_alias": "rem_cab",
            "ac_alias": "ac_cab",
            "season_mode": "winter",
            "target_temp_c": 21.0,
            "assumed_is_on": False,
        })
        # Save params with manual_run=1 and create profile (win_start omitted because disabled in UI)
        r_save = self._post_follow(
            "action=control_params&device_id=cab_dev&sub_action=create_profile"
            "&new_profile_name=%D0%9A%D0%B0%D0%B1%D0%B8%D0%BD%D0%B5%D1%82&new_profile_description="
            "&manual_run=1&win_end=21%3A00&season_mode=winter&target_temp_c=21.0&auto_enabled=1&predictive_enabled=1"
        )
        self.assertEqual(r_save["statusCode"], 200)
        self.assertIn('id="chk-manual-run" name="manual_run" value="1" checked', r_save["body"])
        self.assertIn('id="inp-win-start" name="win_start" value="22:00" disabled', r_save["body"])

        rule = self.store.get_regulation_rule("cab_dev")
        self.assertTrue(rule["manual_run"])
        self.assertEqual(rule["window_start"], "22:00")
        self.assertEqual(rule["window_end"], "21:00")

        profs = self.store.list_room_profiles()
        self.assertEqual(len(profs), 1)
        self.assertTrue(profs[0]["manual_run"])
        self.assertIn("Окно: вручную до 21:00", profs[0]["description"])
        self.assertEqual(diff_rule_from_profile(self.store.get_device_state("cab_dev"), rule, profs[0]), [])
        self.assertIn("Окно: вручную до 21:00", build_ic_profile_description(profs[0]))

        # Without cycle_start: always out of window, control tab shows "Запустить цикл"
        tz = ZoneInfo("Europe/Podgorica")
        now_local = datetime(2026, 12, 31, 14, 0, tzinfo=tz)
        win_info = resolve_effective_window(now_local, rule["window_start"], rule["window_end"], None, now_utc=now_local.astimezone(timezone.utc), manual_run=True)
        self.assertFalse(win_info["in_window"])
        self.assertTrue(win_info["has_window"])

        r_ctrl = self._req("GET", "/settings", query_params={"tab": "control", "device_id": "cab_dev"})
        self.assertEqual(r_ctrl["statusCode"], 200)
        self.assertIn('value="cycle_start"', r_ctrl["body"])

        # cycle_start activates force_in until window_end (21:00)
        r_start = self._post_follow("action=control_modes&device_id=cab_dev&mode_cmd=cycle_start")
        self.assertEqual(r_start["statusCode"], 200)
        ctrl_after_start = self.store.get_control_state("cab_dev")
        self.assertEqual(ctrl_after_start["window_override_mode"], "force_in")

        # cycle_stop clears override immediately in manual_run
        r_stop = self._post_follow("action=control_modes&device_id=cab_dev&mode_cmd=cycle_stop")
        self.assertEqual(r_stop["statusCode"], 200)
        ctrl_after_stop = self.store.get_control_state("cab_dev")
        self.assertIsNone(ctrl_after_stop["window_override_mode"])
        self.assertEqual(ctrl_after_stop["fsm_state"], "OUT_OF_WINDOW")

        # Manual power ON outside cycle: stays OUT_OF_WINDOW before 21:00, but MUST turn OFF at 21:00 (window_end)
        self.store.update_device_power("cab_dev", assumed_is_on=True, mark_command=True)
        dev_on = self.store.get_device_state("cab_dev")
        dt_end_local = datetime(2026, 12, 31, 21, 2, tzinfo=tz)
        res_end = evaluate_and_apply_ic_control(
            self.store,
            self.gw,
            dev=dev_on,
            rule=rule,
            ctrl=ctrl_after_stop,
            raw_temp_c=17.5,
            now_utc=dt_end_local.astimezone(timezone.utc),
            in_window=False,
            now_local=dt_end_local,
            remote_entity="remote.cab_ir",
            remote_available=True,
        )
        self.assertEqual(res_end["reason"], "out_of_window_forced_off")
        self.assertFalse(res_end["assumed_is_on"])
        self.assertFalse(self.store.get_device_state("cab_dev")["assumed_is_on"])

    def test_v272_schema_migration_v6_to_v7_adds_manual_run_and_controller_ip(self) -> None:
        import sqlite3
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            db_p = Path(td) / "v6.db"
            conn = sqlite3.connect(str(db_p))
            conn.executescript(
                """
                CREATE TABLE ic_rooms (room_alias TEXT PRIMARY KEY, room_name TEXT NOT NULL DEFAULT '', ha_area_id TEXT NOT NULL DEFAULT '', ha_area_name TEXT NOT NULL DEFAULT '', area_m2 REAL, height_m REAL, updated_at TEXT NOT NULL);
                CREATE TABLE ic_room_sensors (sensor_id TEXT PRIMARY KEY, room_alias TEXT NOT NULL, sensor_type TEXT NOT NULL, ha_device_id TEXT NOT NULL DEFAULT '', entity_id TEXT NOT NULL, ha_name TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 1, updated_at TEXT NOT NULL);
                CREATE TABLE ic_regulation_rules (device_id TEXT PRIMARY KEY, device_name TEXT NOT NULL DEFAULT '', profile_id TEXT NOT NULL DEFAULT 'custom', auto_enabled INTEGER NOT NULL DEFAULT 1, predictive_enabled INTEGER NOT NULL DEFAULT 1, hysteresis_c REAL NOT NULL DEFAULT 1.0, overshoot_margin_c REAL NOT NULL DEFAULT 2.0, temp_offset_c REAL NOT NULL DEFAULT 0.0, window_start TEXT NOT NULL DEFAULT '22:00', window_end TEXT NOT NULL DEFAULT '10:00', min_hold_minutes INTEGER NOT NULL DEFAULT 15, startup_delay_minutes INTEGER NOT NULL DEFAULT 5, max_on_minutes INTEGER NOT NULL DEFAULT 90, max_off_minutes INTEGER NOT NULL DEFAULT 0, plateau_check_minutes INTEGER NOT NULL DEFAULT 45, plateau_slope_c_h REAL NOT NULL DEFAULT 0.08, plateau_rest_minutes INTEGER NOT NULL DEFAULT 35, ols_window_minutes INTEGER NOT NULL DEFAULT 30, look_ahead_minutes INTEGER NOT NULL DEFAULT 15, min_r2 REAL NOT NULL DEFAULT 0.55, min_slope_c_h REAL NOT NULL DEFAULT 0.15, min_points INTEGER NOT NULL DEFAULT 5, smooth_points INTEGER NOT NULL DEFAULT 3, gradient_check_min_delta_c REAL NOT NULL DEFAULT 0.1, max_retry_count INTEGER NOT NULL DEFAULT 3, updated_at TEXT NOT NULL);
                CREATE TABLE trusted_controllers (kid TEXT PRIMARY KEY, public_key_b64 TEXT NOT NULL, label TEXT NOT NULL DEFAULT '', allowed_cidrs_json TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL, expires_at TEXT, revoked_at TEXT, last_used_at TEXT);
                PRAGMA user_version = 6;
                """
            )
            conn.commit()
            conn.close()
            st = StateStore(db_p)
            try:
                st.upsert_regulation_rule({"device_id": "d_mig", "device_name": "Mig", "manual_run": True, "window_end": "21:00"})
                r = st.get_regulation_rule("d_mig")
                self.assertTrue(r["manual_run"])
                cols_tc = {str(x["name"]) for x in st._conn.execute("PRAGMA table_info(trusted_controllers)").fetchall()}
                self.assertIn("controller_ip", cols_tc)
            finally:
                st.close()

    def test_v272_history_svg_renders_window_end_marker_in_manual_run(self) -> None:
        from zoneinfo import ZoneInfo
        self.store.upsert_device({"device_id": "cab_hist", "device_name": "Кабинет", "season_mode": "winter", "target_temp_c": 21.0})
        self.store.upsert_regulation_rule({"device_id": "cab_hist", "device_name": "Кабинет", "manual_run": True, "window_start": "22:00", "window_end": "21:00"})
        tz = ZoneInfo("Europe/Podgorica")
        dt_pt = datetime(2026, 12, 30, 15, 0, tzinfo=tz).astimezone(timezone.utc)
        self.store.write_telemetry_point_if_needed(
            device_id="cab_hist", device_name="Кабинет", raw_temp_c=19.5, t_eff=19.5,
            humidity_pct=45.0, assumed_is_on=True, fsm_state="ACTIVE_ON", season_mode="winter",
            slope_c_h=0.2, now_utc=dt_pt,
        )
        r = self._req("GET", "/settings", query_params={"tab": "history", "device_id": "cab_hist", "interval": "2026-12-30"})
        self.assertEqual(r["statusCode"], 200)
        self.assertIn("29.12 21:00 - 30.12 21:00", r["body"])
        self.assertEqual(r["body"].count('stroke="#0969da" stroke-width="1" stroke-dasharray="3,3"'), 1)

    def test_v271_ui_e2e_selector_contracts(self) -> None:
        self.store.upsert_room({"room_alias": "living", "room_name": "Гостиная", "ha_area_id": "living", "ha_area_name": "Гостиная"})
        rs = self.store.upsert_room_sensor({
            "room_alias": "living",
            "sensor_type": "temperature",
            "entity_id": "sensor.living_extra_temp",
            "ha_name": "Extra Living Temp",
        })
        self.store.upsert_remote({"remote_alias": "rem_living", "remote_name": "Пульт", "remote_entity": "remote.living_ir", "temperature_sensor": "sensor.living_temp", "humidity_sensor": "sensor.living_hum"})
        self.store.upsert_air_conditioner({"ac_alias": "ac_living", "ac_name": "Кондиционер", "ir_vendor": "LG"})
        self.store.upsert_device({"device_id": "dev1", "device_name": "Гостиная", "remote_alias": "rem_living", "ac_alias": "ac_living", "room_alias": "living"})

        r_ctrl = self._req("GET", "/settings", query_params={"tab": "control", "device_id": "dev1"})
        for tid in ("nav-tab-control", "nav-tab-history", "nav-tab-settings"):
            self.assertIn(f'data-testid="{tid}"', r_ctrl["body"])

        r_hub = self._req("GET", "/settings", query_params={"tab": "settings"})
        for sec in ("rooms", "profiles", "smart_acs", "acs", "system"):
            self.assertIn(f'data-testid="settings-sec-{sec}"', r_hub["body"])

        self.store.upsert_room_profile("p1", "Test", {"target_temp_c": 21.0})
        r_prof = self._req("GET", "/settings", query_params={"tab": "settings", "section": "profiles", "device_id": "dev1"})
        for pid in ("chk-manual-run", "inp-win-start", "btn-prof-create-toggle", "btn-prof-create-submit", "btn-prof-delete"):
            self.assertIn(f'id="{pid}"', r_prof["body"])

        r_rooms = self._req("GET", "/settings", query_params={"tab": "settings", "section": "rooms"})
        self.assertIn('id="sel-room-view"', r_rooms["body"])
        self.assertIn(f'data-testid="room-sensor-chart-{rs["sensor_id"]}"', r_rooms["body"])

        r_pairs = self._req("GET", "/settings", query_params={"tab": "settings", "section": "smart_acs"})
        self.assertIn('data-testid="pair-edit-dev1"', r_pairs["body"])

        r_acs = self._req("GET", "/settings", query_params={"tab": "settings", "section": "acs"})
        self.assertIn('data-testid="ac-edit-ac_living"', r_acs["body"])

        r_ir = self._req("GET", "/settings", query_params={"tab": "settings", "section": "acs", "view": "ir", "ac_alias": "ac_living"})
        self.assertIn('id="ir-top-remote-select"', r_ir["body"])
        self.assertIn('id="btn-ir-test-on_winter"', r_ir["body"])

        r_sys = self._req("GET", "/settings", query_params={"tab": "settings", "section": "system"})
        self.assertIn('id="btn-download-logs"', r_sys["body"])
        self.assertIn('id="btn-gen-pair-code"', r_sys["body"])

        r_pc = self._req("GET", "/settings", query_params={"tab": "settings", "section": "system", "pair_code": "1234-5678"})
        self.assertIn('id="pairCodeModal"', r_pc["body"])
        self.assertIn('id="copyPairCodeBtn"', r_pc["body"])
        self.assertIn('id="closePairCodeBtn"', r_pc["body"])


    def test_v228_save_pair_remote_entity_ir_preset_single_select_and_update_profile(self) -> None:
        import re
        # 1) save_pair updates remote_entity on existing remote
        self.store.upsert_remote({
            "remote_alias": "rem_bed",
            "remote_name": "Пульт Спальня",
            "ha_device_id": "ha_bed_1",
            "remote_entity": "infrared.bedroom_smartir",
            "temperature_sensor": "sensor.bed_t",
            "humidity_sensor": "sensor.bed_h",
        })
        self.store.upsert_air_conditioner({"ac_alias": "AC_Bed", "ac_name": "Спальня", "ir_vendor": "LG"})
        self.store.upsert_device({
            "device_id": "AC_Bed",
            "device_name": "Спальня",
            "remote_alias": "rem_bed",
            "ac_alias": "AC_Bed",
        })
        r_pair = self._post_follow(
            "action=save_remote&section=remotes&orig_remote_alias=rem_bed"
            "&remote_ha_device_id=ha_bed_1&remote_ha_device_name=%D0%9F%D1%83%D0%BB%D1%8C%D1%82+%D0%A1%D0%BF%D0%B0%D0%BB%D1%8C%D0%BD%D1%8F"
            "&remote_alias=rem_bed&remote_entity=remote.bedroom_smartir"
            "&temperature_sensor=sensor.bed_t&humidity_sensor=sensor.bed_h",
            query_params={"tab": "settings", "section": "remotes"},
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
        self.assertIn("Таргет: 19.5°C", profs_after[0]["description"])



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
        self.assertTrue(any("не найден" in e for e in v_missing["errors"]))

        # 2) Legacy infrared.* remote is shown in #sel-remote-ent with warning and #wrap-remote-ent visible
        self.store.upsert_remote({
            "remote_alias": "infrared.bed_smartir",
            "remote_name": "Пульт Спальня",
            "ha_device_id": "ha_bed_1",
            "remote_entity": "infrared.bed_smartir",
            "temperature_sensor": "sensor.bed_t",
        })
        self.store.upsert_air_conditioner({"ac_alias": "AC_Bed2", "ac_name": "Спальня", "ir_vendor": "LG"})
        self.store.upsert_device({
            "device_id": "AC_Bed2",
            "device_name": "Спальня",
            "remote_alias": "infrared.bed_smartir",
            "ac_alias": "AC_Bed2",
        })
        r_edit = self._req("GET", "/settings", query_params={"tab": "settings", "section": "remotes", "remote_alias": "infrared.bed_smartir"})
        self.assertEqual(r_edit["statusCode"], 200)
        self.assertIn("не поддерживается — выберите remote.*", r_edit["body"])
        self.assertIn('id="wrap-remote-ent" style="display:flex;"', r_edit["body"])
        self.assertIn('onchange="onRemoteEntityChanged();"', r_edit["body"])

        # 3) Switching from infrared.* to remote.* auto-updates readonly remote_alias and rebinds pair
        r_save = self._post_follow(
            "action=save_remote&section=remotes&orig_remote_alias=infrared.bed_smartir"
            "&remote_ha_device_id=ha_bed_1&remote_ha_device_name=%D0%9F%D1%83%D0%BB%D1%8C%D1%82+%D0%A1%D0%BF%D0%B0%D0%BB%D1%8C%D0%BD%D1%8F"
            "&remote_alias=infrared.bed_smartir&remote_entity=remote.bed_smartir"
            "&temperature_sensor=sensor.bed_t&humidity_sensor=",
            query_params={"tab": "settings", "section": "remotes"},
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

        self.store.upsert_remote({"remote_alias": "rem_cab", "remote_name": "Пульт Кабинет", "remote_entity": "remote.cab_ir", "temperature_sensor": "sensor.cab_t"})
        self.store.upsert_air_conditioner({"ac_alias": "AC_Cab", "ac_name": "Кондиционер Кабинет", "ir_vendor": "LG"})
        self.store.upsert_device({
            "device_id": "AC_Cab",
            "device_name": "Кондиционер Кабинет",
            "remote_alias": "rem_cab",
            "ac_alias": "AC_Cab",
        })

        # 1) Pair list renders cards without aliases, edit/delete buttons, and pair form has no delete_pair button
        r_list = self._req("GET", "/settings", query_params={"tab": "settings", "section": "smart_acs"})
        self.assertEqual(r_list["statusCode"], 200)
        self.assertIn('class="pair-item"', r_list["body"])
        self.assertIn("Пульт Кабинет — Кондиционер Кабинет", r_list["body"])
        self.assertNotIn("(rem_cab) — Кондиционер Кабинет (AC_Cab)", r_list["body"])
        self.assertIn("Редактировать", r_list["body"])
        self.assertIn("confirmDeletePair(", r_list["body"])

        r_edit = self._req("GET", "/settings", query_params={"tab": "settings", "pair_id": "AC_Cab"})
        self.assertEqual(r_edit["statusCode"], 200)
        self.assertNotIn("value=\'delete_pair\'", r_edit["body"])
        self.assertNotIn("Удалить эту пару?", r_edit["body"])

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
        self.assertIn("Последние 24 часа", r_hist["body"])
        self.assertIn('data-active-tab="history"', r_hist["body"])
        self.assertIn('data-last-cron-at="2026-12-22T10:00:00Z"', r_hist["body"])


    def test_v246_control_fsm_labels_and_smart_log_health_badge(self) -> None:
        from local_storage import append_log

        self.store.upsert_remote({
            "remote_alias": "rem_c2",
            "remote_name": "Пульт Кабинет",
            "remote_entity": "remote.cab",
            "temperature_sensor": "sensor.cab_t",
        })
        self.store.upsert_air_conditioner({"ac_alias": "ac_c2", "ac_name": "Кабинет", "ir_vendor": "LG"})
        self.store.upsert_device({
            "device_id": "ac_c2",
            "device_name": "Кабинет",
            "remote_alias": "rem_c2",
            "ac_alias": "ac_c2",
            "season_mode": "winter",
            "target_temp_c": 22.0,
        })
        self.store.upsert_control_state("ac_c2", {"fsm_state": "ACTIVE_HOLD_ON"})

        # 1. Healthy state + human-readable FSM label + two-line layout
        r1 = self._req("GET", "/settings", query_params={"tab": "control", "device_id": "ac_c2"})
        self.assertEqual(r1["statusCode"], 200)
        self.assertIn("Статус контура:", r1["body"])
        self.assertIn("Работает (охранная пауза после включения)", r1["body"])
        self.assertIn("Телеметрия:", r1["body"])
        self.assertIn('<span class="badge on">ОК</span>', r1["body"])
        self.assertNotIn("logHealthPop", r1["body"])

        # 2. Warn event promotes daily status to warn + clickable popover
        append_log("ic_command_no_reaction", {"device_id": "ac_c2", "delta": 0.01}, level="warn")
        r2 = self._req("GET", "/settings", query_params={"tab": "control", "device_id": "ac_c2"})
        self.assertEqual(r2["statusCode"], 200)
        self.assertIn("Лог: Предупреждения", r2["body"])
        self.assertIn('id="logHealthPop"', r2["body"])
        self.assertIn("ic_command_no_reaction", r2["body"])

        # 3. Global error goes to header sysLogHealthPop; device error promotes device badge and subsequent warn does NOT downgrade it
        append_log("room_sensors_poll_error", {"error": "timeout_504"}, level="error")
        append_log("ic_command_error", {"device_id": "ac_c2", "error": "ir_tx_fail"}, level="error")
        append_log("ic_room_sensor_divergence", {"device_id": "ac_c2", "diff": 2.1}, level="warn")
        r3 = self._req("GET", "/settings", query_params={"tab": "control", "device_id": "ac_c2"})
        self.assertEqual(r3["statusCode"], 200)
        self.assertIn("Система: Ошибки", r3["body"])
        self.assertIn('id="sysLogHealthPop"', r3["body"])
        self.assertIn("room_sensors_poll_error", r3["body"])
        self.assertIn("timeout_504", r3["body"])
        self.assertIn("Лог: Ошибки", r3["body"])
        self.assertIn('class="diff-pop err"', r3["body"])
        self.assertIn("ic_command_error", r3["body"])
        self.assertIn("ir_tx_fail", r3["body"])
        self.assertNotIn("ic_room_sensor_divergence", r3["body"])

    def test_v247_sandbox_mode_blocks_call_service_and_marks_health(self) -> None:
        import urllib.request
        with unittest.mock.patch.object(urllib.request, "urlopen", side_effect=AssertionError("Network POST must not be called in sandbox")):
            gw_sb = DeviceGateway(ha_url="http://localhost:8123", ha_token="tok", sandbox_mode=True)
            ok, meta = gw_sb.call_service("remote", "send_command", {"entity_id": "remote.cab", "command": "b64:AAAA"})
            self.assertTrue(ok)
            self.assertTrue(meta.get("sandbox"))
            self.assertTrue((meta.get("resp") or {}).get("sandbox_blocked"))

        r_h = dispatch_http_request(self.store, gw_sb, "GET", "/health", headers=self._auth_headers())
        self.assertEqual(r_h["statusCode"], 200)
        data = json.loads(r_h["body"])
        self.assertTrue(data.get("sandbox"))


    def test_v248_instance_name_sandbox_auth_and_restore_api(self) -> None:
        import local_auth
        import local_storage

        # 1. SANDBOX_MODE bypasses auth unless SANDBOX_REQUIRE_AUTH is True
        with unittest.mock.patch.object(local_auth, "SANDBOX_MODE", True), unittest.mock.patch.object(local_auth, "SANDBOX_REQUIRE_AUTH", False):
            self.assertTrue(local_auth.is_request_authenticated({}))
        with unittest.mock.patch.object(local_auth, "SANDBOX_MODE", True), unittest.mock.patch.object(local_auth, "SANDBOX_REQUIRE_AUTH", True):
            self.assertFalse(local_auth.is_request_authenticated({}))

        # 2. instance_name priority: DB override > INSTANCE_NAME env > HA location_name
        with unittest.mock.patch.object(self.gw, "ping", return_value=True), unittest.mock.patch.object(self.gw, "get_location_name", return_value="Villa Budva"),              unittest.mock.patch.object(local_storage, "INSTANCE_NAME", ""):
            r_h1 = self._req("GET", "/health")
            d1 = json.loads(r_h1["body"])
            self.assertEqual(d1.get("instance_name"), "Villa Budva")
            self.assertEqual(d1.get("ha_location_name"), "Villa Budva")

        with unittest.mock.patch.object(self.gw, "ping", return_value=True), unittest.mock.patch.object(self.gw, "get_location_name", return_value="Villa Budva"),              unittest.mock.patch.object(local_storage, "INSTANCE_NAME", "Stand-2"):
            r_h2 = self._req("GET", "/health")
            self.assertEqual(json.loads(r_h2["body"]).get("instance_name"), "Stand-2")

            # Save DB override via UI POST
            r_post = self._req(
                "POST",
                "/settings",
                query_params={"tab": "settings", "section": "system"},
                body_text=urllib.parse.urlencode({"action": "save_instance_name", "instance_name": "Apt-101"}),
            )
            self.assertIn(r_post["statusCode"], (200, 302, 303))
            r_h3 = self._req("GET", "/health")
            self.assertEqual(json.loads(r_h3["body"]).get("instance_name"), "Apt-101")

            # Header badge & reports include instance_name
            r_ui = self._req("GET", "/settings", query_params={"tab": "settings", "section": "system"})
            self.assertIn("Apt-101", r_ui["body"])
            r_rep = self._req("GET", "/api/v1/report", query_params={"hours": "24"})
            self.assertIn("Инстанс: **Apt-101**", r_rep["body"])
            r_rrep = self._req("GET", "/api/v1/rooms/report", query_params={"date": "2026-12-26"})
            self.assertIn("Инстанс: **Apt-101**", r_rrep["body"])

        # 3. POST /api/v1/settings/restore preserves target instance_name by default
        bkp = json.loads(self.store.export_all_settings_backup())
        bkp["local_settings"]["instance_name"] = "Source-Box"
        r_rest = self._req("POST", "/api/v1/settings/restore", body_text=json.dumps(bkp))
        self.assertEqual(r_rest["statusCode"], 200)
        self.assertTrue(json.loads(r_rest["body"]).get("ok"))
        self.assertEqual(self.store.get_setting("instance_name"), "Apt-101")

        # 4. POST /api/v1/profiles/restore
        pbkp = self.store.export_room_profiles_backup()
        r_prest = self._req("POST", "/api/v1/profiles/restore", body_text=pbkp)
        self.assertEqual(r_prest["statusCode"], 200)
        self.assertTrue(json.loads(r_prest["body"]).get("ok"))

    def test_v249_health_service_metadata_and_uptime(self) -> None:
        r_h = self._req("GET", "/health")
        self.assertEqual(r_h["statusCode"], 200)
        data = json.loads(r_h["body"])
        self.assertEqual(data.get("service_type"), "smart_ic")
        self.assertEqual(data.get("appliance_type"), "air_conditioner")
        self.assertIsInstance(data.get("uptime_sec"), int)
        self.assertGreaterEqual(data.get("uptime_sec", -1), 0)

    def test_v250_header_version_badge_and_env_override(self) -> None:
        import os
        import config as cfg_mod
        r_ui = self._req("GET", "/settings", query_params={"tab": "control"})
        self.assertEqual(r_ui["statusCode"], 200)
        expected_lbl = cfg_mod.ADDON_VERSION if cfg_mod.ADDON_VERSION.startswith("v") else f"v{cfg_mod.ADDON_VERSION}"
        self.assertIn(expected_lbl, r_ui["body"])

        with unittest.mock.patch.dict(os.environ, {"ADDON_VERSION": "2.0.50-test"}):
            self.assertEqual(cfg_mod._read_addon_version(), "2.0.50-test")


    def test_v251_dockerfile_copies_config_yaml(self) -> None:
        import config as cfg_mod
        df_path = Path(__file__).resolve().parents[1] / "smart_ic_local_bridge" / "Dockerfile"
        self.assertTrue(df_path.is_file(), f"Missing Dockerfile at {df_path}")
        df_txt = df_path.read_text(encoding="utf-8")
        self.assertIn("COPY config.yaml /app/config.yaml", df_txt)
        cfg_ver = re.search(r'(?m)^version:\s*"([^"]+)"', (df_path.parent / "config.yaml").read_text(encoding="utf-8")).group(1)
        self.assertEqual(cfg_ver, cfg_mod.ADDON_VERSION)

    def test_v252_dockerfile_has_cmd_run_sh(self) -> None:
        df_path = Path(__file__).resolve().parents[1] / "smart_ic_local_bridge" / "Dockerfile"
        df_txt = df_path.read_text(encoding="utf-8")
        self.assertIn('CMD ["/run.sh"]', df_txt)


    def test_v253_oauth_callback_uses_gateway_ha_url_and_supervisor_token(self) -> None:
        import io
        import os
        import urllib.error
        import local_auth
        import runner

        seen_calls = []

        class _FakeResp:
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self):
                return b'{"access_token": "tok_ok"}'

        def _fake_urlopen(req, timeout=10):
            hdrs = {k.lower(): v for k, v in req.header_items()}
            seen_calls.append((req.full_url, hdrs.get("authorization", "")))
            if req.full_url.startswith("http://supervisor/core"):
                raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"bad supervisor"))
            return _FakeResp()

        with unittest.mock.patch.dict(os.environ, {"SUPERVISOR_TOKEN": "sup_secret_123"}):
            with unittest.mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
                stderr_buf = io.StringIO()
                with unittest.mock.patch("sys.stderr", stderr_buf):
                    ok = local_auth.exchange_ha_auth_code(
                        "auth_code_secret",
                        "http://ha:8098/",
                        ha_base_url="http://supervisor/core",
                        fallback_base_url="http://ha:8123",
                    )
        self.assertTrue(ok)
        self.assertEqual(seen_calls[0][0], "http://supervisor/core/auth/token")
        self.assertEqual(seen_calls[0][1], "Bearer sup_secret_123")
        self.assertEqual(seen_calls[1][0], "http://ha:8123/auth/token")
        self.assertEqual(seen_calls[1][1], "")
        self.assertNotIn("auth_code_secret", stderr_buf.getvalue())
        self.assertNotIn("sup_secret_123", stderr_buf.getvalue())

        # Also verify runner passes gateway.ha_url (not non-existent base_url)
        state = local_auth.create_oauth_state(next_url="/settings")
        self.gw.ha_url = "http://ha-from-gw:8123"
        with unittest.mock.patch.object(runner, "exchange_ha_auth_code", return_value=True) as ex_mock:
            res = self._req(
                "GET",
                "/auth/callback",
                query_params={"code": "c1", "state": state},
                headers={"Host": "ha:8098"},
            )
        self.assertEqual(res["statusCode"], 302)
        ex_mock.assert_called_once()
        self.assertEqual(ex_mock.call_args.kwargs.get("ha_base_url"), "http://ha-from-gw:8123")
        self.assertEqual(ex_mock.call_args.kwargs.get("fallback_base_url"), "http://ha")


    def test_v254_quiet_http_server_and_flexible_ha_public_url(self) -> None:
        import local_auth
        import runner

        self.assertEqual(
            local_auth.resolve_ha_public_base({"Host": "localhost:8098"}, ha_public_url=""),
            "http://localhost",
        )
        self.assertEqual(
            local_auth.resolve_ha_public_base({"Host": "localhost:8098"}, ha_public_url="ha.local"),
            "http://ha.local",
        )
        self.assertEqual(
            local_auth.resolve_ha_public_base(
                {"Host": "ha.local", "X-Forwarded-Proto": "https"},
                ha_public_url="ha.local",
            ),
            "https://ha.local",
        )
        self.assertEqual(
            local_auth.resolve_ha_public_base({"Host": "localhost:8098"}, ha_public_url="http://localhost:8123/"),
            "http://localhost:8123",
        )

        srv = runner._QuietThreadingHTTPServer.__new__(runner._QuietThreadingHTTPServer)
        with unittest.mock.patch.object(runner.ThreadingHTTPServer, "handle_error") as super_err:
            try:
                raise ConnectionResetError(104, "Connection reset by peer")
            except ConnectionResetError:
                srv.handle_error(None, ("127.0.0.1", 52682))
            super_err.assert_not_called()

            try:
                raise BrokenPipeError(32, "Broken pipe")
            except BrokenPipeError:
                srv.handle_error(None, ("127.0.0.1", 52683))
            super_err.assert_not_called()

            try:
                raise RuntimeError("unexpected")
            except RuntimeError:
                srv.handle_error(None, ("127.0.0.1", 52684))
            super_err.assert_called_once()

    def test_v255_call_service_retry_and_window_override_log(self) -> None:
        import local_storage

        gw = DeviceGateway(ha_url="http://ha.local:8123", ha_token="tok", timeout=1.0)
        calls = {"n": 0}

        def fake_rest(path: str, method: str = "GET", body=None):
            calls["n"] += 1
            if calls["n"] == 1:
                return 0, {"error": "timed out"}
            return 200, []

        with unittest.mock.patch.object(gw, "_rest_json", side_effect=fake_rest), unittest.mock.patch("ha_client.time.sleep") as m_sleep:
            ok, meta = gw.call_service("remote", "send_command", {"entity_id": "remote.test"})
        self.assertTrue(ok)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(meta.get("attempts"), 2)
        m_sleep.assert_called_once()

        with unittest.mock.patch.object(gw, "_rest_json", return_value=(404, {"error": "not found"})), unittest.mock.patch("ha_client.time.sleep") as m_sleep:
            ok404, meta404 = gw.call_service("remote", "send_command", {"entity_id": "remote.test"})
        self.assertFalse(ok404)
        self.assertNotIn("attempts", meta404)
        m_sleep.assert_not_called()

        self.store.upsert_device({
            "device_id": "lg_bed",
            "device_name": "AC Bedroom",
            "remote_entity": "remote.bed",
            "temperature_sensor": "sensor.bed_t",
            "season_mode": "winter",
            "assumed_is_on": False,
        })
        self.store.upsert_regulation_rule({
            "device_id": "lg_bed",
            "device_name": "AC Bedroom",
            "window_start": "21:00",
            "window_end": "10:00",
        })
        res = self._req("POST", "/settings", body_text="action=control_modes&device_id=lg_bed&mode_cmd=cycle_start")
        self.assertEqual(res["statusCode"], 302)
        logs = local_storage.read_recent_logs(tail=20)
        self.assertTrue(
            any(
                l.get("event") == "ic_window_override"
                and (l.get("data") or {}).get("device_id") == "lg_bed"
                and (l.get("data") or {}).get("action") == "cycle_start"
                for l in logs
            )
        )


    def test_v256_stage2_ed25519_cidrs_handoff_and_admin_check(self) -> None:
        import base64
        import json
        import os
        import tempfile
        import time
        import urllib.parse
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        import config as cfg_mod
        import local_auth
        import local_storage
        import runner

        def _b64u(b: bytes) -> str:
            return base64.urlsafe_b64encode(b).decode("ascii").rstrip("=")

        def _sign_token(priv: Ed25519PrivateKey, kid: str, aud: str, jti: str, ttl: int = 30) -> str:
            now = int(time.time())
            h = _b64u(json.dumps({"alg": "EdDSA", "typ": "JWT", "kid": kid}, separators=(",", ":")).encode("utf-8"))
            p = _b64u(json.dumps({"iss": "climate-superadmin", "aud": aud, "iat": now, "exp": now + ttl, "jti": jti}, separators=(",", ":")).encode("utf-8"))
            sig = _b64u(priv.sign(f"{h}.{p}".encode("ascii")))
            return f"{h}.{p}.{sig}"

        # 1. Persistent SECRET_KEY auto-generation
        with tempfile.TemporaryDirectory() as tmp:
            db_p = os.path.join(tmp, "smart_ic_local.db")
            with unittest.mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("SECRET_KEY", None)
                k1 = cfg_mod.resolve_or_create_secret_key(db_p)
                k2 = cfg_mod.resolve_or_create_secret_key(db_p)
            self.assertGreaterEqual(len(k1), 64)
            self.assertEqual(k1, k2)

        # 2. /health exposes instance_uuid, host_id, runtime_mode
        h_res = self._req("GET", "/health")
        self.assertEqual(h_res["statusCode"], 200)
        h_data = json.loads(h_res["body"])
        inst_uuid = h_data.get("instance_uuid")
        self.assertTrue(inst_uuid)
        self.assertTrue(h_data.get("host_id"))
        self.assertIn(h_data.get("runtime_mode"), ("ha_addon", "standalone"))

        # 3. Pair code burn after 3 wrong attempts, then successful pair with disabled 192.168.1.0/24
        priv = Ed25519PrivateKey.generate()
        pub_b64 = _b64u(priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
        kid = "ctrl-k1"
        code1, _ = self.store.create_pair_code(ttl_sec=120)
        for _ in range(3):
            bad_p = self._req(
                "POST",
                "/api/v1/auth/pair",
                body_text=json.dumps({"code": "000000", "kid": kid, "pubkey_b64": pub_b64}),
                client_ip="192.168.1.50",
            )
            self.assertEqual(bad_p["statusCode"], 403)
        # Even the real code is now burned
        burned_p = self._req(
            "POST",
            "/api/v1/auth/pair",
            body_text=json.dumps({"code": code1, "kid": kid, "pubkey_b64": pub_b64}),
            client_ip="192.168.1.50",
        )
        self.assertEqual(burned_p["statusCode"], 403)

        code2, _ = self.store.create_pair_code(ttl_sec=120)
        ok_p = self._req(
            "POST",
            "/api/v1/auth/pair",
            body_text=json.dumps({"code": code2, "kid": kid, "pubkey_b64": pub_b64, "label": "Superadmin"}),
            client_ip="192.168.1.50",
        )
        self.assertEqual(ok_p["statusCode"], 200)
        ctrl = self.store.get_trusted_controller(kid)
        self.assertIsNotNone(ctrl)
        self.assertEqual(ctrl["allowed_cidrs"], [{"cidr": "192.168.1.50/32", "enabled": True, "auto_kid": kid}])

        # 4. Untrusted IP (outside auto-added 192.168.1.50/32) -> 403 ip_not_allowed even with valid Ed25519
        tok1 = _sign_token(priv, kid, inst_uuid, "jti-1")
        r_denied = self._req(
            "POST",
            "/api/v1/auth/handoff",
            headers={"Authorization": f"Bearer {tok1}"},
            client_ip="10.0.0.99",
        )
        self.assertEqual(r_denied["statusCode"], 403)
        self.assertIn("ip_not_allowed", r_denied["body"])

        # Enable 192.168.1.0/24 via System settings UI POST
        res_en = self._req(
            "POST",
            "/settings",
            query_params={"tab": "settings", "section": "system"},
            headers=self._auth_headers(),
            body_text=urllib.parse.urlencode({"action": "save_controller_cidrs", "kid": kid, "new_cidr": "192.168.1.0/24"}),
        )
        self.assertEqual(res_en["statusCode"], 302)

        # Still denied from untrusted IP 10.99.0.5
        tok2 = _sign_token(priv, kid, inst_uuid, "jti-2")
        r_other = self._req(
            "GET",
            "/api/v1/settings/backup",
            headers={"Authorization": f"Bearer {tok2}"},
            client_ip="10.99.0.5",
        )
        self.assertEqual(r_other["statusCode"], 403)

        # Allowed from 192.168.1.50 with valid signature + single-use jti
        tok3 = _sign_token(priv, kid, inst_uuid, "jti-3")
        r_bkp = self._req(
            "GET",
            "/api/v1/settings/backup",
            headers={"Authorization": f"Bearer {tok3}"},
            client_ip="192.168.1.50",
        )
        self.assertEqual(r_bkp["statusCode"], 200)
        self.assertNotIn("trusted_controllers", r_bkp["body"])
        self.assertNotIn(pub_b64, r_bkp["body"])

        # Replay same jti -> 401
        r_replay = self._req(
            "GET",
            "/api/v1/settings/backup",
            headers={"Authorization": f"Bearer {tok3}"},
            client_ip="192.168.1.50",
        )
        self.assertEqual(r_replay["statusCode"], 401)
        self.assertIn("jti_replay", r_replay["body"])

        # 5. Browser handoff ticket (single-use)
        tok4 = _sign_token(priv, kid, inst_uuid, "jti-4")
        r_ho = self._req(
            "POST",
            "/api/v1/auth/handoff",
            headers={"Authorization": f"Bearer {tok4}"},
            client_ip="192.168.1.50",
        )
        self.assertEqual(r_ho["statusCode"], 200)
        ticket = json.loads(r_ho["body"])["ticket"]

        r_go = self._req("GET", "/auth/handoff", query_params={"ticket": ticket})
        self.assertEqual(r_go["statusCode"], 302)
        self.assertIn(cfg_mod.SETTINGS_COOKIE_NAME, r_go["headers"].get("Set-Cookie", ""))

        r_go2 = self._req("GET", "/auth/handoff", query_params={"ticket": ticket})
        self.assertEqual(r_go2["statusCode"], 401)

        # 6. HA OAuth rejects non-system-admin user
        class _FakeResp:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self): return b'{"access_token": "tok_user"}'

        with unittest.mock.patch("urllib.request.urlopen", return_value=_FakeResp()), unittest.mock.patch.object(
            local_auth, "verify_ha_user_is_admin", return_value=False
        ):
            self.assertFalse(local_auth.exchange_ha_auth_code("c1", "http://ha:8098/", ha_base_url="http://ha:8123"))



    def test_v256_health_listen_ports_and_supervisor_mapping(self) -> None:
        import io
        import runner
        import runner
        import os
        from unittest.mock import patch
        import runner
        runner._LISTEN_PORTS_CACHE["ts"] = 0.0
        runner._LISTEN_PORTS_CACHE["ports"] = None
        r_plain = runner.dispatch_http_request(self.store, self.gw, "GET", "/health")
        self.assertEqual(r_plain["statusCode"], 200)
        d_plain = json.loads(r_plain["body"])
        self.assertEqual(d_plain["listen_port"], 8098)
        self.assertEqual(d_plain["listen_ports"], ["8098"])

        class _FakeCtx:
            def __init__(self, payload: dict):
                self._buf = io.BytesIO(json.dumps(payload).encode("utf-8"))
            def __enter__(self):
                return self._buf
            def __exit__(self, *args):
                return False

        def _fake_urlopen(req, timeout=2.0):
            url = getattr(req, "full_url", str(req))
            if "addons/self/info" in url:
                return _FakeCtx({"result": "ok", "data": {"network": {"8098/tcp": 18098}}})
            return _FakeCtx({})

        runner._LISTEN_PORTS_CACHE["ts"] = 0.0
        runner._LISTEN_PORTS_CACHE["ports"] = None
        with patch.dict(os.environ, {"SUPERVISOR_TOKEN": "sup-tok-test"}):
            with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
                r_sup = runner.dispatch_http_request(self.store, self.gw, "GET", "/health")
        d_sup = json.loads(r_sup["body"])
        self.assertEqual(d_sup["listen_ports"], ["8098", "8098:18098"])



    def test_v258_admin_card_layout_controller_ip_and_clean_labels(self) -> None:
        self.store.upsert_trusted_controller(
            kid="kid-v258",
            pubkey_b64="pub-b64",
            allowed_cidrs=[{"cidr": "172.18.0.0/16", "enabled": True}],
            label="Climate Superadmin",
            controller_ip="172.18.0.5",
        )
        r = self._req("GET", "/settings", query_params={"tab": "settings", "section": "system"}, headers=self._auth_headers())
        self.assertEqual(r["statusCode"], 200)
        body = r["body"]
        self.assertIn("<h3>Администрирование</h3>", body)
        self.assertIn("172.18.0.5", body)
        self.assertIn("авторизован:", body)
        self.assertIn("flex-direction:row", body)
        self.assertNotIn("instance_uuid", body)
        self.assertNotIn("host_id", body)
        self.assertNotIn("kid-v258", body.replace('value="kid-v258"', ""))


    def test_v259_auto_kid_cidr_on_pair_and_multi_controller(self) -> None:
        import base64
        import time as _t
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        def _b64u(raw: bytes) -> str:
            return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

        def _sign_tok(priv_k: Ed25519PrivateKey, kid_v: str, aud: str, jti: str) -> str:
            now_i = int(_t.time())
            h_s = _b64u(json.dumps({"alg": "EdDSA", "typ": "JWT", "kid": kid_v}, separators=(",", ":")).encode("utf-8"))
            p_s = _b64u(json.dumps({"aud": aud, "iat": now_i, "exp": now_i + 60, "jti": jti}, separators=(",", ":")).encode("utf-8"))
            s_s = _b64u(priv_k.sign(f"{h_s}.{p_s}".encode("ascii")))
            return f"{h_s}.{p_s}.{s_s}"

        def _pair_from(ip: str, kid: str) -> tuple[Ed25519PrivateKey, str]:
            code, _ = self.store.create_pair_code(ttl_sec=120)
            priv = Ed25519PrivateKey.generate()
            pub_raw = priv.public_key().public_bytes(encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw)
            r_p = self._req(
                "POST", "/api/v1/auth/pair",
                body_text=json.dumps({
                    "code": code, "kid": kid, "pubkey_b64": _b64u(pub_raw),
                    "allowed_cidrs": [{"cidr": "192.168.1.0/24", "enabled": False}],
                }),
                client_ip=ip,
            )
            self.assertEqual(r_p["statusCode"], 200)
            return priv, json.loads(r_p["body"])["instance_uuid"]

        priv1, inst_uuid = _pair_from("172.19.0.1", "sa-ic-1")
        priv2, _ = _pair_from("10.8.0.5", "sa-ic-2")

        c1 = self.store.get_trusted_controller("sa-ic-1")
        self.assertTrue(any(x["cidr"] == "172.19.0.1/32" and x["enabled"] and x.get("auto_kid") == "sa-ic-1" for x in c1["allowed_cidrs"]))
        c2 = self.store.get_trusted_controller("sa-ic-2")
        self.assertTrue(any(x["cidr"] == "10.8.0.5/32" and x["enabled"] and x.get("auto_kid") == "sa-ic-2" for x in c2["allowed_cidrs"]))

        tok1 = _sign_tok(priv1, "sa-ic-1", inst_uuid, "jti-259-1")
        r_ho1 = self._req(
            "POST", "/api/v1/auth/handoff",
            headers={"Authorization": f"Bearer {tok1}"}, client_ip="172.19.0.1",
        )
        self.assertEqual(r_ho1["statusCode"], 200)

        r_sys = self._req("GET", "/settings", query_params={"tab": "settings", "section": "system"}, headers=self._auth_headers())
        self.assertIn("(авто)", r_sys["body"])
        self.assertIn("sa-ic-1", r_sys["body"])

        self._req("POST", "/settings", query_params={"tab": "settings", "section": "system"}, headers=self._auth_headers(), body_text="action=revoke_controller&kid=sa-ic-1")
        self.assertIsNone(self.store.get_trusted_controller("sa-ic-1"))
        self.assertIsNotNone(self.store.get_trusted_controller("sa-ic-2"))
        tok2 = _sign_tok(priv2, "sa-ic-2", inst_uuid, "jti-259-2")
        r_ho2 = self._req(
            "POST", "/api/v1/auth/handoff",
            headers={"Authorization": f"Bearer {tok2}"}, client_ip="10.8.0.5",
        )
        self.assertEqual(r_ho2["statusCode"], 200)


    def test_v262_controller_can_read_rooms(self) -> None:
        import base64
        import time as _t
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        def _b64u(raw: bytes) -> str:
            return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

        code_r = self._req(
            "POST",
            "/settings",
            query_params={"tab": "settings", "section": "system"},
            headers=self._auth_headers(),
            body_text="action=gen_pair_code",
        )
        self.assertEqual(code_r["statusCode"], 302)
        pair_code = urllib.parse.parse_qs(urllib.parse.urlparse(code_r["headers"]["Location"]).query)["pair_code"][0]

        priv = Ed25519PrivateKey.generate()
        pub_b64 = _b64u(priv.public_key().public_bytes(encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw))
        pair_r = self._req(
            "POST",
            "/api/v1/auth/pair",
            body_text=json.dumps({"code": pair_code, "kid": "sa-rooms", "pubkey_b64": pub_b64}),
            client_ip="172.19.0.1",
        )
        self.assertEqual(pair_r["statusCode"], 200)
        inst_uuid = json.loads(pair_r["body"])["instance_uuid"]

        now_i = int(_t.time())
        h_s = _b64u(json.dumps({"alg": "EdDSA", "typ": "JWT", "kid": "sa-rooms"}, separators=(",", ":")).encode("utf-8"))
        p_s = _b64u(json.dumps({"aud": inst_uuid, "iat": now_i, "exp": now_i + 60, "jti": "jti-rooms-1"}, separators=(",", ":")).encode("utf-8"))
        s_s = _b64u(priv.sign(f"{h_s}.{p_s}".encode("ascii")))
        tok = f"{h_s}.{p_s}.{s_s}"

        rooms_r = self._req(
            "GET",
            "/api/v1/rooms",
            headers={"Authorization": f"Bearer {tok}"},
            client_ip="172.19.0.1",
        )
        self.assertEqual(rooms_r["statusCode"], 200)
        self.assertTrue(json.loads(rooms_r["body"]).get("ok"))


    def test_v261_pair_code_modal_and_logs_download_button(self) -> None:
        r_sys = self._req("GET", "/settings", query_params={"tab": "settings", "section": "system"}, headers=self._auth_headers())
        self.assertEqual(r_sys["statusCode"], 200)
        self.assertIn('href="/api/v1/logs?download=1"', r_sys["body"])
        self.assertIn("Скачать журнал (.jsonl)", r_sys["body"])
        dl_logs = self._req("GET", "/api/v1/logs", query_params={"download": "1"}, headers=self._auth_headers())
        self.assertEqual(dl_logs["statusCode"], 200)
        self.assertIn("smart-ic_local_", dl_logs["headers"]["Content-Disposition"])
        self.assertIn("_logs.jsonl", dl_logs["headers"]["Content-Disposition"])


    def test_v274_log_health_isolation_by_device_room_and_global(self) -> None:
        import local_storage
        from local_storage import append_log, get_daily_log_health

        self.store.upsert_room({"room_alias": "r_cab", "room_name": "Кабинет"})
        self.store.upsert_room({"room_alias": "r_liv", "room_name": "Гостиная"})
        self.store.upsert_remote({"remote_alias": "rem1", "remote_name": "Пульт 1", "remote_entity": "remote.r1", "temperature_sensor": "sensor.t1"})
        self.store.upsert_remote({"remote_alias": "rem2", "remote_name": "Пульт 2", "remote_entity": "remote.r2", "temperature_sensor": "sensor.t2"})
        self.store.upsert_air_conditioner({"ac_alias": "ac1", "ac_name": "Кабинет", "ir_vendor": "LG"})
        self.store.upsert_air_conditioner({"ac_alias": "ac2", "ac_name": "Гостиная", "ir_vendor": "LG"})
        self.store.upsert_device({"device_id": "ac_cab", "device_name": "Кабинет", "remote_alias": "rem1", "ac_alias": "ac1", "room_alias": "r_cab"})
        self.store.upsert_device({"device_id": "ac_liv", "device_name": "Гостиная", "remote_alias": "rem2", "ac_alias": "ac2", "room_alias": "r_liv"})

        # 1. Warn on ac_liv must NOT pollute ac_cab control badge
        append_log("ic_unconfirmed_forced_off", {"device_id": "ac_liv", "ok": True}, level="warn")
        r_cab_1 = self._req("GET", "/settings", query_params={"tab": "control", "device_id": "ac_cab"})
        r_liv_1 = self._req("GET", "/settings", query_params={"tab": "control", "device_id": "ac_liv"})
        self.assertIn('<span class="badge on">ОК</span>', r_cab_1["body"])
        self.assertIn("Лог: Предупреждения", r_liv_1["body"])
        self.assertIn("ic_unconfirmed_forced_off", r_liv_1["body"])

        # 2. Room-level warn affects only devices in that room
        append_log("room_sensor_warn", {"room_alias": "r_cab", "diff": 1.5}, level="warn")
        r_cab_2 = self._req("GET", "/settings", query_params={"tab": "control", "device_id": "ac_cab"})
        r_liv_2 = self._req("GET", "/settings", query_params={"tab": "control", "device_id": "ac_liv"})
        self.assertIn("Лог: Предупреждения", r_cab_2["body"])
        self.assertIn("room_sensor_warn", r_cab_2["body"])
        self.assertIn("ic_unconfirmed_forced_off", r_liv_2["body"])
        self.assertNotIn("room_sensor_warn", r_liv_2["body"])

        # 3. Cold rescan when legacy flat log_health.json exists
        hp = Path(local_storage.LOCAL_LOG_DIR) / "log_health.json"
        hp.write_text('{"last_warn": {"ts": "2026-12-31T00:00:00Z", "level": "warn", "event": "legacy"}}', encoding="utf-8")
        tz = self.store.get_active_tz()
        self.assertEqual(get_daily_log_health(tz, device_id="ac_cab", room_alias="r_cab")["event"]["event"], "room_sensor_warn")
        self.assertEqual(get_daily_log_health(tz, device_id="ac_liv", room_alias="r_liv")["event"]["event"], "ic_unconfirmed_forced_off")

        # 4. Global error applies ONLY to header system badge and /health, NOT to device/room badges
        append_log("cron_loop_error", {"error": "boom"}, level="error")
        r_cab_3 = self._req("GET", "/settings", query_params={"tab": "control", "device_id": "ac_cab"})
        r_liv_3 = self._req("GET", "/settings", query_params={"tab": "control", "device_id": "ac_liv"})
        self.assertIn("Система: Ошибки", r_cab_3["body"])
        self.assertIn('id="sysLogHealthPop"', r_cab_3["body"])
        self.assertIn("cron_loop_error", r_cab_3["body"])
        self.assertIn("Лог: Предупреждения", r_cab_3["body"])
        self.assertNotIn("Лог: Ошибки", r_cab_3["body"])
        self.assertIn("Система: Ошибки", r_liv_3["body"])
        self.assertNotIn("Лог: Ошибки", r_liv_3["body"])
        self.assertEqual(get_daily_log_health(tz, scope="global")["status"], "error")
        self.assertEqual(get_daily_log_health(tz)["status"], "error")

    def test_v274_ha_ping_status_health_and_system_ui(self) -> None:
        import io
        import os
        import urllib.error
        import urllib.request
        import runner

        with unittest.mock.patch.dict(os.environ, {"HA_URL": "", "SUPERVISOR_TOKEN": ""}, clear=False):
            with unittest.mock.patch.object(urllib.request, "urlopen", side_effect=AssertionError("Must not call network when HA_URL is unset")):
                gw_unset = DeviceGateway()
                st_unset = gw_unset.ping_status(timeout=2.5)
        self.assertIsNone(st_unset["ha_ok"])
        self.assertEqual(st_unset["ha_target"], "")
        self.assertIn("Не настроен", st_unset["ha_error"])

        gw_dns = DeviceGateway(ha_url="http://ha:8123", ha_token="secret-tok")
        with unittest.mock.patch.object(urllib.request, "urlopen", side_effect=urllib.error.URLError("[Errno -2] Name or service not known")):
            st_dns = gw_dns.ping_status(timeout=2.5)
        self.assertFalse(st_dns["ha_ok"])
        self.assertEqual(st_dns["ha_target"], "http://ha:8123")
        self.assertIn("DNS: не найден хост ha", st_dns["ha_error"])

        with unittest.mock.patch.object(urllib.request, "urlopen", side_effect=urllib.error.HTTPError("http://ha:8123/api/", 401, "Unauthorized", {}, io.BytesIO(b""))):
            st_401 = gw_dns.ping_status(timeout=2.5)
        self.assertFalse(st_401["ha_ok"])
        self.assertIn("HTTP 401", st_401["ha_error"])

        with unittest.mock.patch.object(urllib.request, "urlopen", side_effect=urllib.error.HTTPError("http://ha:8123/api/", 401, "Unauthorized", {}, io.BytesIO(b""))):
            h_res = runner.dispatch_http_request(self.store, gw_dns, "GET", "/health")
            self.assertEqual(h_res["statusCode"], 200)
            h_json = json.loads(h_res["body"])
            self.assertFalse(h_json["ha_ok"])
            self.assertEqual(h_json["ha_target"], "http://ha:8123")
            self.assertIn("HTTP 401", h_json["ha_error"])

            sys_res = runner.dispatch_http_request(
                self.store,
                gw_dns,
                "GET",
                "/settings",
                query_params={"tab": "settings", "section": "system"},
                headers=self._auth_headers(),
            )
            self.assertEqual(sys_res["statusCode"], 200)
            self.assertIn("Связь с Home Assistant", sys_res["body"])
            self.assertIn("API HA:", sys_res["body"])
            self.assertIn("Нет связи", sys_res["body"])
            self.assertIn("http://ha:8123", sys_res["body"])
            self.assertIn("HTTP 401", sys_res["body"])

        # When HA is ok, supervisor/core URL is hidden behind API HA: Подключён
        gw_ok = DeviceGateway(ha_url="http://supervisor/core", ha_token="ok-tok")
        with unittest.mock.patch.object(gw_ok, "ping_status", return_value={"ha_ok": True, "ha_target": "http://supervisor/core", "ha_error": ""}),              unittest.mock.patch.object(gw_ok, "get_location_name", return_value="Home"):
            sys_ok = runner.dispatch_http_request(
                self.store,
                gw_ok,
                "GET",
                "/settings",
                query_params={"tab": "settings", "section": "system"},
                headers=self._auth_headers(),
            )
            self.assertEqual(sys_ok["statusCode"], 200)
            self.assertIn("API HA:", sys_ok["body"])
            self.assertIn("Подключён", sys_ok["body"])
            self.assertNotIn("http://supervisor/core", sys_ok["body"])


    def test_v276_reliable_window_exit_and_sandbox_header_badge(self) -> None:
        import settings_ui
        from local_storage import read_recent_logs

        # 1. Missed grace after downtime: active cycle in DB + out-of-window after grace -> must log 2 events and turn OFF
        self.gw.states["remote.ac_exit"] = {"entity_id": "remote.ac_exit", "state": "on"}
        self.gw.states["sensor.ac_exit_t"] = {"entity_id": "sensor.ac_exit_t", "state": "19.0"}
        self.store.upsert_remote({
            "remote_alias": "rem_exit",
            "remote_name": "Пульт Exit",
            "remote_entity": "remote.ac_exit",
            "temperature_sensor": "sensor.ac_exit_t",
        })
        self.store.upsert_air_conditioner({"ac_alias": "ac_exit_unit", "ac_name": "AC Exit", "ir_vendor": "LG"})
        self.store.upsert_device({
            "device_id": "ac_exit",
            "device_name": "AC Exit",
            "remote_alias": "rem_exit",
            "ac_alias": "ac_exit_unit",
            "season_mode": "winter",
            "assumed_is_on": True,
        })
        self.store.upsert_regulation_rule({
            "device_id": "ac_exit",
            "device_name": "AC Exit",
            "auto_enabled": True,
            "window_start": "21:00",
            "window_end": "10:00",
            "min_hold_minutes": 15,
        })
        self.store.upsert_control_state("ac_exit", {"fsm_state": "ACTIVE_ON"})
        tz = self.store.get_active_tz()
        # 11:30 is well past grace [10:00; 10:15)
        late_local = datetime(2027, 1, 2, 11, 30, tzinfo=tz)
        res_late = evaluate_and_apply_ic_control(
            self.store,
            self.gw,
            dev=self.store.get_device_state("ac_exit"),
            rule=self.store.get_regulation_rule("ac_exit"),
            ctrl=self.store.get_control_state("ac_exit"),
            raw_temp_c=19.0,
            now_utc=late_local.astimezone(timezone.utc),
            in_window=False,
            now_local=late_local,
            remote_entity="remote.ac_exit",
            remote_available=True,
        )
        self.assertEqual(res_late.get("action"), "off")
        self.assertFalse(res_late.get("assumed_is_on"))
        ctrl_after = self.store.get_control_state("ac_exit")
        self.assertEqual(ctrl_after.get("fsm_state"), "OUT_OF_WINDOW")
        self.assertTrue(bool(ctrl_after.get("window_end_reached_at")))
        self.assertTrue(bool(ctrl_after.get("window_exit_handled_at")))
        self.assertEqual(ctrl_after.get("window_exit_status"), "missed_grace")

        logs = read_recent_logs(tail=50)
        ev_reached = [l for l in logs if l.get("event") == "ic_window_end_reached" and (l.get("data") or {}).get("device_id") == "ac_exit"]
        ev_handled = [l for l in logs if l.get("event") == "ic_window_exit_handled" and (l.get("data") or {}).get("device_id") == "ac_exit"]
        self.assertEqual(len(ev_reached), 1)
        self.assertTrue((ev_reached[0].get("data") or {}).get("missed_grace"))
        self.assertEqual(len(ev_handled), 1)
        self.assertEqual((ev_handled[0].get("data") or {}).get("status"), "missed_grace")

        # 2. Manual ON during daytime when already OUT_OF_WINDOW and exit already handled -> stays passive
        self.store.update_device_power("ac_exit", assumed_is_on=True, mark_command=True)
        day_local = datetime(2027, 1, 2, 13, 0, tzinfo=tz)
        res_day = evaluate_and_apply_ic_control(
            self.store,
            self.gw,
            dev=self.store.get_device_state("ac_exit"),
            rule=self.store.get_regulation_rule("ac_exit"),
            ctrl=self.store.get_control_state("ac_exit"),
            raw_temp_c=19.0,
            now_utc=day_local.astimezone(timezone.utc),
            in_window=False,
            now_local=day_local,
            remote_entity="remote.ac_exit",
            remote_available=True,
        )
        self.assertEqual(res_day.get("action"), "none")
        self.assertTrue(res_day.get("assumed_is_on"))

        # 3. Re-entering active window clears window_end_reached_at / window_exit_handled_at
        in_win_local = datetime(2027, 1, 2, 21, 5, tzinfo=tz)
        evaluate_and_apply_ic_control(
            self.store,
            self.gw,
            dev=self.store.get_device_state("ac_exit"),
            rule=self.store.get_regulation_rule("ac_exit"),
            ctrl=self.store.get_control_state("ac_exit"),
            raw_temp_c=19.0,
            now_utc=in_win_local.astimezone(timezone.utc),
            in_window=True,
            now_local=in_win_local,
            remote_entity="remote.ac_exit",
            remote_available=True,
        )
        ctrl_in = self.store.get_control_state("ac_exit")
        self.assertIsNone(ctrl_in.get("window_end_reached_at"))
        self.assertIsNone(ctrl_in.get("window_exit_handled_at"))
        self.assertEqual(ctrl_in.get("window_exit_status"), "")

        # 4. Sandbox header merges (SB) into orange version badge and CSS allows wrapping
        with unittest.mock.patch.object(settings_ui, "SANDBOX_MODE", True):
            r_sb = self._req("GET", "/settings", query_params={"tab": "control"})
        self.assertEqual(r_sb["statusCode"], 200)
        self.assertIn("(SB)", r_sb["body"])
        self.assertIn("background:#f59e0b", r_sb["body"])
        self.assertNotIn(">SANDBOX<", r_sb["body"])

        css_txt = (Path(__file__).resolve().parent.parent / "smart_ic_local_bridge" / "src" / "assets" / "app.css").read_text(encoding="utf-8")
        self.assertIn(".brand{display:flex;flex-wrap:wrap;", css_txt)
        self.assertIn("white-space:nowrap", css_txt)


    def test_v277_api_rooms_includes_control_state_catalog_and_sensors(self) -> None:
        import local_storage
        import base64
        import time as _t
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        def _b64u(raw: bytes) -> str:
            return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

        self.store.upsert_room({"room_alias": "bedroom", "room_name": "Спальня", "ha_area_id": "area_bed", "ha_area_name": "Спальня"})
        self.store.upsert_room_sensor({
            "sensor_id": "sens_bed_co2",
            "room_alias": "bedroom",
            "sensor_type": "co2",
            "entity_id": "sensor.bed_co2",
            "ha_name": "CO2 Спальня",
            "enabled": True,
        })
        now_dt = datetime.now(timezone.utc)
        self.store.append_room_sensor_telemetry_batch([{
            "sensor_id": "sens_bed_co2",
            "room_alias": "bedroom",
            "sensor_type": "co2",
            "ts": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "value_num": 612.0,
            "value_text": "612",
            "status": "ok",
            "expires_at": int(now_dt.timestamp()) + 3600,
        }])
        self.store.upsert_remote({"remote_alias": "rem_bed", "remote_name": "Пульт", "remote_entity": "remote.bed"})
        self.store.upsert_air_conditioner({"ac_alias": "ac_bed", "ac_name": "Конд"})
        self.store.upsert_device({
            "device_id": "bed_ac",
            "device_name": "Кондиционер Спальня",
            "remote_alias": "rem_bed",
            "ac_alias": "ac_bed",
            "room_alias": "bedroom",
            "assumed_is_on": True,
            "target_temp_c": 21.0,
        })
        self.store.upsert_control_state("bed_ac", {"fsm_state": "ACTIVE_ON", "last_reason": "relay_winter_on"})
        self.store.upsert_regulation_rule({"device_id": "bed_ac", "window_start": "21:00", "window_end": "10:00", "manual_run": False})

        priv = Ed25519PrivateKey.generate()
        pub_b64 = _b64u(priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))
        self.store.upsert_trusted_controller(kid="kid-v277", pubkey_b64=pub_b64, allowed_cidrs=["127.0.0.1/32"], label="SA")
        inst_uuid = local_storage.resolve_instance_uuid(self.store.db_path)
        hdr = _b64u(json.dumps({"alg": "EdDSA", "typ": "JWT", "kid": "kid-v277"}).encode("utf-8"))
        pld = _b64u(json.dumps({"iss": "climate-superadmin", "aud": inst_uuid, "iat": int(_t.time()), "exp": int(_t.time()) + 60, "jti": "jti-v277-rooms"}).encode("utf-8"))
        sig = _b64u(priv.sign(f"{hdr}.{pld}".encode("ascii")))
        res = self._req("GET", "/api/v1/rooms", headers={"Authorization": f"Bearer {hdr}.{pld}.{sig}"}, client_ip="127.0.0.1")
        self.assertEqual(res["statusCode"], 200)
        data = json.loads(res["body"])
        self.assertTrue(data["ok"])
        self.assertEqual(len(data["rooms"]), 1)
        self.assertEqual(data["rooms"][0]["control_state"]["fsm_state"], "ACTIVE_ON")
        self.assertIn("cal_season", data["rooms"][0])
        self.assertIn("log_health", data["rooms"][0])
        self.assertEqual(data["rooms"][0]["components"]["remote_entity"], "remote.bed")
        self.assertEqual(data["rooms"][0]["rule"]["window_end"], "10:00")
        self.assertEqual(len(data["rooms_catalog"]), 1)
        self.assertEqual(data["rooms_catalog"][0]["room_alias"], "bedroom")
        self.assertEqual(len(data["room_sensors"]), 1)
        self.assertEqual(data["room_sensors"][0]["last_value_num"], 612.0)
        self.assertIsNone(data["weather"])

        self.store.set_weather_config({"source": "manual", "manual_temp_c": -4.5, "safety_enabled": True})
        pld2 = _b64u(json.dumps({"iss": "climate-superadmin", "aud": inst_uuid, "iat": int(_t.time()), "exp": int(_t.time()) + 60, "jti": "jti-v279-w"}).encode("utf-8"))
        sig2 = _b64u(priv.sign(f"{hdr}.{pld2}".encode("ascii")))
        res_w = self._req("GET", "/api/v1/rooms", headers={"Authorization": f"Bearer {hdr}.{pld2}.{sig2}"}, client_ip="127.0.0.1")
        self.assertEqual(res_w["statusCode"], 200)
        dw = json.loads(res_w["body"])
        self.assertEqual(dw["weather"]["source"], "manual")
        self.assertEqual(dw["weather"]["outdoor_temp_c"], -4.5)
        self.assertTrue(dw["weather"]["safety_enabled"])

if __name__ == "__main__":
    unittest.main()

# BUILD_END: bld-20270102T1022Z-5c7e1a9d | tests/test_smoke.py | verify weather block in GET /api/v1/rooms
