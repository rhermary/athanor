/* Containers (side panel, under GPUs; server side: containers.py): every container running on each server, with its
   type (database, athanor, devcontainer, xp, other), who it is for, its image, and what it runs (XP and devices, ports).
   Read-only. Depends on editors.js ($, h, api). */
(() => {
  let dlg = null, timer = null, data = null, busy = false, err = '';
  const shown = new Set(['database', 'athanor', 'devcontainer', 'xp', 'other']);
  const LABEL = { database: 'Database', athanor: 'Athanor', devcontainer: 'Devcontainer', xp: 'XP', other: 'Other' };
  const WHAT = {
    database: 'A database (Postgres...): the launcher\'s (launcher-db, launcher-synchronised-db) or another project\'s',
    athanor: 'This launcher or its MLflow UI',
    devcontainer: 'A VS Code dev container',
    xp: 'A job of the project (its variables carry the project\'s prefix, or it runs tasks.run)',
    other: 'Anything else',
  };
  const ago = (s) => (s == null ? '' : s < 3600 ? `${Math.max(1, Math.round(s / 60))} min` : s < 86400 * 2 ? `${(s / 3600).toFixed(1)} h` : `${Math.round(s / 86400)} d`);

  async function refresh() {
    if (busy) return;
    busy = true; paint();
    try { data = await api('/api/containers'); err = ''; } catch (e) { err = e.message; }
    busy = false; paint();
  }

  const RISK = {
    database: 'Stop this database? What reads or writes it (MLflow, the Results tab, syncs, running jobs logging to it) fails until it is started again.',
    devcontainer: 'Stop this devcontainer? The VS Code windows and terminals in it end (and the ssh agent relay, when started from it).',
    athanor: 'Stop it? The launcher\'s MLflow UI starts again the next time it is needed.',
    xp: 'Stop this job? Its run ends (SIGTERM, then SIGKILL after 30 s).',
    other: 'Stop this container?',
  };

  async function stop(s, c, b) {
    if (!b.dataset.armed) {                                   // first click arms it, the second stops
      b.dataset.armed = '1'; b.textContent = 'Click again'; b.title = RISK[c.type]; b.classList.add('armed');
      status(RISK[c.type]);
      setTimeout(() => { if (b.isConnected && !b.disabled) { delete b.dataset.armed; b.textContent = 'Stop'; b.classList.remove('armed'); } }, 5000);
      return;
    }
    b.disabled = true; b.textContent = 'Stopping...';
    try {
      const r = await api('/api/containers/stop', { server: s.server, id: c.id });
      status(r.result.ok ? `${s.server}: stopped ${c.name}` : `${s.server}: stopping ${c.name} failed (see Actions)`, !r.result.ok);
    } catch (e) { status(e.message, true); }
    b.disabled = false; delete b.dataset.armed; b.classList.remove('armed');     // the list can be drawn again
    await refresh();
  }

  function row(c, s) {
    const info = [
      c.xp ? h('span', {}, h('b', {}, c.xp)) : '',
      c.devices ? h('span', { class: 'mono' }, `GPUs ${c.devices}`) : '',
      c.compose ? h('span', { class: 'hint' }, `compose ${c.compose}`) : '',
      ...c.ports.map((p) => h('span', { class: 'mono hint', title: 'server port → container port' }, p)),
    ].filter(Boolean);
    return h('tr', {},
      h('td', {}, h('span', { class: 'ct-type ' + c.type, title: WHAT[c.type] }, LABEL[c.type])),
      h('td', {}, h('b', {}, c.name), h('div', { class: 'hint mono' }, c.id)),
      h('td', { title: `Owner from ${c.owner_how}` }, c.owner || h('span', { class: 'hint' }, '?')),
      h('td', { class: 'mono ct-image', title: c.image }, c.image),
      h('td', { class: 'ct-info' }, ...info.flatMap((x, i) => (i ? [' · ', x] : [x]))),
      h('td', { class: 'num', title: `started ${c.started} UTC` }, ago(c.age_s)),
      h('td', {}, c.mine && !(s.here && c.name.startsWith('launcher-app-')) ? (() => {
        const b = h('button', { type: 'button', class: 'tiny danger', title: RISK[c.type] }, 'Stop');
        b.addEventListener('click', () => stop(s, c, b));
        return b;
      })() : (c.mine ? h('span', { class: 'hint', title: 'This launcher: start.sh stop' }, '—') : '')));
  }

  function place(s) {
    const list = s.containers.filter((c) => shown.has(c.type));
    const counts = Object.fromEntries((data.types || []).map((t) => [t, s.containers.filter((c) => c.type === t).length]));
    return h('section', { class: 'ct-place' },
      h('div', { class: 'q-line-head' }, h('h4', {}, s.server), s.here ? h('span', { class: 'gpu-tag mine' }, 'This machine') : '',
        s.ok ? h('span', { class: 'hint' }, `${s.containers.length} running: ` + (data.types || []).filter((t) => counts[t]).map((t) => `${counts[t]} ${LABEL[t].toLowerCase()}`).join(', ')) : '',
        h('span', { class: 'sp' })),
      !s.ok ? h('p', { class: 'dlg-err' }, s.error)
        : list.length ? h('table', { class: 'ct-table' },
          h('thead', {}, h('tr', {}, ...['Type', 'Name', 'Owner', 'Image', 'Runs', 'Up', ''].map((t) => h('th', {}, t)))),
          h('tbody', {}, ...list.map((c) => row(c, s))))
          : h('p', { class: 'hint' }, s.containers.length ? 'None of the types shown.' : 'No container running.'));
  }

  function paint() {
    if (!dlg?.open) return;
    if (dlg.querySelector('button.armed, button[disabled].danger')) return;     // a Stop is armed or running
    const all = (data?.servers || []).flatMap((s) => s.containers);
    const chips = (data?.types || [...shown]).map((t) => h('button', { type: 'button', class: 'chip ct-chip ' + t, 'aria-pressed': String(shown.has(t)), title: WHAT[t],
      onclick: () => { if (shown.has(t)) shown.delete(t); else shown.add(t); paint(); } }, `${LABEL[t]} `, h('small', {}, String(all.filter((c) => c.type === t).length))));
    dlg.replaceChildren(h('div', { class: 'q-wrap' },
      h('div', { class: 'pk-head' }, h('h3', { id: 'ct-title' }, 'Containers'),
        h('span', { class: 'hint' }, data ? `${all.length} running on ${data.servers.length} servers, read at ${data.when}` : ''),
        h('span', { class: 'sp' }),
        h('button', { type: 'button', class: 'ghost', onclick: refresh }, busy ? 'Reading...' : 'Read Again'),
        h('button', { type: 'button', class: 'ghost', onclick: () => dlg.close() }, 'Close')),
      h('p', { class: 'dlg-note' }, 'Every running container of each server, whoever started it. Yours can be stopped (Stop, twice; logged in Actions; on another server through its Connect connection). The owner is the container\'s user, else the home folder its devcontainer or compose project comes from. Click a type to show or hide it.'),
      h('div', { class: 'ct-chips' }, ...chips),
      err ? h('p', { class: 'dlg-err' }, err) : '',
      data ? h('div', { class: 'ct-places' }, ...data.servers.map(place)) : h('p', { class: 'empty' }, 'Reading the containers of each server...')));
  }

  function open() {
    if (!dlg) {
      dlg = h('dialog', { id: 'ctdlg', class: 'wide ctdlg', 'aria-labelledby': 'ct-title' });
      dlg.addEventListener('close', () => { clearInterval(timer); timer = null; });
      document.body.append(dlg);
    }
    dlg.showModal();
    paint();
    refresh();
    clearInterval(timer);
    timer = setInterval(refresh, 30000);
  }

  $('#containers').addEventListener('click', open);
})();
