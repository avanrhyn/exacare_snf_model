/* SNF account graph explorer. Static, no framework, no build step.
   Reads data/app.json (the only contract with pipeline/pipeline.py) and renders three views behind #hash tabs:
   #accounts (ranked list, default), #signals, #how (data model, the six stages, inbound router). */
{
  // ------------------------------------------------------------------ helpers
  const $ = (s, el = document) => el.querySelector(s);
  const ESC = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
  const esc = v => (v == null ? '' : String(v).replace(/[&<>"']/g, c => ESC[c]));
  const isNum = n => typeof n === 'number' && Number.isFinite(n);
  const fmt = n => (isNum(n) ? Math.round(n).toLocaleString('en-US') : '–');
  const fmt1 = n => (isNum(n) ? n.toFixed(1) : '–');
  const pct = x => (isNum(x) ? Math.round(x * 100) + '%' : '–');
  const money = n => (isNum(n) ? '$' + Math.round(n).toLocaleString('en-US') : '–');
  const tierChip = t => (/^[ABCD]$/.test(t) ? `<span class="tier t${t}">${t}</span>` : '–');
  // CMS ships names in capitals; show them in title case so tables are readable
  const tc = s => {
    if (typeof s !== 'string' || s !== s.toUpperCase() || !/[A-Z]/.test(s)) return s;
    return s.toLowerCase()
      .replace(/(^|[\s\-/(&])([a-z])/g, (m, p, c) => p + c.toUpperCase())
      .replace(/\b(Llc|Lp|Llp|Ii|Iii|Snf)\b/g, m => m.toUpperCase());
  };
  const table = (head, rows) =>
    `<div class="scroll"><table><thead><tr>${head.map(h => {
      const [label, c] = Array.isArray(h) ? h : [h, ''];
      return `<th class="${c}">${label}</th>`;
    }).join('')}</tr></thead><tbody>${rows.join('')}</tbody></table></div>`;
  const count = (arr, pred) => arr.filter(pred).length;
  const STATUS = {
    agrees: ['CMS agrees', ''], conflict_cms_chain: ['conflict', 'c'],
    cms_no_chain: ['CMS: no chain', ''], no_cms_chain_info: ['no chain info', ''],
  };
  const statusTag = s => {
    const [label, c] = STATUS[s] || [s || '–', ''];
    return `<span class="tag ${c}">${esc(label)}</span>`;
  };
  const SIG_LABEL = { ownership_change: 'Ownership change', leadership_churn: 'Leadership turnover', census_pressure: 'Census pressure' };

  // mermaid auto-renders on window load while the How tab is still hidden (zero-size diagram); render on first visit instead
  if (window.mermaid) mermaid.initialize({ startOnLoad: false });

  let D, opsById, facsByOp, sigById;
  const sigsOf = o => (o.active_signals || '').split(/[,\s]+/).map(id => sigById.get(id)).filter(Boolean);

  fetch('data/app.json')
    .then(r => { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
    .then(d => { D = d; init(); })
    .catch(e => {
      $('#lede').textContent = `Could not load data/app.json (${e.message}). Serve the web/ folder over HTTP, e.g. python -m http.server -d web.`;
    });

  function init() {
    opsById = new Map(D.operators.map(o => [o.operator_uid, o]));
    sigById = new Map(D.signals.map(s => [s.signal_id, s]));
    facsByOp = new Map();
    for (const f of D.facilities) {
      if (!facsByOp.has(f.operator_uid)) facsByOp.set(f.operator_uid, []);
      facsByOp.get(f.operator_uid).push(f);
    }
    renderHeader();
    initAccounts();
    initSignals();
    renderSteps();
    initRouter();
    window.addEventListener('hashchange', route);
    route();
  }

  // ------------------------------------------------------------------ header: the four findings from the strategy doc
  function retiered() {
    const v = D.tier_matrix.values;
    const total = v.flat().reduce((a, b) => a + b, 0);
    const same = v.reduce((a, row, i) => a + row[i], 0);
    return { moved: total - same, total };
  }

  function renderHeader() {
    const m = D.meta;
    const own = D.signals.filter(s => s.signal_type === 'ownership_change');
    const ahead = count(own, s => /ahead of public data/i.test(s.evidence || ''));
    const { moved, total } = retiered();
    $('#lede').textContent = `${fmt(m.facilities)} facilities resolve to ${fmt(m.operators)} buying accounts, ranked by who to call this week.`;
    const kpis = [
      [m.hidden_parents, '“independent” facilities that belong to chains', ''],
      [m.cms_conflicts, 'facilities where the paid source and CMS disagree', 'warn'],
      [own.length, `ownership changes, ${ahead} before CMS published them`, ''],
      [`${moved}/${total}`, 'accounts change tier vs today’s rule (rebuilt from the brief)', ''],
    ];
    $('#kpis').innerHTML = kpis.map(([v, l, c]) => `<div class="kpi ${c}"><b>${esc(typeof v === 'number' ? fmt(v) : v)}</b><span>${esc(l)}</span></div>`).join('');
    const [pf, po] = String(D.stages.find(s => s.id === 'ingest').n).split('+').map(x => parseInt(x, 10));
    const month = new Date(m.cms_processing_date + 'T12:00:00').toLocaleString('en-US', { month: 'short', year: 'numeric' });
    $('#srcline').textContent = `Sources: paid SNF extract (${pf} facilities, ${po} operators) + CMS Provider Information, ${month}.`;
  }

  // ------------------------------------------------------------------ routing
  const VIEWS = ['accounts', 'signals', 'how'];

  function route() {
    let v = location.hash.slice(1);
    if (!VIEWS.includes(v)) v = 'accounts';
    for (const n of VIEWS) $('#v-' + n).hidden = n !== v;
    for (const a of document.querySelectorAll('#tabs a')) {
      if (a.getAttribute('href') === '#' + v) a.setAttribute('aria-current', 'page');
      else a.removeAttribute('aria-current');
    }
    if (v === 'how') renderModel();
  }

  // ------------------------------------------------------------------ accounts: the ranked list per rep
  const openAccts = new Set();
  const ACCT_COLS = 7;

  function initAccounts() {
    $('#acct-q').addEventListener('input', renderAccounts);
    $('#acct-tier').addEventListener('change', renderAccounts);
    const t = $('#acct-table');
    const toggle = tr => {
      const uid = tr.dataset.uid;
      openAccts.has(uid) ? openAccts.delete(uid) : openAccts.add(uid);
      renderAccounts();
      $(`#acct-table tr.op[data-uid="${CSS.escape(uid)}"]`)?.focus();
    };
    t.addEventListener('click', e => { const tr = e.target.closest('tr.op'); if (tr) toggle(tr); });
    t.addEventListener('keydown', e => {
      const tr = e.target.closest('tr.op');
      if (tr && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); toggle(tr); }
    });
    renderAccounts();
  }

  function kidsRow(o) {
    const facs = [...(facsByOp.get(o.operator_uid) || [])].sort((a, b) => (a.state + a.display_name).localeCompare(b.state + b.display_name));
    const rows = facs.map(f => `<tr><td>${esc(tc(f.display_name))}${f.renamed_in_cms ? `<div class="mv">paid source: ${esc(tc(f.name))}</div>` : ''}</td>
      <td>${esc(tc(f.city))}, ${esc(f.state)}</td><td class="n">${fmt(f.beds_best)}</td><td class="n">${pct(f.occupancy)}</td>
      <td>${esc(tc(f.cms_chain_name) || '–')}</td><td>${statusTag(f.cms_status)}</td><td>${esc(f.effective_from || '–')}</td></tr>`);
    let why = `Priority ${fmt1(o.priority_score)} = fit ${fmt1(o.fit_score)} (size ${fmt1(o.fit_size)} + structure ${fmt(o.fit_structure)} + pain ${fmt1(o.fit_pain)} + reach ${fmt(o.fit_reach)}) + intent ${fmt(o.intent_score)}.`;
    if (o.cms_chain_name) why += ` CMS chain: ${tc(o.cms_chain_name)}, ${fmt(o.cms_facility_count)} facilities.`;
    // why to call now: the headline of each signal on this account, so the rep doesn't need the Signals tab
    const sigs = sigsOf(o).map(s => `<li><b>${esc(SIG_LABEL[s.signal_type])}:</b> ${esc(s.headline)} <span class="mv">· ${esc(s.strength)}${s.event_date ? ' · ' + esc(s.event_date) : ''}</span></li>`).join('');
    return `<tr class="kids"><td colspan="${ACCT_COLS}"><div style="padding:10px 12px">
      ${sigs ? `<ul class="siglist">${sigs}</ul>` : ''}
      <p class="mv" style="white-space:normal;margin:0 0 6px">${esc(why)}</p>
      ${table(['Facility', 'City', ['Beds', 'n'], ['Occ.', 'n'], 'CMS chain', 'CMS check', 'Operator since'], rows)}
    </div></td></tr>`;
  }

  function renderAccounts() {
    const q = $('#acct-q').value.trim().toLowerCase();
    const tier = $('#acct-tier').value;
    const ops = D.operators
      .filter(o => !tier || o.tier === tier)
      .filter(o => !q || [o.operator_name_src, o.operating_brand, o.states].some(v => v && String(v).toLowerCase().includes(q)))
      .sort((a, b) => b.priority_score - a.priority_score);
    $('#acct-count').textContent = `${ops.length} of ${D.operators.length} accounts`;
    const head = ['Account', 'Tier (today → new)', ['Priority', 'n'], ['Buildings', 'n'], ['Beds', 'n hide-s'], ['Est. ACV', 'n'], 'Signals'];
    const rows = ops.map(o => {
      const open = openAccts.has(o.operator_uid);
      const sub = [o.operating_brand, o.states].filter(Boolean).map(esc).join(' · ');
      // readable signal types; coral outline = high strength
      const sigs = sigsOf(o).map(s => `<span class="tag${s.strength === 'high' ? ' c' : ''}">${esc(SIG_LABEL[s.signal_type])}</span>`).join('');
      const fp = o.footprint_facilities;
      // "mapped / true footprint": a bold second number means CMS knows buildings we haven't mapped yet
      const bldgs = `${fmt(o.facilities)} / ${isNum(fp) && fp > o.facilities ? `<b>${fmt(fp)}</b>` : fmt(fp)}`;
      return `<tr class="op" data-uid="${esc(o.operator_uid)}" tabindex="0" aria-expanded="${open}">
        <td><b>${esc(o.operator_name_src)}</b> <span class="tag">${esc(String(o.operator_type).replace('_', '-'))}</span>${sub ? `<div class="mv">${sub}</div>` : ''}</td>
        <td style="white-space:nowrap">${tierChip(o.legacy_tier)} <span class="mv">→</span> ${tierChip(o.tier)}</td>
        <td class="n"><b>${fmt1(o.priority_score)}</b></td><td class="n">${bldgs}</td>
        <td class="n hide-s">${fmt(o.beds)}</td><td class="n">${money(o.est_acv_potential)}</td>
        <td>${sigs || '<span class="mv">–</span>'}</td>
      </tr>${open ? kidsRow(o) : ''}`;
    });
    $('#acct-table').innerHTML = `<thead><tr>${head.map(h => {
      const [l, c] = Array.isArray(h) ? h : [h, ''];
      return `<th class="${c}">${l}</th>`;
    }).join('')}</tr></thead><tbody>${rows.join('') || `<tr><td colspan="${ACCT_COLS}">No accounts match.</td></tr>`}</tbody>`;
  }

  // ------------------------------------------------------------------ signals
  let sigFilter = '';

  function initSignals() {
    const types = ['ownership_change', 'leadership_churn', 'census_pressure'];
    const chips = [['', 'All', D.signals.length], ...types.map(t => [t, SIG_LABEL[t], count(D.signals, s => s.signal_type === t)])];
    const bar = $('#sig-filter');
    bar.innerHTML = chips.map(([t, l, n]) => `<button type="button" class="chip" data-t="${t}" aria-pressed="${t === sigFilter}">${esc(l)} (${n})</button>`).join('');
    bar.addEventListener('click', e => {
      const b = e.target.closest('button[data-t]');
      if (!b) return;
      sigFilter = b.dataset.t;
      for (const c of bar.querySelectorAll('button')) c.setAttribute('aria-pressed', String(c === b));
      renderSignals();
    });
    $('#sig-cards').addEventListener('click', e => {
      const b = e.target.closest('button[aria-controls]');
      if (!b) return;
      const on = b.getAttribute('aria-pressed') !== 'true';
      b.setAttribute('aria-pressed', String(on));
      document.getElementById(b.getAttribute('aria-controls')).hidden = !on;
    });
    renderSignals();
  }

  const prettyTask = s => { try { return JSON.stringify(JSON.parse(s), null, 2); } catch { return s || ''; } };

  function renderSignals() {
    const list = D.signals.filter(s => !sigFilter || s.signal_type === sigFilter).sort((a, b) => b.priority - a.priority);
    $('#sig-cards').innerHTML = list.map(s => {
      const id = esc(s.signal_id);
      return `<article class="card${s.strength === 'high' ? ' high' : ''}">
        <h3>${esc(s.headline)}</h3>
        <div class="meta">${tierChip(s.operator_tier)} ${esc(SIG_LABEL[s.signal_type])} · ${esc(s.strength)} · ${esc(s.event_date || 'this run')}</div>
        <p>${esc(s.detail)}</p>
        <p><span class="k">Why now:</span> ${esc(s.why_now)}</p>
        <p><span class="k">Play:</span> ${esc(s.play)}</p>
        <p><span class="k">Route to:</span> ${esc(s.route_to)}</p>
        <p class="meta">${esc(s.evidence)}</p>
        <div class="row">
          <button type="button" class="chip" aria-pressed="false" aria-controls="${id}-slack">Slack message</button>
          <button type="button" class="chip" aria-pressed="false" aria-controls="${id}-hs">HubSpot task</button>
        </div>
        <pre id="${id}-slack" hidden>${esc(s.slack_message)}</pre>
        <pre id="${id}-hs" hidden>${esc(prettyTask(s.hubspot_task))}</pre>
      </article>`;
    }).join('');
  }

  // ------------------------------------------------------------------ how it works: six stages, one piece of evidence each
  function step(n, name, what, evidence) {
    return `<div class="stage"><div><div class="num">${String(n).padStart(2, '0')}</div><h3>${name}</h3><p>${what}</p></div><div>${evidence}</div></div>`;
  }

  function cleanExample(ex) {
    const r = ex.raw, c = ex.clean;
    const row = (label, raw, clean) =>
      `<dt>${label}</dt><dd>${raw == null || String(raw).toUpperCase() === String(clean).toUpperCase() ? esc(clean) : `<s>${esc(raw)}</s> → ${esc(clean)}`}</dd>`;
    return `<div class="panel"><b>${esc(ex.why)}</b><dl>
      ${row('CCN', r.CMSID, c.ccn)}${row('Name', r.Name, c.display_name)}
      <dt>CMS chain</dt><dd>${esc(tc(c.cms_chain) || '–')} ${statusTag(c.cms_status)}</dd></dl></div>`;
  }

  function renderSteps() {
    const m = D.meta, dq = D.dq, q = D.queue;
    const [pf, po, pc] = String(D.stages.find(s => s.id === 'ingest').n).split('+').map(x => parseInt(x, 10));
    const chains = new Set(D.facilities.map(f => f.cms_chain_name).filter(Boolean)).size;
    const issue = rx => count(dq, d => rx.test(d.issue));
    const out = [];

    out.push(step(1, 'Ingest',
      'Each source lands unchanged in its own table, with lineage on every row (<code>_source</code>, <code>_pulled_at</code>, <code>_row_hash</code>), so any value traces back to the pull it came from.',
      table(['Source', ['Rows', 'n'], 'Refresh'], [
        ['Paid SNF source: facilities', pf, 'weekly'], ['Paid SNF source: operators', po, 'weekly'],
        ['CMS Provider Information', pc, 'monthly'], ['CMS chain footprints', chains, 'monthly'],
        ['Clay (stubbed in the prototype)', null, 'on demand, gaps only'],
      ].map(([s, n, r]) => `<tr><td>${esc(s)}</td><td class="n">${fmt(n)}</td><td>${esc(r)}</td></tr>`))));

    out.push(step(2, 'Clean',
      'Keys and formats are normalised so the sources can join. Every fix or flag is logged with its before and after value.',
      `<div class="ex">${cleanExample(D.examples[0])}${cleanExample(D.examples[2])}</div>
       <p class="say">${issue(/CCN stored as number/)} CCNs and ${issue(/^leading zero stripped$/)} ZIPs had lost their leading zero; ${issue(/'website' is a/)} operator “websites” were LinkedIn or registry pages; ${issue(/census exceeds/)} census counts were above licensed beds. ${fmt(dq.length)} fixes and flags in all.</p>`));

    const hidden = dq.filter(d => /hidden parent/.test(d.issue)).map(d => {
      const f = D.facilities.find(x => x.ccn === d.entity_key) || {};
      const parent = D.operators.find(o => o.cms_chain_name === d.after) || {};
      return `<tr><td>${esc(tc(f.display_name))}, ${esc(f.state)}</td><td>${esc(tc(d.after))}</td><td class="n">${fmt(parent.cms_facility_count)}</td></tr>`;
    });
    const brands = D.operators.filter(o => o.operating_brand).map(o =>
      `<tr><td>${esc(o.operator_name_src)}</td><td>${esc(o.operating_brand)}</td><td class="n">${fmt(o.facilities)}</td></tr>`);
    const paramount = D.operators.filter(o => /^paramount/i.test(o.operator_name_src)).map(o => `${o.operator_name_src} (${o.states})`);
    out.push(step(3, 'Resolve',
      'Every facility gets exactly one buying account. The CMS chain ID settles who really operates what; a similar name alone never merges two operators.',
      `<h4>Hidden parents: listed as independent, CMS says chain</h4>${table(['Facility', 'Real parent (CMS)', ['Chain size', 'n']], hidden)}
       <h4>Individual owners resolved to an operating brand</h4>${table(['Owner (paid source)', 'Operating brand (CMS)', ['Buildings', 'n']], brands)}
       <p class="say">Kept apart: ${esc(paramount.join(', '))} look alike by name but sit in different CMS chains, so they stay ${paramount.length} accounts. ${fmt(m.cms_conflicts)} facilities where the paid source and CMS disagree go to a review queue or become ownership-change signals.</p>`));

    const gaps = D.operators.filter(o => (o.unmapped_facilities || 0) > 0)
      .sort((a, b) => b.unmapped_facilities - a.unmapped_facilities).slice(0, 5)
      .map(o => `<tr><td>${esc(o.operator_name_src)}</td><td class="n">${fmt(o.facilities)}</td><td class="n">${fmt(o.cms_facility_count)}</td><td class="n"><b>+${fmt(o.unmapped_facilities)}</b></td></tr>`);
    const task = t => count(q, x => x.task === t);
    out.push(step(4, 'Enrich',
      'CMS fills in the regulated facts (beds, census, staff turnover, administrator departures) and each operator’s full chain footprint, for free. Paid lookups run only for what is still missing.',
      `<h4>True size: CMS knows buildings we haven’t mapped</h4>${table(['Operator', ['Mapped', 'n'], ['In CMS chain', 'n'], ['Gap', 'n']], gaps)}
       <p class="say">Clay queue, gaps only: ${task('find_company_domain')} domain lookups, ${task('find_contacts')} contact searches and ${task('pull_unmapped_facilities')} pulls of unmapped facilities from CMS.</p>`));

    const tm = D.tier_matrix, { moved, total } = retiered();
    const mrows = tm.rows.map((r, i) => `<tr><th>${tierChip(r)}</th>${tm.cols.map((c, j) => {
      const v = tm.values[i][j];
      return `<td class="${i === j ? 'hit' : v ? (j < i ? 'up' : 'dn') : ''}">${v || ''}</td>`;
    }).join('')}</tr>`).join('');
    out.push(step(5, 'Score',
      'Fit (who to sell to) = size 45 + multi-site structure 15 + admissions pain 20 + reachability 10. Intent (when to call) comes from signals; in production it would decay over time. Tiers: A above 60, B above 45, C above 30.',
      `<h4>Today’s rule, rebuilt from the brief (rows) vs new score (columns)</h4>
       <div class="scroll"><table class="matrix" style="max-width:340px"><thead><tr><th>Today ↓ New →</th>${tm.cols.map(c => `<th>${tierChip(c)}</th>`).join('')}</tr></thead><tbody>${mrows}</tbody></table></div>
       <p class="say">The sample has no tier field, so today’s rule is rebuilt from the brief: A = 10+ facilities with a website or LinkedIn, B = 5+, C = 2+, D = 1 (the brief’s innovation job titles aren’t in the sample). Against it, ${moved} of ${total} accounts change tier (green moved up, coral moved down): the new score counts beds, the real CMS footprint and census pain.</p>`));

    const by = t => D.signals.filter(s => s.signal_type === t);
    const ahead = count(by('ownership_change'), s => /ahead of public data/i.test(s.evidence || ''));
    out.push(step(6, 'Signals',
      'Each run is compared with the last one and with CMS. Three signals first, each delivered where it will be acted on.',
      table(['Signal', ['Found', 'n'], 'Delivered as'], [
        `<tr><td>Ownership change <span class="mv">${ahead} ahead of CMS</span></td><td class="n">${by('ownership_change').length}</td><td>HubSpot task to the acquirer’s owner + Slack</td></tr>`,
        `<tr><td>Leadership turnover</td><td class="n">${by('leadership_churn').length}</td><td>BDR task to multithread into the building</td></tr>`,
        `<tr><td>Census pressure</td><td class="n">${by('census_pressure').length}</td><td>Weekly digest line (changes slowly)</td></tr>`,
      ]) + `<p class="say"><a href="#signals">See every signal with its Slack message and HubSpot task →</a></p>`));

    $('#steps').innerHTML = out.join('');
  }

  let modelDone = false;
  function renderModel() {
    if (modelDone || !window.mermaid) return; // CDN blocked: the diagram source stays readable as text
    modelDone = true;
    const root = document.documentElement;
    const dark = root.dataset.theme === 'dark' || (root.dataset.theme !== 'light' && matchMedia('(prefers-color-scheme: dark)').matches);
    mermaid.initialize({ startOnLoad: false, theme: dark ? 'dark' : 'neutral' });
    mermaid.run({ nodes: [$('#er')] }).catch(e => console.warn('mermaid', e));
  }

  // ------------------------------------------------------------------ inbound router (port of pipeline.inbound_router)
  const SUFFIXES = /\b(LLC|L L C|INC|CORP|CORPORATION|CO|LP|LLP|L L P|LLLP|THE|COMPANY)\b/g;
  const ABBREV = {
    CTR: 'CENTER', CTRE: 'CENTER', CENTRE: 'CENTER', REHAB: 'REHABILITATION', NSG: 'NURSING', NRSG: 'NURSING',
    HCC: 'HEALTH CARE CENTER', NH: 'NURSING HOME', CO: 'COUNTY', MT: 'MOUNT', ST: 'SAINT', SNF: 'SKILLED NURSING FACILITY',
    HEALTHCARE: 'HEALTH CARE', VLY: 'VALLEY', '&': 'AND',
  };
  const FACILITY_GENERIC = new Set(['REHABILITATION', 'CENTER', 'NURSING', 'HEALTH', 'CARE', 'AND', 'THE', 'OF', 'AT', 'HOME',
    'SKILLED', 'FACILITY', 'HEALTHCARE']);
  const FREE_MAIL = new Set(['gmail.com', 'yahoo.com', 'outlook.com', 'hotmail.com', 'aol.com']);
  const toks = s => s.split(' ').filter(Boolean);

  function normName(s) {
    if (typeof s !== 'string') return '';
    s = s.toUpperCase().replace(/&/g, ' AND ').replace(/\+/g, ' AND ');
    s = s.replace(/[^A-Z0-9 ]/g, ' ').replace(SUFFIXES, ' ');
    const out = toks(s).map(t => (Object.prototype.hasOwnProperty.call(ABBREV, t) ? ABBREV[t] : t));
    return toks(out.join(' ')).join(' ');
  }

  // Ratcliff/Obershelp, same algorithm and tie-breaking as Python's difflib.SequenceMatcher.ratio()
  function seqRatio(a, b) {
    const la = a.length, lb = b.length;
    if (!la && !lb) return 1;
    const b2j = new Map();
    for (let j = 0; j < lb; j++) {
      if (!b2j.has(b[j])) b2j.set(b[j], []);
      b2j.get(b[j]).push(j);
    }
    const longest = (alo, ahi, blo, bhi) => {
      let bi = alo, bj = blo, size = 0, j2len = new Map();
      for (let i = alo; i < ahi; i++) {
        const next = new Map();
        for (const j of b2j.get(a[i]) || []) {
          if (j < blo) continue;
          if (j >= bhi) break;
          const k = (j2len.get(j - 1) || 0) + 1;
          next.set(j, k);
          if (k > size) { bi = i - k + 1; bj = j - k + 1; size = k; }
        }
        j2len = next;
      }
      return [bi, bj, size];
    };
    let matched = 0;
    const queue = [[0, la, 0, lb]];
    while (queue.length) {
      const [alo, ahi, blo, bhi] = queue.pop();
      const [i, j, k] = longest(alo, ahi, blo, bhi);
      if (k) {
        matched += k;
        if (alo < i && blo < j) queue.push([alo, i, blo, j]);
        if (i + k < ahi && j + k < bhi) queue.push([i + k, ahi, j + k, bhi]);
      }
    }
    return (2 * matched) / (la + lb);
  }

  // 0.5 x token overlap / smaller set + 0.5 x character ratio: robust to word order and truncation
  function nameSim(a, b) {
    const na = normName(a), nb = normName(b);
    const ta = new Set(toks(na)), tb = new Set(toks(nb));
    if (!ta.size || !tb.size) return 0;
    let inter = 0;
    for (const t of ta) if (tb.has(t)) inter++;
    return (inter / Math.min(ta.size, tb.size)) * 0.5 + seqRatio(na, nb) * 0.5;
  }

  function routeResult(o, fac, method, trace) {
    return {
      match: method, operator: o.operator_name_src, tier: o.tier,
      facility: fac ? `${fac.display_name} (${fac.ccn})` : null,
      recent_ownership_change: Boolean(o.recent_changes),
      route_to: `Owner of ${o.operator_name_src} (Tier ${o.tier})`, trace,
    };
  }

  function inboundRouter(form) {
    const trace = [];
    const email = form.email || '';
    const dom = email.includes('@') ? email.split('@').pop().toLowerCase() : null;
    if (dom && !FREE_MAIL.has(dom)) {
      const hit = D.operators.filter(o => o.website_domain === dom);
      trace.push(`email domain '${dom}' -> ${hit.length} operator match`);
      if (hit.length === 1) return routeResult(hit[0], null, 'email_domain', trace);
    } else if (dom) {
      trace.push(`free-mail domain '${dom}' ignored`);
    }
    const company = form.company || '', st = form.state || '';
    // a facility candidate must share a distinctive word, so "Rehabilitation Center" alone never matches
    const key = new Set(toks(normName(company)).filter(t => !FACILITY_GENERIC.has(t)));
    const cand = D.facilities
      .filter(f => !st || f.state === st)
      .map(f => ({ f, sim: nameSim(company, f.display_name), shares: toks(normName(f.display_name)).some(t => key.has(t)) }))
      .filter(c => c.sim >= 0.6 && c.shares)
      .sort((a, b) => b.sim - a.sim);
    trace.push(`facility-name match '${company}' in ${st || 'any state'} -> ${cand.length} candidates`);
    if (cand.length) {
      const uids = new Set(cand.map(c => c.f.operator_uid));
      if (uids.size === 1) {
        const facility = cand.length === 1 || cand[0].sim - cand[1].sim > 0.1 ? cand[0].f : null;
        trace.push(cand.length > 1 ? 'all candidates roll up to one operator' : 'unique facility');
        return routeResult(opsById.get([...uids][0]), facility, 'facility_name+state', trace);
      }
      trace.push(`candidates span ${uids.size} operators -> ambiguous`);
    }
    const on = D.operators.map(o => ({ o, sim: nameSim(company, o.operator_name_src) }))
      .filter(x => x.sim >= 0.7).sort((a, b) => b.sim - a.sim);
    if (on.length) {
      trace.push(`operator-name match -> ${on[0].o.operator_name_src}`);
      return routeResult(on[0].o, null, 'operator_name', trace);
    }
    trace.push('no match -> create lead, GTM Ops review');
    return { match: 'none', trace };
  }

  function initRouter() {
    const presets = D.inbound;
    const fill = f => { $('#r-email').value = f.email; $('#r-company').value = f.company; $('#r-state').value = f.state; };
    $('#r-presets').innerHTML = presets.map((p, i) =>
      `<button type="button" class="chip" data-i="${i}">${esc(p.form.company)} · ${esc(p.form.state)}</button>`).join('');
    $('#r-presets').addEventListener('click', e => {
      const b = e.target.closest('button[data-i]');
      if (b) { fill(presets[+b.dataset.i].form); runRouter(); }
    });
    $('#router-form').addEventListener('submit', e => { e.preventDefault(); runRouter(); });
    // acceptance check: every preset must agree with the Python router's output
    const fails = presets.filter(p => inboundRouter(p.form).operator !== p.operator);
    if (fails.length) console.warn('Router port disagrees with pipeline on', fails.map(p => p.form.company));
    fill(presets[1].form); // Heritage Manor, LA: the 9-building roll-up from the design write-up
    runRouter();
  }

  function runRouter() {
    const form = { email: $('#r-email').value.trim(), company: $('#r-company').value.trim(), state: $('#r-state').value.trim().toUpperCase() };
    $('#r-state').value = form.state;
    const r = inboundRouter(form);
    const preset = D.inbound.find(p => p.form.email === form.email && p.form.company === form.company && p.form.state === form.state);
    const check = !preset ? '' : preset.operator === r.operator
      ? '<p class="okc">✓ matches the Python pipeline</p>'
      : `<p class="bad">✗ pipeline routed this to ${esc(preset.operator)}</p>`;
    const rows = r.match === 'none'
      ? [['Result', 'No match: create a lead for GTM Ops review']]
      : [
        ['Tier', tierChip(r.tier)],
        ['Facility', esc(r.facility || 'operator-level match')],
        ['Matched on', esc(r.match)],
        ['Recent ownership change', r.recent_ownership_change ? '<span class="bad">yes</span>' : 'no'],
        ['Route to', esc(r.route_to)],
      ];
    $('#router-out').innerHTML = `<h3>${r.match === 'none' ? 'Unmatched' : esc(r.operator)}</h3>
      <table class="kv"><tbody>${rows.map(([k, v]) => `<tr><th scope="row">${k}</th><td>${v}</td></tr>`).join('')}</tbody></table>
      <ol>${r.trace.map(t => `<li>${esc(t)}</li>`).join('')}</ol>${check}`;
  }
}
