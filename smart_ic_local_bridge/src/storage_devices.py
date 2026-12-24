# FILE_BUILD: bld-20261224T1240Z-7b4e9a2f | smart_ic_local_bridge/src/storage_devices.py
import json
import math
from typing import Any

from config import DEFAULT_TARGET_TEMP_C
from storage_helpers import _parse_json_dict, _utc_iso, device_row_to_ui_dict
from utils import normalize_target_temp, safe_float


class _DevicesMixin:
    def _enrich_pair_row_locked(self, d: dict[str, Any]) -> dict[str, Any]:
        rem_alias = str(d.get("remote_alias") or "").strip()
        ac_alias = str(d.get("ac_alias") or d.get("ir_device_name") or "").strip()
        d.setdefault("remote_ha_device_id", "")
        d.setdefault("remote_ha_device_name", "")
        d.setdefault("sensor_ha_device_id", "")
        d.setdefault("sensor_ha_device_name", "")
        d.setdefault("entity_mapping_json", "{}")
        d.setdefault("ir_device_name", ac_alias)
        d.setdefault("ir_vendor", "")
        d.setdefault("ir_pronto_winter", "")
        d.setdefault("ir_pronto_summer", "")
        d.setdefault("ir_pronto_off", "")
        d.setdefault("ir_b64_winter", "")
        d.setdefault("ir_b64_summer", "")
        d.setdefault("ir_b64_off", "")
        d.setdefault("ir_cmd_modes_json", "{}")
        d.setdefault("ir_tested_json", "{}")
        em = _parse_json_dict(d.get("entity_mapping_json"))
        if rem_alias:
            r_row = self._conn.execute("SELECT * FROM ic_remotes WHERE remote_alias=?", (rem_alias,)).fetchone()
            if r_row:
                rr = dict(r_row)
                d["remote_ha_device_id"] = str(rr.get("ha_device_id") or "")
                d["remote_ha_device_name"] = str(rr.get("remote_name") or rem_alias)
                d["sensor_ha_device_id"] = str(rr.get("sensor_ha_device_id") or "")
                d["sensor_ha_device_name"] = str(rr.get("sensor_ha_device_name") or "")
                em["remote_entity"] = str(rr.get("remote_entity") or "")
                em["temperature_sensor"] = str(rr.get("temperature_sensor") or "")
                em["humidity_sensor"] = str(rr.get("humidity_sensor") or "")
                d["entity_mapping_json"] = json.dumps(em, ensure_ascii=False)
        if ac_alias:
            a_row = self._conn.execute("SELECT * FROM ic_air_conditioners WHERE ac_alias=?", (ac_alias,)).fetchone()
            if a_row:
                ar = dict(a_row)
                d["ac_alias"] = ac_alias
                d["ir_device_name"] = ac_alias
                if ar.get("ac_name"):
                    d["device_name"] = str(ar["ac_name"])
                d["ir_vendor"] = str(ar.get("ir_vendor") or "")
                d["ir_pronto_winter"] = str(ar.get("ir_pronto_winter") or "")
                d["ir_pronto_summer"] = str(ar.get("ir_pronto_summer") or "")
                d["ir_pronto_off"] = str(ar.get("ir_pronto_off") or "")
                d["ir_b64_winter"] = str(ar.get("ir_b64_winter") or "")
                d["ir_b64_summer"] = str(ar.get("ir_b64_summer") or "")
                d["ir_b64_off"] = str(ar.get("ir_b64_off") or "")
                d["ir_cmd_modes_json"] = str(ar.get("ir_cmd_modes_json") or "{}")
                d["ir_tested_json"] = str(ar.get("ir_tested_json") or "{}")
        return d

    def list_device_states(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM ic_devices ORDER BY device_name, device_id").fetchall()
            return [self._enrich_pair_row_locked(dict(r)) for r in rows]

    def get_device_state(self, device_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ic_devices WHERE device_id = ?",
                (str(device_id or "").strip(),),
            ).fetchone()
            return self._enrich_pair_row_locked(dict(row)) if row else None

    def list_remotes(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM ic_remotes ORDER BY remote_name, remote_alias").fetchall()
            return [dict(r) for r in rows]

    def get_remote(self, remote_alias: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ic_remotes WHERE remote_alias = ?",
                (str(remote_alias or "").strip(),),
            ).fetchone()
            return dict(row) if row else None

    def upsert_remote(self, data: dict[str, Any], old_alias: str = "") -> str:
        alias = str(data.get("remote_alias") or "").strip()
        if not alias:
            raise ValueError("remote_alias is required")
        old_a = str(old_alias or "").strip()
        now_iso = _utc_iso()
        with self._lock:
            existing = self.get_remote(old_a or alias) or {}
            rname = str(data.get("remote_name") or existing.get("remote_name") or alias).strip()
            ha_did = str(data.get("ha_device_id", existing.get("ha_device_id", "")) or "").strip()
            rem_eid = str(data.get("remote_entity", existing.get("remote_entity", "")) or "").strip()
            sens_did = str(data.get("sensor_ha_device_id", existing.get("sensor_ha_device_id", "")) or "").strip()
            sens_name = str(data.get("sensor_ha_device_name", existing.get("sensor_ha_device_name", "")) or "").strip()
            temp_s = str(data.get("temperature_sensor", existing.get("temperature_sensor", "")) or "").strip()
            hum_s = str(data.get("humidity_sensor", existing.get("humidity_sensor", "")) or "").strip()
            if old_a and old_a != alias:
                if self._conn.execute("SELECT 1 FROM ic_remotes WHERE remote_alias=?", (alias,)).fetchone():
                    raise ValueError(f"Пульт с алиасом '{alias}' уже существует.")
                self._conn.execute("DELETE FROM ic_remotes WHERE remote_alias=?", (old_a,))
                self._conn.execute("UPDATE ic_devices SET remote_alias=? WHERE remote_alias=?", (alias, old_a))
            self._conn.execute(
                """
                INSERT INTO ic_remotes (
                    remote_alias, remote_name, ha_device_id, remote_entity,
                    sensor_ha_device_id, sensor_ha_device_name,
                    temperature_sensor, humidity_sensor, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(remote_alias) DO UPDATE SET
                    remote_name=excluded.remote_name,
                    ha_device_id=excluded.ha_device_id,
                    remote_entity=excluded.remote_entity,
                    sensor_ha_device_id=excluded.sensor_ha_device_id,
                    sensor_ha_device_name=excluded.sensor_ha_device_name,
                    temperature_sensor=excluded.temperature_sensor,
                    humidity_sensor=excluded.humidity_sensor,
                    updated_at=excluded.updated_at
                """,
                (alias, rname, ha_did, rem_eid, sens_did, sens_name, temp_s, hum_s, now_iso),
            )
            self._conn.commit()
        return alias

    def delete_remote(self, remote_alias: str) -> tuple[bool, str]:
        alias = str(remote_alias or "").strip()
        if not alias:
            return False, "Не указан алиас пульта."
        with self._lock:
            used = self._conn.execute(
                "SELECT device_name, device_id FROM ic_devices WHERE remote_alias=?",
                (alias,),
            ).fetchall()
            if used:
                names = ", ".join(str(r["device_name"] or r["device_id"]) for r in used)
                return False, f"Нельзя удалить пульт «{alias}»: он используется в паре ({names})."
            self._conn.execute("DELETE FROM ic_remotes WHERE remote_alias=?", (alias,))
            self._conn.commit()
        return True, f"Пульт «{alias}» удалён."

    def list_air_conditioners(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM ic_air_conditioners ORDER BY ac_name, ac_alias").fetchall()
            return [dict(r) for r in rows]

    def get_air_conditioner(self, ac_alias: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ic_air_conditioners WHERE ac_alias = ?",
                (str(ac_alias or "").strip(),),
            ).fetchone()
            return dict(row) if row else None

    def upsert_air_conditioner(self, data: dict[str, Any], old_alias: str = "") -> str:
        alias = str(data.get("ac_alias") or data.get("ir_device_name") or "").strip()
        if not alias:
            raise ValueError("ac_alias is required")
        old_a = str(old_alias or "").strip()
        now_iso = _utc_iso()
        with self._lock:
            existing = self.get_air_conditioner(old_a or alias) or {}
            ac_name = str(data.get("ac_name") or data.get("device_name") or existing.get("ac_name") or alias).strip()
            vendor = str(data.get("ir_vendor", existing.get("ir_vendor", "")) or "").strip()
            ir_cmd_modes = data.get("ir_cmd_modes")
            modes_json = json.dumps(ir_cmd_modes, ensure_ascii=False) if isinstance(ir_cmd_modes, dict) else str(data.get("ir_cmd_modes_json") or existing.get("ir_cmd_modes_json") or "{}")
            ir_tested = data.get("ir_tested")
            tested_json = json.dumps(ir_tested, ensure_ascii=False) if isinstance(ir_tested, dict) else str(data.get("ir_tested_json") or existing.get("ir_tested_json") or "{}")
            if old_a and old_a != alias:
                if self._conn.execute("SELECT 1 FROM ic_air_conditioners WHERE ac_alias=?", (alias,)).fetchone():
                    raise ValueError(f"Кондиционер с алиасом '{alias}' уже существует.")
                self._conn.execute("DELETE FROM ic_air_conditioners WHERE ac_alias=?", (old_a,))
                self._conn.execute(
                    "UPDATE ic_devices SET ac_alias=?, device_name=? WHERE ac_alias=?",
                    (alias, ac_name, old_a),
                )
                if (
                    self._conn.execute("SELECT 1 FROM ic_devices WHERE device_id=?", (old_a,)).fetchone()
                    and not self._conn.execute("SELECT 1 FROM ic_devices WHERE device_id=?", (alias,)).fetchone()
                ):
                    self._conn.execute("UPDATE ic_devices SET device_id=? WHERE device_id=?", (alias, old_a))
                    self._conn.execute("UPDATE ic_regulation_rules SET device_id=? WHERE device_id=?", (alias, old_a))
                    self._conn.execute("UPDATE ic_control_state SET device_id=? WHERE device_id=?", (alias, old_a))
                    self._conn.execute("UPDATE ic_telemetry_points SET device_id=? WHERE device_id=?", (alias, old_a))
            else:
                self._conn.execute(
                    "UPDATE ic_devices SET device_name=? WHERE ac_alias=?",
                    (ac_name, alias),
                )
            self._conn.execute(
                """
                INSERT INTO ic_air_conditioners (
                    ac_alias, ac_name, ir_vendor,
                    ir_pronto_winter, ir_pronto_summer, ir_pronto_off,
                    ir_b64_winter, ir_b64_summer, ir_b64_off,
                    ir_cmd_modes_json, ir_tested_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ac_alias) DO UPDATE SET
                    ac_name=excluded.ac_name,
                    ir_vendor=excluded.ir_vendor,
                    ir_pronto_winter=excluded.ir_pronto_winter,
                    ir_pronto_summer=excluded.ir_pronto_summer,
                    ir_pronto_off=excluded.ir_pronto_off,
                    ir_b64_winter=excluded.ir_b64_winter,
                    ir_b64_summer=excluded.ir_b64_summer,
                    ir_b64_off=excluded.ir_b64_off,
                    ir_cmd_modes_json=excluded.ir_cmd_modes_json,
                    ir_tested_json=excluded.ir_tested_json,
                    updated_at=excluded.updated_at
                """,
                (
                    alias,
                    ac_name,
                    vendor,
                    str(data.get("ir_pronto_winter", existing.get("ir_pronto_winter", "")) or "").strip(),
                    str(data.get("ir_pronto_summer", existing.get("ir_pronto_summer", "")) or "").strip(),
                    str(data.get("ir_pronto_off", existing.get("ir_pronto_off", "")) or "").strip(),
                    str(data.get("ir_b64_winter", existing.get("ir_b64_winter", "")) or "").strip(),
                    str(data.get("ir_b64_summer", existing.get("ir_b64_summer", "")) or "").strip(),
                    str(data.get("ir_b64_off", existing.get("ir_b64_off", "")) or "").strip(),
                    modes_json,
                    tested_json,
                    now_iso,
                ),
            )
            self._conn.commit()
        return alias

    def delete_air_conditioner(self, ac_alias: str) -> tuple[bool, str]:
        alias = str(ac_alias or "").strip()
        if not alias:
            return False, "Не указан алиас кондиционера."
        with self._lock:
            used = self._conn.execute(
                "SELECT device_name, device_id FROM ic_devices WHERE ac_alias=?",
                (alias,),
            ).fetchall()
            if used:
                names = ", ".join(str(r["device_name"] or r["device_id"]) for r in used)
                return False, f"Нельзя удалить кондиционер «{alias}»: он используется в паре ({names})."
            self._conn.execute("DELETE FROM ic_air_conditioners WHERE ac_alias=?", (alias,))
            self._conn.commit()
        return True, f"Кондиционер «{alias}» удалён."

    def clone_ir_button_for_ac(self, target_ac_alias: str, target_cmd: str, source_ac_alias: str, source_cmd: str) -> bool:
        cmd_fields = {
            "on_winter": ("ir_pronto_winter", "ir_b64_winter"),
            "on_summer": ("ir_pronto_summer", "ir_b64_summer"),
            "off": ("ir_pronto_off", "ir_b64_off"),
        }
        if target_cmd not in cmd_fields or source_cmd not in cmd_fields:
            return False
        src = self.get_air_conditioner(source_ac_alias)
        tgt = self.get_air_conditioner(target_ac_alias)
        if not src or not tgt:
            return False
        sp_f, sb_f = cmd_fields[source_cmd]
        tp_f, tb_f = cmd_fields[target_cmd]
        pronto = str(src.get(sp_f) or "").strip()
        if not pronto:
            return False
        b64 = str(src.get(sb_f) or "").strip()
        modes = _parse_json_dict(tgt.get("ir_cmd_modes_json"))
        modes[target_cmd] = "manual"
        self.upsert_air_conditioner(
            {
                "ac_alias": target_ac_alias,
                tp_f: pronto,
                tb_f: b64,
                "ir_cmd_modes": modes,
            }
        )
        return True

    def upsert_device(self, data: dict[str, Any]) -> None:
        dev_id = str(data.get("device_id") or "").strip()
        if not dev_id:
            raise ValueError("device_id is required")
        now_iso = _utc_iso()
        with self._lock:
            existing = self.get_device_state(dev_id) or {}
            season_raw = str(data.get("season_mode") or existing.get("season_mode") or "winter").strip().lower()
            season = "summer" if season_raw in ("summer", "cool") else "winter"

            temp_val = data["temperature_c"] if "temperature_c" in data else existing.get("temperature_c")
            if temp_val is not None and not math.isfinite(safe_float(temp_val, float("nan"))):
                temp_val = None
            hum_val = data["humidity_pct"] if "humidity_pct" in data else existing.get("humidity_pct")
            if hum_val is not None and not math.isfinite(safe_float(hum_val, float("nan"))):
                hum_val = None

            ac_alias_val = str(
                data["ac_alias"]
                if "ac_alias" in data
                else (data["ir_device_name"] if "ir_device_name" in data else (existing.get("ac_alias") or existing.get("ir_device_name") or ""))
            ).strip()
            rem_alias_val = str(data.get("remote_alias", existing.get("remote_alias", "")) or "").strip()
            raw_room_al = data.get("room_alias", existing.get("room_alias", ""))
            room_alias_val = str(raw_room_al or "").strip() or None
            has_legacy_rem_fields = any(
                k in data
                for k in (
                    "entity_mapping",
                    "entity_mapping_json",
                    "remote_ha_device_id",
                    "remote_entity",
                    "temperature_sensor",
                    "humidity_sensor",
                )
            )
            if not rem_alias_val and has_legacy_rem_fields:
                rem_alias_val = f"rem_{dev_id}"

            dev_name = str(data.get("device_name") or existing.get("device_name") or dev_id).strip()
            params = (
                dev_id,
                dev_name,
                rem_alias_val,
                ac_alias_val,
                room_alias_val,
                1 if bool(data.get("assumed_is_on", existing.get("assumed_is_on", False))) else 0,
                season,
                normalize_target_temp(data.get("target_temp_c", existing.get("target_temp_c")), DEFAULT_TARGET_TEMP_C),
                1 if bool(data.get("vacation_mode", existing.get("vacation_mode", False))) else 0,
                float(temp_val) if temp_val is not None else None,
                float(hum_val) if hum_val is not None else None,
                data.get("last_command_at", existing.get("last_command_at")),
                now_iso,
            )
            self._conn.execute(
                """
                INSERT INTO ic_devices (
                    device_id, device_name, remote_alias, ac_alias, room_alias,
                    assumed_is_on, season_mode, target_temp_c, vacation_mode,
                    temperature_c, humidity_pct, last_command_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(device_id) DO UPDATE SET
                    device_name=excluded.device_name,
                    remote_alias=excluded.remote_alias,
                    ac_alias=excluded.ac_alias,
                    room_alias=excluded.room_alias,
                    assumed_is_on=excluded.assumed_is_on,
                    season_mode=excluded.season_mode,
                    target_temp_c=excluded.target_temp_c,
                    vacation_mode=excluded.vacation_mode,
                    temperature_c=excluded.temperature_c,
                    humidity_pct=excluded.humidity_pct,
                    last_command_at=excluded.last_command_at,
                    updated_at=excluded.updated_at
                """,
                params,
            )
            if ac_alias_val and not self.get_air_conditioner(ac_alias_val):
                ir_tested = data.get("ir_tested")
                it_json = json.dumps(ir_tested, ensure_ascii=False) if isinstance(ir_tested, dict) else str(data.get("ir_tested_json") or "{}")
                ir_cmd_modes = data.get("ir_cmd_modes")
                modes_json = json.dumps(ir_cmd_modes, ensure_ascii=False) if isinstance(ir_cmd_modes, dict) else str(data.get("ir_cmd_modes_json") or "{}")
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO ic_air_conditioners (
                        ac_alias, ac_name, ir_vendor,
                        ir_pronto_winter, ir_pronto_summer, ir_pronto_off,
                        ir_b64_winter, ir_b64_summer, ir_b64_off,
                        ir_cmd_modes_json, ir_tested_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ac_alias_val,
                        dev_name,
                        str(data.get("ir_vendor") or "").strip(),
                        str(data.get("ir_pronto_winter") or "").strip(),
                        str(data.get("ir_pronto_summer") or "").strip(),
                        str(data.get("ir_pronto_off") or "").strip(),
                        str(data.get("ir_b64_winter") or "").strip(),
                        str(data.get("ir_b64_summer") or "").strip(),
                        str(data.get("ir_b64_off") or "").strip(),
                        modes_json,
                        it_json,
                        now_iso,
                    ),
                )
            if rem_alias_val and has_legacy_rem_fields and not self.get_remote(rem_alias_val):
                em = data.get("entity_mapping")
                if not isinstance(em, dict):
                    em = _parse_json_dict(data.get("entity_mapping_json"))
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO ic_remotes (
                        remote_alias, remote_name, ha_device_id, remote_entity,
                        sensor_ha_device_id, sensor_ha_device_name,
                        temperature_sensor, humidity_sensor, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rem_alias_val,
                        str(data.get("remote_ha_device_name") or rem_alias_val).strip(),
                        str(data.get("remote_ha_device_id") or "").strip(),
                        str(data.get("remote_entity") or em.get("remote_entity") or "").strip(),
                        str(data.get("sensor_ha_device_id") or "").strip(),
                        str(data.get("sensor_ha_device_name") or "").strip(),
                        str(data.get("temperature_sensor") or em.get("temperature_sensor") or "").strip(),
                        str(data.get("humidity_sensor") or em.get("humidity_sensor") or "").strip(),
                        now_iso,
                    ),
                )
            self._conn.commit()

    def update_device_power(self, device_id: str, assumed_is_on: bool, mark_command: bool = True) -> None:
        now_iso = _utc_iso()
        with self._lock:
            if mark_command:
                self._conn.execute(
                    "UPDATE ic_devices SET assumed_is_on=?, last_command_at=?, updated_at=? WHERE device_id=?",
                    (1 if assumed_is_on else 0, now_iso, now_iso, str(device_id)),
                )
            else:
                self._conn.execute(
                    "UPDATE ic_devices SET assumed_is_on=?, updated_at=? WHERE device_id=?",
                    (1 if assumed_is_on else 0, now_iso, str(device_id)),
                )
            self._conn.commit()

    def update_device_readings(self, device_id: str, temp_c: float | None, hum_pct: float | None) -> None:
        now_iso = _utc_iso()
        t_val = float(temp_c) if temp_c is not None and math.isfinite(float(temp_c)) else None
        h_val = float(hum_pct) if hum_pct is not None and math.isfinite(float(hum_pct)) else None
        with self._lock:
            self._conn.execute(
                "UPDATE ic_devices SET temperature_c=?, humidity_pct=?, updated_at=? WHERE device_id=?",
                (t_val, h_val, now_iso, str(device_id)),
            )
            self._conn.commit()

    def rename_device_id(self, old_id: str, new_id: str) -> bool:
        src = str(old_id or "").strip()
        dst = str(new_id or "").strip()
        if not src or not dst:
            return False
        if src == dst:
            return True
        with self._lock:
            exists_src = self._conn.execute("SELECT 1 FROM ic_devices WHERE device_id=?", (src,)).fetchone()
            exists_dst = self._conn.execute("SELECT 1 FROM ic_devices WHERE device_id=?", (dst,)).fetchone()
            if not exists_src or exists_dst:
                return False
            self._conn.execute("UPDATE ic_devices SET device_id=?, ac_alias=? WHERE device_id=?", (dst, dst, src))
            self._conn.execute("UPDATE ic_regulation_rules SET device_id=? WHERE device_id=?", (dst, src))
            self._conn.execute("UPDATE ic_control_state SET device_id=? WHERE device_id=?", (dst, src))
            self._conn.execute("UPDATE ic_telemetry_points SET device_id=? WHERE device_id=?", (dst, src))
            self._conn.commit()
            return True

    def delete_device(self, device_id: str) -> None:
        did = str(device_id or "").strip()
        with self._lock:
            self._conn.execute("DELETE FROM ic_devices WHERE device_id=?", (did,))
            self._conn.execute("DELETE FROM ic_regulation_rules WHERE device_id=?", (did,))
            self._conn.execute("DELETE FROM ic_control_state WHERE device_id=?", (did,))
            self._conn.execute("DELETE FROM ic_telemetry_points WHERE device_id=?", (did,))
            self._conn.commit()

    def clone_ir_button(self, target_device_id: str, target_cmd: str, source_device_id: str, source_cmd: str) -> bool:
        cmd_fields = {
            "on_winter": ("ir_pronto_winter", "ir_b64_winter"),
            "on_summer": ("ir_pronto_summer", "ir_b64_summer"),
            "off": ("ir_pronto_off", "ir_b64_off"),
        }
        if target_cmd not in cmd_fields or source_cmd not in cmd_fields:
            return False
        src = self.get_device_state(source_device_id)
        tgt = self.get_device_state(target_device_id)
        if not src or not tgt:
            return False
        sp_f, sb_f = cmd_fields[source_cmd]
        tp_f, tb_f = cmd_fields[target_cmd]
        pronto = str(src.get(sp_f) or "").strip()
        if not pronto:
            return False
        b64 = str(src.get(sb_f) or "").strip()
        tgt_ui = device_row_to_ui_dict(tgt)
        modes = dict(tgt_ui.get("ir_cmd_modes") or {})
        modes[target_cmd] = "manual"
        tgt_ac = str(tgt.get("ac_alias") or tgt.get("ir_device_name") or tgt.get("device_id") or "").strip()
        if not tgt_ac:
            return False
        self.upsert_air_conditioner(
            {
                "ac_alias": tgt_ac,
                "ac_name": str(tgt.get("device_name") or tgt_ac),
                tp_f: pronto,
                tb_f: b64,
                "ir_cmd_modes": modes,
            }
        )
        if not str(tgt.get("ac_alias") or "").strip():
            self.upsert_device({"device_id": str(tgt["device_id"]), "ac_alias": tgt_ac})
        return True

    def clone_ir_settings(self, target_device_id: str, source_device_id: str) -> bool:
        src = self.get_device_state(source_device_id)
        tgt = self.get_device_state(target_device_id)
        if not src or not tgt:
            return False
        tgt_ac = str(tgt.get("ac_alias") or tgt.get("ir_device_name") or tgt.get("device_id") or "").strip()
        if not tgt_ac:
            return False
        self.upsert_air_conditioner(
            {
                "ac_alias": tgt_ac,
                "ac_name": str(tgt.get("device_name") or tgt_ac),
                "ir_vendor": str(src.get("ir_vendor") or ""),
                "ir_pronto_winter": str(src.get("ir_pronto_winter") or ""),
                "ir_pronto_summer": str(src.get("ir_pronto_summer") or ""),
                "ir_pronto_off": str(src.get("ir_pronto_off") or ""),
                "ir_b64_winter": str(src.get("ir_b64_winter") or ""),
                "ir_b64_summer": str(src.get("ir_b64_summer") or ""),
                "ir_b64_off": str(src.get("ir_b64_off") or ""),
                "ir_cmd_modes_json": str(src.get("ir_cmd_modes_json") or "{}"),
                "ir_tested_json": "{}",
            }
        )
        if not str(tgt.get("ac_alias") or "").strip():
            self.upsert_device({"device_id": str(tgt["device_id"]), "ac_alias": tgt_ac})
        return True
# BUILD_END: bld-20261224T1240Z-7b4e9a2f | smart_ic_local_bridge/src/storage_devices.py | persist nullable room_alias FK on ic_devices
