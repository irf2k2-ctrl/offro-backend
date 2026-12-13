/* Settings > App Version Management (admin dashboard). A thin client for /admin/app-version: the server validates everything and
 * enforces permissions; this file only shows the form and the server's messages. All HTML is built with the escaping h`...` tag. */
(function () {
  'use strict';
  var API = '/admin/app-version';
  var PLATFORMS = [['android', 'Android (Google Play)'], ['ios', 'iOS (App Store)']];
  var state = { data: null, busy: {} };

  function esc(v) { return v === null || v === undefined ? '' : String(v).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;'); }
  function Raw(s) { this.s = s; }
  function raw(s) { return new Raw(s); }
  function h(strings) { var out = strings[0]; for (var i = 1; i < strings.length; i++) { var v = arguments[i]; out += (v instanceof Raw ? v.s : esc(v)) + strings[i]; } return out; }
  function $(id) { return document.getElementById(id); }

  function canEdit() {
    var me = window._rbacMe;
    if (!me || me.role === 'Super Admin') return true;
    var p = me.permissions || {};
    return !!(p['Settings'] && p['Settings'].edit);
  }
  async function api(path, opts) {
    var r = await fetch(API + path, Object.assign({ credentials: 'include' }, opts || {}));
    var body = null; try { body = await r.json(); } catch (e) { body = null; }
    if (!r.ok) {
      var d = body && body.detail, msg = (d && (d.message || (typeof d === 'string' && d))) || ('Request failed (' + r.status + ')');
      var err = new Error(msg); err.status = r.status; err.code = d && d.code; throw err;
    }
    return body;
  }
  function ist(iso) {
    if (!iso) return '—';
    try { return new Date(iso).toLocaleString('en-IN', { timeZone: 'Asia/Kolkata', day: '2-digit', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' }); } catch (e) { return iso; }
  }

  function card(p, title) {
    var d = state.data[p], ro = !canEdit() ? ' disabled' : '';
    return h`<div class="av-card" data-platform="${p}"><div class="av-title">${title}</div>` +
      h`<div class="av-meta">${d.updated_at ? 'Last changed ' + ist(d.updated_at) + ' by ' + ((d.updated_by && d.updated_by.name) || 'an administrator') : 'Not configured yet'}</div>` +
      h`<div class="av-row"><div><label>Latest published version</label><input type="text" data-f="latest_version" value="${d.latest_version}" placeholder="1.1.7"${raw(ro)}></div>` +
      h`<div><label>Latest build number</label><input type="text" inputmode="numeric" data-f="latest_build" value="${d.latest_build || ''}" placeholder="76"${raw(ro)}></div></div>` +
      h`<div class="av-row"><div><label>Minimum supported version</label><input type="text" data-f="min_version" value="${d.min_version}" placeholder="1.1.6"${raw(ro)}></div>` +
      h`<div><label>Minimum supported build</label><input type="text" inputmode="numeric" data-f="min_build" value="${d.min_build || ''}" placeholder="75"${raw(ro)}></div></div>` +
      h`<div class="av-f"><label>${p === 'ios' ? 'App Store URL' : 'Play Store URL'}</label><input type="text" data-f="store_url" value="${d.store_url}" placeholder="${p === 'ios' ? 'https://apps.apple.com/in/app/offro/id...' : 'https://play.google.com/store/apps/details?id=...'}"${raw(ro)}></div>` +
      h`<div class="av-f"><label>Mandatory update message (max 300 characters)</label><textarea data-f="message" maxlength="300"${raw(ro)}>${d.message}</textarea></div>` +
      h`<label class="av-sw"><input type="checkbox" data-f="enforce"${raw(d.enforce ? ' checked' : '')}${raw(ro)}> Enforce mandatory update (blocks versions below the minimum)</label>` +
      h`<label class="av-confirm"><input type="checkbox" data-f="store_confirmed"${raw(ro)}> <span>I confirm the version above is already live in the ${p === 'ios' ? 'App Store' : 'Play Store'}. (Needed when turning enforcement on or raising the minimum.)</span></label>` +
      h`<div class="av-msg" data-msg role="status"></div>` +
      (canEdit() ? h`<button type="button" class="btn-p" data-save="${p}">Save ${p === 'ios' ? 'iOS' : 'Android'}</button>` : '<div class="av-meta">View only</div>') + '</div>';
  }

  function draw() {
    $('av_cards').innerHTML = PLATFORMS.map(function (x) { return card(x[0], x[1]); }).join('');
  }

  async function loadHistory() {
    var body = $('av_hist');
    try {
      var rows = (await api('/audit?limit=50')).items || [];
      body.innerHTML = rows.length ? rows.map(function (e) {
        var b = e.before || {}, a = e.after || {};
        return h`<tr><td>${ist(e.at)}</td><td>${e.platform === 'ios' ? 'iOS' : 'Android'}</td><td>${(e.admin && e.admin.name) || '—'}</td>` +
               h`<td>${(b.min_version || '—') + ' (' + (b.min_build || 0) + ')'} → <b>${(a.min_version || '—') + ' (' + (a.min_build || 0) + ')'}</b></td>` +
               h`<td>${(b.enforce ? 'On' : 'Off') + ' → ' + (a.enforce ? 'On' : 'Off')}</td></tr>`;
      }).join('') : '<tr><td colspan="5">No changes yet.</td></tr>';
    } catch (e) { body.innerHTML = h`<tr><td colspan="5">${e.message}</td></tr>`; }
  }

  async function load() {
    $('av_denied').hidden = true; $('av_body').hidden = false;
    try {
      state.data = await api('');
      draw(); loadHistory();
    } catch (e) {
      if (e.status === 403) { $('av_denied').hidden = false; $('av_body').hidden = true; }
      else { $('av_cards').innerHTML = h`<div class="av-warn">${e.message}</div>`; }
    }
  }

  async function save(p) {
    var box = document.querySelector('.av-card[data-platform="' + p + '"]'), msg = box.querySelector('[data-msg]');
    if (state.busy[p]) return;
    var get = function (f) { var el = box.querySelector('[data-f="' + f + '"]'); return el.type === 'checkbox' ? el.checked : el.value.trim(); };
    var payload = { latest_version: get('latest_version'), latest_build: get('latest_build'), min_version: get('min_version'), min_build: get('min_build'),
                    store_url: get('store_url'), message: get('message'), enforce: get('enforce'), store_confirmed: get('store_confirmed') };
    msg.className = 'av-msg'; msg.textContent = '';
    state.busy[p] = true;
    try {
      var r = await api('/' + p, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
      state.data[p] = r.policy; draw(); loadHistory();
      var again = document.querySelector('.av-card[data-platform="' + p + '"] [data-msg]');
      again.className = 'av-msg ok'; again.textContent = r.changed ? 'Saved.' : 'Nothing changed.';
    } catch (e) { msg.className = 'av-msg err'; msg.textContent = e.message; }
    state.busy[p] = false;
  }

  document.addEventListener('click', function (ev) {
    var b = ev.target.closest && ev.target.closest('[data-save]');
    if (b && b.closest('#section-app_versions')) save(b.getAttribute('data-save'));
  });
  window.AppVersions = { open: load };
})();
