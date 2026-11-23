/* SSH Connections (the button under GPUs; server side: sshconn.py): the ssh connections the launcher has open (the
   Connect connection of each server, the GPU readers' own ones, the commands running over them), whether your ssh
   agent answers (needed to open new ones), and what closing each one does. A close is logged (Actions) like any
   other command; a Connect connection is closed with the Disconnect of the Servers view.
   Depends on editors.js ($, h, api, status). */
(() => {
  let dlg = null, timer = null, last = null, err = '';
  const KIND = { connect: 'Connect', gpu: 'GPU reader', command: 'Command', other: 'Unknown' };
  const WHAT = {
    connect: 'The shared connection opened by Connect in Servers: every command to the server and its database tunnels go through it. Closes by itself after 4 h without use.',
    gpu: 'Reads the GPUs (GPU view, and the queue before it launches there). Its own connection: closes after 5 min unused, reopened at the next read (needs your ssh agent).',
    command: 'An ssh command running now.',
    other: 'An ssh connection the launcher did not open itself.',
  };

  const age = (s) => (s == null ? '' : s < 60 ? `${s} s` : s < 3600 ? `${Math.floor(s / 60)} min`
    : `${Math.floor(s / 3600)} h ${String(Math.floor((s % 3600) / 60)).padStart(2, '0')}`);

  async function refresh() {
    try { last = await api('/api/ssh'); err = ''; } catch (e) { err = e.message; }
    paint();
  }

  async function close(c, b) {
    if (!b.dataset.armed) {                                   // first click arms it, the second runs it
      b.dataset.armed = '1'; b.textContent = 'Click again'; b.classList.add('armed');
      setTimeout(() => { if (b.isConnected) { delete b.dataset.armed; b.textContent = label(c); b.classList.remove('armed'); } }, 4000);
      return;
    }
    b.disabled = true; b.classList.remove('armed');           // the list can be drawn again
    try {
      if (c.kind === 'connect') {
        const r = await api('/api/servers/run', { server: c.server, action: 'disconnect' });
        status(r.result.ok ? `${c.server}: disconnected` : `${c.server}: disconnect failed (see Actions)`, !r.result.ok);
        await refresh();
      } else {
        const r = await api('/api/ssh/close', { id: c.id });
        status(r.result.ok ? `${r.result.title}: done` : `${r.result.title}: failed (see Actions)`, !r.result.ok);
        last = r; paint();
      }
    } catch (e) { status(e.message, true); b.disabled = false; }
  }
  const label = (c) => (c.kind === 'connect' ? 'Disconnect' : c.kind === 'command' ? 'Stop' : 'Close');

  function row(c) {
    const b = h('button', { type: 'button', class: 'tiny ' + (c.kind === 'gpu' ? 'ghost' : 'danger'), title: c.effect }, label(c));
    b.addEventListener('click', () => close(c, b));
    return h('li', { class: 'ssh-item ' + c.kind },
      h('div', { class: 'ssh-main' },
        h('span', { class: 'ssh-kind ' + c.kind, title: WHAT[c.kind] }, KIND[c.kind]),
        h('strong', {}, c.server || (c.kind === 'gpu' ? 'this machine (its docker host)' : '?')),
        h('span', { class: 'hint' }, `pid ${c.pid}${c.age != null ? ` · open ${age(c.age)}` : ''}`),
        h('span', { class: 'sp' }), b),
      c.uses.length ? h('ul', { class: 'ssh-uses' }, ...c.uses.map((u) => h('li', {}, u))) : '',
      h('div', { class: 'ssh-effect hint' }, h('b', {}, `${label(c)}: `), c.effect),
      h('details', { class: 'ssh-cmd' }, h('summary', {}, c.kind === 'command' ? 'Command' : 'Process'), h('code', {}, c.title || c.path)));
  }

  function paint() {
    if (!dlg?.open) return;
    if (dlg.querySelector('button.armed')) return;           // a close is armed: keep its button
    const cs = last?.connections || [];
    dlg.replaceChildren(h('div', { class: 'q-wrap' },
      h('div', { class: 'pk-head' }, h('h3', { id: 'ssh-title' }, 'SSH Connections'),
        h('span', { class: 'hint' }, last ? `${cs.length} open · read every 5 s` : ''),
        h('span', { class: 'sp' }),
        h('button', { type: 'button', class: 'ghost', onclick: () => dlg.close() }, 'Close')),
      err ? h('p', { class: 'q-note paused' }, err) : '',
      last ? h('p', { class: 'q-note' + (last.agent.ok ? '' : ' paused') }, last.agent.text) : h('p', { class: 'empty' }, 'Reading the connections...'),
      h('p', { class: 'dlg-note' }, 'Each server has a Connect connection (Servers) and, once its GPUs were read, a GPU reader of its own. Closing a GPU reader is harmless; '
        + 'disconnecting stops what runs on that server from here. Open connections keep working without your ssh agent; new ones need it.'),
      last && !cs.length ? h('p', { class: 'empty' }, 'No ssh connection is open.') : '',
      cs.length ? h('ol', { class: 'q-list' }, ...cs.map(row)) : ''));
  }

  function open() {
    if (!dlg) {
      dlg = h('dialog', { id: 'sshdlg', class: 'wide sshdlg', 'aria-labelledby': 'ssh-title' });
      dlg.addEventListener('close', () => { clearInterval(timer); timer = null; });
      document.body.append(dlg);
    }
    last = null; err = '';
    dlg.showModal();
    paint();
    refresh();
    clearInterval(timer);
    timer = setInterval(refresh, 5000);
  }

  $('#sshconns').addEventListener('click', open);
})();
