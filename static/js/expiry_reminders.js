/* Notifications > Expiry Reminders (admin dashboard). A thin client for /admin/expiry-reminders: the server validates and enforces
 * permissions; every value shown is escaped. No device tokens, phone numbers or secrets are ever received. */
(function () {
  'use strict';
  var API = '/admin/expiry-reminders';
  var TYPES = [['subscription', 'Store subscription'], ['product', 'Product'], ['banner', 'Banner'], ['deal', 'Deal / offer']];
  function esc(v) { return v === null || v === undefined ? '' : String(v).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;'); }
  function $(id) { return document.getElementById(id); }
  function canEdit() {
    var me = window._rbacMe;
    if (!me || me.role === 'Super Admin') return true;
    var p = me.permissions || {};
    return !!(p['Notifications'] && p['Notifications'].edit);
  }
  async function api(path, opts) {
    var r = await fetch(API + path, Object.assign({ credentials: 'include' }, opts || {}));
    var body = null; try { body = await r.json(); } catch (e) { body = null; }
    if (!r.ok) { var d = body && body.detail; var err = new Error((typeof d === 'string' && d) || (d && d.message) || ('Request failed (' + r.status + ')')); err.status = r.status; throw err; }
    return body;
  }
  function ist(iso) { if (!iso) return '—'; try { return new Date(iso).toLocaleString('en-IN', { timeZone: 'Asia/Kolkata', day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit' }); } catch (e) { return iso; } }
  function msg(t, kind) { var m = $('er_msg'); m.textContent = t || ''; m.className = 'er-msg' + (kind ? ' ' + kind : ''); }
  function tag(s) { var bad = /fail|no_token/.test(s || ''); return '<span class="er-tag ' + (bad ? 'bad' : (s === 'sent' ? 'good' : '')) + '">' + esc(s) + '</span>'; }
  function items(r) { return (r.items || []).map(function (i) { return esc(i.type) + ': ' + esc(i.name) + ' (' + esc(i.expiry_date) + ', ' + esc(i.stage) + ')'; }).join('<br>') || '—'; }

  function fill(s) {
    $('er_enabled').checked = !!s.enabled;
    $('er_first').value = s.first_days; $('er_final').value = s.final_days; $('er_hour').value = s.send_hour;
    $('er_types').innerHTML = TYPES.map(function (t) {
      return '<label class="er-sw" style="text-transform:none;font-size:13px;letter-spacing:0"><input type="checkbox" data-type="' + t[0] + '"' + (s.types[t[0]] ? ' checked' : '') + '> ' + esc(t[1]) + '</label>';
    }).join('');
    $('er_thread').textContent = s.thread_enabled_on_server ? 'The background job is running on this server.' : 'The background job is OFF on this server (EXPIRY_REMINDERS_ENABLED is not set), so nothing is sent automatically.';
    var ro = !canEdit();
    ['er_enabled', 'er_first', 'er_final', 'er_hour'].forEach(function (id) { $(id).disabled = ro; });
    Array.prototype.forEach.call(document.querySelectorAll('#er_types input'), function (i) { i.disabled = ro; });
    $('er_save').hidden = ro; $('er_dry').hidden = ro;
  }
  function rowsFail(d) {
    $('er_fail').innerHTML = (d.rows || []).map(function (r) {
      return '<tr><td>' + esc(ist(r.created_at)) + '</td><td>' + esc(r.merchant_id) + '</td><td>' + esc(r.country) + '</td><td>' + tag(r.status) + '</td><td>' + esc(r.attempts) + '</td><td>' + esc(r.error_class) + '</td><td>' + items(r) + '</td></tr>';
    }).join('') || '<tr><td colspan="7">No delivery failures.</td></tr>';
  }
  function rowsHist(d) {
    $('er_hist').innerHTML = (d.rows || []).map(function (r) {
      return '<tr><td>' + esc(r.local_date) + '<br><small>' + esc(ist(r.sent_at || r.created_at)) + '</small></td><td>' + esc(r.merchant_id) + '</td><td>' + esc(r.country) + ' / ' + esc(r.language) + '</td><td>' + tag(r.status) + '</td><td dir="auto"><b>' + esc(r.title) + '</b><br>' + esc(r.body) + '</td><td>' + items(r) + '</td></tr>';
    }).join('') || '<tr><td colspan="6">No reminders yet.</td></tr>';
  }
  async function open() {
    $('er_denied').hidden = true; $('er_body').hidden = false;
    try {
      var r = await Promise.all([api('/settings'), api('/failures'), api('/history')]);
      fill(r[0]); rowsFail(r[1]); rowsHist(r[2]);
    } catch (e) {
      if (e.status === 403 || e.status === 401) { $('er_denied').hidden = false; $('er_body').hidden = true; } else { msg(e.message, 'err'); }
    }
  }
  async function save() {
    var types = {}; Array.prototype.forEach.call(document.querySelectorAll('#er_types input'), function (i) { types[i.getAttribute('data-type')] = i.checked; });
    var body = { enabled: $('er_enabled').checked, types: types, first_days: parseInt($('er_first').value, 10), final_days: parseInt($('er_final').value, 10), send_hour: parseInt($('er_hour').value, 10) };
    msg('Saving...');
    try { var s = await api('/settings', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }); fill(s); msg('Saved.', 'ok'); }
    catch (e) { msg(e.message, 'err'); }
  }
  async function dry() {
    msg('Checking...');
    try { var r = await api('/dry-run', { method: 'POST' }); msg('Right now ' + r.would_send + ' merchant(s) would receive a reminder. Nothing was sent.', 'ok'); }
    catch (e) { msg(e.message, 'err'); }
  }
  document.addEventListener('click', function (ev) {
    if (ev.target && ev.target.id === 'er_save') save();
    if (ev.target && ev.target.id === 'er_dry') dry();
  });
  window.ExpiryReminders = { open: open };
})();
