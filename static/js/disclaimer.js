/* Administrator > Content & Settings > Disclaimer (Super Admin only).
 * No content of its own: the text is stored by the existing Legal Documents / Translations architecture (document slug "disclaimer").
 *   English  : GET /legal/disclaimer (read) ; POST /admin/translations/documents (first save) ; PUT /admin/translations/documents/disclaimer/english
 *   Other    : GET /admin/translations/documents/disclaimer?lang= ; PUT /admin/translations/strings/<lang>/doc_disclaimer ; POST /admin/translations/publish (track "documents")
 * Every language is edited and published on its own. Nothing here is hardcoded wording. */
(function () {
  var SLUG = 'disclaimer', KEY = 'doc_disclaimer', TRACK = 'documents';
  var st = { lang: 'en', exists: false, max: 0, loaded: false, seq: 0, status: '' };
  function $(id) { return document.getElementById(id); }
  function msg(text, ok) { var m = $('dsc_msg'); if (!m) return; m.textContent = text || ''; m.style.color = ok === false ? 'var(--danger)' : 'var(--primary)'; }
  function codeOf(d) { var x = d && d.detail; return x && typeof x === 'object' ? (x.code || '') : ''; }
  var TEXT = {
    forbidden: 'Only a Super Admin can change the Disclaimer.', empty_content: 'The Disclaimer text cannot be empty.',
    too_long: 'The text is too long.', nothing_to_publish: 'Nothing new to publish for this language.', document_exists: 'The English text already exists. Reload the page.',
    language_disabled: 'This language is disabled.', unknown_language: 'This language does not exist.'
  };
  function errText(d, status) { var c = codeOf(d); return TEXT[c] || (status === 401 || status === 403 ? TEXT.forbidden : ('Could not save' + (c ? ' (' + c + ')' : '') + '.')); }
  function api(method, url, body) {
    return fetch(url, { method: method, credentials: 'include', headers: body ? { 'Content-Type': 'application/json' } : {}, body: body ? JSON.stringify(body) : undefined })
      .then(function (r) { return r.json().catch(function () { return {}; }).then(function (d) { return { ok: r.ok, status: r.status, data: d }; }); });
  }
  function counter() { var t = $('dsc_text'), c = $('dsc_count'); if (t && c) c.textContent = t.value.length + (st.max ? ' / ' + st.max : '') + ' characters'; }
  function render() {
    var en = st.lang === 'en';
    $('dsc_ref_wrap').style.display = en ? 'none' : '';
    $('dsc_save').textContent = en ? 'Save Disclaimer' : 'Save Translation';
    $('dsc_publish').style.display = en ? 'none' : '';
    $('dsc_status').textContent = en ? '' : (st.status ? 'Status: ' + st.status : '');
    $('dsc_hint').textContent = en
      ? 'English is the source text. It is shown to customers whose language has no published translation.'
      : 'This language is saved as a draft. Customers see it only after you press Publish Translation (this publishes all legal-document translations of the language).';
    counter();
  }
  function loadLanguages() {
    return api('GET', '/admin/translations/languages').then(function (r) {
      var sel = $('dsc_lang'), cur = sel.value || 'en';
      sel.innerHTML = '';
      var add = function (code, label) { var o = document.createElement('option'); o.value = code; o.textContent = label; sel.appendChild(o); };
      add('en', 'English (source text)');
      ((r.ok && r.data && r.data.languages) || []).forEach(function (l) {
        if (l.status === 'disabled') return;
        add(l.code, (l.name_en || l.code) + (l.name_native && l.name_native !== l.name_en ? ' (' + l.name_native + ')' : '') + ' - ' + l.code);
      });
      sel.value = Array.prototype.some.call(sel.options, function (o) { return o.value === cur; }) ? cur : 'en';
    });
  }
  function select(lang) {
    st.lang = lang; var seq = ++st.seq, t = $('dsc_text');
    msg(''); t.value = ''; t.disabled = true; $('dsc_ref').textContent = '';
    var done = function () { if (seq === st.seq) { t.disabled = false; render(); } };
    if (lang === 'en') {
      return fetch('/legal/' + SLUG, { credentials: 'include', cache: 'no-store' }).then(function (r) {
        if (seq !== st.seq) return;
        if (r.ok) return r.json().then(function (d) { st.exists = true; t.value = d.content || ''; });
        st.exists = false;
      }).catch(function () { msg('Could not load the Disclaimer.', false); }).then(done);
    }
    return api('GET', '/admin/translations/documents/' + SLUG + '?lang=' + encodeURIComponent(lang)).then(function (r) {
      if (seq !== st.seq) return;
      if (!r.ok) { msg(errText(r.data, r.status), false); return; }
      st.max = r.data.max_length || 0; st.status = r.data.status || '';
      $('dsc_ref').textContent = r.data.english || '(The English text has not been entered yet. Enter it first.)';
      t.value = r.data.value || '';
    }).then(done);
  }
  function save() {
    var text = $('dsc_text').value, lang = st.lang, btn = $('dsc_save');
    btn.disabled = true; msg('Saving...');
    var p;
    if (lang === 'en') {
      p = st.exists ? api('PUT', '/admin/translations/documents/' + SLUG + '/english', { content: text })
                    : api('POST', '/admin/translations/documents', { slug: SLUG, title: 'Disclaimer', content: text, audience: 'customer' });
    } else {
      p = api('PUT', '/admin/translations/strings/' + encodeURIComponent(lang) + '/' + KEY, { value: text });
    }
    return p.then(function (r) {
      btn.disabled = false;
      if (!r.ok) { msg(errText(r.data, r.status), false); return; }
      if (lang === 'en') { st.exists = true; msg('Saved. Customers see the new English text immediately.'); }
      else { st.status = (r.data && r.data.status) || 'modified'; msg('Saved as a draft. Press Publish Translation to make it live.'); render(); }
    }).catch(function () { btn.disabled = false; msg('Network error. Nothing was saved.', false); });
  }
  function publish() {
    if (st.lang === 'en') return;
    if (!window.confirm('Publish all legal-document translations of this language, including the Disclaimer? Customers will see them in the app.')) return;
    var btn = $('dsc_publish'); btn.disabled = true; msg('Publishing...');
    return api('POST', '/admin/translations/publish', { lang: st.lang, track: TRACK, note: 'Disclaimer' }).then(function (r) {
      btn.disabled = false;
      if (!r.ok) { msg(errText(r.data, r.status), false); return; }
      st.status = 'published'; msg('Published. The app shows this translation to customers of this language.'); render();
    }).catch(function () { btn.disabled = false; msg('Network error. Nothing was published.', false); });
  }
  window.DisclaimerAdmin = {
    open: function () {
      if (!st.loaded) {
        st.loaded = true;
        $('dsc_lang').addEventListener('change', function () { select(this.value); });
        $('dsc_text').addEventListener('input', counter);
        $('dsc_save').addEventListener('click', save);
        $('dsc_publish').addEventListener('click', publish);
      }
      return loadLanguages().then(function () { return select($('dsc_lang').value || 'en'); });
    }
  };
})();
