# FILE_BUILD: bld-20261231T1055Z-8a3c4e2d | tests/ui_e2e.py
"""Headless browser UI E2E smoke tests."""

from __future__ import annotations

import os
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT_DIR / "smart_ic_local_bridge" / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

os.environ.setdefault("DEBUG", "false")
os.environ.setdefault("TZ_NAME", "Europe/Podgorica")

from playwright.sync_api import sync_playwright  # noqa: E402

import config  # noqa: E402
import ha_client  # noqa: E402
import local_auth  # noqa: E402
import local_storage  # noqa: E402
import runner  # noqa: E402


class _MockGateway(ha_client.DeviceGateway):
    def __init__(self) -> None:
        super().__init__(ha_url="http://ha.local:8123", ha_token="mock")
        self.states: dict[str, dict[str, Any]] = {
            "remote.living_ir": {"entity_id": "remote.living_ir", "state": "on", "attributes": {}},
            "sensor.living_temp": {"entity_id": "sensor.living_temp", "state": "20.5", "attributes": {"device_class": "temperature"}},
            "sensor.living_hum": {"entity_id": "sensor.living_hum", "state": "48.0", "attributes": {"device_class": "humidity"}},
            "sensor.living_extra_temp": {"entity_id": "sensor.living_extra_temp", "state": "20.1", "attributes": {"device_class": "temperature"}},
        }
        self.service_calls: list[tuple[str, str, dict[str, Any]]] = []

    def ping(self) -> bool:
        return True

    def get_states(self) -> list[dict[str, Any]]:
        return list(self.states.values())

    def get_state(self, entity_id: str) -> dict[str, Any] | None:
        return self.states.get(entity_id)

    def call_service(self, domain: str, service: str, data: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        self.service_calls.append((domain, service, data))
        return True, {"status": 200, "elapsed_ms": 5.0, "resp": {}}

    def list_available_devices(self) -> dict[str, Any]:
        return {
            "ha_loaded": True,
            "ir_remotes": [{"ha_device_id": "ha_rem_1", "name": "Пульт", "area_name": "Гостиная", "remote_entities": ["remote.living_ir"], "default_remote_entity": "remote.living_ir", "needs_mapping": False}],
            "climate_sensors": [{"ha_device_id": "ha_rem_1", "name": "Датчик", "area_name": "Гостиная", "temperature_entities": ["sensor.living_temp"], "humidity_entities": ["sensor.living_hum"], "default_temperature_sensor": "sensor.living_temp", "default_humidity_sensor": "sensor.living_hum", "needs_mapping": False}],
            "areas": [{"area_id": "living", "name": "Гостиная"}],
            "remote_states": {"remote.living_ir": "on"},
            "sensor_states": {"sensor.living_temp": "20.5", "sensor.living_hum": "48.0", "sensor.living_extra_temp": "20.1"},
        }

    def get_all_states(self) -> list[dict[str, Any]]:
        return list(self.states.values())


def run_e2e() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        store = local_storage.StateStore(Path(tmpdir) / "e2e.db")
        gw = _MockGateway()
        store.set_setting("onboarding_dismissed", "1")
        store.upsert_room({"room_alias": "living", "room_name": "Гостиная", "ha_area_id": "living", "ha_area_name": "Гостиная"})
        rs = store.upsert_room_sensor({
            "room_alias": "living",
            "sensor_type": "temperature",
            "entity_id": "sensor.living_extra_temp",
            "ha_name": "Extra Living Temp",
            "ha_device_id": "extra_living_dev",
        })
        store.upsert_remote({"remote_alias": "rem_living", "remote_name": "Пульт", "ha_device_id": "ha_rem_1", "remote_entity": "remote.living_ir", "temperature_sensor": "sensor.living_temp", "humidity_sensor": "sensor.living_hum"})
        store.upsert_air_conditioner({"ac_alias": "ac_living", "ac_name": "Кондиционер", "ir_vendor": "LG"})
        store.upsert_device({"device_id": "dev1", "device_name": "Гостиная", "remote_alias": "rem_living", "ac_alias": "ac_living", "room_alias": "living", "season_mode": "winter", "target_temp_c": 20.0, "temperature_c": 20.5, "humidity_pct": 48.0})
        store.upsert_regulation_rule(local_storage.default_ic_regulation_rule("dev1", "Гостиная"))

        now_utc = datetime.now(timezone.utc)
        dt1 = now_utc - timedelta(hours=1)
        dt2 = now_utc - timedelta(minutes=30)
        store.write_telemetry_point_if_needed(
            device_id="dev1", device_name="Гостиная", raw_temp_c=19.8, t_eff=19.8,
            humidity_pct=48.0, assumed_is_on=False, fsm_state="IDLE_OFF", season_mode="winter",
            slope_c_h=0.0, now_utc=dt1,
        )
        store.write_telemetry_point_if_needed(
            device_id="dev1", device_name="Гостиная", raw_temp_c=20.2, t_eff=20.2,
            humidity_pct=48.0, assumed_is_on=True, fsm_state="ACTIVE_ON", season_mode="winter",
            slope_c_h=0.4, now_utc=dt2,
        )
        store.append_room_sensor_telemetry_batch([
            {"sensor_id": rs["sensor_id"], "room_alias": "living", "sensor_type": "temperature", "ts": dt1.strftime("%Y-%m-%dT%H:%M:%SZ"), "value_num": 19.6, "status": "ok"},
            {"sensor_id": rs["sensor_id"], "room_alias": "living", "sensor_type": "temperature", "ts": dt2.strftime("%Y-%m-%dT%H:%M:%SZ"), "value_num": 20.1, "status": "ok"},
        ], now_utc=now_utc)

        cron_status: dict[str, Any] = {"last_cron_at": None, "last_cron_ok": None}
        if True:
            handler_cls = runner.make_http_handler(store, gw, cron_status)
            server = ThreadingHTTPServer(("localhost", 0), handler_cls)
            port = server.server_address[1]
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                base_url = f"http://localhost:{port}"
                with sync_playwright() as p:
                    browser = p.chromium.launch(headless=True)
                    ctx = browser.new_context(permissions=["clipboard-write"])
                    ctx.add_cookies([{"name": config.SETTINGS_COOKIE_NAME, "value": local_auth.create_session_token(), "url": base_url}])
                    page = ctx.new_page()
                    page_errors: list[str] = []
                    console_errors: list[str] = []
                    bad_responses: list[str] = []
                    recent_requests: list[str] = []
                    asset_checks: dict[str, dict[str, str]] = {}
                    close_onclick = ""
                    page.on("pageerror", lambda err: page_errors.append(str(err)))
                    page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
                    def _on_response(resp: Any) -> None:
                        u = resp.url
                        recent_requests.append(f"{resp.request.method} {resp.status} {u}")
                        if len(recent_requests) > 15:
                            recent_requests.pop(0)
                        if resp.status >= 400:
                            bad_responses.append(f"{resp.status} {u}")
                        if "/assets/app.js" in u or "/assets/app.css" in u:
                            asset_checks[u] = {"status": str(resp.status), "cache_control": str(resp.headers.get("cache-control") or "")}
                    page.on("response", _on_response)
                    try:
                        # 1. Control tab & assets check
                        page.goto(f"{base_url}/settings?tab=control&device_id=dev1", wait_until="networkidle")
                        assert asset_checks, "No app.js/app.css requests captured"
                        for u, meta in asset_checks.items():
                            assert meta["status"] == "200", f"Bad asset status: {u} {meta}"
                            assert "v=dev" not in u, f"Unexpected v=dev in {u}"
                            assert "no-cache" in meta["cache_control"].lower(), f"Missing no-cache: {u} {meta}"
                        assert page.locator("select[name='season_mode']").is_visible(), "Season selector missing on control tab"
                        assert page.locator("input[name='target_temp_c']").is_visible(), "Target temp input missing on control tab"

                        # 2. History tab, extra sensors overlay & chart zoom
                        page.locator("nav.tabs a[href*='tab=history']").first.click()
                        page.wait_for_load_state("networkidle")
                        with page.expect_navigation(wait_until="networkidle"):
                            page.locator("select[name='interval']").select_option("last24h")
                        page.locator(".hist-chart-wrap svg").wait_for(state="visible", timeout=5000)
                        with page.expect_navigation(wait_until="networkidle"):
                            page.locator("input[name='extra_sensors']").check()
                        page.locator(".hist-chart-wrap svg").wait_for(state="visible", timeout=5000)
                        hist_html = page.locator(".hist-chart-wrap").inner_html()
                        assert 'stroke="#1f6feb"' in hist_html, "Main contour line missing"
                        assert 'stroke="#8250df"' in hist_html, "Extra sensor line missing"
                        assert hist_html.index('stroke="#8250df"') > hist_html.index('stroke="#1f6feb"'), "Extra sensor should be drawn above main line"
                        assert "Extra Living Temp" in hist_html, "Extra sensor legend missing"
                        page.locator(".hist-chart-wrap svg").click()
                        page.locator("#histZoomOverlay.open").wait_for(state="visible", timeout=3000)
                        page.locator("#histZoomClose").click()
                        page.locator("#histZoomOverlay.open").wait_for(state="detached", timeout=3000)

                        # 3. Settings -> Profiles CRUD
                        page.locator("nav.tabs a[href*='tab=settings']").first.click()
                        page.wait_for_load_state("networkidle")
                        page.locator("a[href*='section=profiles']").first.click()
                        page.wait_for_load_state("networkidle")
                        chk_mr = page.locator("#chk-manual-run")
                        inp_ws = page.locator("#inp-win-start")
                        assert chk_mr.is_visible() and not inp_ws.is_disabled(), "Manual run checkbox or win_start state invalid"
                        chk_mr.check()
                        assert inp_ws.is_disabled(), "win_start should be disabled when manual_run is checked"
                        chk_mr.uncheck()
                        assert not inp_ws.is_disabled(), "win_start should re-enable when manual_run is unchecked"
                        page.locator("button:has-text('Создать профиль')").click()
                        page.locator("#create-prof-box input[name='new_profile_name']").fill("E2E Зима")
                        page.locator("#create-prof-box input[name='new_profile_description']").fill("")
                        page.locator("#create-prof-box button:has-text('Сохранить как новый профиль')").click()
                        page.wait_for_load_state("networkidle")
                        desc_text = page.locator("#ctrl_profile_desc").inner_text()
                        assert "Таргет:" in desc_text and "Окно:" in desc_text, f"Auto-description broken: {desc_text}"
                        page.locator("#btn-prof-delete").click()
                        page.locator("#appConfirmModal").wait_for(state="visible", timeout=3000)
                        page.locator("#appConfirmOkBtn").click()
                        page.wait_for_load_state("networkidle")
                        assert store.list_room_profiles() == [], "Profile was not deleted via UI modal"

                        # 4. Settings -> Rooms & room sensor day chart modal
                        page.locator("nav.tabs a[href*='tab=settings']").first.click()
                        page.wait_for_load_state("networkidle")
                        page.locator("a[href*='section=rooms']").first.click()
                        page.wait_for_load_state("networkidle")
                        page.locator("a[href*='room_alias=living']:not([href*='sensor_id='])").first.click()
                        page.wait_for_load_state("networkidle")
                        page.locator("button[onclick*='openRoomSensorChart']").first.click()
                        page.locator("#histZoomOverlay.open").wait_for(state="visible", timeout=3000)
                        page.locator("#histZoomStage svg polyline").wait_for(state="attached", timeout=3000)
                        page.locator("#histZoomClose").click()
                        page.locator("#histZoomOverlay.open").wait_for(state="detached", timeout=3000)

                        # 5. Settings -> Smart ACs -> pair form & IR codes from pair (no top remote selector)
                        page.locator("nav.tabs a[href*='tab=settings']").first.click()
                        page.wait_for_load_state("networkidle")
                        page.locator("a[href*='section=smart_acs']").first.click()
                        page.wait_for_load_state("networkidle")
                        page.locator("a[href*='pair_id=dev1']").first.click()
                        page.wait_for_load_state("networkidle")
                        assert page.locator("#smart-ac-summary").is_visible()
                        assert page.locator("#btn-pair-ir-codes").is_visible(), "Pair IR codes link missing"
                        page.locator("#btn-pair-ir-codes").click()
                        page.wait_for_load_state("networkidle")
                        pair_top_sel = page.locator("#ir-top-remote-select")
                        assert pair_top_sel.is_visible(), "Top remote selector should be visible when opened from pair"
                        assert pair_top_sel.is_disabled(), "Top remote selector should be disabled when opened from pair"
                        assert pair_top_sel.input_value() == "remote.living_ir", f"Expected pair remote in disabled selector, got {pair_top_sel.input_value()}"

                        # 6. Settings -> ACs -> IR codes without pair_id: prefilled top selector, sync & server validation
                        page.locator("nav.tabs a[href*='tab=settings']").first.click()
                        page.wait_for_load_state("networkidle")
                        page.locator("a[href*='section=acs']").first.click()
                        page.wait_for_load_state("networkidle")
                        page.locator("a[href*='ac_alias=ac_living']:not([href*='view=ir'])").first.click()
                        page.wait_for_load_state("networkidle")
                        page.locator("#btn-ac-detail").click()
                        page.wait_for_load_state("networkidle")
                        top_sel = page.locator("#ir-top-remote-select")
                        assert top_sel.is_visible(), "Top remote selector missing when opened from AC"
                        assert top_sel.input_value() == "remote.living_ir", f"Expected prefilled remote.living_ir, got {top_sel.input_value()!r}"
                        top_sel.select_option("")
                        synced_val = page.locator("#ir-form-on_winter select[name='learn_remote_entity']").input_value()
                        assert synced_val == "", f"Expected synced empty learn_remote_entity, got {synced_val!r}"
                        page.locator("#ir-form-on_winter .row button:has-text('Проверить')").click()
                        page.wait_for_load_state("networkidle")
                        err_alert = page.locator(".alert.err").inner_text()
                        assert "Выберите пульт для проверки команды" in err_alert, f"Unexpected validation message: {err_alert}"
                        assert gw.service_calls == [], f"Unexpected service calls on missing remote: {gw.service_calls}"

                        # 7. Settings -> System -> logs download & pair code modal
                        page.locator("nav.tabs a[href*='tab=settings']").first.click()
                        page.wait_for_load_state("networkidle")
                        page.locator("a[href*='section=system']").first.click()
                        page.wait_for_load_state("networkidle")
                        dl_link = page.locator("a[href*='/api/v1/logs?download=1']")
                        assert dl_link.is_visible(), "Logs download link missing"
                        dl_resp = page.request.get(f"{base_url}/api/v1/logs?download=1")
                        assert dl_resp.status == 200, f"Logs download failed: {dl_resp.status}"
                        page.locator("form button:has-text('Сгенерировать код привязки')").click()
                        page.locator("#pairCodeModal").wait_for(state="visible", timeout=3000)
                        page.locator("#copyPairCodeBtn").click()
                        page.wait_for_function(
                            "() => (document.getElementById('copyPairCodeBtn')?.textContent || '').trim() === 'Скопировано'",
                            timeout=3000,
                        )
                        close_onclick = page.locator("#pairCodeModal button:has-text('Закрыть')").get_attribute("onclick") or ""
                        page.locator("#pairCodeModal button:has-text('Закрыть')").click()
                        page.locator("#pairCodeModal").wait_for(state="detached", timeout=3000)
                        page.wait_for_function("() => !window.location.search.includes('pair_code=')", timeout=3000)
                        assert not page_errors, f"Uncaught page errors: {page_errors}"
                        assert not console_errors, f"Console errors: {console_errors}"
                        assert not bad_responses, f"HTTP >= 400 responses: {bad_responses}"
                    except Exception:
                        try:
                            loc_href = page.evaluate('() => window.location.href')
                            modal_cnt = page.locator('#pairCodeModal').count()
                            body_txt = page.evaluate("() => (document.body?.innerText || '').slice(0, 400)")
                        except Exception as diag_exc:
                            loc_href, modal_cnt, body_txt = f'<eval err: {diag_exc}>', -1, ''
                        print('=== SMART-IC E2E FAILURE DIAGNOSTICS ===', flush=True)
                        print(f'page.url={page.url} window.location.href={loc_href} pairCodeModal_count={modal_cnt}', flush=True)
                        print(f'close_onclick={close_onclick!r}', flush=True)
                        print(f'page_errors={page_errors}', flush=True)
                        print(f'console_errors={console_errors}', flush=True)
                        print(f'bad_responses={bad_responses}', flush=True)
                        print(f'recent_requests={recent_requests}', flush=True)
                        print(f'body_snippet={body_txt!r}', flush=True)
                        raise
                    finally:
                        browser.close()
            finally:
                server.shutdown()
                server.server_close()
                store.close()
    print("UI E2E Playwright checks passed.")


if __name__ == "__main__":
    run_e2e()
# BUILD_END: bld-20261231T1055Z-8a3c4e2d | tests/ui_e2e.py | exclude sensor_id links when clicking room_alias in E2E
