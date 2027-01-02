# FILE_BUILD: bld-20270102T0655Z-4f8b2c9a | smart_ic_local_bridge/src/storage_profiles.py
import json
import uuid
from typing import Any

from storage_helpers import _parse_json_dict, _parse_ndjson_or_json_rows, _utc_iso, default_ic_regulation_rule
from utils import normalize_hhmm, parse_temp_offset, safe_float, safe_int


class _ProfilesRulesMixin:
    def list_room_profiles(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM ic_room_profiles ORDER BY profile_name, profile_id").fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                params = _parse_json_dict(d.get("params_json"))
                merged = {**params, **d}
                merged["params"] = params
                out.append(merged)
            return out

    def get_room_profile(self, profile_id: str) -> dict[str, Any] | None:
        pid = str(profile_id or "").strip()
        if not pid:
            return None
        for p in self.list_room_profiles():
            if str(p.get("profile_id") or "") == pid:
                return p
        return None

    def export_room_profiles_backup(self) -> str:
        profs = self.list_room_profiles()
        items = []
        for p in profs:
            params = dict(p.get("params") or {})
            items.append(
                {
                    "profile_id": str(p.get("profile_id") or ""),
                    "profile_name": str(p.get("profile_name") or ""),
                    "updated_at": str(p.get("updated_at") or ""),
                    **params,
                }
            )
        return json.dumps(
            {"schema": "smart-ic-profiles-v1", "exported_at": _utc_iso(), "profiles": items},
            ensure_ascii=False,
            indent=2,
        )

    def restore_room_profiles(self, raw_text: str) -> int:
        s = str(raw_text or "").strip()
        if not s:
            return 0
        rows: list[dict[str, Any]] = []
        try:
            parsed = json.loads(s)
            if isinstance(parsed, dict) and isinstance(parsed.get("profiles"), list):
                rows = [x for x in parsed["profiles"] if isinstance(x, dict)]
            elif isinstance(parsed, list):
                rows = [x for x in parsed if isinstance(x, dict)]
            elif isinstance(parsed, dict):
                rows = [parsed]
        except (json.JSONDecodeError, TypeError, ValueError):
            rows = _parse_ndjson_or_json_rows(s)

        existing = self.list_room_profiles()
        existing_ids = {str(p.get("profile_id") or "").strip() for p in existing}
        existing_names = {str(p.get("profile_name") or "").strip() for p in existing}

        count = 0
        skip_keys = {"user_id", "profile_id", "profile_name", "updated_at", "device_id", "ir_hub_id", "sensor_id"}
        for r in rows:
            pid = str(r.get("profile_id") or "").strip() or str(uuid.uuid4())
            if pid in existing_ids:
                pid = str(uuid.uuid4())
            pname = str(r.get("profile_name") or pid).strip()
            if pname in existing_names:
                pname = f"{pname} ({pid})"
            params = {k: v for k, v in r.items() if k not in skip_keys}
            self.upsert_room_profile(pid, pname, params)
            existing_ids.add(pid)
            existing_names.add(pname)
            count += 1
        self._append_log("ic_profiles_restored", {"count": count, "mode": "append"}, level="info")
        return count

    def upsert_room_profile(self, profile_id: str, profile_name: str, params: dict[str, Any]) -> None:
        pid = str(profile_id or "").strip()
        if not pid:
            raise ValueError("profile_id is required")
        now_iso = _utc_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO ic_room_profiles(profile_id, profile_name, params_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(profile_id) DO UPDATE SET
                    profile_name=excluded.profile_name,
                    params_json=excluded.params_json,
                    updated_at=excluded.updated_at
                """,
                (pid, str(profile_name or pid).strip(), json.dumps(params or {}, ensure_ascii=False), now_iso),
            )
            self._conn.commit()

    def find_room_profile_by_name(self, profile_name: str, *, exclude_id: str = "") -> dict[str, Any] | None:
        clean_name = str(profile_name or "").strip().lower()
        excl = str(exclude_id or "").strip()
        if not clean_name:
            return None
        for p in self.list_room_profiles():
            pid = str(p.get("profile_id") or "").strip()
            if excl and pid == excl:
                continue
            if str(p.get("profile_name") or "").strip().lower() == clean_name:
                return p
        return None

    def list_room_profile_usage(self, profile_id: str) -> list[str]:
        pid = str(profile_id or "").strip()
        if not pid:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT device_id, device_name FROM ic_regulation_rules WHERE profile_id=? ORDER BY device_name, device_id",
                (pid,),
            ).fetchall()
            return [str(r["device_name"] or r["device_id"]) for r in rows]

    def get_all_room_profile_usages(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        with self._lock:
            rows = self._conn.execute(
                "SELECT profile_id, device_id, device_name FROM ic_regulation_rules WHERE profile_id IS NOT NULL AND profile_id != '' AND profile_id != 'custom' ORDER BY device_name, device_id"
            ).fetchall()
            for r in rows:
                pid = str(r["profile_id"] or "").strip()
                if pid:
                    out.setdefault(pid, []).append(str(r["device_name"] or r["device_id"]))
        return out

    def rename_room_profile(self, profile_id: str, new_name: str) -> bool:
        pid = str(profile_id or "").strip()
        clean_name = str(new_name or "").strip()
        if not pid or not clean_name:
            return False
        if self.find_room_profile_by_name(clean_name, exclude_id=pid) is not None:
            return False
        now_iso = _utc_iso()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE ic_room_profiles SET profile_name=?, updated_at=? WHERE profile_id=?",
                (clean_name, now_iso, pid),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def update_room_profile_description(self, profile_id: str, new_description: str) -> bool:
        pid = str(profile_id or "").strip()
        if not pid:
            return False
        desc = str(new_description or "").strip()
        now_iso = _utc_iso()
        with self._lock:
            row = self._conn.execute(
                "SELECT params_json FROM ic_room_profiles WHERE profile_id=?",
                (pid,),
            ).fetchone()
            if not row:
                return False
            try:
                params = json.loads(str(row["params_json"] or "{}"))
            except (json.JSONDecodeError, TypeError):
                params = {}
            if not isinstance(params, dict):
                params = {}
            params["description"] = desc
            cur = self._conn.execute(
                "UPDATE ic_room_profiles SET params_json=?, updated_at=? WHERE profile_id=?",
                (json.dumps(params, ensure_ascii=False), now_iso, pid),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def export_all_settings_backup(self) -> str:
        with self._lock:
            local_settings = {
                str(r["key"]): str(r["value"] or "")
                for r in self._conn.execute("SELECT key, value FROM local_settings ORDER BY key").fetchall()
            }
            remotes = [dict(r) for r in self._conn.execute("SELECT * FROM ic_remotes ORDER BY remote_alias").fetchall()]
            air_conditioners = [dict(r) for r in self._conn.execute("SELECT * FROM ic_air_conditioners ORDER BY ac_alias").fetchall()]
            devices = [dict(r) for r in self._conn.execute("SELECT * FROM ic_devices ORDER BY device_id").fetchall()]
            room_profiles = [dict(r) for r in self._conn.execute("SELECT * FROM ic_room_profiles ORDER BY profile_name, profile_id").fetchall()]
            regulation_rules = [dict(r) for r in self._conn.execute("SELECT * FROM ic_regulation_rules ORDER BY device_id").fetchall()]
            rooms = [dict(r) for r in self._conn.execute("SELECT * FROM ic_rooms ORDER BY room_alias").fetchall()]
            room_sensors = [dict(r) for r in self._conn.execute("SELECT * FROM ic_room_sensors ORDER BY room_alias, sensor_id").fetchall()]
        return json.dumps(
            {
                "schema": "smart-ic-settings-v1",
                "exported_at": _utc_iso(),
                "local_settings": local_settings,
                "remotes": remotes,
                "air_conditioners": air_conditioners,
                "devices": devices,
                "room_profiles": room_profiles,
                "regulation_rules": regulation_rules,
                "rooms": rooms,
                "room_sensors": room_sensors,
            },
            ensure_ascii=False,
            indent=2,
        )

    def import_all_settings_backup(self, raw_text: str, *, preserve_instance_name: bool = False) -> dict[str, int]:
        s = str(raw_text or "").strip()
        if not s:
            raise ValueError("Файл настроек пуст.")
        try:
            parsed = json.loads(s)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            raise ValueError(f"Некорректный JSON в файле настроек: {exc}") from exc
        if not isinstance(parsed, dict) or parsed.get("schema") != "smart-ic-settings-v1":
            raise ValueError("Неверный формат файла настроек (ожидается schema: smart-ic-settings-v1).")

        local_settings = parsed.get("local_settings") if isinstance(parsed.get("local_settings"), dict) else {}
        remotes = [r for r in (parsed.get("remotes") or []) if isinstance(r, dict) and str(r.get("remote_alias") or "").strip()]
        acs = [a for a in (parsed.get("air_conditioners") or []) if isinstance(a, dict) and str(a.get("ac_alias") or "").strip()]
        devices = [d for d in (parsed.get("devices") or []) if isinstance(d, dict) and str(d.get("device_id") or "").strip()]
        profiles = [p for p in (parsed.get("room_profiles") or []) if isinstance(p, dict) and str(p.get("profile_id") or "").strip()]
        rules = [r for r in (parsed.get("regulation_rules") or []) if isinstance(r, dict) and str(r.get("device_id") or "").strip()]
        rooms = [r for r in (parsed.get("rooms") or []) if isinstance(r, dict) and str(r.get("room_alias") or "").strip()]
        room_sensors = [s for s in (parsed.get("room_sensors") or []) if isinstance(s, dict) and str(s.get("sensor_id") or "").strip()]

        # Application-level validation before mutating DB
        room_aliases_seen: set[str] = set()
        ha_areas_seen: dict[str, str] = {}
        for r in rooms:
            r_al = str(r.get("room_alias") or "").strip()
            if r_al in room_aliases_seen:
                raise ValueError(f"Дублирующийся room_alias в резервной копии: «{r_al}».")
            room_aliases_seen.add(r_al)
            aid = str(r.get("ha_area_id") or "").strip()
            if aid:
                if aid in ha_areas_seen:
                    raise ValueError(
                        f"Конфликт ha_area_id «{aid}» в резервной копии: указан в «{ha_areas_seen[aid]}» и «{r_al}»."
                    )
                ha_areas_seen[aid] = r_al

        for d in devices:
            d_room = str(d.get("room_alias") or "").strip()
            if d_room and d_room not in room_aliases_seen:
                raise ValueError(
                    f"Устройство «{d.get('device_id')}» ссылается на отсутствующую комнату «{d_room}»."
                )
            d["room_alias"] = d_room or None

        with self._lock:
            valid_stypes = {
                str(r[0]) for r in self._conn.execute("SELECT type_key FROM ic_sensor_types").fetchall()
            }
        for s in room_sensors:
            s_room = str(s.get("room_alias") or "").strip()
            if s_room not in room_aliases_seen:
                raise ValueError(
                    f"Датчик «{s.get('sensor_id')}» ссылается на отсутствующую комнату «{s_room}»."
                )
            s_type = str(s.get("sensor_type") or "").strip().lower()
            if s_type not in valid_stypes:
                raise ValueError(
                    f"Датчик «{s.get('sensor_id')}» использует неизвестный тип «{s_type}»."
                )
            s["sensor_type"] = s_type

        now_iso = _utc_iso()
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM ic_regulation_rules")
            self._conn.execute("DELETE FROM ic_devices")
            self._conn.execute("DELETE FROM ic_air_conditioners")
            self._conn.execute("DELETE FROM ic_remotes")
            self._conn.execute("DELETE FROM ic_room_sensors")
            self._conn.execute("DELETE FROM ic_rooms")
            self._conn.execute("DELETE FROM ic_room_profiles")

            for k, v in local_settings.items():
                key_s = str(k or "").strip()
                if key_s:
                    if preserve_instance_name and key_s == "instance_name":
                        continue
                    self._conn.execute(
                        "INSERT OR REPLACE INTO local_settings(key, value, updated_at) VALUES (?, ?, ?)",
                        (key_s, "" if v is None else str(v), now_iso),
                    )

            def _bulk_restore(table: str, items: list[dict[str, Any]]) -> None:
                cols = [str(c[1]) for c in self._conn.execute(f"PRAGMA table_info({table})").fetchall()]
                if not cols:
                    return
                for item in items:
                    row_map = {c: item[c] for c in cols if c in item}
                    if "updated_at" in cols and not row_map.get("updated_at"):
                        row_map["updated_at"] = now_iso
                    if not row_map:
                        continue
                    use_cols = list(row_map.keys())
                    cols_sql = ", ".join(use_cols)
                    ph_sql = ", ".join("?" for _ in use_cols)
                    self._conn.execute(
                        f"INSERT OR REPLACE INTO {table} ({cols_sql}) VALUES ({ph_sql})",
                        tuple(row_map[c] for c in use_cols),
                    )

            _bulk_restore("ic_rooms", rooms)
            _bulk_restore("ic_remotes", remotes)
            _bulk_restore("ic_air_conditioners", acs)
            _bulk_restore("ic_room_profiles", profiles)
            _bulk_restore("ic_devices", devices)
            _bulk_restore("ic_regulation_rules", rules)
            _bulk_restore("ic_room_sensors", room_sensors)

            valid_dids = [str(d.get("device_id") or "").strip() for d in devices if str(d.get("device_id") or "").strip()]
            if valid_dids:
                ph = ",".join("?" for _ in valid_dids)
                self._conn.execute(f"DELETE FROM ic_telemetry_points WHERE device_id NOT IN ({ph})", tuple(valid_dids))
                self._conn.execute(f"DELETE FROM ic_control_state WHERE device_id NOT IN ({ph})", tuple(valid_dids))
            else:
                self._conn.execute("DELETE FROM ic_telemetry_points")
                self._conn.execute("DELETE FROM ic_control_state")
            valid_rooms = [str(r.get("room_alias") or "").strip() for r in rooms if str(r.get("room_alias") or "").strip()]
            if valid_rooms:
                phr = ",".join("?" for _ in valid_rooms)
                self._conn.execute(f"DELETE FROM ic_room_sensor_telemetry WHERE room_alias NOT IN ({phr})", tuple(valid_rooms))
            else:
                self._conn.execute("DELETE FROM ic_room_sensor_telemetry")

        return {
            "remotes": len(remotes),
            "air_conditioners": len(acs),
            "devices": len(devices),
            "profiles": len(profiles),
            "rules": len(rules),
            "rooms": len(rooms),
            "room_sensors": len(room_sensors),
        }

    def delete_room_profile_with_report(self, profile_id: str) -> tuple[bool, list[str]]:
        pid = str(profile_id or "").strip()
        if not pid:
            return False, []
        with self._lock:
            rows = self._conn.execute(
                "SELECT device_id, device_name FROM ic_regulation_rules WHERE profile_id=? ORDER BY device_name, device_id",
                (pid,),
            ).fetchall()
            detached = [str(r["device_name"] or r["device_id"]) for r in rows]
            cur = self._conn.execute("DELETE FROM ic_room_profiles WHERE profile_id=?", (pid,))
            self._conn.execute(
                "UPDATE ic_regulation_rules SET profile_id='custom' WHERE profile_id=?",
                (pid,),
            )
            self._conn.commit()
            return cur.rowcount > 0, detached

    def delete_room_profile(self, profile_id: str) -> None:
        self.delete_room_profile_with_report(profile_id)

    def get_regulation_rule(self, device_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ic_regulation_rules WHERE device_id = ?",
                (str(device_id or "").strip(),),
            ).fetchone()
            if not row:
                return None
            d = dict(row)
            d["auto_enabled"] = bool(d.get("auto_enabled", 1))
            d["predictive_enabled"] = bool(d.get("predictive_enabled", 1))
            d["manual_run"] = bool(d.get("manual_run", 0))
            return d

    def upsert_regulation_rule(self, rule: dict[str, Any]) -> None:
        did = str(rule.get("device_id") or "").strip()
        if not did:
            raise ValueError("device_id is required")
        base = default_ic_regulation_rule(did, str(rule.get("device_name") or did))
        merged = {**base, **{k: v for k, v in rule.items() if v is not None}}
        now_iso = _utc_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO ic_regulation_rules (
                    device_id, device_name, profile_id, auto_enabled, predictive_enabled,
                    hysteresis_c, overshoot_margin_c, temp_offset_c, window_start, window_end, manual_run, min_hold_minutes,
                    startup_delay_minutes, max_on_minutes, max_off_minutes, plateau_check_minutes,
                    plateau_slope_c_h, plateau_rest_minutes, ols_window_minutes, look_ahead_minutes,
                    min_r2, min_slope_c_h, min_points, smooth_points, gradient_check_min_delta_c,
                    max_retry_count, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(device_id) DO UPDATE SET
                    device_name=excluded.device_name,
                    profile_id=excluded.profile_id,
                    auto_enabled=excluded.auto_enabled,
                    predictive_enabled=excluded.predictive_enabled,
                    hysteresis_c=excluded.hysteresis_c,
                    overshoot_margin_c=excluded.overshoot_margin_c,
                    temp_offset_c=excluded.temp_offset_c,
                    window_start=excluded.window_start,
                    window_end=excluded.window_end,
                    manual_run=excluded.manual_run,
                    min_hold_minutes=excluded.min_hold_minutes,
                    startup_delay_minutes=excluded.startup_delay_minutes,
                    max_on_minutes=excluded.max_on_minutes,
                    max_off_minutes=excluded.max_off_minutes,
                    plateau_check_minutes=excluded.plateau_check_minutes,
                    plateau_slope_c_h=excluded.plateau_slope_c_h,
                    plateau_rest_minutes=excluded.plateau_rest_minutes,
                    ols_window_minutes=excluded.ols_window_minutes,
                    look_ahead_minutes=excluded.look_ahead_minutes,
                    min_r2=excluded.min_r2,
                    min_slope_c_h=excluded.min_slope_c_h,
                    min_points=excluded.min_points,
                    smooth_points=excluded.smooth_points,
                    gradient_check_min_delta_c=excluded.gradient_check_min_delta_c,
                    max_retry_count=excluded.max_retry_count,
                    updated_at=excluded.updated_at
                """,
                (
                    did,
                    str(merged["device_name"]),
                    str(merged["profile_id"] or "custom"),
                    1 if bool(merged["auto_enabled"]) else 0,
                    1 if bool(merged["predictive_enabled"]) else 0,
                    safe_float(merged["hysteresis_c"], 1.0),
                    safe_float(merged["overshoot_margin_c"], 2.0),
                    parse_temp_offset(merged["temp_offset_c"], 0.0),
                    normalize_hhmm(merged["window_start"]) or "22:00",
                    normalize_hhmm(merged["window_end"]) or "10:00",
                    1 if bool(merged.get("manual_run", False)) else 0,
                    max(1, safe_int(merged["min_hold_minutes"], 15)),
                    max(0, safe_int(merged["startup_delay_minutes"], 5)),
                    max(0, safe_int(merged["max_on_minutes"], 90)),
                    max(0, safe_int(merged["max_off_minutes"], 0)),
                    max(0, safe_int(merged["plateau_check_minutes"], 45)),
                    max(0.0, safe_float(merged["plateau_slope_c_h"], 0.08)),
                    max(1, safe_int(merged["plateau_rest_minutes"], 35)),
                    max(10, safe_int(merged["ols_window_minutes"], 30)),
                    max(0, safe_int(merged["look_ahead_minutes"], 15)),
                    min(1.0, max(0.0, safe_float(merged["min_r2"], 0.55))),
                    max(0.0, safe_float(merged["min_slope_c_h"], 0.15)),
                    max(3, safe_int(merged["min_points"], 5)),
                    max(1, safe_int(merged["smooth_points"], 3)),
                    max(0.0, safe_float(merged["gradient_check_min_delta_c"], 0.1)),
                    max(0, safe_int(merged["max_retry_count"], 3)),
                    now_iso,
                ),
            )
            self._conn.commit()

    def get_control_state(self, device_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ic_control_state WHERE device_id = ?",
                (str(device_id or "").strip(),),
            ).fetchone()
            if not row:
                return None
            d = dict(row)
            d["command_mismatch"] = bool(d.get("command_mismatch", 0))
            d["pending_window_off"] = bool(d.get("pending_window_off", 0))
            return d

    def upsert_control_state(self, device_id: str, ctrl: dict[str, Any]) -> None:
        did = str(device_id or "").strip()
        now_iso = _utc_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO ic_control_state (
                    device_id, fsm_state, hold_until, hold_started_at, hold_start_temp_c,
                    retry_count, command_mismatch, window_reset_at, window_override_mode,
                    window_override_until, last_slope_c_h, last_r2, last_predicted_temp_c,
                    last_reason, pending_window_off, remote_unavailable_since,
                    window_end_reached_at, window_exit_handled_at, window_exit_status, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(device_id) DO UPDATE SET
                    fsm_state=excluded.fsm_state,
                    hold_until=excluded.hold_until,
                    hold_started_at=excluded.hold_started_at,
                    hold_start_temp_c=excluded.hold_start_temp_c,
                    retry_count=excluded.retry_count,
                    command_mismatch=excluded.command_mismatch,
                    window_reset_at=excluded.window_reset_at,
                    window_override_mode=excluded.window_override_mode,
                    window_override_until=excluded.window_override_until,
                    last_slope_c_h=excluded.last_slope_c_h,
                    last_r2=excluded.last_r2,
                    last_predicted_temp_c=excluded.last_predicted_temp_c,
                    last_reason=excluded.last_reason,
                    pending_window_off=excluded.pending_window_off,
                    remote_unavailable_since=excluded.remote_unavailable_since,
                    window_end_reached_at=excluded.window_end_reached_at,
                    window_exit_handled_at=excluded.window_exit_handled_at,
                    window_exit_status=excluded.window_exit_status,
                    updated_at=excluded.updated_at
                """,
                (
                    did,
                    str(ctrl.get("fsm_state") or "IDLE_OFF"),
                    ctrl.get("hold_until"),
                    ctrl.get("hold_started_at"),
                    ctrl.get("hold_start_temp_c"),
                    max(0, safe_int(ctrl.get("retry_count"), 0)),
                    1 if bool(ctrl.get("command_mismatch", False)) else 0,
                    ctrl.get("window_reset_at"),
                    ctrl.get("window_override_mode"),
                    ctrl.get("window_override_until"),
                    ctrl.get("last_slope_c_h"),
                    ctrl.get("last_r2"),
                    ctrl.get("last_predicted_temp_c"),
                    str(ctrl.get("last_reason") or ""),
                    1 if bool(ctrl.get("pending_window_off", False)) else 0,
                    ctrl.get("remote_unavailable_since"),
                    ctrl.get("window_end_reached_at"),
                    ctrl.get("window_exit_handled_at"),
                    str(ctrl.get("window_exit_status") or ""),
                    now_iso,
                ),
            )
            self._conn.commit()
# BUILD_END: bld-20270102T0655Z-4f8b2c9a | smart_ic_local_bridge/src/storage_profiles.py | persist window_end_reached_at, window_exit_handled_at, window_exit_status in upsert_control_state
