"""The ssh connections the launcher has open, for the SSH Connections dialog (the button under GPUs).

Three kinds, read from this machine's (the launcher's container's) ssh processes:
- Connect: the shared connection to a server (remote.py, opened by Connect in Servers). Every command to that server
  goes through it, and so do the database tunnels of the Sync tab and of the Results / MLflow tabs. It closes by
  itself after 4 h without any command using it.
- GPU reader: the connection gpus.py keeps to read a server's GPUs (the GPU view, and the queue before it launches an
  item there). It is separate from Connect: it closes after 5 min unused and opens again at the next read, which needs
  your ssh agent.
- Command: an ssh process running now (a sync copy, a launch, a read...), over one of the connections above.

Closing one goes through actions.py (logged) like the other commands: ssh -O exit for a connection, kill -TERM for a
command. Closing a Connect connection is the Disconnect of the Servers view (app.py runs it).
"""
import os
import re
import json
import shlex
import socket
import subprocess
import tempfile
import time
from pathlib import Path

import actions
import agent_relay
import core
import gpus
import remote
import sources

GPU_DIR = Path(tempfile.gettempdir())                     # gpus.py: ControlPath=<tmp>/xp-launcher-ssh-%C
GPU_PREFIX = "xp-launcher-ssh-"
CLK = os.sysconf("SC_CLK_TCK")
EFFECT = {
    "connect": "Disconnects the server, as Disconnect in Servers: the commands running over it stop, its database "
               "tunnels close, and nothing more is sent there (the queue's items for it wait) until you Connect again, "
               "which needs your ssh agent.",
    "gpu": "Harmless: it only reads the GPUs. The next read opens it again if your ssh agent answers; otherwise the "
           "server's GPUs show as unknown and the queue's items for it wait.",
    "command": "Stops this command: the step running it fails (a copy left half done is redone by the next sync).",
    "other": "A connection in the launcher's folder that matches no server of the settings (one removed since?). "
             "Closing it stops it.",
}


def _uptime():
    return float(Path("/proc/uptime").read_text().split()[0])


def _procs():
    """[{pid, start, age (s), argv, title}] of this user's ssh processes."""
    out, up, uid = [], _uptime(), os.getuid()
    for d in Path("/proc").iterdir():
        if not d.name.isdigit():
            continue
        try:
            if d.stat().st_uid != uid:
                continue
            raw = (d / "cmdline").read_bytes()
            stat = (d / "stat").read_text()
        except OSError:
            continue
        argv = [a.decode(errors="replace") for a in raw.rstrip(b"\0").split(b"\0")] if raw else []
        if not argv or not (Path(argv[0]).name == "ssh" or argv[0].startswith("ssh: ")):
            continue
        start = int(stat.rsplit(")", 1)[1].split()[19])         # field 22: start time, in clock ticks after boot
        out.append({"pid": int(d.name), "start": start, "age": max(0, int(up - start / CLK)), "argv": argv,
                    "title": " ".join(argv)})
    return out


def _hash(sv):
    """The %C of a server (what both control paths end with): ssh -G works it out, nothing is sent."""
    r = subprocess.run(["ssh", "-G", "-o", "ControlPath=%C", *remote._target(sv)],  # pylint: disable=protected-access
                       capture_output=True, text=True, timeout=10, check=False, stdin=subprocess.DEVNULL)
    m = re.search(r"^controlpath (\S+)$", r.stdout, re.M)
    return m.group(1) if m else None


def _master_pid(path, sv):
    if not path.exists():
        return None
    r = subprocess.run(["ssh", "-o", f"ControlPath={path}", "-O", "check", *remote._target(sv)],  # pylint: disable=protected-access
                       capture_output=True, text=True, timeout=10, check=False, stdin=subprocess.DEVNULL)
    m = re.search(r"pid=(\d+)", r.stderr + r.stdout)
    return int(m.group(1)) if r.returncode == 0 and m else None


def _unix_alive(path):
    with socket.socket(socket.AF_UNIX) as c:
        c.settimeout(2)
        try:
            c.connect(str(path))
        except OSError:
            return False
    return True


def _tunnels(sv):
    """The database tunnels open on the server's Connect connection: [text]."""
    out = []
    for which, what in (("sync", "the synchronised database"), ("own", "its own database")):
        folder = remote.CTL_DIR / f"pg-{core.slug(sv['name'])}-{which}"
        for s in folder.glob(".s.PGSQL.*") if folder.is_dir() else []:
            if _unix_alive(s):
                out.append(f"Sync tab: tunnel to {what} ({s})")
    st = sources._STATE                                       # pylint: disable=protected-access
    if st["which"] != "local" and st["server"] == sv["name"] and st["port"] and sources._alive(st["port"]):  # pylint: disable=protected-access
        out.append(f"Results / MLflow tabs: tunnel to {sources._what(st['which'], sv['name'])} (127.0.0.1:{st['port']})")  # pylint: disable=protected-access
    return out


def _agent():
    sock = os.environ.get("SSH_AUTH_SOCK")
    if not sock:
        return {"ok": False, "text": "no ssh agent given to the launcher (SSH_AUTH_SOCK is not set)"}
    try:
        r = subprocess.run(["ssh-add", "-l"], capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired) as err:
        return {"ok": False, "text": f"ssh-add: {err}"}
    if r.returncode == 0:
        n = len([ln for ln in r.stdout.splitlines() if ln.strip()])
        return {"ok": True, "text": f"your ssh agent answers ({n} key{'s' if n != 1 else ''}): new connections can open"}
    if r.returncode == 1:
        return {"ok": False, "text": "your ssh agent answers but has no key: new connections cannot open"}
    return {"ok": False, "text": "your ssh agent does not answer (VS Code / ssh session closed?): new connections "
                                 "cannot open; the open ones keep working"}


def _relay():
    """What the agent relay (agent_relay.py, started by start.sh) says of the agents it can reach: its status file next
    to the socket it lends (SSH_AUTH_SOCK + .json), or None. `stale`: not written for a while (the relay stopped, or
    it is older than its status file: start.sh agent restarts it)."""
    sock = os.environ.get("SSH_AUTH_SOCK")
    if not sock:
        return None
    try:
        st = json.loads(Path(sock + ".json").read_text())
        age = time.time() - Path(sock + ".json").stat().st_mtime
    except (OSError, ValueError):
        return {"missing": True, "listen": sock}
    return {**st, "stale": age > 3 * (st.get("every_s") or 20) + 10, "age_s": int(age)}


def _where(cfg):
    """Where the launcher's ssh runs: this container (or machine) and the server it is on."""
    me = gpus.identify(core.active_servers(cfg))
    return {"hostname": socket.gethostname(), "container": os.path.exists("/.dockerenv"), "server": me.get("server"),
            "host": me.get("hostname"), "connect_dir": str(remote.CTL_DIR), "gpu_dir": str(GPU_DIR)}


def _ident(p):
    return f"{p['pid']}:{p['start']}"


def view(cfg):
    """{agent, relay, where, connections: [{id, kind, server, pid, age, path, tcp: [{local, remote}], title,
    uses: [text], effect}]}."""
    procs = _procs()
    by_pid = {p["pid"]: p for p in procs}
    used, out = set(), []
    servers = [s for s in cfg["servers"] if s.get("name") and s.get("host")]
    for sv in servers:
        h = _hash(sv)
        if not h:
            continue
        for kind, path in (("connect", remote.CTL_DIR / h), ("gpu", GPU_DIR / (GPU_PREFIX + h))):
            pid = _master_pid(path, sv)
            if pid is None:
                continue
            used.add(pid)
            p = by_pid.get(pid)
            out.append({"id": _ident(p) if p else str(pid), "kind": kind, "server": sv["name"], "pid": pid,
                        "age": p["age"] if p else None, "path": str(path), "title": p["title"] if p else "",
                        "uses": _tunnels(sv) if kind == "connect" else [], "effect": EFFECT[kind]})
    for p in procs:
        if p["pid"] in used:
            continue
        a = p["argv"]
        if a[0].startswith("ssh: "):                          # a master not matched to a server of the settings
            path = a[0][5:].replace(" [mux]", "")
            gpu = Path(path).name.startswith(GPU_PREFIX)        # e.g. the docker host, read for this machine's GPUs
            if gpu or path.startswith(str(remote.CTL_DIR)):
                out.append({"id": _ident(p), "kind": "gpu" if gpu else "other", "server": "", "pid": p["pid"],
                            "age": p["age"], "path": path, "title": p["title"], "uses": [],
                            "effect": EFFECT["gpu" if gpu else "other"]})
            continue
        if "-O" in a or "-G" in a:                              # our own checks (ssh -O check, ssh -G)
            continue
        sv = next((s for s in servers if s["host"] in a), None)
        if sv is None and not any(str(remote.CTL_DIR) in x or GPU_PREFIX in x for x in a):
            continue                                            # not the launcher's (e.g. VS Code's own ssh)
        out.append({"id": _ident(p), "kind": "command", "server": sv["name"] if sv else "", "pid": p["pid"],
                    "age": p["age"], "path": "", "title": shlex.join(a), "uses": [], "effect": EFFECT["command"]})
    order = {"connect": 0, "gpu": 1, "command": 2, "other": 3}
    out.sort(key=lambda c: (order[c["kind"]], c["server"], c["pid"]))
    for c in out:
        c["tcp"] = agent_relay._tcp_peers(c["pid"])          # pylint: disable=protected-access
    return {"agent": _agent(), "relay": _relay(), "where": _where(cfg), "connections": out}


def close_steps(cfg, ident):
    """(server name, title, steps) to close the connection or stop the command `ident` (from view(); checked again: it
    must still be the same process). A Connect connection is closed by the app's Disconnect instead."""
    conns = {c["id"]: c for c in view(cfg)["connections"]}
    c = conns.get(str(ident))
    if c is None:
        raise ValueError("that ssh process is gone (or was not one of the launcher's): read the list again")
    if c["kind"] == "connect":
        raise ValueError("a Connect connection is closed with Disconnect")
    where = c["server"] or "?"
    if c["kind"] in ("gpu", "other") and c["path"]:
        sv = remote.server(cfg, c["server"]) if c["server"] else {"host": "x"}
        argv = ["ssh", "-o", f"ControlPath={c['path']}", "-O", "exit",
                *remote._target(sv)]                          # pylint: disable=protected-access
        label = f"close the {'GPU reader' if c['kind'] == 'gpu' else 'ssh'} connection to {where} (pid {c['pid']})"
    else:
        argv = ["kill", "-TERM", str(c["pid"])]
        label = f"stop the ssh command (pid {c['pid']}): {c['title'][:160]}"
    return c["server"] or None, label, [actions.step(label, argv, timeout=15)]
