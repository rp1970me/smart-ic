# FILE_BUILD: bld-20261224T1322Z-5c1e8a3b | tests/test_techdebt_v5.py
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path

os.environ.setdefault("SMART_IC_AUTH_MODE", "none")

from config import SETTINGS_COOKIE_NAME  # noqa: E402
from ha_client import DeviceGateway  # noqa: E402
from local_auth import create_session_token  # noqa: E402
from local_storage import SCHEMA_VERSION, StateStore  # noqa: E402
from runner import dispatch_http_request  # noqa: E402


class _FakeGw:
    def __init__(self, *, fail_catalog: bool = False) -> None:
        self.fail_catalog = fail_catalog

    def list_available_devices(self) -> dict:
        if self.fail_catalog:
            raise RuntimeError("HA offline")
        return {
            "ir_remotes": [],
            "climate_sensors": [],
            "room_sensor_candidates": [],
            "areas": [{"area_id": "area_bed", "name": "Спальня"}],
            "remote_states": {},
            "sensor_states": {},
        }

    def get_states(self) -> list:
        return []


class SmartIcTechDebtV5Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test_v5.db"
        self.store = StateStore(str(self.db_path))
        self.gw = _FakeGw()

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_schema_v5_fk_and_legacy_offset_drop(self) -> None:
        self.assertEqual(self.store.get_schema_version(), SCHEMA_VERSION)
        self.assertEqual(SCHEMA_VERSION, 5)
        fk_on = int(self.store._conn.execute("PRAGMA foreign_keys").fetchone()[0])
        self.assertEqual(fk_on, 1)
        rule_cols = {
            str(r["name"])
            for r in self.store._conn.execute("PRAGMA table_info(ic_regulation_rules)").fetchall()
        }
        self.assertIn("temp_offset_c", rule_cols)
        self.assertNotIn("temp_offset_winter_c", rule_cols)
        self.assertNotIn("temp_offset_summer_c", rule_cols)

    def test_strict_ha_area_check_blocks_save_when_ha_down(self) -> None:
        down_gw = _FakeGw(fail_catalog=True)
        res = dispatch_http_request(
            self.store,
            down_gw,
            "POST",
            "/settings",
            query_params={"tab": "rooms"},
            headers={"Cookie": f"{SETTINGS_COOKIE_NAME}={create_session_token()}"},
            body_text="action=save_room&room_name=Test&room_alias=t_down&ha_area_id=area_bed",
            client_ip="127.0.0.1",
        )
        self.assertEqual(res["statusCode"], 302)
        self.assertIn("lvl=err", res["headers"]["Location"])
        self.assertIsNone(self.store.get_room("t_down"))

    def test_backup_validation_rejects_dup_area_and_dangling_refs(self) -> None:
        self.store.upsert_room(
            {"room_name": "Спальня", "room_alias": "bedroom", "ha_area_id": "area_bed", "ha_area_name": "Спальня"}
        )
        self.store.upsert_room_sensor(
            {"room_alias": "bedroom", "sensor_type": "temperature", "entity_id": "sensor.t1", "ha_name": "T1"}
        )
        bkp = json.loads(self.store.export_all_settings_backup())

        bad_dup = json.loads(json.dumps(bkp))
        bad_dup["rooms"].append({"room_alias": "other", "room_name": "Other", "ha_area_id": "area_bed"})
        with self.assertRaises(ValueError):
            self.store.import_all_settings_backup(json.dumps(bad_dup))

        bad_ref = json.loads(json.dumps(bkp))
        bad_ref["room_sensors"][0]["room_alias"] = "missing_room"
        with self.assertRaises(ValueError):
            self.store.import_all_settings_backup(json.dumps(bad_ref))

    def test_gateway_60s_cache_and_thread_local_sqlite(self) -> None:
        gw = DeviceGateway("http://localhost:8123", "test-token")
        calls = {"n": 0}

        def _fake_regs() -> dict:
            calls["n"] += 1
            return {"devices": [], "entities": [], "areas": [{"area_id": "a1", "name": "R1"}]}

        gw.fetch_registries = _fake_regs  # type: ignore[method-assign]
        gw.get_states = lambda: []  # type: ignore[method-assign]
        gw.list_available_devices()
        gw.list_available_devices()
        self.assertEqual(calls["n"], 1)
        gw.invalidate_catalog_cache()
        gw.list_available_devices()
        self.assertEqual(calls["n"], 2)

        self.store.upsert_room({"room_name": "R1", "room_alias": "r1"})
        errs: list[Exception] = []

        def _worker() -> None:
            try:
                self.assertIsNotNone(self.store.get_room("r1"))
            except Exception as exc:
                errs.append(exc)
            finally:
                self.store.close_thread_connection()

        t = threading.Thread(target=_worker)
        t.start()
        t.join(timeout=5)
        self.assertEqual(errs, [])

    def test_thread_local_sqlite_cleanup_prevents_leak(self) -> None:
        self.store.upsert_room({"room_name": "R_Leak", "room_alias": "r_leak"})
        for _ in range(10):
            t = threading.Thread(target=lambda: self.store.get_room("r_leak"))
            t.start()
            t.join(timeout=5)
        # Next thread triggers _prune_dead_connections()
        def _final_worker() -> None:
            self.assertIsNotNone(self.store.get_room("r_leak"))
            self.store.close_thread_connection()
        t_last = threading.Thread(target=_final_worker)
        t_last.start()
        t_last.join(timeout=5)
        self.assertLessEqual(len(self.store._conns), 1)


if __name__ == "__main__":
    unittest.main()
# BUILD_END: bld-20261224T1322Z-5c1e8a3b | tests/test_techdebt_v5.py | add thread-local SQLite cleanup test and session auth header
