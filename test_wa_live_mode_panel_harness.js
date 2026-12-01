// Runs the REAL static/js/wa_campaigns_editor.js (and the real h()/raw()/esc() helpers of wa_campaigns.js) against a fake backend, with no
// browser and no network, and prints what the Review & Schedule screen shows. Used by test_wa_live_mode_visibility.py.
// Only the server (api) is fake: it keeps the run mode the way the real endpoints do (POST run-config saves it, GET returns it).
const fs = require('fs'), vm = require('vm'), path = require('path');
const root = __dirname;
const core = fs.readFileSync(path.join(root, 'static/js/wa_campaigns.js'), 'utf8');
const editor = fs.readFileSync(path.join(root, 'static/js/wa_campaigns_editor.js'), 'utf8');
const a = core.indexOf('  function esc(v)'), b = core.indexOf('  function setHtml(el, html)');
if (a < 0 || b < 0) throw new Error('helpers not found in wa_campaigns.js');
const helpers = core.slice(a, b);

function run(scenario) {
  const els = {};
  const server = { status: 'scheduled', version: 3, run_config: scenario.initial === undefined ? { mode: 'test', set_at: null } : scenario.initial,
                   snapshot: { eligible: 3, id: 's1' }, calls: [], reject: scenario.reject || null, omitRunConfig: !!scenario.omitRunConfig };
  const toasts = [];
  const sandbox = { console, setTimeout, setInterval, clearInterval, clearTimeout, encodeURIComponent, Date, Promise, Object, String, Number, Array, JSON };
  sandbox.window = sandbox;
  sandbox.document = { getElementById: (id) => els[id] || (els[id] = { innerHTML: '', value: '', hidden: false, id }) };
  const mods = {};
  const kitSrc = `var Raw, esc, raw, h;\n${helpers}\n kit = { h: h, raw: raw, esc: esc };`;
  vm.createContext(sandbox);
  vm.runInContext('var kit;' + kitSrc, sandbox);
  const base = sandbox.kit;
  const K = {
    h: base.h, raw: base.raw, setHtml: (el, html) => { if (el) el.innerHTML = html; }, $: (id) => sandbox.document.getElementById(id),
    num: (n) => String(n), can: () => true, fmtDateTime: (x) => String(x), toast: (t, k) => toasts.push([k, t]), badge: (s) => s,
    confirm: async () => scenario.confirm !== false, busy: async (el, fn) => fn(),
    api: async (p, opts) => {
      opts = opts || {};
      server.calls.push([(opts.method || 'GET'), p]);
      if (p === '/campaigns/c1' && !opts.method) {
        const c = { id: 'c1', name: 'pending cart2', status: server.status, version: server.version, template: { name: 'offro_offer', language: 'en' },
                    snapshot: server.snapshot, schedule: { send_at: '2026-12-01T10:00:00Z', mode: 'scheduled' }, template_problems: [] };
        if (!server.omitRunConfig) c.run_config = JSON.parse(JSON.stringify(server.run_config));
        return c;
      }
      if (p === '/campaigns/c1/run-config') {
        if (server.reject) { const e = new Error(server.reject); e.status = 400; throw e; }
        const j = opts.json || {};
        server.run_config = { mode: j.mode, set_at: j.mode === 'live' ? '2026-11-29T14:00:00Z' : '2026-11-29T14:05:00Z' };
        server.version += 1;
        return { id: 'c1', mode: j.mode, run_config: server.run_config };
      }
      if (p.indexOf('/confirmation') > 0) return { warnings: [] };
      return {};
    },
  };
  sandbox.window.WaCampaigns = { kit: K, register: (n, m) => { mods[n] = m; } };
  vm.runInContext(editor, sandbox);
  const ed = mods.editor, H = ed.handlers;
  const out = { steps: {} };
  const snap = (name) => { out.steps[name] = { actions: els.wac_ed_actions ? els.wac_ed_actions.innerHTML : '', msg: els.wac_ed_rmsg ? (els.wac_ed_rmsg.textContent || els.wac_ed_rmsg.innerHTML || '') : '' }; };
  const el = (attrs) => ({ getAttribute: (k) => (attrs || {})[k], setAttribute() {}, removeAttribute() {}, disabled: false });
  const tick = () => new Promise((r) => setTimeout(r, 15));
  return (async () => {
    await ed.openCampaign('c1'); await tick();
    H['ed-sub'](el({ 'data-sub': 'review' })); await tick();
    snap('opened');
    if (scenario.actions) {
      for (const [name, act] of scenario.actions) {
        await H[act](el()); await tick(); await tick();
        snap(name);
      }
    }
    out.calls = server.calls; out.toasts = toasts; out.saved = server.run_config;
    return out;
  })();
}

(async () => {
  const scenarios = JSON.parse(process.argv[2]);
  const res = {};
  for (const k of Object.keys(scenarios)) res[k] = await run(scenarios[k]);
  process.stdout.write(JSON.stringify(res));
  process.exit(0);
})().catch((e) => { process.stderr.write(String(e && e.stack || e)); process.exit(1); });
