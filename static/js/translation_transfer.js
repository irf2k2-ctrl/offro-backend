/* Translation Transfer (TEMPORARY) - admin dashboard panel for the one-time Staging -> Production transfer of the published Arabic text.
 *
 * Loaded after translations.js, which shows this tab only to a system Super Admin on a staging or production server. The browser only
 * mirrors what the server allows: every endpoint (/admin/translations/transfer/*) checks the Super Admin role, the server's own
 * environment, the package, and (for Apply) a recorded dry run + the typed phrase again.
 *   Staging   : Export Published Translation Package (read-only) -> downloads transfer.json, shows the summary and SHA-256.
 *   Production: upload transfer.json -> Dry run (writes nothing) -> report -> Apply (disabled until the dry run is clean, the report is
 *               ticked as reviewed and the exact phrase is typed). Apply sets/keeps the Arabic country mapping (Jordan + Saudi Arabia)
 *               BEFORE Arabic is activated; the server does this in one ordered operation.
 * Nothing here talks to the other environment: the administrator carries the file between the two dashboards.
 * REMOVE AFTER USE: delete this file and the lines that mention TranslationTransfer in translations.js, translations.html and admin_dashboard.html.
 * Output safety: every value is escaped (esc) before it goes into HTML; innerHTML is assigned only through setHtml().
 */
(function () {
  'use strict';

  var API = '/admin/translations/transfer';
  var PHRASE = 'TRANSFER ARABIC TO PRODUCTION';
  var st = { pane: null, status: null, summary: null, pkg: null, file: null, report: null, busy: false, msg: '', msgGood: false, applied: null, reviewed: false };

  function esc(v) {
    if (v === null || v === undefined || v === false) return '';
    return String(v).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  function setHtml(el, html) { if (el) el.innerHTML = html; }
  function $(id) { return document.getElementById(id); }
  function short(s) { s = String(s || ''); return s.length > 16 ? s.slice(0, 16) + '…' : s; }

  function message(res, data, status) {
    var d = data && data.detail;
    if (d && typeof d === 'object') {
      var text = typeof d.detail === 'string' ? d.detail : '';
      if (d.detail && typeof d.detail === 'object') {
        if (d.detail.conflicts) text = 'Conflicts: ' + d.detail.conflicts.map(esc).join('; ');
        else if (d.detail.problems) text = 'Package problems: ' + d.detail.problems.map(esc).join('; ');
      }
      return (text || d.code || 'The request was refused.') + (d.code ? ' [' + d.code + ']' : '');
    }
    if (status === 401) return 'Your session has expired. Please sign in again.';
    if (status === 403) return 'Only a Super Admin can use this.';
    if (status >= 500) return 'The server could not complete the request.';
    return 'The request could not be completed (' + status + ').';
  }
  async function call(path, init) {
    init = init || {};
    init.credentials = 'include';
    init.headers = Object.assign({ 'Accept': 'application/json' }, init.headers || {});
    var res;
    try { res = await fetch(API + path, init); } catch (e) { throw new Error('Could not reach the server. Check your connection.'); }
    if (res.status === 401) { window.location.href = '/admin'; throw new Error('Your session has expired.'); }
    var data = null; try { data = await res.json(); } catch (e) { data = null; }
    if (!res.ok) throw new Error(message(res, data, res.status));
    return data;
  }

  function pill(text, cls) { return '<span class="trn-pill ' + cls + '">' + esc(text) + '</span>'; }
  function row(label, value) { return '<tr><th style="text-align:left;white-space:nowrap;padding-right:16px">' + esc(label) + '</th><td>' + value + '</td></tr>'; }
  function code(v) { return '<code style="word-break:break-all">' + esc(v) + '</code>'; }

  // ── staging: export ──────────────────────────────────────────────────────────────────────
  function summaryTable(s) {
    var l = s.language || {};
    return '<table class="trn-table"><tbody>' +
      row('Source environment', esc(s.source_environment)) +
      row('Language', esc(l.name_en) + ' (' + esc(l.code) + ') · ' + esc(l.name_native) + ' · ' + esc((l.direction || '').toUpperCase()) + ' · ' + esc(l.status)) +
      row('Translation keys in the package', esc(s.keys)) +
      row('Published Arabic values', esc(s.values)) +
      row('Published version', 'v' + esc(s.version) + ' (' + esc(s.track) + ')') +
      row('Version hash (SHA-256)', code(s.version_hash)) +
      row('Package SHA-256', code(s.package_sha256)) + '</tbody></table>';
  }
  function renderExport() {
    var out = '<div class="trn-box"><h4>Export Published Translation Package</h4>' +
      '<p class="trn-note">Staging only. Reads this server\'s published Arabic text and downloads it as <b>transfer.json</b>. Nothing is changed on Staging. ' +
      'The file contains the app translation text (app keys only) and no credentials; keep it private and delete it after the transfer.</p>' +
      '<div class="trn-form"><div><label>Language</label><select id="trt_lang"><option value="ar">Arabic (ar)</option></select></div>' +
      '<div><button type="button" class="btn-p" id="trt_export"' + (st.busy ? ' disabled' : '') + '><i class="fas fa-file-export me-1"></i>Export Published Translation Package</button></div></div>';
    if (st.summary) {
      out += '<h5 style="margin-top:14px">Package summary</h5>' + summaryTable(st.summary) +
        '<p style="margin-top:10px"><button type="button" class="btn-s" id="trt_download"><i class="fas fa-download me-1"></i>Download transfer.json again</button></p>';
    }
    return out + '</div>';
  }
  async function doExport() {
    st.busy = true; st.msg = ''; st.summary = null; st.pkg = null; paint();
    try {
      var r = await call('/export', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ lang: ($('trt_lang') || {}).value || 'ar' }) });
      st.summary = r.summary; st.pkg = r.package; st.msgGood = true; st.msg = 'Exported. The file was downloaded as transfer.json. Check the SHA-256 below, then upload it in the Production dashboard.';
      st.busy = false; paint(); download();
    } catch (e) { st.busy = false; st.msgGood = false; st.msg = e.message; paint(); }
  }
  function download() {
    if (!st.pkg) return;
    var blob = new Blob([JSON.stringify(st.pkg)], { type: 'application/json' });
    var url = URL.createObjectURL(blob), a = document.createElement('a');
    a.href = url; a.download = 'transfer.json'; document.body.appendChild(a); a.click(); document.body.removeChild(a);
    setTimeout(function () { URL.revokeObjectURL(url); }, 2000);
  }

  // ── production: dry run + apply ──────────────────────────────────────────────────────────
  function countsRow(label, obj) {
    return row(label, ['languages', 'keys', 'values', 'versions'].map(function (k) {
      var map = { languages: 'translation_languages', keys: 'translation_keys', values: 'translation_values', versions: 'translation_versions' };
      return esc(k) + ': <b>' + esc((obj || {})[map[k]]) + '</b>';
    }).join(' &nbsp; '));
  }
  function reportHtml(r) {
    var l = r.language || {}, pv = r.published_version || {}, ex = r.existing_production || {};
    var out = '<h5 style="margin-top:14px">Dry-run report ' + pill('nothing was written', 'ok') + '</h5><table class="trn-table"><tbody>' +
      row('Source environment', esc(r.source_environment)) + row('Target environment', esc(r.target_environment)) +
      row('Language', esc(l.name_en) + ' (' + esc(l.code) + ') · ' + esc(l.name_native) + ' · ' + esc((l.direction || '').toUpperCase()) + ' · package status: ' + esc(l.status)) +
      row('Translation keys in the package', esc(r.keys_in_package)) + row('Arabic values in the package', esc(r.values_in_package)) +
      row('Published version in the package', 'v' + esc(pv.version) + ' (' + esc(pv.track) + ') · hash ' + code(pv.hash)) +
      row('Package SHA-256', code(r.package_sha256)) + '</tbody></table>';
    out += '<h5 style="margin-top:14px">Existing Production records</h5><table class="trn-table"><tbody>' +
      row('Language record', ex.language ? esc(ex.language.name_en) + ' (' + esc(ex.language.code) + ') · ' + esc(ex.language.name_native) + ' · ' + esc((ex.language.direction || '').toUpperCase()) + ' · status: <b>' + esc(ex.language.status) + '</b>' : 'none') +
      row('Country mapping', (ex.country_mapping || []).length ? esc(ex.country_mapping.join(', ')) : 'none') +
      row('Keys already in Production', esc(ex.keys)) + row('Arabic values already in Production', esc(ex.values)) + row('Arabic versions already in Production', esc(ex.versions)) + '</tbody></table>';
    var cm = r.country_mapping || {}, ac = r.activation || {};
    out += '<h5 style="margin-top:14px">Activation and country mapping</h5><table class="trn-table"><tbody>' +
      row('Production Arabic now', esc(ac.production_language_status) + (ac.adopts_existing_draft ? ' (the existing draft is adopted in place, not deleted)' : '')) +
      row('Arabic after the transfer', esc(ac.after_transfer) + (ac.will_activate ? ' (switched on only after the mapping below is in place)' : ' (already active)')) +
      row('Required countries', esc((cm.required_names || []).join(', ')) + ' (' + esc((cm.required || []).join(', ')) + ')') +
      row('Existing Production mapping', (cm.existing || []).length ? esc(cm.existing.join(', ')) : 'none / empty') +
      row('Mapping action', esc(({ preserve: 'kept as it is (already correct)', set: 'will be set (empty now)', already_correct: 'already correct', conflict: 'CONFLICT' })[cm.action] || cm.action)) +
      row('Kill switch', ac.kill_switch_on ? '<b>ON</b> (Arabic will not be served until it is turned off)' : 'off') + '</tbody></table>';
    if ((r.steps || []).length) out += '<h5 style="margin-top:14px">What Apply will do, in this order</h5><ol style="margin:0 0 0 18px">' + r.steps.map(function (t) { return '<li>' + esc(t) + '</li>'; }).join('') + '</ol>';
    out += '<h5 style="margin-top:14px">Before → after</h5><table class="trn-table"><thead><tr><th>Track</th><th>Language</th><th>Production now</th><th>After transfer</th><th>Strings</th><th>Status</th></tr></thead><tbody>' +
      (r.versions || []).map(function (v) { return '<tr><td>' + esc(v.track) + '</td><td>' + esc(v.lang) + '</td><td>' + esc(v.before) + '</td><td>' + esc(v.after) + '</td><td>' + esc(v.strings) + '</td><td>' + esc(v.status) + '</td></tr>'; }).join('') + '</tbody></table>';
    out += '<h5 style="margin-top:14px">Records</h5><table class="trn-table"><tbody>' + countsRow('Would be inserted', r.would_insert) + countsRow('Would be skipped (already identical)', r.skipped_identical) + '</tbody></table>';
    if ((r.language_differences || []).length) {
      out += '<h5 style="margin-top:14px">Differences in the existing language record</h5><table class="trn-table"><thead><tr><th>Field</th><th>Production has</th><th>Package has</th></tr></thead><tbody>' +
        r.language_differences.map(function (d) { return '<tr><td>' + esc(d.field) + '</td><td>' + esc(d.production) + '</td><td>' + esc(d.package) + '</td></tr>'; }).join('') + '</tbody></table>';
    }
    if (r.conflict_count) {
      out += '<div class="trn-alert" style="margin-top:12px"><b>' + esc(r.conflict_count) + ' conflict(s). Nothing can be applied.</b> The existing Production records are not changed or deleted by this tool; ' +
        'resolve them by hand (with approval) and run the dry run again.<ul style="margin:8px 0 0 18px">' + (r.conflicts || []).map(function (c) { return '<li>' + esc(c) + '</li>'; }).join('') + '</ul></div>';
    } else {
      out += '<div class="trn-alert good" style="margin-top:12px">No conflicts. ' + esc(r.note) + '</div>';
    }
    return out;
  }
  function applyBox() {
    var r = st.report;
    if (!r) return '';
    if (st.applied) return '<div class="trn-alert good" style="margin-top:12px"><b>Transfer applied.</b> Written: ' + esc(JSON.stringify(st.applied.written)) + '. Country mapping: ' + esc(st.applied.mapping_action) +
      '. Arabic activated: ' + esc(st.applied.activated ? 'yes' : 'already active') + '. ' + esc(st.applied.note) +
      ' Remember to remove this temporary feature and delete transfer.json.</div>';
    if (r.no_op) return '<div class="trn-alert good" style="margin-top:12px"><b>Nothing to apply.</b> Arabic is already active in Production and everything in the package is already there and identical. Nothing will be written.</div>';
    if (!r.can_apply) return '<p class="trn-hint" style="margin-top:12px">Apply is disabled: the dry run found conflicts.</p>';
    return '<div class="trn-box" style="margin-top:14px"><h4>Apply transfer</h4>' +
      '<p class="trn-note">Inserts only what is missing; nothing existing is overwritten or deleted and the kill switch is untouched. ' +
      '<b>Arabic becomes ACTIVE in Production, offered in Jordan and Saudi Arabia only.</b> The country mapping is put in place first and read back; ' +
      'Arabic is switched on only after that, and is switched back off if the published manifest does not show exactly those two countries.</p>' +
      '<label class="small fw-bold"><input type="checkbox" id="trt_reviewed"' + (st.reviewed ? ' checked' : '') + '> I have reviewed the dry-run report above and approve this transfer and the activation of Arabic for Jordan and Saudi Arabia.</label>' +
      '<div style="margin-top:8px"><label class="small fw-bold">Type <code>' + esc(PHRASE) + '</code> to confirm</label>' +
      '<input type="text" id="trt_phrase" autocomplete="off" maxlength="60" style="width:100%;max-width:420px"></div>' +
      '<div style="margin-top:10px"><button type="button" class="btn-p" id="trt_apply" disabled><i class="fas fa-check me-1"></i>Apply transfer</button></div></div>';
  }
  function renderImport() {
    // The file input is rendered once and never replaced (a re-render would clear the chosen file); everything that changes lives in #trt_dyn.
    return '<div class="trn-box"><h4>Import Translation Package</h4>' +
      '<p class="trn-note">Production only. Upload the <b>transfer.json</b> exported from Staging. The package is validated first; the dry run only reports and writes nothing.</p>' +
      '<div class="trn-form"><div><label>transfer.json</label><input type="file" id="trt_file" accept=".json,application/json"></div>' +
      '<div><button type="button" class="btn-p" id="trt_check" disabled><i class="fas fa-search me-1"></i>Run dry run</button></div></div>' +
      '<div id="trt_dyn"></div></div>';
  }
  function dynHtml() {
    var msg = st.msg ? '<div class="trn-alert' + (st.msgGood ? ' good' : '') + '" role="alert" style="margin:10px 0">' + esc(st.msg) + '</div>' : '';
    return msg + (st.report ? reportHtml(st.report) + applyBox() : '');
  }
  function paintDyn() {
    setHtml($('trt_dyn'), dynHtml());
    var c = $('trt_check'); if (c) c.disabled = st.busy || !st.file;
    var r = $('trt_reviewed'), t = $('trt_phrase');
    if (r) r.addEventListener('change', function (e) { st.reviewed = !!e.target.checked; syncApplyButton(); });
    if (t) t.addEventListener('input', syncApplyButton);
    var a = $('trt_apply'); if (a) a.addEventListener('click', doApply);
    syncApplyButton();
  }
  async function doCheck() {
    if (!st.file) return;
    st.busy = true; st.msg = ''; st.report = null; st.applied = null; st.reviewed = false; paintDyn();
    try {
      var fd = new FormData(); fd.append('file', st.file, st.file.name);
      st.report = await call('/check', { method: 'POST', body: fd });
      st.msgGood = true; st.msg = st.report.can_apply ? 'Dry run completed with no conflicts. Nothing was written.' : 'Dry run completed: conflicts found. Nothing was written.';
    } catch (e) { st.msgGood = false; st.msg = e.message; }
    st.busy = false; paintDyn();
  }
  async function doApply() {
    var phrase = ($('trt_phrase') || {}).value || '';
    if (!st.file || !st.report || !st.report.can_apply || !st.reviewed || phrase.trim() !== PHRASE) return;
    st.busy = true; st.msg = ''; paintDyn();
    try {
      var fd = new FormData(); fd.append('file', st.file, st.file.name); fd.append('confirm', phrase.trim()); fd.append('package_sha256', st.report.package_sha256);
      st.applied = await call('/apply', { method: 'POST', body: fd });
      st.msgGood = true; st.msg = 'Transfer applied.';
    } catch (e) { st.msgGood = false; st.msg = e.message; }
    st.busy = false; paintDyn();
  }

  // ── shell ────────────────────────────────────────────────────────────────────────────────
  function syncApplyButton() {
    var b = $('trt_apply'); if (!b) return;
    var phrase = (($('trt_phrase') || {}).value || '').trim();
    b.disabled = st.busy || !(st.report && st.report.can_apply && st.reviewed && phrase === PHRASE && st.file);
  }
  function paint() {
    var s = st.status || {}, env = s.environment || 'unknown';
    var head = '<div class="trn-alert" style="margin-bottom:12px"><b>Temporary feature.</b> One-time transfer of the published Arabic text from Staging to Production. ' +
      'Super Admin only. Remove it after the transfer. ' + pill(env.toUpperCase(), env === 'production' ? 'prod' : env === 'staging' ? 'stg' : 'warn') + '</div>';
    var body;
    if (env === 'staging') body = renderExport();
    else if (env === 'production') body = renderImport();
    else body = '<div class="trn-alert">This server\'s environment is not identified as staging or production, so the transfer is disabled.</div>';
    var msg = env === 'production' || !st.msg ? '' : '<div class="trn-alert' + (st.msgGood ? ' good' : '') + '" role="alert" style="margin:10px 0">' + esc(st.msg) + '</div>';
    setHtml(st.pane, head + msg + body);
    wire();
    if (env === 'production') paintDyn();
  }
  function wire() {
    var p = st.pane; if (!p) return;
    var on = function (id, ev, fn) { var el = $(id); if (el) el.addEventListener(ev, fn); };
    on('trt_export', 'click', doExport);
    on('trt_download', 'click', download);
    on('trt_check', 'click', doCheck);
    on('trt_file', 'change', function (e) {
      st.file = (e.target.files && e.target.files[0]) || null; st.report = null; st.applied = null; st.reviewed = false; st.msg = '';   // a different file voids any earlier dry run
      paintDyn();
    });
  }
  async function render(pane) {
    st.pane = pane; st.msg = ''; st.file = null; st.report = null; st.applied = null; st.reviewed = false; setHtml(pane, '<div class="trn-empty"><i class="fas fa-spinner fa-spin"></i> Loading...</div>');
    try { st.status = await call('/status'); } catch (e) { st.status = null; setHtml(pane, '<div class="trn-alert">' + esc(e.message) + '</div>'); return; }
    paint();
  }

  window.TranslationTransfer = { render: render };
})();
