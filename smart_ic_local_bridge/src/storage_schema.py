# FILE_BUILD: bld-20270102T0655Z-4f8b2c9a | smart_ic_local_bridge/src/storage_schema.py
import sqlite3
from pathlib import Path

from storage_helpers import _parse_json_dict, _utc_iso, _utc_now

SCHEMA_VERSION = 7
SCHEMA_BACKUP_KEEP = 5


class _SchemaMixin:
    def get_schema_version(self) -> int:
        with self._lock:
            row = self._conn.execute("PRAGMA user_version").fetchone()
            return int(row[0]) if row else 0

    def _seed_sensor_types_locked(self) -> None:
        base_types = [
            ("temperature", "Температура", "°C", "float", '["temperature"]', 10),
            ("humidity", "Влажность", "%", "float", '["humidity"]', 20),
            ("co2", "CO₂", "ppm", "float", '["carbon_dioxide"]', 30),
        ]
        for type_key, label, unit, value_kind, dc_json, sort_order in base_types:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO ic_sensor_types (
                    type_key, label, unit, value_kind, ha_device_classes_json, sort_order
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (type_key, label, unit, value_kind, dc_json, sort_order),
            )

    def _create_base_tables_locked(self) -> None:
        ddl_statements = [
            """
            CREATE TABLE IF NOT EXISTS local_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS ic_sensor_types (
                type_key TEXT PRIMARY KEY,
                label TEXT NOT NULL,
                unit TEXT NOT NULL DEFAULT '',
                value_kind TEXT NOT NULL DEFAULT 'float',
                ha_device_classes_json TEXT NOT NULL DEFAULT '[]',
                sort_order INTEGER NOT NULL DEFAULT 100
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS ic_rooms (
                room_alias TEXT PRIMARY KEY,
                room_name TEXT NOT NULL,
                ha_area_id TEXT NOT NULL DEFAULT '',
                ha_area_name TEXT NOT NULL DEFAULT '',
                area_m2 REAL,
                height_m REAL,
                meta_json TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_ic_rooms_ha_area_unique
                ON ic_rooms(ha_area_id) WHERE ha_area_id <> ''
            """,
            """
            CREATE TABLE IF NOT EXISTS ic_devices (
                device_id TEXT PRIMARY KEY,
                device_name TEXT NOT NULL,
                remote_alias TEXT NOT NULL DEFAULT '',
                ac_alias TEXT NOT NULL DEFAULT '',
                room_alias TEXT REFERENCES ic_rooms(room_alias) ON DELETE SET NULL ON UPDATE CASCADE,
                assumed_is_on INTEGER NOT NULL DEFAULT 0,
                season_mode TEXT NOT NULL DEFAULT 'winter',
                target_temp_c REAL NOT NULL DEFAULT 24.0,
                vacation_mode INTEGER NOT NULL DEFAULT 0,
                temperature_c REAL,
                humidity_pct REAL,
                last_command_at TEXT,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS ic_room_profiles (
                profile_id TEXT PRIMARY KEY,
                profile_name TEXT NOT NULL,
                params_json TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS ic_regulation_rules (
                device_id TEXT PRIMARY KEY,
                device_name TEXT NOT NULL DEFAULT '',
                profile_id TEXT NOT NULL DEFAULT 'custom',
                auto_enabled INTEGER NOT NULL DEFAULT 1,
                predictive_enabled INTEGER NOT NULL DEFAULT 1,
                hysteresis_c REAL NOT NULL DEFAULT 1.0,
                overshoot_margin_c REAL NOT NULL DEFAULT 2.0,
                temp_offset_c REAL NOT NULL DEFAULT 0.0,
                window_start TEXT NOT NULL DEFAULT '22:00',
                window_end TEXT NOT NULL DEFAULT '10:00',
                manual_run INTEGER NOT NULL DEFAULT 0,
                min_hold_minutes INTEGER NOT NULL DEFAULT 15,
                startup_delay_minutes INTEGER NOT NULL DEFAULT 5,
                max_on_minutes INTEGER NOT NULL DEFAULT 90,
                max_off_minutes INTEGER NOT NULL DEFAULT 0,
                plateau_check_minutes INTEGER NOT NULL DEFAULT 45,
                plateau_slope_c_h REAL NOT NULL DEFAULT 0.08,
                plateau_rest_minutes INTEGER NOT NULL DEFAULT 35,
                ols_window_minutes INTEGER NOT NULL DEFAULT 30,
                look_ahead_minutes INTEGER NOT NULL DEFAULT 15,
                min_r2 REAL NOT NULL DEFAULT 0.55,
                min_slope_c_h REAL NOT NULL DEFAULT 0.15,
                min_points INTEGER NOT NULL DEFAULT 5,
                smooth_points INTEGER NOT NULL DEFAULT 3,
                gradient_check_min_delta_c REAL NOT NULL DEFAULT 0.1,
                max_retry_count INTEGER NOT NULL DEFAULT 3,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS ic_control_state (
                device_id TEXT PRIMARY KEY,
                fsm_state TEXT NOT NULL DEFAULT 'IDLE_OFF',
                hold_until TEXT,
                hold_started_at TEXT,
                hold_start_temp_c REAL,
                retry_count INTEGER NOT NULL DEFAULT 0,
                command_mismatch INTEGER NOT NULL DEFAULT 0,
                window_reset_at TEXT,
                window_override_mode TEXT,
                window_override_until TEXT,
                last_slope_c_h REAL,
                last_r2 REAL,
                last_predicted_temp_c REAL,
                last_reason TEXT NOT NULL DEFAULT '',
                pending_window_off INTEGER NOT NULL DEFAULT 0,
                remote_unavailable_since TEXT,
                window_end_reached_at TEXT,
                window_exit_handled_at TEXT,
                window_exit_status TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS ic_telemetry_points (
                device_id TEXT NOT NULL,
                ts TEXT NOT NULL,
                device_name TEXT NOT NULL DEFAULT '',
                raw_temp_c REAL,
                temperature_c REAL,
                humidity_pct REAL,
                assumed_is_on INTEGER NOT NULL DEFAULT 0,
                fsm_state TEXT NOT NULL DEFAULT 'IDLE_OFF',
                season_mode TEXT NOT NULL DEFAULT 'winter',
                slope_c_h REAL,
                status TEXT NOT NULL DEFAULT 'ok',
                expires_at INTEGER NOT NULL,
                PRIMARY KEY (device_id, ts)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_ic_telemetry_expires
                ON ic_telemetry_points(expires_at)
            """,
            """
            CREATE TABLE IF NOT EXISTS ic_remotes (
                remote_alias TEXT PRIMARY KEY,
                remote_name TEXT NOT NULL DEFAULT '',
                ha_device_id TEXT NOT NULL DEFAULT '',
                remote_entity TEXT NOT NULL DEFAULT '',
                sensor_ha_device_id TEXT NOT NULL DEFAULT '',
                sensor_ha_device_name TEXT NOT NULL DEFAULT '',
                temperature_sensor TEXT NOT NULL DEFAULT '',
                humidity_sensor TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS ic_air_conditioners (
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
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS ic_room_sensors (
                sensor_id TEXT PRIMARY KEY,
                room_alias TEXT NOT NULL REFERENCES ic_rooms(room_alias) ON DELETE CASCADE ON UPDATE CASCADE,
                sensor_type TEXT NOT NULL REFERENCES ic_sensor_types(type_key),
                ha_device_id TEXT NOT NULL DEFAULT '',
                entity_id TEXT NOT NULL,
                ha_name TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                rules_json TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_ic_room_sensors_room
                ON ic_room_sensors(room_alias)
            """,
            """
            CREATE TABLE IF NOT EXISTS ic_room_sensor_telemetry (
                sensor_id TEXT NOT NULL REFERENCES ic_room_sensors(sensor_id) ON DELETE CASCADE,
                room_alias TEXT NOT NULL,
                sensor_type TEXT NOT NULL,
                ts TEXT NOT NULL,
                value_num REAL,
                value_text TEXT,
                status TEXT NOT NULL DEFAULT 'ok',
                expires_at INTEGER NOT NULL,
                PRIMARY KEY (sensor_id, ts)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_ic_room_sensor_telemetry_room_ts
                ON ic_room_sensor_telemetry(room_alias, ts)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_ic_room_sensor_telemetry_expires
                ON ic_room_sensor_telemetry(expires_at)
            """,
            """
            CREATE TABLE IF NOT EXISTS trusted_controllers (
                kid TEXT PRIMARY KEY,
                pubkey_b64 TEXT NOT NULL,
                allowed_cidrs_json TEXT NOT NULL DEFAULT '[]',
                label TEXT NOT NULL DEFAULT '',
                controller_ip TEXT NOT NULL DEFAULT '',
                expires_at TEXT,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS auth_jti_replay (
                jti TEXT PRIMARY KEY,
                expires_at INTEGER NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS auth_handoff_tickets (
                ticket_hash TEXT PRIMARY KEY,
                kid TEXT NOT NULL,
                expires_at INTEGER NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS auth_pair_codes (
                code_hash TEXT PRIMARY KEY,
                attempts INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 3,
                expires_at INTEGER NOT NULL,
                created_at TEXT NOT NULL
            )
            """,
        ]
        for stmt in ddl_statements:
            self._conn.execute(stmt)
        self._seed_sensor_types_locked()

    def _backup_before_migration_locked(self, from_version: int) -> Path | None:
        if self.db_path == ":memory:":
            return None
        src_path = Path(self.db_path)
        if not src_path.exists():
            return None
        bak_dir = src_path.parent / "backups"
        bak_dir.mkdir(parents=True, exist_ok=True)
        ts_tag = _utc_now().strftime("%Y%m%dT%H%M%SZ")
        bak_path = bak_dir / f"{src_path.stem}_pre_v{SCHEMA_VERSION}_from_v{from_version}_{ts_tag}.db"
        bak_conn = sqlite3.connect(str(bak_path), timeout=15.0)
        try:
            self._conn.backup(bak_conn)
            bak_conn.commit()
        finally:
            bak_conn.close()
        existing_baks = sorted(
            bak_dir.glob(f"{src_path.stem}_pre_v*.db"),
            key=lambda p: (p.stat().st_mtime, p.name),
            reverse=True,
        )
        for old_bak in existing_baks[SCHEMA_BACKUP_KEEP:]:
            try:
                old_bak.unlink()
            except OSError as exc:
                self._append_log("db_backup_prune_error", {"file": str(old_bak.name), "error": str(exc)}, level="debug")
        return bak_path

    def _migrate_v0_to_v1_locked(self) -> None:
        self._create_base_tables_locked()
        cols = {str(r["name"]) for r in self._conn.execute("PRAGMA table_info(ic_devices)").fetchall()}
        if "ir_vendor" not in cols:
            self._conn.execute("ALTER TABLE ic_devices ADD COLUMN ir_vendor TEXT NOT NULL DEFAULT ''")
        if "ir_cmd_modes_json" not in cols:
            self._conn.execute("ALTER TABLE ic_devices ADD COLUMN ir_cmd_modes_json TEXT NOT NULL DEFAULT '{}'")
        if "remote_alias" not in cols:
            self._conn.execute("ALTER TABLE ic_devices ADD COLUMN remote_alias TEXT NOT NULL DEFAULT ''")
        if "ac_alias" not in cols:
            self._conn.execute("ALTER TABLE ic_devices ADD COLUMN ac_alias TEXT NOT NULL DEFAULT ''")
        ctrl_cols = {str(r["name"]) for r in self._conn.execute("PRAGMA table_info(ic_control_state)").fetchall()}
        if "pending_window_off" not in ctrl_cols:
            self._conn.execute("ALTER TABLE ic_control_state ADD COLUMN pending_window_off INTEGER NOT NULL DEFAULT 0")
        if "remote_unavailable_since" not in ctrl_cols:
            self._conn.execute("ALTER TABLE ic_control_state ADD COLUMN remote_unavailable_since TEXT")
        if "entity_mapping_json" in cols or "ir_pronto_winter" in cols:
            self._migrate_split_objects_locked()

    def _migrate_v1_to_v2_locked(self) -> None:
        self._create_base_tables_locked()
        cols = {str(r["name"]) for r in self._conn.execute("PRAGMA table_info(ic_devices)").fetchall()}
        target_cols = {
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
        }
        if cols == target_cols:
            return
        if "entity_mapping_json" in cols or "ir_pronto_winter" in cols:
            self._migrate_split_objects_locked()
        self._conn.execute("DROP TABLE IF EXISTS ic_devices_v2")
        self._conn.execute(
            """
            CREATE TABLE ic_devices_v2 (
                device_id TEXT PRIMARY KEY,
                device_name TEXT NOT NULL,
                remote_alias TEXT NOT NULL DEFAULT '',
                ac_alias TEXT NOT NULL DEFAULT '',
                room_alias TEXT,
                assumed_is_on INTEGER NOT NULL DEFAULT 0,
                season_mode TEXT NOT NULL DEFAULT 'winter',
                target_temp_c REAL NOT NULL DEFAULT 24.0,
                vacation_mode INTEGER NOT NULL DEFAULT 0,
                temperature_c REAL,
                humidity_pct REAL,
                last_command_at TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )
        room_expr = "NULLIF(TRIM(room_alias), '')" if "room_alias" in cols else "NULL"
        self._conn.execute(
            f"""
            INSERT INTO ic_devices_v2 (
                device_id, device_name, remote_alias, ac_alias, room_alias,
                assumed_is_on, season_mode, target_temp_c, vacation_mode,
                temperature_c, humidity_pct, last_command_at, updated_at
            )
            SELECT
                device_id, device_name, remote_alias, ac_alias, {room_expr},
                assumed_is_on, season_mode, target_temp_c, vacation_mode,
                temperature_c, humidity_pct, last_command_at, updated_at
            FROM ic_devices
            """
        )
        self._conn.execute("DROP TABLE ic_devices")
        self._conn.execute("ALTER TABLE ic_devices_v2 RENAME TO ic_devices")

    def _migrate_v2_to_v3_locked(self) -> None:
        cols = {str(r[1]) for r in self._conn.execute("PRAGMA table_info(ic_devices)").fetchall()}
        if "room_alias" not in cols:
            self._conn.execute("ALTER TABLE ic_devices ADD COLUMN room_alias TEXT")
        self._create_base_tables_locked()

    def _migrate_v3_to_v4_locked(self) -> None:
        self._create_base_tables_locked()
        r_cols = {str(r[1]) for r in self._conn.execute("PRAGMA table_info(ic_rooms)").fetchall()}
        if "height_m" not in r_cols:
            self._conn.execute("DROP TABLE IF EXISTS ic_rooms_v4")
            self._conn.execute(
                """
                CREATE TABLE ic_rooms_v4 (
                    room_alias TEXT PRIMARY KEY,
                    room_name TEXT NOT NULL,
                    ha_area_id TEXT NOT NULL DEFAULT '',
                    ha_area_name TEXT NOT NULL DEFAULT '',
                    area_m2 REAL,
                    height_m REAL,
                    meta_json TEXT NOT NULL DEFAULT '{}',
                    updated_at TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                INSERT INTO ic_rooms_v4 (
                    room_alias, room_name, ha_area_id, ha_area_name,
                    area_m2, height_m, meta_json, updated_at
                )
                SELECT
                    room_alias, room_name, ha_area_id, ha_area_name,
                    area_m2, NULL, meta_json, updated_at
                FROM ic_rooms
                """
            )
            self._conn.execute("DROP TABLE ic_rooms")
            self._conn.execute("ALTER TABLE ic_rooms_v4 RENAME TO ic_rooms")
        rows = self._conn.execute(
            "SELECT room_alias, ha_area_id FROM ic_rooms WHERE ha_area_id <> '' ORDER BY updated_at DESC, room_alias"
        ).fetchall()
        seen_areas: set[str] = set()
        for r in rows:
            aid = str(r[1] or "")
            if aid in seen_areas:
                self._conn.execute(
                    "UPDATE ic_rooms SET ha_area_id = '', ha_area_name = '' WHERE room_alias = ?",
                    (str(r[0]),),
                )
            else:
                seen_areas.add(aid)
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_ic_rooms_ha_area_unique ON ic_rooms(ha_area_id) WHERE ha_area_id <> ''"
        )

    def _migrate_v4_to_v5_locked(self) -> None:
        self._create_base_tables_locked()
        # 1. Drop legacy temp_offset_winter_c / temp_offset_summer_c from ic_regulation_rules
        rule_cols = {str(r[1]) for r in self._conn.execute("PRAGMA table_info(ic_regulation_rules)").fetchall()}
        if "temp_offset_winter_c" in rule_cols or "temp_offset_summer_c" in rule_cols:
            self._conn.execute("DROP TABLE IF EXISTS ic_regulation_rules_v5")
            self._conn.execute(
                """
                CREATE TABLE ic_regulation_rules_v5 (
                    device_id TEXT PRIMARY KEY,
                    device_name TEXT NOT NULL DEFAULT '',
                    profile_id TEXT NOT NULL DEFAULT 'custom',
                    auto_enabled INTEGER NOT NULL DEFAULT 1,
                    predictive_enabled INTEGER NOT NULL DEFAULT 1,
                    hysteresis_c REAL NOT NULL DEFAULT 1.0,
                    overshoot_margin_c REAL NOT NULL DEFAULT 2.0,
                    temp_offset_c REAL NOT NULL DEFAULT 0.0,
                    window_start TEXT NOT NULL DEFAULT '22:00',
                    window_end TEXT NOT NULL DEFAULT '10:00',
                    min_hold_minutes INTEGER NOT NULL DEFAULT 15,
                    startup_delay_minutes INTEGER NOT NULL DEFAULT 5,
                    max_on_minutes INTEGER NOT NULL DEFAULT 90,
                    max_off_minutes INTEGER NOT NULL DEFAULT 0,
                    plateau_check_minutes INTEGER NOT NULL DEFAULT 45,
                    plateau_slope_c_h REAL NOT NULL DEFAULT 0.08,
                    plateau_rest_minutes INTEGER NOT NULL DEFAULT 35,
                    ols_window_minutes INTEGER NOT NULL DEFAULT 30,
                    look_ahead_minutes INTEGER NOT NULL DEFAULT 15,
                    min_r2 REAL NOT NULL DEFAULT 0.55,
                    min_slope_c_h REAL NOT NULL DEFAULT 0.15,
                    min_points INTEGER NOT NULL DEFAULT 5,
                    smooth_points INTEGER NOT NULL DEFAULT 3,
                    gradient_check_min_delta_c REAL NOT NULL DEFAULT 0.1,
                    max_retry_count INTEGER NOT NULL DEFAULT 3,
                    updated_at TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                INSERT INTO ic_regulation_rules_v5 (
                    device_id, device_name, profile_id, auto_enabled, predictive_enabled,
                    hysteresis_c, overshoot_margin_c, temp_offset_c,
                    window_start, window_end, min_hold_minutes, startup_delay_minutes,
                    max_on_minutes, max_off_minutes, plateau_check_minutes, plateau_slope_c_h,
                    plateau_rest_minutes, ols_window_minutes, look_ahead_minutes, min_r2,
                    min_slope_c_h, min_points, smooth_points, gradient_check_min_delta_c,
                    max_retry_count, updated_at
                )
                SELECT
                    device_id, device_name, profile_id, auto_enabled, predictive_enabled,
                    hysteresis_c, overshoot_margin_c, temp_offset_c,
                    window_start, window_end, min_hold_minutes, startup_delay_minutes,
                    max_on_minutes, max_off_minutes, plateau_check_minutes, plateau_slope_c_h,
                    plateau_rest_minutes, ols_window_minutes, look_ahead_minutes, min_r2,
                    min_slope_c_h, min_points, smooth_points, gradient_check_min_delta_c,
                    max_retry_count, updated_at
                FROM ic_regulation_rules
                """
            )
            self._conn.execute("DROP TABLE ic_regulation_rules")
            self._conn.execute("ALTER TABLE ic_regulation_rules_v5 RENAME TO ic_regulation_rules")

        # 2. Rebuild ic_devices with FK room_alias -> ic_rooms(room_alias) ON DELETE SET NULL ON UPDATE CASCADE
        self._conn.execute("DROP TABLE IF EXISTS ic_devices_v5")
        self._conn.execute(
            """
            CREATE TABLE ic_devices_v5 (
                device_id TEXT PRIMARY KEY,
                device_name TEXT NOT NULL,
                remote_alias TEXT NOT NULL DEFAULT '',
                ac_alias TEXT NOT NULL DEFAULT '',
                room_alias TEXT REFERENCES ic_rooms(room_alias) ON DELETE SET NULL ON UPDATE CASCADE,
                assumed_is_on INTEGER NOT NULL DEFAULT 0,
                season_mode TEXT NOT NULL DEFAULT 'winter',
                target_temp_c REAL NOT NULL DEFAULT 24.0,
                vacation_mode INTEGER NOT NULL DEFAULT 0,
                temperature_c REAL,
                humidity_pct REAL,
                last_command_at TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )
        self._conn.execute(
            """
            INSERT INTO ic_devices_v5 (
                device_id, device_name, remote_alias, ac_alias, room_alias,
                assumed_is_on, season_mode, target_temp_c, vacation_mode,
                temperature_c, humidity_pct, last_command_at, updated_at
            )
            SELECT
                d.device_id,
                d.device_name,
                d.remote_alias,
                d.ac_alias,
                CASE
                    WHEN TRIM(COALESCE(d.room_alias, '')) <> ''
                         AND EXISTS (SELECT 1 FROM ic_rooms r WHERE r.room_alias = d.room_alias)
                    THEN d.room_alias
                    ELSE NULL
                END,
                d.assumed_is_on, d.season_mode, d.target_temp_c, d.vacation_mode,
                d.temperature_c, d.humidity_pct, d.last_command_at, d.updated_at
            FROM ic_devices d
            """
        )
        self._conn.execute("DROP TABLE ic_devices")
        self._conn.execute("ALTER TABLE ic_devices_v5 RENAME TO ic_devices")

        # 3. Rebuild ic_room_sensors with FK room_alias -> ic_rooms & sensor_type -> ic_sensor_types
        self._conn.execute("DROP TABLE IF EXISTS ic_room_sensors_v5")
        self._conn.execute(
            """
            CREATE TABLE ic_room_sensors_v5 (
                sensor_id TEXT PRIMARY KEY,
                room_alias TEXT NOT NULL REFERENCES ic_rooms(room_alias) ON DELETE CASCADE ON UPDATE CASCADE,
                sensor_type TEXT NOT NULL REFERENCES ic_sensor_types(type_key),
                ha_device_id TEXT NOT NULL DEFAULT '',
                entity_id TEXT NOT NULL,
                ha_name TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL
            )
            """
        )
        self._conn.execute(
            """
            INSERT INTO ic_room_sensors_v5 (
                sensor_id, room_alias, sensor_type, ha_device_id,
                entity_id, ha_name, enabled, updated_at
            )
            SELECT
                s.sensor_id, s.room_alias, s.sensor_type, s.ha_device_id,
                s.entity_id, s.ha_name, s.enabled, s.updated_at
            FROM ic_room_sensors s
            WHERE EXISTS (SELECT 1 FROM ic_rooms r WHERE r.room_alias = s.room_alias)
              AND EXISTS (SELECT 1 FROM ic_sensor_types t WHERE t.type_key = s.sensor_type)
            """
        )
        self._conn.execute("DROP TABLE ic_room_sensors")
        self._conn.execute("ALTER TABLE ic_room_sensors_v5 RENAME TO ic_room_sensors")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_ic_room_sensors_room ON ic_room_sensors(room_alias)")

        # 4. Rebuild ic_room_sensor_telemetry with FK sensor_id -> ic_room_sensors ON DELETE CASCADE
        self._conn.execute("DROP TABLE IF EXISTS ic_room_sensor_telemetry_v5")
        self._conn.execute(
            """
            CREATE TABLE ic_room_sensor_telemetry_v5 (
                sensor_id TEXT NOT NULL REFERENCES ic_room_sensors(sensor_id) ON DELETE CASCADE,
                room_alias TEXT NOT NULL,
                sensor_type TEXT NOT NULL,
                ts TEXT NOT NULL,
                value_num REAL,
                value_text TEXT,
                status TEXT NOT NULL DEFAULT 'ok',
                expires_at INTEGER NOT NULL,
                PRIMARY KEY (sensor_id, ts)
            )
            """
        )
        self._conn.execute(
            """
            INSERT INTO ic_room_sensor_telemetry_v5 (
                sensor_id, room_alias, sensor_type, ts,
                value_num, value_text, status, expires_at
            )
            SELECT
                t.sensor_id, t.room_alias, t.sensor_type, t.ts,
                t.value_num, t.value_text, t.status, t.expires_at
            FROM ic_room_sensor_telemetry t
            WHERE EXISTS (SELECT 1 FROM ic_room_sensors s WHERE s.sensor_id = t.sensor_id)
            """
        )
        self._conn.execute("DROP TABLE ic_room_sensor_telemetry")
        self._conn.execute("ALTER TABLE ic_room_sensor_telemetry_v5 RENAME TO ic_room_sensor_telemetry")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ic_room_sensor_telemetry_room_ts ON ic_room_sensor_telemetry(room_alias, ts)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ic_room_sensor_telemetry_expires ON ic_room_sensor_telemetry(expires_at)"
        )

    def _migrate_v5_to_v6_locked(self) -> None:
        self._create_base_tables_locked()

    def _migrate_v6_to_v7_locked(self) -> None:
        self._create_base_tables_locked()
        cols = {str(r[1]) for r in self._conn.execute("PRAGMA table_info(ic_room_sensors)").fetchall()}
        if "rules_json" not in cols:
            self._conn.execute("ALTER TABLE ic_room_sensors ADD COLUMN rules_json TEXT NOT NULL DEFAULT '{}'")

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.execute("PRAGMA foreign_keys=ON;")

            tbl_row = self._conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchone()
            has_tables = bool(tbl_row and int(tbl_row[0]) > 0)
            current_ver = int(self._conn.execute("PRAGMA user_version").fetchone()[0])

            if not has_tables and current_ver == 0:
                self._create_base_tables_locked()
                self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                self._conn.commit()
                return

            if current_ver > SCHEMA_VERSION:
                self._append_log(
                    "db_schema_version_ahead",
                    {"current_version": current_ver, "expected_version": SCHEMA_VERSION},
                    level="warn",
                )
                return

            if current_ver == SCHEMA_VERSION:
                self._ensure_post_migration_columns_locked()
                return

            bak_path = self._backup_before_migration_locked(current_ver)
            if bak_path is not None:
                self._append_log(
                    "db_migration_backup_created",
                    {"from_version": current_ver, "to_version": SCHEMA_VERSION, "backup_file": str(bak_path.name)},
                )

            migrations = {
                1: self._migrate_v0_to_v1_locked,
                2: self._migrate_v1_to_v2_locked,
                3: self._migrate_v2_to_v3_locked,
                4: self._migrate_v3_to_v4_locked,
                5: self._migrate_v4_to_v5_locked,
                6: self._migrate_v5_to_v6_locked,
                7: self._migrate_v6_to_v7_locked,
            }
            self._conn.execute("PRAGMA foreign_keys=OFF;")
            try:
                for target_ver in range(current_ver + 1, SCHEMA_VERSION + 1):
                    fn = migrations.get(target_ver)
                    if fn is None:
                        raise RuntimeError(f"Missing DB migration step for version {target_ver}")
                    try:
                        if not self._conn.in_transaction:
                            self._conn.execute("BEGIN")
                        fn()
                        self._conn.execute(f"PRAGMA user_version = {int(target_ver)}")
                        self._conn.commit()
                        self._append_log(
                            "db_migration_step_ok",
                            {"from_version": target_ver - 1, "to_version": target_ver},
                        )
                    except Exception as exc:
                        if self._conn.in_transaction:
                            self._conn.rollback()
                        self._append_log(
                            "db_migration_failed",
                            {"from_version": target_ver - 1, "to_version": target_ver, "error": str(exc)},
                            level="error",
                        )
                        raise
            finally:
                self._conn.execute("PRAGMA foreign_keys=ON;")
            self._ensure_post_migration_columns_locked()

    def _ensure_post_migration_columns_locked(self) -> None:
        tc_cols = {str(r["name"]) for r in self._conn.execute("PRAGMA table_info(trusted_controllers)").fetchall()}
        if tc_cols and "controller_ip" not in tc_cols:
            self._conn.execute("ALTER TABLE trusted_controllers ADD COLUMN controller_ip TEXT NOT NULL DEFAULT ''")
            self._conn.commit()
        rule_cols = {str(r["name"]) for r in self._conn.execute("PRAGMA table_info(ic_regulation_rules)").fetchall()}
        if rule_cols and "manual_run" not in rule_cols:
            self._conn.execute("ALTER TABLE ic_regulation_rules ADD COLUMN manual_run INTEGER NOT NULL DEFAULT 0")
            self._conn.commit()
        ctrl_cols = {str(r["name"]) for r in self._conn.execute("PRAGMA table_info(ic_control_state)").fetchall()}
        if ctrl_cols:
            added_ctrl = False
            if "window_end_reached_at" not in ctrl_cols:
                self._conn.execute("ALTER TABLE ic_control_state ADD COLUMN window_end_reached_at TEXT")
                added_ctrl = True
            if "window_exit_handled_at" not in ctrl_cols:
                self._conn.execute("ALTER TABLE ic_control_state ADD COLUMN window_exit_handled_at TEXT")
                added_ctrl = True
            if "window_exit_status" not in ctrl_cols:
                self._conn.execute("ALTER TABLE ic_control_state ADD COLUMN window_exit_status TEXT NOT NULL DEFAULT ''")
                added_ctrl = True
            if added_ctrl:
                self._conn.commit()

    def _migrate_split_objects_locked(self) -> None:
        now_iso = _utc_iso()
        rows = self._conn.execute("SELECT * FROM ic_devices").fetchall()
        for r in rows:
            d = dict(r)
            did = str(d.get("device_id") or "").strip()
            em = _parse_json_dict(d.get("entity_mapping_json"))
            ac_alias = str(d.get("ac_alias") or d.get("ir_device_name") or did).strip()
            if ac_alias:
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
                        ac_alias,
                        str(d.get("device_name") or ac_alias),
                        str(d.get("ir_vendor") or ""),
                        str(d.get("ir_pronto_winter") or ""),
                        str(d.get("ir_pronto_summer") or ""),
                        str(d.get("ir_pronto_off") or ""),
                        str(d.get("ir_b64_winter") or ""),
                        str(d.get("ir_b64_summer") or ""),
                        str(d.get("ir_b64_off") or ""),
                        str(d.get("ir_cmd_modes_json") or "{}"),
                        str(d.get("ir_tested_json") or "{}"),
                        str(d.get("updated_at") or now_iso),
                    ),
                )
            rem_eid = str(em.get("remote_entity") or "").strip()
            rem_ha = str(d.get("remote_ha_device_id") or "").strip()
            rem_alias = str(d.get("remote_alias") or "").strip()
            if not rem_alias:
                rem_alias = rem_eid.split(".", 1)[-1] if rem_eid else rem_ha
            if not rem_alias and did:
                rem_alias = f"rem_{did}"
            if rem_alias and (rem_eid or rem_ha or em.get("temperature_sensor") or em.get("humidity_sensor")):
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO ic_remotes (
                        remote_alias, remote_name, ha_device_id, remote_entity,
                        sensor_ha_device_id, sensor_ha_device_name,
                        temperature_sensor, humidity_sensor, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rem_alias,
                        str(d.get("remote_ha_device_name") or rem_alias),
                        rem_ha,
                        rem_eid,
                        str(em.get("sensor_ha_device_id") or ""),
                        str(em.get("sensor_ha_device_name") or ""),
                        str(em.get("temperature_sensor") or ""),
                        str(em.get("humidity_sensor") or ""),
                        str(d.get("updated_at") or now_iso),
                    ),
                )
            self._conn.execute(
                "UPDATE ic_devices SET ac_alias=?, remote_alias=? WHERE device_id=?",
                (ac_alias, rem_alias, did),
            )
# BUILD_END: bld-20270102T0655Z-4f8b2c9a | smart_ic_local_bridge/src/storage_schema.py | add window_end_reached_at, window_exit_handled_at, window_exit_status to ic_control_state
