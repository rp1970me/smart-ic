// FILE_BUILD: bld-20261225T1310Z-8f2d4a9c | smart_ic_local_bridge/src/assets/app.js
function toggleIrBtnMode(cmd, mode) {
  const map = {
    existing: 'ir-existing-' + cmd,
    learn: 'ir-learn-' + cmd,
    manual: 'ir-manual-' + cmd,
    preset: 'ir-preset-' + cmd,
    clone: 'ir-clone-' + cmd
  };
  for (const [k, id] of Object.entries(map)) {
    const el = document.getElementById(id);
    if (el) el.style.display = (k === mode) ? 'block' : 'none';
  }
}
function prepareIrCommandSubmit(form, cmd) {
  const act = document.getElementById('ir-act-' + cmd);
  if (!act || act.value !== 'apply_ir_preset_button') return true;
  const bSel = form.querySelector('select[name="builtin_preset_select"]');
  if (bSel && bSel.value) return true;
  return prepareButtonPresetSubmit(form);
}
function toggleProfileDescEdit(open, reset) {
  const view = document.getElementById('prof-desc-view');
  const box = document.getElementById('prof-desc-edit-box');
  if (!box) return;
  const inp = document.getElementById('inp-prof-desc');
  let targetH = 0;
  if (open && view) {
    const plate = view.querySelector('.prof-desc-plate');
    targetH = Math.round((plate ? plate.getBoundingClientRect().height : view.getBoundingClientRect().height) || 0);
  }
  if (view) view.style.display = open ? 'none' : 'flex';
  box.style.display = open ? 'flex' : 'none';
  if (reset && inp) {
    const sel = document.getElementById('ctrl_room_profile');
    if (sel) {
      const m = JSON.parse(sel.getAttribute('data-profiles') || '{}');
      const x = m[sel.value] || {};
      inp.value = x.desc || '';
    }
  }
  if (open && inp) {
    if (targetH > 0) {
      box.style.minHeight = targetH + 'px';
      const actRow = box.lastElementChild;
      const actH = actRow ? Math.round(actRow.getBoundingClientRect().height) : 28;
      inp.style.height = 'auto';
      const fitH = Math.max(36, targetH - actH - 20, inp.scrollHeight);
      inp.style.height = fitH + 'px';
    }
    inp.focus();
    inp.select();
  } else {
    box.style.minHeight = '';
    if (inp) inp.style.height = '';
  }
}
function onProfileSelectChange(sel) {
  const m = JSON.parse(sel.getAttribute('data-profiles') || '{}');
  const x = m[sel.value] || {};
  const descEl = document.getElementById('ctrl_profile_desc');
  if (descEl) {
    const dTxt = (x.desc || '').trim();
    descEl.textContent = dTxt || 'Описание не задано';
    descEl.classList.toggle('muted', !dTxt);
  }
  document.getElementById('ctrl_profile_season').textContent = x.season || '—';
  document.getElementById('ctrl_profile_created').textContent = x.created || '—';
  const hasVal = Boolean(sel.value);
  ['btn-prof-apply', 'btn-prof-rename', 'btn-prof-delete', 'btn-prof-edit-desc'].forEach(id => {
    const b = document.getElementById(id);
    if (b) b.disabled = !hasVal;
  });
  const ren = document.getElementById('inp-prof-rename');
  if (ren && hasVal) ren.placeholder = x.name || 'Новое название';
  const descInp = document.getElementById('inp-prof-desc');
  if (descInp) descInp.value = x.desc || '';
  toggleProfileDescEdit(false);
}
function onPairRemoteSelectChange() {
  const sel = document.getElementById('sel-pair-remote');
  const box = document.getElementById('remote-obj-box');
  const delBtn = document.getElementById('btn-rem-del');
  const ed = document.getElementById('pair-editor');
  if (!sel || !box || !ed) return;
  const val = sel.value;
  const cat = JSON.parse(ed.getAttribute('data-ha-catalog') || '{}');
  const saved = (cat.saved_remotes || {})[val];
  const remEntWrap = document.getElementById('wrap-remote-ent');
  const remNameInp = document.getElementById('inp-remote-name');
  box.style.display = 'block';
  const dot = document.getElementById('rem-status-dot');
  if (val === '__new__' || !saved) {
    if (delBtn) delBtn.style.display = 'none';
    if (dot) { dot.className = 'rem-status-dot st-off'; dot.title = 'Пульт не выбран'; }
    if (remEntWrap) remEntWrap.style.display = 'none';
    if (remNameInp) { remNameInp.value = ''; remNameInp.dataset.manual = ''; }
    document.getElementById('inp-orig-rem-alias').value = '';
    document.getElementById('sel-remote-dev').value = '';
    document.getElementById('inp-remote-alias').value = '';
    document.getElementById('sel-remote-ent').value = '';
    document.getElementById('sel-sensor-dev').value = '';
    document.getElementById('sel-temp-ent').value = '';
    document.getElementById('sel-hum-ent').value = '';
  } else {
    if (delBtn) delBtn.style.display = 'inline-block';
    if (dot) {
      const dCls = saved._dot_cls || 'off';
      dot.className = 'rem-status-dot st-' + dCls;
      dot.title = saved._dot_title || '';
    }
    const remHa = (cat.remotes || []).find(r => r.ha_device_id === (saved.ha_device_id || ''));
    const ents = (remHa && remHa.remote_entities) ? remHa.remote_entities : [];
    const badEnt = Boolean(saved.remote_entity && !String(saved.remote_entity).startsWith('remote.'));
    if (remEntWrap) remEntWrap.style.display = (ents.length > 1 || badEnt) ? 'flex' : 'none';
    if (remNameInp) { remNameInp.value = saved.remote_name || ''; remNameInp.dataset.manual = '1'; }
    document.getElementById('inp-orig-rem-alias').value = saved.remote_alias || '';
    document.getElementById('sel-remote-dev').value = saved.ha_device_id || '';
    document.getElementById('inp-remote-alias').value = saved.remote_alias || '';
    document.getElementById('sel-remote-ent').value = saved.remote_entity || '';
    document.getElementById('sel-sensor-dev').value = saved.sensor_ha_device_id || '';
    document.getElementById('sel-temp-ent').value = saved.temperature_sensor || '';
    document.getElementById('sel-hum-ent').value = saved.humidity_sensor || '';
  }
  applyRoomAndDeviceFilters();
}
function onPairAcSelectChange() {
  const sel = document.getElementById('sel-pair-ac');
  const box = document.getElementById('ac-obj-box');
  const delBtn = document.getElementById('btn-ac-del');
  const detBtn = document.getElementById('btn-ac-detail');
  const ed = document.getElementById('pair-editor');
  if (!sel || !box || !ed) return;
  const val = sel.value;
  const cat = JSON.parse(ed.getAttribute('data-ha-catalog') || '{}');
  const saved = (cat.saved_acs || {})[val];
  box.style.display = 'block';
  const acDot = document.getElementById('ac-status-dot');
  const pairInp = document.querySelector('input[name="orig_device_id"]');
  const curPid = pairInp ? pairInp.value : '';
  if (val === '__new__' || !saved) {
    if (acDot) { acDot.className = 'rem-status-dot st-off'; acDot.title = 'Кондиционер не выбран'; }
    if (delBtn) delBtn.style.display = 'none';
    if (detBtn) {
      detBtn.href = '#';
      detBtn.onclick = function() { return false; };
      detBtn.style.pointerEvents = 'none';
      detBtn.style.opacity = '0.5';
    }
    document.getElementById('inp-orig-ac-alias').value = '';
    document.getElementById('inp-ac-name').value = '';
    document.getElementById('inp-ac-alias').value = '';
    document.getElementById('inp-ac-vendor').value = '';
  } else {
    if (acDot) {
      const aCls = saved._dot_cls || 'off';
      acDot.className = 'rem-status-dot st-' + aCls;
      acDot.title = saved._dot_title || '';
    }
    if (delBtn) delBtn.style.display = 'inline-block';
    if (detBtn) {
      const bp = (ed.getAttribute('data-base-path') || '').replace(/\/+$/, '');
      detBtn.href = bp + '/settings?tab=settings&view=ir&ac_alias=' + encodeURIComponent(saved.ac_alias || '') + (curPid ? '&pair_id=' + encodeURIComponent(curPid) : '');
      detBtn.onclick = null;
      detBtn.style.pointerEvents = '';
      detBtn.style.opacity = '';
    }
    document.getElementById('inp-orig-ac-alias').value = saved.ac_alias || '';
    document.getElementById('inp-ac-name').value = saved.ac_name || '';
    document.getElementById('inp-ac-alias').value = saved.ac_alias || '';
    document.getElementById('inp-ac-vendor').value = saved.ir_vendor || '';
  }
}
function onRemoteDeviceChanged() {
  const box = document.getElementById('pair-editor');
  const remDevSel = document.getElementById('sel-remote-dev');
  const remEntWrap = document.getElementById('wrap-remote-ent');
  const remEntSel = document.getElementById('sel-remote-ent');
  const remNameInp = document.getElementById('inp-remote-name');
  const remAliasInp = document.getElementById('inp-remote-alias');
  if (box && remDevSel && remEntWrap && remEntSel) {
    const cat = JSON.parse(box.getAttribute('data-ha-catalog') || '{}');
    const rem = (cat.remotes || []).find(r => r.ha_device_id === remDevSel.value);
    const ents = (rem && rem.remote_entities) ? rem.remote_entities : [];
    remEntWrap.style.display = (ents.length > 1) ? 'flex' : 'none';
    if (rem && rem.default_remote_entity) remEntSel.value = rem.default_remote_entity;
    if (rem && remNameInp && (!remNameInp.value || remNameInp.dataset.manual !== '1')) remNameInp.value = rem.name || '';
    if (rem && remAliasInp) {
      const eid = rem.default_remote_entity || '';
      remAliasInp.value = eid ? eid.split('.').pop() : (rem.ha_device_id || '');
    }
    const eid = rem ? (rem.default_remote_entity || '') : '';
    _updateRemoteDot(eid, cat);
  }
  applyRoomAndDeviceFilters();
}
function _updateRemoteDot(eid, cat) {
  const dot = document.getElementById('rem-status-dot');
  if (!dot) return;
  const rStates = cat.remote_states || {};
  const sStates = cat.sensor_states || {};
  const haLoaded = Boolean(cat.ha_loaded);
  const teid = (document.getElementById('sel-temp-ent') || {}).value || '';
  if (!eid || !teid) {
    dot.className = 'rem-status-dot st-off';
    dot.title = !eid ? 'Пульт не выбран' : 'Не выбран датчик температуры';
  } else if (!haLoaded) {
    dot.className = 'rem-status-dot st-warn';
    dot.title = 'HA недоступен / статус неизвестен';
  } else if (!eid.startsWith('remote.')) {
    dot.className = 'rem-status-dot st-warn';
    dot.title = 'Сущность ' + eid + ' не поддерживается (нужна remote.*)';
  } else {
    const rst = rStates[eid];
    const tst = sStates[teid];
    const remOk = (rst === 'on' || rst === 'off');
    const sensOk = (tst !== undefined && tst !== 'unavailable' && tst !== 'unknown');
    if (remOk && sensOk) {
      dot.className = 'rem-status-dot st-on';
      dot.title = 'Пульт (' + rst + ') и датчик (' + tst + ') доступны в HA';
    } else {
      dot.className = 'rem-status-dot st-warn';
      dot.title = !remOk ? ('Статус пульта HA: ' + (rst || 'не найден')) : ('Статус датчика HA: ' + (tst || 'не найден'));
    }
  }
}
function onRemoteEntityChanged() {
  const box = document.getElementById('pair-editor');
  const remEntSel = document.getElementById('sel-remote-ent');
  const remDevSel = document.getElementById('sel-remote-dev');
  const remAliasInp = document.getElementById('inp-remote-alias');
  if (!remEntSel) return;
  const eid = remEntSel.value || '';
  if (remAliasInp) {
    remAliasInp.value = eid ? eid.split('.').pop() : (remDevSel ? remDevSel.value : '');
  }
  if (box) {
    const cat = JSON.parse(box.getAttribute('data-ha-catalog') || '{}');
    _updateRemoteDot(eid, cat);
  }
}
function applyRoomAndDeviceFilters() {
  const roomSel = document.getElementById('sel-pair-room');
  const roomOpt = roomSel && roomSel.selectedIndex >= 0 ? roomSel.options[roomSel.selectedIndex] : null;
  const areaId = roomOpt && roomOpt.value ? (roomOpt.getAttribute('data-ha-area-id') || '') : '';
  const areaName = roomOpt && roomOpt.value ? (roomOpt.getAttribute('data-ha-area-name') || '') : '';
  const hasArea = Boolean(areaId || areaName);
  const remDev = (document.getElementById('sel-remote-dev') || {}).value || '';
  const sensDev = (document.getElementById('sel-sensor-dev') || {}).value || '';

  function _matchArea(opt) {
    if (!hasArea) return true;
    const oAid = opt.getAttribute('data-area-id') || '';
    const oAn = opt.getAttribute('data-area') || '';
    if (areaId && oAid) return oAid === areaId;
    if (areaName && oAn) return oAn === areaName;
    return false;
  }

  for (const id of ['sel-remote-dev', 'sel-sensor-dev']) {
    const sel = document.getElementById(id);
    if (!sel) continue;
    for (const opt of sel.options) {
      if (!opt.value) { opt.hidden = false; continue; }
      opt.hidden = !_matchArea(opt);
    }
  }

  const activeDev = sensDev || remDev;
  for (const id of ['sel-temp-ent', 'sel-hum-ent']) {
    const sel = document.getElementById(id);
    if (!sel) continue;
    for (const opt of sel.options) {
      if (!opt.value) { opt.hidden = false; continue; }
      const oDev = opt.getAttribute('data-dev') || '';
      const areaOk = _matchArea(opt);
      const devOk = !activeDev || oDev === activeDev;
      opt.hidden = !(areaOk && devOk);
      if (opt.hidden && opt.selected) sel.value = '';
    }
  }
}
function onRoomHaAreaChange() {
  const sel = document.getElementById('sel-room-ha-area');
  const aliasInp = document.getElementById('inp-room-alias');
  const nameInp = document.getElementById('inp-room-name');
  if (sel) {
    const aid = sel.value || '';
    const opt = sel.selectedIndex >= 0 ? sel.options[sel.selectedIndex] : null;
    const aname = (opt && aid) ? (opt.getAttribute('data-name') || opt.textContent || '') : '';
    if (aid && aliasInp && aliasInp.getAttribute('data-manual') !== '1') {
      aliasInp.value = aid.toLowerCase().replace(/[^a-z0-9_]+/g, '_').replace(/^_+|_+$/g, '');
    }
    if (aid && nameInp && nameInp.getAttribute('data-manual') !== '1') {
      nameInp.value = aname.trim();
    }
  }
  filterRoomSensorEntities();
}
function filterRoomSensorEntities() {
  const typeSel = document.getElementById('sel-room-sensor-type');
  const entSel = document.getElementById('sel-room-sensor-entity');
  const areaSel = document.getElementById('sel-room-ha-area');
  if (!typeSel || !entSel) return;
  const tOpt = typeSel.selectedIndex >= 0 ? typeSel.options[typeSel.selectedIndex] : null;
  const allowed = tOpt ? (tOpt.getAttribute('data-dclasses') || '').split(',').filter(Boolean) : [];
  const areaId = areaSel ? (areaSel.value || '') : '';
  for (const opt of entSel.options) {
    if (!opt.value) { opt.hidden = false; continue; }
    const dc = opt.getAttribute('data-dclass') || '';
    const optArea = opt.getAttribute('data-area-id') || '';
    const typeOk = allowed.length === 0 || allowed.includes(dc);
    const areaOk = !areaId || optArea === areaId;
    const ok = typeOk && areaOk;
    opt.hidden = !ok;
    if (!ok && opt.selected) entSel.value = '';
  }
}
function onAddRoomSensorSubmit(form) {
  const entSel = document.getElementById('sel-room-sensor-entity');
  if (!entSel || !entSel.value) { alert('Выберите сущность HA.'); return false; }
  const opt = entSel.options[entSel.selectedIndex];
  const nmInp = document.getElementById('inp-rs-ha-name');
  const dvInp = document.getElementById('inp-rs-ha-dev');
  if (nmInp) nmInp.value = opt.getAttribute('data-name') || opt.value;
  if (dvInp) dvInp.value = opt.getAttribute('data-dev') || '';
  return true;
}
document.addEventListener('DOMContentLoaded', function() {
  filterRoomSensorEntities();
});
async function submitProfileRestore(form) {
  const inp = document.getElementById('profile-restore-input');
  if (!inp || !inp.files || inp.files.length === 0) { alert('Выберите файл бэкапа или ydb_ic_room_profiles_*.txt'); return false; }
  form.querySelector('input[name="profiles_backup_text"]').value = await inp.files[0].text();
  form.submit();
  return false;
}
function submitAllSettingsRestore(form) {
  const inp = document.getElementById('settings-restore-input');
  if (!inp || !inp.files || inp.files.length === 0) { alert('Выберите файл настроек smart_ic_settings_backup.json'); return false; }
  const msg = 'Все текущие настройки, пары, пульты, кондиционеры, ИК-коды и профили будут полностью перезаписаны, а телеметрия отсутствующих пар удалена. Продолжить?';
  openConfirmModal(msg, async function() {
    form.querySelector('input[name="settings_backup_text"]').value = await inp.files[0].text();
    saveScrollForPost();
    form.submit();
  }, 'Перезаписать');
  return false;
}
function confirmDeletePair(did) {
  openConfirmModal(
    'Удалить эту пару? Будут удалены только связка, правила регулирования и история температуры. Пульт и кондиционер с сохранёнными ИК-кодами останутся в базе.',
    function() {
      const f = document.getElementById('pair-list-delete-form');
      const inp = document.getElementById('pair-list-delete-id');
      if (f && inp) {
        inp.value = did || '';
        f.submit();
      }
    },
    'Удалить'
  );
}
function saveScrollForPost() {
  try {
    sessionStorage.setItem('smart_ic_scroll_post', '1');
    sessionStorage.setItem('smart_ic_scroll_y', String(window.scrollY || window.pageYOffset || 0));
  } catch (_e) {}
}
async function loadButtonPresetFile(inp) {
  const form = inp.closest('form');
  const pSel = form.querySelector('.btn-preset-sel');
  const aSel = form.querySelector('.btn-alias-sel');
  const pickBtn = form.querySelector('.file-pick-btn');
  pSel.innerHTML = '';
  aSel.innerHTML = '';
  if (!inp.files || inp.files.length === 0) {
    if (pickBtn) { pickBtn.textContent = 'Выберите'; pickBtn.title = ''; }
    return;
  }
  if (pickBtn) {
    pickBtn.textContent = inp.files[0].name;
    pickBtn.title = inp.files[0].name;
  }
  try {
    const data = JSON.parse(await inp.files[0].text());
    const profs = data.profiles || {};
    form._irProfiles = profs;
    for (const [k, v] of Object.entries(profs)) {
      const opt = document.createElement('option');
      opt.value = k;
      opt.textContent = (v && v.label) ? `${v.label} (${k})` : k;
      pSel.appendChild(opt);
    }
    syncButtonPresetAliases(pSel);
  } catch (e) { alert('Ошибка чтения JSON пресетов: ' + e); }
}
function syncButtonPresetAliases(pSel) {
  const form = pSel.closest('form');
  const aSel = form.querySelector('.btn-alias-sel');
  aSel.innerHTML = '';
  const profs = form._irProfiles || {};
  const prof = profs[pSel.value] || {};
  const cmds = prof.commands || {};
  const defAlias = form.getAttribute('data-default-alias') || '';
  for (const k of Object.keys(cmds)) {
    const opt = document.createElement('option');
    opt.value = k;
    opt.textContent = k;
    if (k === defAlias) opt.selected = true;
    aSel.appendChild(opt);
  }
}
function prepareButtonPresetSubmit(form) {
  const pSel = form.querySelector('.btn-preset-sel');
  const aSel = form.querySelector('.btn-alias-sel');
  const profs = form._irProfiles || {};
  const prof = profs[pSel.value];
  const entry = prof && prof.commands ? prof.commands[aSel.value] : null;
  if (!entry) { alert('Выберите файл, пресет и алиас команды.'); return false; }
  form.querySelector('input[name="custom_preset_cmd_json"]').value = JSON.stringify(entry);
  return true;
}
document.addEventListener('DOMContentLoaded', () => {
  if (document.getElementById('pair-editor')) applyRoomAndDeviceFilters();
  const isStandalone = (window.matchMedia && window.matchMedia('(display-mode: standalone)').matches) || window.navigator.standalone === true;
  if (isStandalone) {
    document.body.classList.add('is-pwa');
  } else {
    const wrap = document.getElementById('pwaInstallWrap');
    const btn = document.getElementById('pwaInstallBtn');
    const iosHint = document.getElementById('pwaIosHint');
    const iosClose = document.getElementById('pwaIosClose');
    let deferredPrompt = null;
    window.addEventListener('beforeinstallprompt', (e) => {
      e.preventDefault();
      deferredPrompt = e;
      if (wrap) wrap.classList.add('show');
      if (iosHint) iosHint.classList.remove('show');
    });
    if (btn) {
      btn.addEventListener('click', () => {
        if (!deferredPrompt) return;
        deferredPrompt.prompt();
        deferredPrompt.userChoice.then(() => { deferredPrompt = null; if (wrap) wrap.classList.remove('show'); }).catch(() => {});
      });
    }
    const isIos = /iphone|ipad|ipod/i.test(navigator.userAgent || '');
    let dismissed = false;
    try { dismissed = localStorage.getItem('smart_ic_pwa_ios_dismissed') === '1'; } catch (_e) {}
    if (isIos && !dismissed && iosHint) iosHint.classList.add('show');
    if (iosClose && iosHint) {
      iosClose.addEventListener('click', () => {
        iosHint.classList.remove('show');
        try { localStorage.setItem('smart_ic_pwa_ios_dismissed', '1'); } catch (_e) {}
      });
    }
  }
  try {
    if (sessionStorage.getItem('smart_ic_scroll_post') === '1') {
      sessionStorage.removeItem('smart_ic_scroll_post');
      const sy = parseInt(sessionStorage.getItem('smart_ic_scroll_y') || '0', 10);
      if (sy > 0) window.scrollTo(0, sy);
    }
  } catch (_e) {}
  document.addEventListener('submit', (e) => {
    const f = e.target;
    if (f && f.tagName === 'FORM' && (f.method || '').toLowerCase() === 'post') {
      saveScrollForPost();
    }
  });

  const ov = document.getElementById('histZoomOverlay');
  const stage = document.getElementById('histZoomStage');
  const closeBtn = document.getElementById('histZoomClose');
  const applyZoomLayout = () => {
    if (!ov || !stage || !ov.classList.contains('open')) return;
    const w = ov.clientWidth || window.innerWidth;
    const h = ov.clientHeight || window.innerHeight;
    if (h > w) {
      stage.classList.add('is-portrait');
      stage.style.width = Math.max(240, Math.floor(h * 0.88)) + 'px';
      stage.style.maxHeight = Math.max(200, Math.floor(w * 0.88)) + 'px';
    } else {
      stage.classList.remove('is-portrait');
      stage.style.width = '';
      stage.style.maxHeight = '';
    }
  };
  const bindHistZoom = () => {
    document.querySelectorAll('.hist-chart-wrap svg').forEach((svg) => {
      svg.addEventListener('click', () => {
        if (!ov || !stage) return;
        stage.innerHTML = '';
        const clone = svg.cloneNode(true);
        clone.removeAttribute('width');
        clone.removeAttribute('height');
        clone.style.width = '100%';
        clone.style.height = 'auto';
        clone.style.display = 'block';
        stage.appendChild(clone);
        ov.classList.add('open');
        applyZoomLayout();
      });
    });
  };
  bindHistZoom();

  const activeTab = document.body.getAttribute('data-active-tab') || '';
  if (activeTab === 'control' || activeTab === 'history') {
    let refreshTimer = null;
    let refreshing = false;
    const getRefreshTargetMs = () => {
      const ivSec = Math.max(30, parseInt(document.body.getAttribute('data-cron-interval') || '300', 10) || 300);
      const rawLast = document.body.getAttribute('data-last-cron-at') || '';
      const parsedLast = rawLast ? Date.parse(rawLast) : NaN;
      if (Number.isFinite(parsedLast)) return parsedLast + ivSec * 1000 + 5000;
      return Date.now() + ivSec * 1000;
    };
    const canAutoRefreshNow = () => {
      if (document.hidden || refreshing) return false;
      if (ov && ov.classList.contains('open')) return false;
      const ae = document.activeElement;
      if (ae && /^(INPUT|SELECT|TEXTAREA)$/.test(ae.tagName)) return false;
      return true;
    };
    const buildCleanRefreshUrl = () => {
      const u = new URL(window.location.href);
      u.searchParams.delete('msg');
      u.searchParams.delete('lvl');
      return u.toString();
    };
    const runAutoRefresh = async () => {
      if (!canAutoRefreshNow()) {
        scheduleAutoRefresh(10000);
        return;
      }
      refreshing = true;
      try {
        const resp = await fetch(buildCleanRefreshUrl(), { credentials: 'same-origin', cache: 'no-store' });
        if (resp.ok) {
          const htmlText = await resp.text();
          const doc = new DOMParser().parseFromString(htmlText, 'text/html');
          const newWrap = doc.querySelector('.wrap');
          const curWrap = document.querySelector('.wrap');
          if (newWrap && curWrap && doc.body && doc.body.getAttribute('data-active-tab') === activeTab) {
            const newLast = doc.body.getAttribute('data-last-cron-at') || '';
            if (newLast) document.body.setAttribute('data-last-cron-at', newLast);
            curWrap.innerHTML = newWrap.innerHTML;
            bindHistZoom();
          }
        }
      } catch (_e) {
      } finally {
        refreshing = false;
        scheduleAutoRefresh();
      }
    };
    const scheduleAutoRefresh = (overrideDelayMs) => {
      if (refreshTimer) clearTimeout(refreshTimer);
      const delay = (typeof overrideDelayMs === 'number')
        ? overrideDelayMs
        : Math.max(10000, getRefreshTargetMs() - Date.now());
      refreshTimer = setTimeout(runAutoRefresh, delay);
    };
    scheduleAutoRefresh();
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden && Date.now() >= getRefreshTargetMs()) {
        runAutoRefresh();
      }
    });
  }
  window.addEventListener('resize', applyZoomLayout);
  if (closeBtn && ov) closeBtn.addEventListener('click', () => ov.classList.remove('open'));
  if (ov) ov.addEventListener('click', (e) => { if (e.target === ov) ov.classList.remove('open'); });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && ov) ov.classList.remove('open'); });

  const irForms = Array.from(document.querySelectorAll('form[id^="ir-form-"]'));
  if (irForms.length > 0) {
    let irSubmitting = false;
    let pendingHref = '';
    const snapForm = (form) => {
      const vals = [];
      form.querySelectorAll('input, select, textarea').forEach((el) => {
        if (el.type === 'hidden' || el.type === 'file' || el.type === 'submit' || el.type === 'button') return;
        const key = el.name || el.className || el.tagName;
        if (el.type === 'radio' || el.type === 'checkbox') {
          vals.push(key + ':' + el.value + '=' + (el.checked ? '1' : '0'));
        } else {
          vals.push(key + '=' + el.value);
        }
      });
      return vals.join('|');
    };
    irForms.forEach((form) => {
      form.dataset.initSnap = snapForm(form);
      const syncDirty = () => {
        form.dataset.dirty = (snapForm(form) !== form.dataset.initSnap) ? '1' : '0';
      };
      form.addEventListener('input', syncDirty);
      form.addEventListener('change', syncDirty);
      form.addEventListener('submit', () => { irSubmitting = true; });
    });
    const getDirtyIrForms = () => irForms.filter((f) => f.dataset.dirty === '1');
    const modal = document.getElementById('irDirtyModal');
    const btnSave = document.getElementById('irDirtySaveBtn');
    const btnDiscard = document.getElementById('irDirtyDiscardBtn');
    const btnStay = document.getElementById('irDirtyStayBtn');
    window.addEventListener('beforeunload', (e) => {
      if (!irSubmitting && getDirtyIrForms().length > 0) {
        e.preventDefault();
        e.returnValue = '';
      }
    });
    document.addEventListener('click', (e) => {
      const a = e.target && e.target.closest ? e.target.closest('a[href]') : null;
      if (!a) return;
      const href = a.getAttribute('href') || '';
      if (!href || href.startsWith('#') || a.hasAttribute('download')) return;
      if (getDirtyIrForms().length === 0) return;
      e.preventDefault();
      pendingHref = a.href;
      if (modal) modal.style.display = 'flex';
    });
    if (btnStay && modal) {
      btnStay.addEventListener('click', () => {
        modal.style.display = 'none';
        pendingHref = '';
      });
    }
    if (btnDiscard) {
      btnDiscard.addEventListener('click', () => {
        irSubmitting = true;
        irForms.forEach((f) => { f.dataset.dirty = '0'; });
        if (modal) modal.style.display = 'none';
        if (pendingHref) window.location.href = pendingHref;
      });
    }
    if (btnSave) {
      btnSave.addEventListener('click', async () => {
        const dirty = getDirtyIrForms();
        btnSave.disabled = true;
        try {
          for (const f of dirty) {
            const cmd = f.getAttribute('data-default-alias') || '';
            const actInp = document.getElementById('ir-act-' + cmd);
            if (actInp) actInp.value = 'save_ir_button';
            await fetch(f.action, {
              method: 'POST',
              body: new URLSearchParams(new FormData(f)),
              credentials: 'same-origin',
            });
            f.dataset.dirty = '0';
          }
          irSubmitting = true;
          if (modal) modal.style.display = 'none';
          if (pendingHref) window.location.href = pendingHref;
        } catch (err) {
          alert('Не удалось сохранить изменения: ' + err);
        } finally {
          btnSave.disabled = false;
        }
      });
    }
  }
});
let _appConfirmCb = null;
function openConfirmModal(msg, onConfirm, okLabel) {
  const modal = document.getElementById('appConfirmModal');
  const msgEl = document.getElementById('appConfirmMsg');
  const okBtn = document.getElementById('appConfirmOkBtn');
  if (!modal || !msgEl || !okBtn) {
    if (window.confirm(msg) && typeof onConfirm === 'function') onConfirm();
    return;
  }
  _appConfirmCb = (typeof onConfirm === 'function') ? onConfirm : null;
  msgEl.textContent = String(msg || '');
  okBtn.textContent = okLabel || 'Подтвердить';
  modal.style.display = 'flex';
}
function closeConfirmModal() {
  const modal = document.getElementById('appConfirmModal');
  if (modal) modal.style.display = 'none';
  _appConfirmCb = null;
}
document.addEventListener('DOMContentLoaded', () => {
  const cModal = document.getElementById('appConfirmModal');
  const cCancel = document.getElementById('appConfirmCancelBtn');
  const cOk = document.getElementById('appConfirmOkBtn');
  if (cCancel) cCancel.addEventListener('click', closeConfirmModal);
  if (cOk) {
    cOk.addEventListener('click', () => {
      const cb = _appConfirmCb;
      closeConfirmModal();
      if (cb) cb();
    });
  }
  if (cModal) {
    cModal.addEventListener('click', (e) => {
      if (e.target === cModal) closeConfirmModal();
    });
  }
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && cModal && cModal.style.display !== 'none') closeConfirmModal();
  });
});
function confirmDeleteProfile() {
  const sel = document.getElementById('ctrl_room_profile');
  if (!sel || !sel.value) return false;
  const m = JSON.parse(sel.getAttribute('data-profiles') || '{}');
  const x = m[sel.value] || {};
  const used = Array.isArray(x.used_by) ? x.used_by : [];
  const msg = used.length > 0
    ? ('Профиль «' + (x.name || sel.value) + '» используется в: ' + used.join(', ') + '. Удалить и перевести комнаты в custom (текущие параметры сохранятся)?')
    : ('Удалить профиль «' + (x.name || sel.value) + '»?');
  openConfirmModal(msg, function() {
    const act = document.getElementById('prof-manage-action');
    const form = document.getElementById('prof-manage-form');
    if (act) act.value = 'profile_delete';
    if (form) {
      saveScrollForPost();
      form.submit();
    }
  }, 'Удалить');
  return false;
}

function onWeatherIgnoreChange(chk) {
  const fs = document.getElementById('weather-fields-wrap');
  if (fs) fs.disabled = Boolean(chk && chk.checked);
}

function onWeatherSafetyChange(chk) {
  const fs = document.getElementById('weather-safety-fieldset');
  if (fs) fs.disabled = !Boolean(chk && chk.checked);
}

function onWeatherSourceChange(sel) {
  const v = sel ? sel.value : 'weather';
  const sWrap = document.getElementById('weather-sensor-wrap');
  const fWrap = document.getElementById('weather-forecast-wrap');
  const mWrap = document.getElementById('weather-manual-wrap');
  if (sWrap) sWrap.style.display = (v === 'sensor') ? 'block' : 'none';
  if (fWrap) fWrap.style.display = (v === 'weather') ? 'block' : 'none';
  if (mWrap) mWrap.style.display = (v === 'manual') ? 'block' : 'none';
}


function onRoomViewChange(sel, basePath) {
  if (sel && sel.value) {
    const bp = (basePath || '').replace(/[/]+$/, '');
    window.location.href = bp + '/settings?tab=settings&section=rooms&room_alias=' + encodeURIComponent(sel.value);
  }
}
function onRoomsReportClick(link, basePath) {
  const inp = document.getElementById('rooms-report-date');
  const d = inp ? (inp.value || '') : '';
  const bp = (basePath || '').replace(/[/]+$/, '');
  if (link) link.href = bp + '/api/v1/rooms/report?download=1&date=' + encodeURIComponent(d);
}
function onRoomFormSubmit() {
  const sel = document.getElementById('sel-room-ha-area');
  const inp = document.getElementById('inp-room-ha-area-name');
  if (sel && inp) {
    const opt = sel.selectedIndex >= 0 ? sel.options[sel.selectedIndex] : null;
    inp.value = (opt && opt.value) ? (opt.getAttribute('data-name') || '') : '';
  }
  return true;
}

async function openRoomSensorChart(sensorId) {
  const ov = document.getElementById('histZoomOverlay');
  const stage = document.getElementById('histZoomStage');
  if (!ov || !stage || !sensorId) return;
  const bp = (document.body.getAttribute('data-base-path') || '').replace(/[/]+$/, '');
  stage.innerHTML = '';
  const loading = document.createElement('p');
  loading.className = 'muted';
  loading.textContent = 'Загрузка графика за текущие сутки...';
  stage.appendChild(loading);
  ov.classList.add('open');
  try {
    const resp = await fetch(bp + '/api/v1/rooms/sensor_telemetry?sensor_id=' + encodeURIComponent(sensorId), {
      credentials: 'same-origin'
    });
    const data = await resp.json();
    stage.innerHTML = '';
    if (!resp.ok || !data || !data.ok) {
      const errP = document.createElement('p');
      errP.className = 'muted';
      errP.textContent = 'Не удалось загрузить телеметрию датчика.';
      stage.appendChild(errP);
      return;
    }
    const hdr = document.createElement('div');
    hdr.className = 'card-head';
    hdr.style.marginBottom = '8px';
    const title = document.createElement('strong');
    const s = data.sensor || {};
    title.textContent = (s.room_name ? s.room_name + ' — ' : '') + (s.type_label || s.sensor_type || '') + ': ' + (s.ha_name || s.entity_id || '') + ' (' + (data.date || '') + ')';
    const meta = document.createElement('span');
    meta.className = 'muted';
    const st = data.stats || {};
    meta.textContent = 'Мин: ' + (st.min || '—') + ' · Средн: ' + (st.avg || '—') + ' · Макс: ' + (st.max || '—') + ' · Точек: ' + (st.count || '0');
    hdr.appendChild(title);
    hdr.appendChild(meta);
    stage.appendChild(hdr);
    const wrap = document.createElement('div');
    wrap.innerHTML = data.svg || '';
    stage.appendChild(wrap);
  } catch (e) {
    stage.innerHTML = '';
    const errP = document.createElement('p');
    errP.className = 'muted';
    errP.textContent = 'Ошибка загрузки графика.';
    stage.appendChild(errP);
  }
}

document.addEventListener('click', (e) => {
  const btn = e.target && e.target.closest ? e.target.closest('[data-confirm-msg]') : null;
  if (!btn) return;
  e.preventDefault();
  const msg = btn.getAttribute('data-confirm-msg') || 'Подтвердить действие?';
  const formId = btn.getAttribute('data-confirm-form') || '';
  const actId = btn.getAttribute('data-confirm-action-id') || '';
  const actVal = btn.getAttribute('data-confirm-action-val') || '';
  const okLabel = btn.getAttribute('data-confirm-label') || 'Удалить';
  openConfirmModal(msg, function() {
    if (actId && actVal) {
      const actEl = document.getElementById(actId);
      if (actEl) actEl.value = actVal;
    }
    const form = formId ? document.getElementById(formId) : btn.closest('form');
    if (form) {
      saveScrollForPost();
      form.submit();
    }
  }, okLabel);
});
function toggleSensorFailsafeBox() {
  const box = document.querySelector('[data-role="sensor-failsafe-box"]');
  const fsRadio = document.querySelector('input[name="failsafe_mode"][value="failsafe"]');
  if (box && fsRadio) box.style.display = fsRadio.checked ? 'block' : 'none';
}
// BUILD_END: bld-20261225T1310Z-8f2d4a9c | smart_ic_local_bridge/src/assets/app.js | route onRoomViewChange to settings&section=rooms
