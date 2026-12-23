# FILE_BUILD: bld-20261223T1545Z-6f2a8c1e | tests/test_weather_season.py
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1] / "smart_ic_local_bridge" / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from automation import run_cron_cycle
from ha_client import DeviceGateway
from local_storage import StateStore, default_ic_regulation_rule


class _FakeGw(DeviceGateway):
    def __init__(self) -> None:
        super().__init__(ha_url="http://localhost:8123", ha_token="tok")
        self.states: dict[str, dict] = {}
        self.calls: list[tuple[str, str, dict]] = []

    def ping(self) -> bool:
        return True

    def get_states(self) -> list[dict]:
        return list(self.states.values())

    def get_state(self, entity_id: str) -> dict | None:
        return self.states.get(entity_id)

    def send_ir_command(self, remote_entity: str, ir_device: str, command: str, *, pronto_hex: str = "", b64_code: str = "", **_kw):
        self.calls.append((remote_entity, ir_device, {"command": command}))
        return {"ok": True, "status": 200}


class SmartIcWeatherSeasonTests(unittest.TestCase):
    def _seed_room(self, store: StateStore, gw: _FakeGw, *, season_mode: str = "summer", target_t: float = 24.0, room_t: str = "26.0") -> None:
        gw.states["remote.r1"] = {"entity_id": "remote.r1", "state": "on"}
        gw.states["sensor.room_t"] = {"entity_id": "sensor.room_t", "state": room_t, "attributes": {"device_class": "temperature"}}
        gw.states["sensor.out_t"] = {"entity_id": "sensor.out_t", "state": "30.0", "attributes": {"device_class": "temperature"}}
        store.upsert_remote({
            "remote_alias": "rem1",
            "remote_name": "Пульт",
            "remote_entity": "remote.r1",
            "temperature_sensor": "sensor.room_t",
        })
        store.upsert_air_conditioner({"ac_alias": "ac1", "ac_name": "Гостиная", "ir_vendor": "LG"})
        store.upsert_device({
            "device_id": "ac1",
            "device_name": "Гостиная",
            "remote_alias": "rem1",
            "ac_alias": "ac1",
            "season_mode": season_mode,
            "target_temp_c": target_t,
            "assumed_is_on": False,
        })
        store.upsert_regulation_rule({
            **default_ic_regulation_rule("ac1", "Гостиная"),
            "window_start": "00:00",
            "window_end": "00:00",
            "hysteresis_c": 1.0,
            "max_off_minutes": 60,
        })

    def test_safety_high_temp_and_hysteresis_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "hi.db")
            gw = _FakeGw()
            try:
                self._seed_room(store, gw, season_mode="summer", target_t=24.0, room_t="26.0")
                store.set_weather_config({
                    "source": "sensor",
                    "entity_id": "sensor.out_t",
                    "safety_enabled": True,
                    "safety_min_temp_c": -15.0,
                    "safety_max_temp_c": 43.0,
                    "safety_hyst_c": 2.0,
                })
                now_utc = datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc)

                # 43.0 C >= 43.0 -> blocked
                gw.states["sensor.out_t"]["state"] = "43.0"
                r1 = run_cron_cycle(store, gw, now_utc=now_utc)
                self.assertEqual(r1["results"][0]["reason"], "compressor_blocked_weather")
                self.assertEqual(len(gw.calls), 0)
                self.assertTrue(store.get_weather_config()["safety_blocked"])

                # 41.5 C in hysteresis corridor (41.0 < 41.5 < 43.0) -> still blocked
                gw.states["sensor.out_t"]["state"] = "41.5"
                r2 = run_cron_cycle(store, gw, now_utc=now_utc + timedelta(minutes=5))
                self.assertEqual(r2["results"][0]["reason"], "compressor_blocked_weather")
                self.assertEqual(len(gw.calls), 0)

                # 41.0 C <= 43.0 - 2.0 -> released, relay summer ON fires
                gw.states["sensor.out_t"]["state"] = "41.0"
                r3 = run_cron_cycle(store, gw, now_utc=now_utc + timedelta(minutes=10))
                self.assertEqual(r3["results"][0]["reason"], "relay_summer_on")
                self.assertEqual(len(gw.calls), 1)
                self.assertFalse(store.get_weather_config()["safety_blocked"])
            finally:
                store.close()

    def test_safety_blocks_max_off_keepalive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "maxoff_safe.db")
            gw = _FakeGw()
            try:
                # Winter, room_t=21.5 < target=22.0 (in deadband above low_thr=21.0), max_off elapsed
                self._seed_room(store, gw, season_mode="winter", target_t=22.0, room_t="21.5")
                now_utc = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
                store.upsert_control_state("ac1", {
                    "fsm_state": "IDLE_OFF",
                    "window_reset_at": (now_utc - timedelta(minutes=90)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "last_reason": "in_deadband",
                })
                store.set_weather_config({
                    "source": "sensor",
                    "entity_id": "sensor.out_t",
                    "winter_warm_c": 15.0,
                    "safety_enabled": True,
                    "safety_min_temp_c": -15.0,
                    "safety_max_temp_c": 43.0,
                    "safety_hyst_c": 2.0,
                })
                gw.states["sensor.out_t"]["state"] = "-16.0"
                res = run_cron_cycle(store, gw, now_utc=now_utc)
                self.assertEqual(res["results"][0]["reason"], "compressor_blocked_weather")
                self.assertEqual(len(gw.calls), 0)
            finally:
                store.close()

    def test_calendar_season_priority_for_max_off_over_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "cal_maxoff.db")
            gw = _FakeGw()
            try:
                # Profile is winter (heating), room_t=21.5 < target=22.0, max_off elapsed
                self._seed_room(store, gw, season_mode="winter", target_t=22.0, room_t="21.5")
                now_july = datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc)
                store.upsert_control_state("ac1", {
                    "fsm_state": "IDLE_OFF",
                    "window_reset_at": (now_july - timedelta(minutes=90)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "last_reason": "in_deadband",
                })
                store.set_season_config({
                    "winter_start": "10-15",
                    "winter_end": "04-14",
                    "summer_start": "04-15",
                    "summer_end": "10-14",
                })
                store.set_weather_config({
                    "source": "manual",
                    "manual_temp_c": 18.0,
                    "winter_warm_c": 15.0,
                    "summer_cool_c": 16.0,
                    "safety_enabled": False,
                })
                # In July calendar season is summer: 18.0 > summer_cool_c(16.0) -> max_off NOT blocked
                r1 = run_cron_cycle(store, gw, now_utc=now_july)
                self.assertEqual(r1["results"][0]["reason"], "max_off_keepalive_on")
                self.assertEqual(len(gw.calls), 1)

                # Reset to IDLE_OFF and set manual_temp_c=15.0 <= summer_cool_c(16.0) -> max_off blocked
                gw.calls.clear()
                store.upsert_device({"device_id": "ac1", "assumed_is_on": False})
                store.upsert_control_state("ac1", {
                    "fsm_state": "IDLE_OFF",
                    "window_reset_at": (now_july - timedelta(minutes=90)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "last_reason": "in_deadband",
                })
                store.set_weather_config({
                    "source": "manual",
                    "manual_temp_c": 15.0,
                    "winter_warm_c": 15.0,
                    "summer_cool_c": 16.0,
                    "safety_enabled": False,
                })
                r2 = run_cron_cycle(store, gw, now_utc=now_july)
                self.assertEqual(r2["results"][0]["reason"], "max_off_blocked_weather")
                self.assertEqual(len(gw.calls), 0)
            finally:
                store.close()

    def test_safety_latch_reset_validation_and_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "bkp.db")
            try:
                # safety_max <= safety_min auto-corrects to > safety_min
                cfg = store.set_weather_config({
                    "source": "manual",
                    "manual_temp_c": 20.0,
                    "safety_enabled": True,
                    "safety_min_temp_c": 20.0,
                    "safety_max_temp_c": 20.0,
                    "safety_hyst_c": 2.5,
                })
                self.assertGreater(cfg["safety_max_temp_c"], cfg["safety_min_temp_c"])

                store.set_weather_safety_blocked(True)
                self.assertTrue(store.get_weather_config()["safety_blocked"])

                # Disabling safety resets active latch
                cfg2 = store.set_weather_config({
                    "source": "manual",
                    "manual_temp_c": 20.0,
                    "safety_enabled": False,
                    "safety_min_temp_c": -15.0,
                    "safety_max_temp_c": 43.0,
                    "safety_hyst_c": 2.5,
                })
                self.assertFalse(cfg2["safety_blocked"])

                # Backup & restore preserves season dates and weather safety fields
                store.set_season_config({
                    "winter_start": "10-15",
                    "winter_end": "04-14",
                    "summer_start": "04-15",
                    "summer_end": "10-14",
                })
                store.set_weather_config({
                    "source": "manual",
                    "manual_temp_c": 21.0,
                    "safety_enabled": True,
                    "safety_min_temp_c": -12.0,
                    "safety_max_temp_c": 41.0,
                    "safety_hyst_c": 3.0,
                })
                bkp = store.export_all_settings_backup()
                store.set_season_config({"winter_start": "", "winter_end": "", "summer_start": "", "summer_end": ""})
                store.set_weather_config({"source": "none", "safety_enabled": False, "safety_min_temp_c": -5.0, "safety_max_temp_c": 35.0, "safety_hyst_c": 1.0})
                store.import_all_settings_backup(bkp)

                sc = store.get_season_config()
                wc = store.get_weather_config()
                self.assertEqual(sc["winter_start"], "10-15")
                self.assertEqual(sc["summer_end"], "10-14")
                self.assertTrue(wc["safety_enabled"])
                self.assertEqual(wc["safety_min_temp_c"], -12.0)
                self.assertEqual(wc["safety_max_temp_c"], 41.0)
                self.assertEqual(wc["safety_hyst_c"], 3.0)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
# BUILD_END: bld-20261223T1545Z-6f2a8c1e | tests/test_weather_season.py | dense weather safety, hysteresis, calendar season max_off, and backup tests
