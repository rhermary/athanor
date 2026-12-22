/* Queue of experiments (server side: xpqueue.py). "Add to queue" freezes the current selection into a script; the
   queue starts the items one after the other, each when enough GPUs are free, and sets only the devices variable
   then. Items run on this machine or on the server chosen in "Run on" when they were queued: each server has its own
   line. The Queue button of the side panel shows it.
   Depends on editors.js ($, h, api, status, openDialog) and app.js (cfg, st, table, blk, xpDef). */
(() => {
  let dlg = null, timer = null, last = null;
  const STATUS = { waiting: 'Waiting', starting: 'Starting', started: 'Started', failed: 'Failed' };

  function devicesVar() {
    return Object.keys(table).find((n) => n.startsWith(cfg.project.env_prefix) && /DEVICES$/i.test(n));
  }
  function parseDevices(v) {
    const t = String(v || '').trim();
    if (t.startsWith('[')) { const idx = (t.match(/\d+/g) || []).map(Number); return { idx, n: Math.max(1, idx.length) }; }
    if (/^\d+$/.test(t)) return { idx: null, n: Math.max(1, Number(t)) };
    return { idx: null, n: 1 };
  }

  function badge() {
    const b = $('#queue');
    if (!b || !last) return;
    const waiting = last.items.filter((x) => x.status === 'waiting' && !x.manual).length;
    const manual = last.items.filter((x) => x.status === 'waiting' && x.manual).length;
    b.textContent = `Queue${waiting ? ` (${waiting} waiting)` : ''}${manual ? ` (${manual} manual)` : ''}${last.items.some((x) => x.status === 'waiting' && (last.paused_lines || []).includes(x.line ?? '')) ? ' - paused' : ''}`;
  }

  async function refresh() {
    try { last = await api('/api/queue' + (dlg?.open ? '?gpus=1' : '')); } catch (e) { return; }
    badge();
    if (dlg?.open) paint();
  }

  /* ---------- adding the current selection ---------- */

  /* the GPUs of where an item runs: this machine, or its server */
  function gpusOf(server) { return server ? last.server_gpus?.[server]?.gpus || null : last.gpus || null; }
  // the line (machine) of an item: '' for this machine, also when queued for the server the launcher runs on
  const lineOf = (it) => it.line ?? (it.server && it.server !== last?.here ? it.server : '');
  const lineName = (key) => (key ? key : `This machine${last?.here ? ` (${last.here})` : ''}`);

  /* the choices of the last Add to Queue, offered again the next time (this browser only) */
  const LAST_KEY = 'athanor.queue.lastAdd';
  function lastAdd() { try { return JSON.parse(localStorage.getItem(LAST_KEY) || '{}') || {}; } catch (e) { return {}; } }
  function keepAdd(v) { try { localStorage.setItem(LAST_KEY, JSON.stringify(v)); } catch (e) { /* not kept: the defaults next time */ } }

  function addDialog() {
    if (!st.xp) { status('Create an XP first', true); return; }
    const prev = lastAdd();
    const server = runOn();
    const dv = devicesVar();
    const value = dv ? table[dv]?.value ?? '' : '';
    const p = parseDevices(value);
    const opts = xpDef().blocks.filter((b) => b.rows.length > 1).map((b) => `${b.label}: ${st.blocks[b.id]}`).join(' · ');
    openDialog({
      title: `Queue "${st.xp}"${server ? ` on ${server}` : ''}`,
      fields: [
        { key: 'when', type: 'select', label: 'Start', value: prev.when === 'manual' ? 'manual' : 'auto', options: [
          { value: 'auto', label: 'Automatically, in its turn, when its GPUs are free' },
          { value: 'manual', label: 'Manually: it waits in the queue until I start it (Start now)' }] },
        { type: 'note', label: `${server ? `Runs on ${server} (Run on, next to Launch), in its own line, when its GPUs are free. ` : ''}${opts || 'no option to choose'}${st.loop ? ` · loop: ${st.loop}` : ''}. The script is written now from this selection (later edits of the XP do not change it); `
          + (dv ? `only ${dv} is set when it starts.` : 'there is no devices variable (…DEVICES): it starts as soon as it is first in the queue.') },
        ...(dv ? [
          { key: 'mode', type: 'select', label: `GPUs (${dv} is ${value || 'empty'} now)`, value: prev.mode === 'fixed' && p.idx ? 'fixed' : 'auto', options: [
            { value: 'auto', label: 'Any free GPUs, as many as below' },
            ...(p.idx ? [{ value: 'fixed', label: `Exactly ${value}, when they are free` }] : [])] },
          { key: 'count', label: 'How many GPUs (any free ones)', value: prev.count ? String(prev.count) : String(p.n) },
          { key: 'minfree', label: 'Minimum free memory per GPU (GiB)', value: prev.minfree || '', placeholder: 'empty: free GPUs only',
            hint: 'Empty: it waits for GPUs nothing runs on (under 512 MiB used). A number: it starts on GPUs with at least that much memory free, '
              + 'next to what already runs there (the memory asked by items started in the last 5 minutes counts as used).' },
        ] : []),
      ],
      submitLabel: 'Add to Queue',
      onSubmit: async (v) => {
        const count = v.count === undefined ? undefined : Number(v.count);
        if (count !== undefined && !(count >= 1)) throw new Error('How many GPUs: a number, 1 or more');
        const minfree = (v.minfree || '').trim();
        if (minfree && !(Number(minfree) > 0)) throw new Error('Minimum free memory: a number of GiB above 0, or empty');
        const r = await api('/api/queue/add', { sel: st, mode: v.mode || 'auto', count, manual: v.when === 'manual', server,
          min_free_gib: minfree ? Number(minfree) : null });
        keepAdd({ when: v.when, mode: v.mode, count, minfree });
        last = r.queue;
        badge();
        if (r.item.manual) { status(`Queued "${st.xp}" to start by hand: Queue > Start now`, false, { label: 'Show the queue', fn: open }); return; }
        const pos = last.items.filter((x) => x.status === 'waiting' && !x.manual && lineOf(x) === (server && server !== last.here ? server : '')).length;
        status(`Queued "${st.xp}" (${pos === 1 ? 'first in line' : `#${pos} in line`}): it starts when ${r.item.mode === 'fixed' ? `GPUs ${r.item.devices_var ? value : ''} are` : r.item.mode === 'none' ? 'it is first' : `${r.item.count} GPU(s) are`} free${r.item.min_free_mib ? ` (${gib(r.item.min_free_mib)} GiB each)` : ''}`, false,
          { label: 'Show the queue', fn: open });
      },
    });
  }

  /* ---------- the queue ---------- */

  const gib = (mib) => String(Math.round(mib / 102.4) / 10);
  // a GPU an item can take: free (a whole GPU), or with the memory it asks for available
  const usable = (g, it) => (it.min_free_mib ? g.avail_mib >= it.min_free_mib : g.free);
  const memTitle = (g) => `${g.why || 'free'}. ${gib(g.avail_mib)} GiB available = ${gib(g.mem_total)} total - ${gib(g.mem_used - g.mine_mib)} used by others`
    + ` - ${gib(Math.max(g.mine_mib, g.peak_mib || 0, g.asked_mib || 0))} held by your jobs (the most of: what they use now ${gib(g.mine_mib)}, the most they used since they run ${gib(g.peak_mib || 0)}, what they asked for ${gib(g.asked_mib || 0)})`
    + ((g.held_by || []).length ? `. Given to your running job${g.held_by.length > 1 ? 's' : ''} ${g.held_by.join(', ')}: taken for items that want a whole GPU until ${g.held_by.length > 1 ? 'they end' : 'it ends'}` : '');

  /* GPUs chosen in the queue window for each waiting item (until it starts); otherwise a suggestion */
  const chosen = {};

  /* {item id: [GPU indices]}: what each waiting item would start on: the GPUs picked by hand, else its fixed ones,
     else the next free ones not suggested to an item above it */
  function suggestions(items) {
    const taken = {}, out = {};                              // per server: GPUs suggested to an item above
    for (const it of items.filter((x) => x.status === 'waiting')) {
      const where = lineOf(it);
      const t = taken[where] || (taken[where] = new Set());
      const free = (gpusOf(lineOf(it)) || []).filter((g) => usable(g, it)).map((g) => g.index);
      if (chosen[it.id]) out[it.id] = chosen[it.id];
      else if (it.mode === 'fixed') out[it.id] = it.fixed || [];
      else out[it.id] = free.filter((g) => !t.has(g)).slice(0, it.count);
      out[it.id].forEach((g) => t.add(g));
    }
    return out;
  }

  async function startOn(it, devices) {
    try { last = await api('/api/queue/act', { action: 'start', id: it.id, devices }); } catch (e) { status(e.message, true); return; }
    delete chosen[it.id];
    badge(); paint();
  }

  async function act(action, id, value) {
    try { last = await api('/api/queue/act', { action, id, ...(value !== undefined ? { value } : {}) }); } catch (e) { status(e.message, true); return; }
    badge();
    paint();
  }

  /* ---------- an item: what it is, then (waiting) its settings, each with an explicit mode, and Start now ---------- */

  async function setting(it, action, value, done) {
    try { last = await api('/api/queue/act', { action, id: it.id, value }); if (done) status(done); }
    catch (e) { status(e.message, true); }
    badge(); paint();
  }

  // a segmented choice: the current one pressed; picking another runs its function
  function seg(label, choices, current) {
    return h('span', { class: 'q-seg', role: 'group', 'aria-label': label },
      ...choices.map(([key, text, fn, title]) => h('button', { type: 'button', 'aria-pressed': String(key === current), title: title || '',
        onclick: () => { if (key !== current) fn(); } }, text)));
  }

  // a number saved on Enter or when leaving it; Escape puts the saved value back
  function numField(value, label, unit, save, opts = {}) {
    const input = h('input', { type: 'text', inputmode: 'decimal', class: 'mono q-num', value: value ?? '', 'aria-label': label });
    let sent = false;
    const go = () => {
      const v = input.value.trim();
      if (sent || v === String(value ?? '')) return;
      if (!v && opts.emptyReverts) { input.value = value ?? ''; if (opts.onEmpty) opts.onEmpty(); return; }
      sent = true; input.blur(); save(v);                  // blurred: the list can be drawn again
    };
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); go(); }
      if (e.key === 'Escape') { e.preventDefault(); input.value = value ?? ''; input.blur(); if (opts.onEmpty && !value) opts.onEmpty(); }
    });
    input.addEventListener('change', go);
    if (opts.focus) setTimeout(() => input.focus(), 0);
    return h('span', { class: 'q-numwrap' }, input, unit ? h('span', { class: 'hint' }, unit) : '');
  }

  const memOpen = {};                               // item id -> "At least" picked, no amount saved yet

  function gpusRow(it) {
    const list = gpusOf(lineOf(it));
    const fixed = it.mode === 'fixed';
    const toFixed = () => setting(it, 'gpus', `[${(list ? list.filter((g) => usable(g, it)).map((g) => g.index) : []).slice(0, it.count).join(', ') || '0'}]`);
    const control = fixed
      ? (list
        ? h('span', { class: 'q-gpus', role: 'group', 'aria-label': `GPUs ${it.xp} waits for` }, ...list.map((g) => {
          const on = (it.fixed || []).includes(g.index);
          return h('button', { type: 'button', class: 'q-gpu ' + (usable(g, it) ? 'free' : 'busy'), 'aria-pressed': String(on),
            title: `GPU ${g.index}: ${g.free ? 'free' : g.why}; ${gib(g.avail_mib)} GiB available. Click to ${on ? 'stop waiting for' : 'wait for'} it`,
            onclick: () => {
              const next = new Set(it.fixed || []);
              if (on) next.delete(g.index); else next.add(g.index);
              if (!next.size) { status('Keep at least one GPU (or choose "Any free")', true); return; }
              setting(it, 'gpus', `[${[...next].sort((a, b) => a - b).join(', ')}]`);
            } }, String(g.index));
        }))
        : numField(`[${(it.fixed || []).join(', ')}]`, `GPUs ${it.xp} waits for`, 'e.g. [0, 2]', (v) => setting(it, 'gpus', v)))
      : numField(String(it.count), `How many free GPUs ${it.xp} waits for`, it.count > 1 ? 'GPUs' : 'GPU', (v) => setting(it, 'gpus', v));
    return [h('span', { class: 'q-lbl' }, 'GPUs'), h('div', { class: 'q-ctl' },
      seg('Which GPUs', [['auto', 'Any free', () => setting(it, 'gpus', String((it.fixed || []).length || it.count)), 'Any GPUs that are free, as many as given'],
        ['fixed', 'Exactly', toFixed, 'Exactly the GPUs chosen, when they are free']], fixed ? 'fixed' : 'auto'), control)];
  }

  function memRow(it) {
    const atLeast = !!it.min_free_mib || memOpen[it.id];
    const control = atLeast
      ? numField(it.min_free_mib ? gib(it.min_free_mib) : '', `Minimum free memory per GPU for ${it.xp}`, 'GiB free on each GPU',
        (v) => { delete memOpen[it.id]; setting(it, 'min_free', v); },
        { focus: !it.min_free_mib, emptyReverts: !it.min_free_mib, onEmpty: () => { delete memOpen[it.id]; paint(); } })
      : h('span', { class: 'hint' }, 'nothing else may run on its GPUs (under 512 MiB used)');
    return [h('span', { class: 'q-lbl' }, 'Memory'), h('div', { class: 'q-ctl' },
      seg('Memory it needs', [['whole', 'Whole GPU', () => { delete memOpen[it.id]; if (it.min_free_mib) setting(it, 'min_free', ''); else paint(); }, 'Wait for GPUs nothing runs on'],
        ['atleast', 'At least…', () => { memOpen[it.id] = true; paint(); }, 'Start next to what runs there, when enough memory is free']], atLeast ? 'atleast' : 'whole'), control)];
  }

  function startsRow(it) {
    return [h('span', { class: 'q-lbl' }, 'Starts'), h('div', { class: 'q-ctl' },
      seg('How it starts', [['auto', 'In its turn', () => act('auto', it.id), 'The queue starts it in its turn, when its GPUs are free'],
        ['manual', 'By hand only', () => act('manual', it.id), 'It waits until you start it (Start now): it does not hold up the others']], it.manual ? 'manual' : 'auto'))];
  }

  function startNow(it, sel) {
    if (it.mode === 'none') {
      return h('div', { class: 'q-now' }, h('span', { class: 'q-lbl' }, 'Start now'),
        h('button', { type: 'button', class: 'tiny' + (it.manual ? ' primary' : ''), onclick: () => startOn(it, undefined) }, 'Start Now'));
    }
    const list = gpusOf(lineOf(it));
    const pick = list
      ? h('span', { class: 'q-gpus', role: 'group', 'aria-label': `GPUs to start ${it.xp} on now` }, ...list.map((g) => h('button', {
        type: 'button', class: 'q-gpu ' + (usable(g, it) ? 'free' : 'busy'), 'aria-pressed': String(sel.includes(g.index)),
        title: `GPU ${g.index} (${g.name}): ${g.free ? 'free' : g.why}; ${gib(g.avail_mib)} GiB available. Click to choose it`,
        onclick: () => {
          const now = new Set(sel);
          if (now.has(g.index)) now.delete(g.index); else now.add(g.index);
          chosen[it.id] = [...now].sort((a, b) => a - b);
          paint();
        } }, String(g.index))))
      : (() => {
        const input = h('input', { type: 'text', class: 'mono q-num', value: chosen[it.id] ? `[${chosen[it.id].join(', ')}]` : it.queued_value || '',
          'aria-label': `${it.devices_var} for ${it.xp}`, placeholder: '[0]' });
        input.addEventListener('input', () => { const m = input.value.match(/\d+/g); chosen[it.id] = m ? m.map(Number) : []; });
        return input;
      })();
    return h('div', { class: 'q-now' }, h('span', { class: 'q-lbl' }, 'Start now'), pick,
      h('button', { type: 'button', class: 'tiny' + (it.manual ? ' primary' : ''), disabled: sel.length ? null : '',
        title: sel.length ? 'Start it now on these GPUs, whatever the queue' : 'Choose GPUs first', onclick: () => startOn(it, `[${sel.join(', ')}]`) },
      sel.length ? `Start on GPU${sel.length > 1 ? 's' : ''} ${sel.join(', ')}` : 'Start on…'),
      h('span', { class: 'hint' }, list ? 'green: usable for it now' : ''));
  }

  function itemRow(it, i, items, sugg) {
    const waiting = it.status === 'waiting';
    const btn = (label, action, title, cls = 'tiny ghost') => h('button', { type: 'button', class: cls, title, onclick: () => act(action, it.id) }, label);
    const same = (x) => lineOf(x) === lineOf(it);
    const pos = waiting && !it.manual ? items.filter((x, k) => k <= i && x.status === 'waiting' && !x.manual && same(x)).length : null;
    const given = it.devices != null && !waiting ? `${it.devices_var}=${it.devices}` : '';
    return h('li', { class: 'q-item ' + it.status },
      h('div', { class: 'q-head' },
        h('span', { class: 'q-pos', title: it.manual ? 'Started by hand only' : 'Its turn in its line' }, waiting ? (it.manual ? '✋' : `#${pos}`) : ''),
        h('b', { class: 'q-xp' }, it.xp),
        lineOf(it) !== (it.server || '') ? h('span', { class: 'q-opt', title: `Queued for ${it.server}, the machine the launcher runs on: it waits in this machine's line` }, `queued for ${it.server}`) : '',
        h('span', { class: 'q-status ' + it.status + (waiting && it.manual ? ' manual' : '') }, waiting && it.manual ? 'Manual' : STATUS[it.status] || it.status),
        given ? h('span', { class: 'hint mono' }, given) : '',
        h('span', { class: 'sp' }),
        h('div', { class: 'q-acts' },
          waiting && items.slice(0, i).some((x) => x.status === 'waiting' && same(x)) ? btn('Up', 'up', 'Earlier in its line') : '',
          waiting && items.slice(i + 1).some((x) => x.status === 'waiting' && same(x)) ? btn('Down', 'down', 'Later in its line') : '',
          it.status === 'failed' ? btn('Retry', 'retry', 'Put it back in the queue', 'tiny') : '',
          it.status !== 'starting' ? btn('Remove', 'remove', 'Remove it from the queue', 'tiny danger') : '')),
      (it.options || []).length || it.loop ? h('div', { class: 'q-opts' }, ...(it.options || []).map((o) => h('span', { class: 'q-opt' }, h('small', {}, o.block), ' ', o.option)),
        it.loop ? h('span', { class: 'q-opt loop', title: 'Command loop' }, it.loop) : '') : '',
      waiting && it.mode !== 'none' ? h('div', { class: 'q-settings' }, ...startsRow(it), ...gpusRow(it), ...memRow(it)) : '',
      waiting && it.mode === 'none' ? h('div', { class: 'q-settings' }, ...startsRow(it), h('span', { class: 'q-lbl' }, 'GPUs'), h('span', { class: 'hint' }, 'no devices variable: it starts when it is first')) : '',
      waiting ? startNow(it, sugg[it.id] || []) : '',
      h('div', { class: 'q-meta hint' }, `Queued ${it.created.replace('T', ' ')}`, it.requeued ? ` (requeued${typeof it.requeued === 'string' ? ` ${it.requeued}` : ''})` : '', it.started ? ` · started ${it.started.replace('T', ' ')}` : '',
        it.path ? ' · ' : '', it.path ? h('code', {}, it.path) : '', it.folder ? ` · on ${it.server}: ` : '', it.folder ? h('code', {}, it.folder) : ''),
      it.output ? h('details', { class: 'q-out' }, h('summary', {}, it.status === 'failed' ? 'Output (failed)' : 'Output of the launch'), h('pre', {}, it.output)) : '');
  }

  function paint() {
    if (!dlg || !last) return;
    if (dlg.contains(document.activeElement) && document.activeElement.tagName === 'INPUT') return;   // typing devices
    const items = last.items;
    for (const id of Object.keys(chosen)) if (!items.some((x) => x.id === id && x.status === 'waiting')) delete chosen[id];
    const sugg = suggestions(items);
    const waiting = items.filter((x) => x.status === 'waiting').length;
    const done = items.length - waiting - items.filter((x) => x.status === 'starting').length;
    dlg.replaceChildren(h('div', { class: 'q-wrap' },
      h('div', { class: 'pk-head' }, h('h3', { id: 'q-title' }, 'Queue'),
        h('span', { class: 'hint' }, `${waiting} waiting · checked every ${last.poll_s} s`),
        h('span', { class: 'sp' }),
        (() => {
          const lines = [...new Set(['', ...items.map(lineOf)])];
          const all = lines.every((k) => (last.paused_lines || []).includes(k));
          return h('button', { type: 'button', class: 'ghost', title: all ? 'Let every machine start its items again' : 'Pause every machine (each one can be resumed on its own)',
            onclick: () => act(all ? 'resume' : 'pause') }, all ? 'Resume All' : 'Pause All');
        })(),
        done ? h('button', { type: 'button', class: 'ghost', title: 'Remove the started and failed items of every line', onclick: () => act('clear') }, `Clear All ${done} Done`) : '',
        h('button', { type: 'button', class: 'ghost', onclick: () => dlg.close() }, 'Close')),
      h('p', { class: 'dlg-note' }, 'Each machine has its own line (this machine and the server the launcher runs on are one): its items start one after the other, when the GPUs they wait for are free '
        + '(whole GPUs: nothing runs there; or at least the memory asked, counting what your running jobs asked for). A GPU just given counts as taken for 5 minutes. '
        + 'Change an item\'s settings in place; Start now starts it at once on the GPUs you pick. Add items with "Add to Queue" next to Launch.'),
      ...lineSections(items, sugg)));
  }

  /* one section per machine: its GPUs, its note, its own Pause / Resume and Clear, and its items in order */
  function gpuLine(list, note) {
    return h('p', { class: 'q-gpuline hint' }, ...(list ? ['GPUs:', ...list.map((g) => h('span', { class: 'q-gpu-s ' + (g.free ? 'free' : 'busy'), title: memTitle(g) },
      `${g.index} ${g.free ? 'free' : g.why} · ${gib(g.avail_mib)} GiB available${Math.max(g.peak_mib || 0, g.asked_mib || 0) > g.mine_mib ? ` (${gib(Math.max(g.peak_mib || 0, g.asked_mib || 0))} GiB held by your jobs)` : ''}`))]
      : [note || 'GPUs unknown']));
  }

  function lineSections(items, sugg) {
    if (!items.length) return [h('p', { class: 'empty' }, 'The queue is empty.')];
    const keys = [...new Set(items.map(lineOf))].sort((a, b) => (a === '' ? -1 : b === '' ? 1 : a.localeCompare(b)));
    return keys.map((key) => {
      const mine = items.map((it, i) => [it, i]).filter(([it]) => lineOf(it) === key);
      const waiting = mine.filter(([it]) => it.status === 'waiting').length;
      const done = mine.filter(([it]) => it.status === 'started' || it.status === 'failed').length;
      const paused = (last.paused_lines || []).includes(key);
      const note = (last.line_notes || {})[key];
      const gl = key ? last.server_gpus?.[key] : { gpus: last.gpus, note: last.gpus_note };
      return h('section', { class: 'q-line' + (paused ? ' paused' : '') },
        h('div', { class: 'q-line-head' }, h('h4', {}, lineName(key)),
          h('span', { class: 'hint' }, `${waiting} waiting${done ? ` · ${done} done` : ''}`),
          paused ? h('span', { class: 'q-status manual' }, 'Paused') : '',
          h('span', { class: 'sp' }),
          h('button', { type: 'button', class: 'tiny ghost', title: paused ? 'Let its items start again' : 'Nothing of this line starts until you resume it (the other lines go on)',
            onclick: () => act(paused ? 'resume_line' : 'pause_line', null, key) }, paused ? 'Resume' : 'Pause'),
          done ? h('button', { type: 'button', class: 'tiny ghost', title: 'Remove the started and failed items of this line', onclick: () => act('clear', null, key) }, `Clear ${done} Done`) : ''),
        waiting && gl ? gpuLine(gl.gpus, gl.note) : '',
        note && !paused ? h('p', { class: 'q-note' }, note) : '',
        h('ol', { class: 'q-list' }, ...mine.map(([it, i]) => itemRow(it, i, items, sugg))));
    });
  }

  function open() {
    if (!dlg) {
      dlg = h('dialog', { id: 'queuedlg', class: 'wide queuedlg', 'aria-labelledby': 'q-title' });
      dlg.addEventListener('close', () => { clearInterval(timer); timer = null; });
      document.body.append(dlg);
    }
    dlg.replaceChildren(h('div', { class: 'q-wrap' }, h('p', { class: 'empty' }, 'Reading the queue...')));
    dlg.showModal();
    refresh();
    clearInterval(timer);
    timer = setInterval(refresh, 4000);
  }

  $('#queue').addEventListener('click', open);
  $('#enqueue').addEventListener('click', addDialog);
  refresh();
  setInterval(() => { if (!dlg?.open) refresh(); }, 30000);    // the count on the button
  window.XPQueue = { open, refresh };
})();
