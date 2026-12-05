/* Administrator > Social Media: country-wise social links + the ONE global WhatsApp number.
 *   GET  /admin/social/countries            countries (the one country master) + whether each has its own links
 *   GET  /admin/social/countries/<ISO>      that country's links (India without its own document: the existing links)
 *   PUT  /admin/social/countries/<ISO>      save that country only (Settings > edit)
 *   GET  /admin/social                      the global WhatsApp number
 *   PUT  /admin/social/whatsapp             change the global WhatsApp number (Super Admin only)
 * Selecting a country never changes another country's links; the WhatsApp card does not depend on the selected country. */
(function () {
  var PLATFORMS = ['instagram', 'facebook', 'youtube', 'tiktok', 'website'];
  var st = { countries: [], iso: '', loaded: false, seq: 0, wa: '', canWa: false };
  function $(id) { return document.getElementById(id); }
  function isSuper() { return !!(window._rbacMe && window._rbacMe.role === 'Super Admin'); }
  function msg(text, ok) { var m = $('sm_msg'); if (!m) return; m.textContent = text || ''; m.style.color = ok === false ? 'var(--danger)' : 'var(--primary)'; }
  function api(method, url, body) {
    return fetch(url, { method: method, credentials: 'include', headers: body ? { 'Content-Type': 'application/json' } : {}, body: body ? JSON.stringify(body) : undefined })
      .then(function (r) { return r.json().catch(function () { return {}; }).then(function (d) { return { ok: r.ok, status: r.status, data: d }; }); });
  }
  function errText(r) {
    var d = r.data && r.data.detail;
    if (d && typeof d === 'object' && d.message) return d.message;
    if (typeof d === 'string' && d) return d;
    return r.status === 403 || r.status === 401 ? 'You do not have permission to do this.' : 'Could not save.';
  }
  function countryOf(iso) { return st.countries.filter(function (c) { return c.iso === iso; })[0] || null; }
  function label(c) { return (c.flag ? c.flag + ' ' : '') + c.name; }

  // The stored WhatsApp number is digits with the country code (e.g. 919876543210): split it for the dial-code selector.
  function splitWa(digits) {
    var best = null;
    st.countries.forEach(function (c) { if (digits.indexOf(String(c.dial)) === 0 && (!best || String(c.dial).length > String(best.dial).length)) best = c; });
    return best ? { dial: String(best.dial), number: digits.slice(String(best.dial).length) } : { dial: '', number: digits };
  }
  function waDigits() {
    var dial = $('sm_wa_dial').value, num = $('sm_whatsapp').value.replace(/\D/g, '');
    return num ? dial + num : '';
  }

  function fillCountries() {
    var sel = $('sm_country'), cur = st.iso;
    sel.innerHTML = '';
    st.countries.forEach(function (c) { var o = document.createElement('option'); o.value = c.iso; o.textContent = label(c) + (c.configured ? '' : ''); sel.appendChild(o); });
    var dsel = $('sm_wa_dial'); dsel.innerHTML = '';
    var seen = {};
    st.countries.forEach(function (c) { if (seen[c.dial]) return; seen[c.dial] = 1; var o = document.createElement('option'); o.value = String(c.dial); o.textContent = '+' + c.dial; dsel.appendChild(o); });
    if (cur && countryOf(cur)) sel.value = cur;
  }

  function loadCountry(iso) {
    var seq = ++st.seq; st.iso = iso; msg('');
    var c = countryOf(iso);
    $('sm_title').textContent = 'Social Media Links' + (c ? ' (' + c.name + ')' : '');
    PLATFORMS.forEach(function (p) { $('sm_' + p).value = ''; $('sm_' + p).disabled = true; });
    $('sm_save').disabled = true;
    if (!iso) return Promise.resolve();
    return api('GET', '/admin/social/countries/' + encodeURIComponent(iso)).then(function (r) {
      if (seq !== st.seq) return;                      // a newer country was chosen meanwhile
      if (!r.ok) { msg(errText(r), false); return; }
      PLATFORMS.forEach(function (p) { $('sm_' + p).value = r.data[p] || ''; $('sm_' + p).disabled = false; });
      $('sm_source').textContent = r.data.source === 'legacy_india' ? 'These are the links already in use. Saving stores them for India.'
        : (r.data.source === 'none' ? 'No links are configured for this country yet: customers there see none.' : '');
      $('sm_save').disabled = false;
    });
  }

  function loadWhatsapp() {
    return api('GET', '/admin/social').then(function (r) {
      st.wa = (r.ok && r.data && r.data.whatsapp) || '';
      var s = splitWa(String(st.wa).replace(/\D/g, ''));
      if (s.dial) $('sm_wa_dial').value = s.dial;
      $('sm_whatsapp').value = s.number;
      st.canWa = isSuper();
      $('sm_wa_dial').disabled = !st.canWa; $('sm_whatsapp').disabled = !st.canWa;
      $('sm_wa_note').textContent = st.canWa ? 'Used globally for all countries.' : 'Used globally for all countries. Only a Super Admin can change it.';
    });
  }

  function save() {
    var iso = st.iso; if (!iso) return;
    var body = {}; PLATFORMS.forEach(function (p) { body[p] = $('sm_' + p).value.trim(); });
    var btn = $('sm_save'); btn.disabled = true; msg('Saving...');
    var wa = st.canWa ? waDigits() : st.wa, waChanged = st.canWa && wa !== String(st.wa).replace(/\D/g, '');
    api('PUT', '/admin/social/countries/' + encodeURIComponent(iso), body).then(function (r) {
      if (!r.ok) { btn.disabled = false; msg(errText(r), false); return; }
      PLATFORMS.forEach(function (p) { $('sm_' + p).value = r.data[p] || ''; });
      var c = countryOf(iso); if (c) c.configured = true;
      if (!waChanged) { btn.disabled = false; msg('Saved.'); return; }
      return api('PUT', '/admin/social/whatsapp', { whatsapp: wa }).then(function (w) {
        btn.disabled = false;
        if (!w.ok) { msg('Links saved, but the WhatsApp number was not: ' + errText(w), false); return; }
        st.wa = w.data.whatsapp || ''; msg('Saved.');
      });
    }).catch(function () { btn.disabled = false; msg('Network error. Nothing was saved.', false); });
  }

  window.SocialLinks = {
    open: function () {
      if (!st.loaded) {
        st.loaded = true;
        $('sm_country').addEventListener('change', function () { loadCountry(this.value); });
        $('sm_save').addEventListener('click', save);
        $('sm_whatsapp').addEventListener('input', function () { this.value = this.value.replace(/[^0-9]/g, '').slice(0, 14); });
      }
      return api('GET', '/admin/social/countries').then(function (r) {
        st.countries = (r.ok && Array.isArray(r.data)) ? r.data : [];
        if (!st.countries.length) { msg('No country is available for your account.', false); return; }
        if (!st.iso || !countryOf(st.iso)) st.iso = countryOf('IN') ? 'IN' : st.countries[0].iso;
        fillCountries();
        return Promise.all([loadWhatsapp(), loadCountry(st.iso)]);
      });
    }
  };
})();
