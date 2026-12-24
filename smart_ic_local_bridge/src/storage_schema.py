# FILE_BUILD: bld-20261224T1150Z-9e3c4a7b | smart_ic_local_bridge/src/storage_schema.py
import sqlite3
from pathlib import Path

from storage_helpers import _parse_json_dict, _utc_iso, _utc_now

SCHEMA_VERSION = 4
SCHEMA_BACKUP_KEEP = 5


class _SchemaMixin:
    def get_schema_version(self) -> int:
        with self._lock:
            row = self._conn.execute("PRAGMA user_version").fetchone()
            return int(row[0]) if row else 0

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
            CREATE TABLE IF NOT EXISTS ic_devices (
                device_id TEXT PRIMARY KEY,
                device_name TEXT NOT NULL,
                remote_alias TEXT NOT NULL DEFAULT '',
                ac_alias TEXT NOT NULL DEFAULT '',
                room_alias TEXT NOT NULL DEFAULT '',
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
                temp_offset_winter_c REAL NOT NULL DEFAULT 0.0,
                temp_offset_summer_c REAL NOT NULL DEFAULT 0.0,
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
            CREATE TABLE IF NOT EXISTS ic_room_sensors (
                sensor_id TEXT PRIMARY KEY,
                room_alias TEXT NOT NULL,
                sensor_type TEXT NOT NULL,
                ha_device_id TEXT NOT NULL DEFAULT '',
                entity_id TEXT NOT NULL,
                ha_name TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_ic_room_sensors_room
                ON ic_room_sensors(room_alias)
            """,
            """
            CREATE TABLE IF NOT EXISTS ic_room_sensor_telemetry (
                sensor_id TEXT NOT NULL,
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
            except OSError:
                pass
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
        self._migrate_split_objects_locked()

    def _migrate_v1_to_v2_locked(self) -> None:
        cols = {str(r["name"]) for r in self._conn.execute("PRAGMA table_info(ic_devices)").fetchall()}
        target_cols = {
            "device_id",
            "device_name",
            "remote_alias",
            "ac_alias",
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
        # Ensure any remaining split objects from legacy columns are migrated before dropping them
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
            INSERT INTO ic_devices_v2 (
                device_id, device_name, remote_alias, ac_alias,
                assumed_is_on, season_mode, target_temp_c, vacation_mode,
                temperature_c, humidity_pct, last_command_at, updated_at
            )
            SELECT
                device_id, device_name, remote_alias, ac_alias,
                assumed_is_on, season_mode, target_temp_c, vacation_mode,
                temperature_c, humidity_pct, last_command_at, updated_at
            FROM ic_devices
            """
        )
        self._conn.execute("DROP TABLE ic_devices")
        self._conn.execute("ALTER TABLE ic_devices_v2 RENAME TO ic_devices")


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

    def _migrate_v2_to_v3_locked(self) -> None:
        cols = {
            str(r[1])
            for r in self._conn.execute("PRAGMA table_info(ic_devices)").fetchall()
        }
        if "room_alias" not in cols:
            self._conn.execute("ALTER TABLE ic_devices ADD COLUMN room_alias TEXT NOT NULL DEFAULT ''")
        for ddl in (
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
            CREATE TABLE IF NOT EXISTS ic_room_sensors (
                sensor_id TEXT PRIMARY KEY,
                room_alias TEXT NOT NULL,
                sensor_type TEXT NOT NULL,
                ha_device_id TEXT NOT NULL DEFAULT '',
                entity_id TEXT NOT NULL,
                ha_name TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_ic_room_sensors_room ON ic_room_sensors(room_alias)",
            """
            CREATE TABLE IF NOT EXISTS ic_room_sensor_telemetry (
                sensor_id TEXT NOT NULL,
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
            "CREATE INDEX IF NOT EXISTS idx_ic_room_sensor_telemetry_room_ts ON ic_room_sensor_telemetry(room_alias, ts)",
            "CREATE INDEX IF NOT EXISTS idx_ic_room_sensor_telemetry_expires ON ic_room_sensor_telemetry(expires_at)",
        ):
            self._conn.execute(ddl)
        self._seed_sensor_types_locked()


    def _migrate_v3_to_v4_locked(self) -> None:
        cols = {
            str(r[1])
            for r in self._conn.execute("PRAGMA table_info(ic_rooms)").fetchall()
        }
        if "height_m" not in cols:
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
        # Ensure unique ha_area_id before creating unique partial index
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

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")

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
            }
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
                        str(d.get("device_name") or ac_alias).strip(),
                        str(d.get("ir_vendor") or "").strip(),
                        str(d.get("ir_pronto_winter") or "").strip(),
                        str(d.get("ir_pronto_summer") or "").strip(),
                        str(d.get("ir_pronto_off") or "").strip(),
                        str(d.get("ir_b64_winter") or "").strip(),
                        str(d.get("ir_b64_summer") or "").strip(),
                        str(d.get("ir_b64_off") or "").strip(),
                        str(d.get("ir_cmd_modes_json") or "{}"),
                        str(d.get("ir_tested_json") or "{}"),
                        str(d.get("updated_at") or now_iso),
                    ),
                )
                if not str(d.get("ac_alias") or "").strip():
                    self._conn.execute("UPDATE ic_devices SET ac_alias=? WHERE device_id=?", (ac_alias, did))

            rem_eid = str(em.get("remote_entity") or "").strip()
            rem_ha_id = str(d.get("remote_ha_device_id") or "").strip()
            rem_alias = str(d.get("remote_alias") or "").strip()
            if not rem_alias and (rem_ha_id or rem_eid):
                rem_alias = rem_eid.split(".", 1)[-1] if rem_eid else rem_ha_id
            if rem_alias:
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
                        str(d.get("remote_ha_device_name") or rem_alias).strip(),
                        rem_ha_id,
                        rem_eid,
                        str(d.get("sensor_ha_device_id") or "").strip(),
                        str(d.get("sensor_ha_device_name") or "").strip(),
                        str(em.get("temperature_sensor") or "").strip(),
                        str(em.get("humidity_sensor") or "").strip(),
                        str(d.get("updated_at") or now_iso),
                    ),
                )
                if not str(d.get("remote_alias") or "").strip():
                    self._conn.execute("UPDATE ic_devices SET remote_alias=? WHERE device_id=?", (rem_alias, did))
# BUILD_END: bld-20261224T1150Z-9e3c4a7b | smart_ic_local_bridge/src/storage_schema.py | schema v4 with ic_rooms.height_m and unique ha_area_id index
