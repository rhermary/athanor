"""Queue of experiments, launched one after the other, each when enough GPUs are free: on this machine, or on another
server (an item queued with "Run on" set to it: remote_launch.py). Each server has its own line: the first waiting
item of one server does not hold up the items of another. The GPUs of another server are read over ssh.

An item is frozen when it is queued: its script is rendered then, from the selection of that moment (options, command
loop, edited values), so later edits of the XP do not change it. Only the devices variable (the one ending in DEVICES,
e.g. APP_SETTINGS__DEVICES) is left open and set when the item starts:
    auto    any N free GPUs (N: the number of GPUs the value asked for when queued: [1, 3] -> 2, 2 -> 2)
    fixed   exactly the GPUs of the value, when they are all free
A GPU is free when nvidia-smi shows no process on it and less than FREE_MIB used. A GPU just given to an item stays
taken for RESERVE_S seconds (the container needs some time before its process appears).

The queue is kept next to the settings (.queue.json) and checked every POLL_S seconds by a thread of the app, and at
once when it changes. Items run in order: the first waiting item blocks the ones after it. A manual item is never
started by the queue (and blocks nothing): it waits for "Start now", which can also be given the devices to use.
"""
import getpass
import json
import os
import re
import subprocess
import threading
import time
import uuid
from datetime import datetime

import core
import gpus
import marks
import remote
import remote_launch

POLL_S = 20
RESERVE_S = 300
FREE_MIB = 512
TOKEN = "XPQUEUEDEVICES0TOKEN"                               # stands for the devices value in the frozen script
LAUNCH_WAIT_S = 30

_LOCK = threading.RLock()
_WAKE = threading.Event()
_STARTED = False
_ACTIVE = set()                                  # ids of the items this run of the launcher is launching (threads)


def _path():
    return core.state_path(".queue.json")


def _load():
    try:
        data = json.loads(_path().read_text())
    except (OSError, ValueError):
        data = {}
    out = {"paused": False, "items": list(data.get("items") or []), "note": data.get("note", ""),
           "paused_lines": list(data.get("paused_lines") or []), "line_notes": dict(data.get("line_notes") or {})}
    if data.get("paused"):                          # the pause of the whole queue, from before: each line paused
        out["paused_lines"] = sorted(set(out["paused_lines"]) | {"", *(it.get("server") or "" for it in out["items"])})
    return out


def line_of(item, local):
    """The line (machine) an item waits in: "" for this machine (also when queued for the server the launcher runs
    on), else the server's name."""
    return _machine(item.get("server"), local) or ""


def _save(data):
    tmp = _path().with_name(_path().name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    os.replace(tmp, _path())


def devices_var(cfg, table):
    """Name of the devices variable of a selection (env_prefix ... DEVICES), or None."""
    prefix = cfg["project"]["env_prefix"]
    return next((n for n in table if n.startswith(prefix) and n.upper().endswith("DEVICES")), None)


def parse_devices(value):
    """(GPU indices or None, how many GPUs): "[1, 3]" -> ([1, 3], 2); "2" -> (None, 2); "auto" -> (None, 1)."""
    text = str(value or "").strip()
    if text.startswith("["):
        idx = [int(x) for x in re.findall(r"\d+", text)]
        return idx, max(1, len(idx))
    if re.fullmatch(r"\d+", text):
        return None, max(1, int(text))
    return None, 1


def _summary(cfg, sel):
    xp = core.xp_of(cfg, sel["xp"])
    def shown(c, b):
        if isinstance(c, list):
            return c[0] if len(c) == 1 else f"{len(c)} values: " + ", ".join(c)
        return c or (b["rows"][0]["name"] if b["rows"] else "")
    return [{"block": b["label"], "option": shown(sel.get("blocks", {}).get(b["id"]), b)} for b in xp["blocks"] if len(b["rows"]) > 1]


def _var_in(script, name, value):
    """Whether the script sets variable `name` to `value`, written as core.render writes it: a shell variable, a -e of
    the container, or a variable of the loop."""
    v = core.dq(str(value))
    return any(form in script for form in (f'{name}="{v}"', f'-e "{name}={v}"', core.outer_escape(f'{name}="{v}"')))


def blocks_from_script(cfg, xp_name, script):
    """The option of each block (of several options) that a launch script was written with, found back from the
    values of its variables: the option all of whose variables the script sets (the one setting most of them when
    several do; an option without variables when no other one matches). A list block, or one no option matches, is
    left out. {block id: option name}."""
    try:
        xp = core.xp_of(cfg, xp_name)
    except (ValueError, KeyError):
        return {}
    out = {}
    for b in xp["blocks"]:
        if len(b["rows"]) < 2 or b.get("kind") == "list":
            continue
        full = [r for r in b["rows"] if (r.get("vars") or {}) and all(_var_in(script, k, v) for k, v in r["vars"].items())]
        full.sort(key=lambda r: len(r["vars"]), reverse=True)
        bare = [r for r in b["rows"] if not r.get("vars")]
        if full and (len(full) == 1 or len(full[0]["vars"]) > len(full[1]["vars"])):
            out[b["id"]] = full[0]["name"]
        elif not full and len(bare) == 1:
            out[b["id"]] = bare[0]["name"]
    return out


def _fill_options(cfg, item):
    """A requeued item made from a script: its options found back (blocks_from_script), for the queue and the marks."""
    blocks = blocks_from_script(cfg, item["xp"], item.get("script", ""))
    xp = core.xp_of(cfg, item["xp"])
    item["blocks"] = blocks
    item["options"] = [{"block": b["label"], "option": blocks.get(b["id"], "?")} for b in xp["blocks"]
                       if len(b["rows"]) > 1]


def add(cfg, sel, mode="auto", count=None, manual=False, server=None, min_free_gib=None):
    """Queue the selection: render its script now (the devices left open), for this machine or for `server` (its
    name). min_free_gib: start on GPUs with that much memory free (shared with what runs there); None: on free GPUs
    only (no process, under FREE_MIB used). Returns the item."""
    need_mib = _min_free_mib(min_free_gib)
    if server and server == here(cfg):                  # the launcher runs there: no ssh, no copy of the project
        server = None
    sv = remote.server(cfg, server) if server else None
    table, _ = core.collect(cfg, sel)
    if (table.get("DEBUG") or {}).get("value", "0").strip() not in ("", "0"):
        raise ValueError("DEBUG=1 attaches the container to a terminal: queue only runs with DEBUG=0")
    dvar = devices_var(cfg, table)
    value = (table.get(dvar) or {}).get("value", "") if dvar else ""
    fixed, n = parse_devices(value)
    if mode == "fixed" and fixed is None:
        raise ValueError(f"{dvar or 'the devices variable'} is '{value}': give GPU indices ([0, 1]) to keep them fixed")
    if count is not None:
        n = max(1, int(count))
    frozen = dict(sel, values={**(sel.get("values") or {}), **({dvar: TOKEN} if dvar else {})})
    script, _, _ = core.render(cfg, frozen, remote_launch.workdir(sv) if sv else None, remote_launch.logdir(sv) if sv else None)
    item = {"id": uuid.uuid4().hex[:10], "xp": sel["xp"], "options": _summary(cfg, sel),
            "loop": sel.get("loop"), "devices_var": dvar, "mode": mode if dvar else "none",
            "count": n if mode == "auto" else len(fixed or []), "fixed": fixed if mode == "fixed" else None,
            "queued_value": value, "script": script, "status": "waiting", "manual": bool(manual),
            "min_free_mib": need_mib if dvar else None,
            "server": server or None,                           # checked above (remote.server)
            "config": (table.get(cfg["project"]["config_var"]) or {}).get("value", "").strip(),
            "image": remote_launch.image_of(table),
            "blocks": sel.get("blocks") or {},                  # what it runs: its cells of the Results (marks.py)
            "created": datetime.now().isoformat(timespec="seconds")}
    with _LOCK:
        data = _load()
        data["items"].append(item)
        _save(data)
    _WAKE.set()
    return item


_HERE = [0.0, None]                              # (time, name of the server the launcher runs on): asked every minute


def here(cfg):
    """The server of the settings the launcher runs on (gpus.identify: its host name or address), or None."""
    if time.time() - _HERE[0] > 60:
        try:
            _HERE[:] = [time.time(), gpus.identify(core.active_servers(cfg))["server"]]
        except Exception:  # pylint: disable=broad-except  # unknown: the servers stay servers
            _HERE[:] = [time.time(), None]
    return _HERE[1]


def _machine(server, local):
    """The machine an item runs on: None for this one (no server, or the server the launcher runs on)."""
    return None if (server or None) in (None, local) else server


CONTAINER = re.compile(r"\b[0-9a-f]{64}\b")          # docker start prints the full id of the job's container
_RUNNING = {}                                    # machine (None: this one) -> (time, {container id: job} or None)
RUNNING_S = 15
JOBS_SCRIPT = ('echo "@@UID $(id -u)"; ids=$(docker ps -q --no-trunc 2>/dev/null); '
               "[ -n \"$ids\" ] && docker inspect --format '@@C {{.Id}} {{.Config.User}} {{json .Config.Env}}' $ids; exit 0")


def _running(server):
    """Your containers running on this machine (server None) or on `server` (over its Connect connection), asked at
    most every RUNNING_S: {container id: {xp, gpus: [indices its devices variable gives it]}}; None when unknown (not
    connected, no docker)."""
    hit = _RUNNING.get(server)
    if hit and time.time() - hit[0] < RUNNING_S:
        return hit[1]
    jobs = None
    try:
        cfg = core.load()
        if server is None:
            argv = ["bash", "-c", JOBS_SCRIPT]
        else:
            sv = remote.server(cfg, server)
            argv = remote.ssh_argv(sv, JOBS_SCRIPT) if remote.connected(sv) else None
        r = subprocess.run(argv, capture_output=True, text=True, timeout=20, check=False,
                           stdin=subprocess.DEVNULL) if argv else None
        if r is not None and r.returncode == 0 and "@@UID " in r.stdout:
            jobs, uid, prefix = {}, None, cfg["project"]["env_prefix"]
            for ln in r.stdout.splitlines():
                if ln.startswith("@@UID "):
                    uid = ln.split()[1]
                elif ln.startswith("@@C "):
                    parts = ln.split(" ", 3)
                    if len(parts) < 4 or parts[2].split(":")[0] != uid:
                        continue
                    try:
                        env = dict(e.split("=", 1) for e in json.loads(parts[3]) or [] if "=" in e)
                    except ValueError:
                        env = {}
                    dev = next((v for k, v in env.items() if k.startswith(prefix) and k.upper().endswith("DEVICES")), "")
                    idx, _ = parse_devices(dev)
                    jobs[parts[1]] = {"xp": env.get(f"{prefix}SETTINGS__EXPERIMENT") or parts[1][:12], "gpus": idx or []}
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        jobs = None
    _RUNNING[server] = (time.time(), jobs)
    return jobs


def _holders(machine):
    """GPU index -> [(container id, XP)] of your containers running on `machine` (None: this one) that were given it."""
    out = {}
    for cid, j in (_running(machine) or {}).items():
        for g in j["gpus"]:
            out.setdefault(g, []).append((cid, j["xp"]))
    return out


_PEAK = {}                                       # (machine, GPU) -> (container ids on it, most MiB they used together)


def _peak(machine, i, cids, mine):
    """The most memory your containers on GPU `i` used together since that set of containers last changed (one
    started or ended), `mine` being what they use now: a job between two checkpoints counts with what it used."""
    key = (machine, i)
    if not cids:
        _PEAK.pop(key, None)
        return mine
    old = _PEAK.get(key)
    peak = max(old[1], mine) if old and old[0] == cids else mine
    _PEAK[key] = (cids, peak)
    return peak


HISTORY = ".queue-history.json"                  # container (12) -> the queue item that started it: for Requeue
HISTORY_KEEP = 2000
RUNTIME = ("id", "status", "devices", "gpus", "path", "started", "started_at", "output", "returncode", "action",
           "folder", "container", "created")


def _remember(item):
    """Keep what a started item was (its frozen script and choices), by its container, so that Jobs can queue it
    again."""
    cid = (item.get("container") or "")[:12]
    if not cid:
        return
    path = core.state_path(HISTORY)
    try:
        hist = json.loads(path.read_text())
    except (OSError, ValueError):
        hist = {}
    hist[cid] = {**{k: v for k, v in item.items() if k not in RUNTIME}, "started": item.get("started")}
    hist = dict(list(hist.items())[-HISTORY_KEEP:])
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(hist))
    os.replace(tmp, path)


def history(cid):
    """The queue item that started container `cid` (12 characters), or None."""
    try:
        return json.loads(core.state_path(HISTORY).read_text()).get(cid[:12])
    except (OSError, ValueError):
        return None


def requeue(fields, note=""):
    """Queue again what `fields` describe (a remembered item, or one made from a launch script): a new waiting item at
    the end of the queue. Returns it."""
    item = {**{k: v for k, v in fields.items() if k not in RUNTIME}, "id": uuid.uuid4().hex[:10], "status": "waiting",
            "created": datetime.now().isoformat(timespec="seconds"), "requeued": note or True}
    item.pop("started", None)
    if TOKEN not in item.get("script", "") and item.get("mode") != "none":
        raise ValueError("its script has no devices to set: it cannot be queued again")
    with _LOCK:
        data = _load()
        data["items"].append(item)
        _save(data)
    _WAKE.set()
    return item


def item_from_script(cfg, xp, script, server=None):
    """Fields of a queue item made from a launch script (one written by Launch, or by the queue before it remembered
    its items): its devices value turned back into a choice (as many GPUs as it had, any free ones)."""
    prefix = re.escape(cfg["project"]["env_prefix"])
    m = re.search(rf'(-e\s+"?)({prefix}\w*DEVICES)=([^"\s]*)', script)
    if not m:
        raise ValueError("no devices variable found in its script: it cannot be queued again")
    value = m.group(3)
    _, n = parse_devices(value)
    script = script[:m.start(3)] + TOKEN + script[m.end(3):]
    out = {"xp": xp, "options": [], "loop": None, "devices_var": m.group(2), "mode": "auto", "count": n,
           "fixed": None, "queued_value": value, "script": script, "manual": False, "min_free_mib": None,
           "server": server, "config": "", "image": "", "blocks": {}}
    try:
        _fill_options(cfg, out)
    except (ValueError, KeyError):                     # an XP no longer in the settings: no options shown
        pass
    return out


def _job_runs(it, local):
    """Whether the job of a started item still runs: its container (from the launch output) is running. Unknown
    (no container id, the machine not reachable): for RESERVE_S after the start."""
    cid = it.get("container") or next(iter(CONTAINER.findall(it.get("output") or "")), None)
    ids = _running(_machine(it.get("server"), local)) if cid else None
    if ids is None:
        return time.time() - it.get("started_at", 0) < RESERVE_S
    return cid in ids


def _reserved(items, server, local=None):
    """GPU index -> [(XP, MiB it asked for, or None: the whole GPU)] of the items given it, on `server` (None: this
    machine; `local`: the server this machine is, the same GPUs): an item that asked for some memory holds it as long
    as its job runs; one that took whole GPUs, for RESERVE_S (then its processes show)."""
    now, out = time.time(), {}
    server = _machine(server, local)
    for it in items:
        if _machine(it.get("server"), local) != server or it.get("status") not in ("starting", "started"):
            continue
        if it.get("min_free_mib") and it["status"] == "started" and not _job_runs(it, local):
            continue
        if not it.get("min_free_mib") and now - it.get("started_at", 0) >= RESERVE_S:
            continue
        for g in it.get("gpus") or []:
            out.setdefault(g, []).append((it["xp"], it.get("min_free_mib")))
    return out


def _state(i, name, used, total, busy, reserved, mine=0, held=(), peak=0):
    """A GPU for the queue. free: for an item that wants a whole GPU: no process, under FREE_MIB used, not given to a
    queue item lately, and not given to one of your containers still running (`held`: [(id, XP)], even between two
    steps of its loop). avail_mib: for an item that asks for some free memory: the total, minus what the others use
    (used minus `mine`: your processes), minus the most your containers on it used since they run together (`peak`) or
    what your queued jobs on it asked for when more; 0 when a queue item took it whole lately."""
    res = reserved.get(i, [])
    asked = [m for _, m in res if m]
    why = ("a process runs on it" if busy else f"{int(used)} MiB used" if used >= FREE_MIB
           else f"used by your job {', '.join(x for _, x in held)} (between two steps)" if held
           else f"just given to {', '.join(x for x, _ in res)}" if res else "")
    hold = max(mine, peak, sum(asked))
    avail = 0 if any(m is None for _, m in res) else max(0, int((total or 0) - (used - mine) - hold))
    return {"index": i, "name": name, "free": not why, "why": why, "mem_used": used, "mem_total": total,
            "avail_mib": avail, "mine_mib": mine, "asked_mib": sum(asked), "peak_mib": peak,
            "held_by": [x for _, x in held], "given": [{"xp": x, "mib": m} for x, m in res]}


_REMOTE_GPUS = {}                                # server -> (time, states, note): ssh is asked at most every CACHE_S
CACHE_S = 10


def server_gpu_states(cfg, items, server):
    """As gpu_states, for the GPUs of another server (over ssh); of this machine when the launcher runs on `server`."""
    if server == here(cfg):
        return gpu_states(items, server)
    hit = _REMOTE_GPUS.get(server)
    if hit and time.time() - hit[0] < CACHE_S:
        smi, note = hit[1], hit[2]
    else:
        try:
            smi, note = gpus.state(core.active_servers(cfg), server)["gpus"], ""
        except Exception as err:  # pylint: disable=broad-except  # unreachable, no nvidia-smi
            smi, note = None, f"GPUs of {server} unknown: {err}"
        _REMOTE_GPUS[server] = (time.time(), smi, note)
    if smi is None:
        return None, note
    reserved = _reserved(items, server)
    me = (remote.server(cfg, server).get("user") or getpass.getuser())
    holders = _holders(server)
    out = []
    for g in smi:
        i = int(g["index"])
        mine = sum(p.get("mem") or 0 for p in g.get("processes") or [] if p.get("user") == me)
        held = holders.get(i, [])
        out.append(_state(i, g["name"], g.get("mem_used") or 0, g.get("mem_total"), bool(g.get("processes")), reserved,
                          mine, held, _peak(server, i, frozenset(c for c, _ in held), mine)))
    return out, ""


def gpu_states(items, local=None):
    """([{index, name, free, why, mem_used, mem_total}], note) of this machine's GPUs: nvidia-smi only (fast enough to
    be asked every few seconds). why: a process, memory used, or given to a queued item less than RESERVE_S ago."""
    try:
        smi, apps = gpus._local_gpus(), gpus._local_apps()   # pylint: disable=protected-access
    except Exception as err:  # pylint: disable=broad-except  # no nvidia-smi
        return None, f"GPUs of this machine unknown: {err}"
    if not smi:
        return None, "GPUs of this machine unknown: nvidia-smi is not available"
    with_proc = {a["gpu_uuid"] for a in apps}
    reserved = _reserved(items, None, local)
    holders = _holders(None)
    mine = _mine_local(apps) if reserved or holders else {}
    out = []
    for g in smi:
        i, m = int(g["index"]), mine.get(g["gpu_uuid"], 0)
        held = holders.get(i, [])
        out.append(_state(i, g["name"], gpus._num(g["memory.used"]) or 0,  # pylint: disable=protected-access
                          gpus._num(g["memory.total"]), g["gpu_uuid"] in with_proc, reserved, m,  # pylint: disable=protected-access
                          held, _peak(None, i, frozenset(c for c, _ in held), m)))
    return out, ""


def _mine_local(apps):
    """GPU uuid -> MiB used by your processes on this machine's GPUs (their owners: ps here, else on the docker host,
    cached per process); a process whose owner is unknown counts as someone else's."""
    try:
        me = gpus.identify(core.active_servers(core.load()))
        procs, _, _ = gpus._owners(("local",), [a["pid"] for a in apps], me.get("via"))  # pylint: disable=protected-access
    except Exception:  # pylint: disable=broad-except
        return {}
    out, uid = {}, str(os.getuid())
    for a in apps:
        if (procs.get(a["pid"]) or {}).get("uid") == uid:
            out[a["gpu_uuid"]] = out.get(a["gpu_uuid"], 0) + (gpus._num(a["used_gpu_memory"]) or 0)  # pylint: disable=protected-access
    return out


def usable(g, need_mib=None):
    """Whether GPU state `g` can take an item: free (a whole GPU), or with `need_mib` MiB available."""
    return g["free"] if not need_mib else g["avail_mib"] >= need_mib


def _free_gpus(cfg, items, server=None, need_mib=None):
    """(indices of the GPUs an item can take, or None; note), on this machine or on `server`."""
    states, note = server_gpu_states(cfg, items, server) if server else gpu_states(items, here(cfg))
    return (None, note) if states is None else ([g["index"] for g in states if usable(g, need_mib)], "")


def _record(cfg, item, gpu_list):
    """The item's script with its devices, written into <scripts_dir>/<XP>/ (as the Launch button does); the item
    marked as starting. Returns (script, path)."""
    value = "[" + ", ".join(str(g) for g in gpu_list) + "]" if gpu_list is not None else item.get("queued_value", "")
    script = item["script"].replace(TOKEN, value)
    root = core.project_root(cfg)
    folder = root / core.xp_dir(cfg, item["xp"])
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S") + (f"_{core.slug(item['server'])}" if item.get("server") else "")
    path, n = folder / f"{stamp}_queue.sh", 1
    while path.exists():
        n += 1
        path = folder / f"{stamp}_queue_{n}.sh"
    path.write_text(script)
    path.chmod(0o755)
    item.update(status="starting", devices=value, gpus=gpu_list or [], path=str(path.relative_to(root)),
                started=datetime.now().isoformat(timespec="seconds"), started_at=time.time())
    return script, path


def _launch(cfg, item, gpu_list):
    """Write the item's script with its devices and run it here (as the Launch button does)."""
    _, path = _record(cfg, item, gpu_list)
    proc = subprocess.Popen(["bash", str(path)], cwd=core.project_root(cfg), stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, start_new_session=True)
    try:
        out, _ = proc.communicate(timeout=LAUNCH_WAIT_S)
    except subprocess.TimeoutExpired:
        threading.Thread(target=proc.communicate, daemon=True).start()
        item.update(status="started", output="(still running after the launch wait)")
        marks.record_launch(cfg, {"xp": item["xp"], "blocks": item.get("blocks") or {}}, None, item.get("path", ""))
        return
    item.update(status="started" if proc.returncode == 0 else "failed", returncode=proc.returncode, output=out[-4000:],
                container=next(iter(CONTAINER.findall(out)), None))
    _remember(item)
    if proc.returncode == 0:
        marks.record_launch(cfg, {"xp": item["xp"], "blocks": item.get("blocks") or {}}, None, item.get("path", ""))


def _launch_remote(cfg, item, gpu_list):
    """Write the item's script and launch it on its server, in a thread (copying the project there can take a
    while): the item stays "starting" until the launch is done."""
    script, _ = _record(cfg, item, gpu_list)
    sv = remote.server(cfg, item["server"])
    _ACTIVE.add(item["id"])

    def run():
        try:
            res, folder = remote_launch.launch(cfg, sv, script, item["xp"], item.get("config", ""), item.get("image", ""))
            text = remote_launch.output_of(res)
            upd = {"status": "started" if res["ok"] else "failed", "output": text[-4000:],
                   "action": res["id"], "folder": folder, "container": next(iter(CONTAINER.findall(text)), None)}
            if res["ok"]:
                marks.record_launch(cfg, {"xp": item["xp"], "blocks": item.get("blocks") or {}}, sv["name"], folder)
        except Exception as err:  # pylint: disable=broad-except
            upd = {"status": "failed", "output": f"{type(err).__name__}: {err}"}
        with _LOCK:
            data = _load()
            for it in data["items"]:
                if it["id"] == item["id"]:
                    it.update(upd)
                    _remember(it)
            _save(data)
        _ACTIVE.discard(item["id"])
    threading.Thread(target=run, daemon=True, name=f"queue-{sv['name']}").start()


def _pick(item, free):
    """GPUs to give to the item from `free`, or None when it has to wait."""
    if item["mode"] == "fixed":
        return item["fixed"] if set(item["fixed"]) <= set(free) else None
    return free[:item["count"]] if len(free) >= item["count"] else None


WAIT = object()


def _devices_for(cfg, items, target, forced, devices):
    """(GPUs to start `target` on, or WAIT; note)."""
    where = f"{target['server']}: " if target.get("server") else ""
    if devices is not None and target["mode"] != "none":
        idx, _ = parse_devices(devices)
        if idx is None:
            raise ValueError(f"devices: give GPU indices, e.g. [0, 1] (got '{devices}')")
        return idx, ""
    if target["mode"] == "none":
        return None, ""
    need_mib = target.get("min_free_mib")
    free, note = _free_gpus(cfg, items, target.get("server"), need_mib)
    if free is None:
        if not forced:
            return WAIT, note
        return (target["fixed"] if target["mode"] == "fixed" else None), note
    gpu_list = _pick(target, free)
    if gpu_list is None and not forced:
        mem = f" with {need_mib / 1024:g} GiB free" if need_mib else ""
        need = (f"{target['fixed']}{mem}" if target["mode"] == "fixed"
                else f"{target['count']} {'GPU(s)' + mem if need_mib else 'free GPU(s)'}")
        return WAIT, f"{where}waiting for {need}; free now: {free or 'none'}"
    if gpu_list is None:                                     # started by hand: the free ones, else what was queued
        gpu_list = free[:target["count"]] if target["mode"] == "auto" and free else (target["fixed"] or None)
    return gpu_list, ""


def _interrupted(items):
    """Items left "starting" by a launch this run of the launcher is not doing (it restarted during the launch): failed,
    so that they can be retried or removed."""
    for it in items:
        if it["status"] == "starting" and it["id"] not in _ACTIVE and time.time() - it.get("started_at", 0) > 60:
            it.update(status="failed", output=(it.get("output") or "") + "\n(the launch was interrupted: the launcher "
                      "restarted before it ended. Look in Jobs whether the job runs before Retry.)")


def step(force_id=None, devices=None):
    """Start the first waiting (not manual) item of each server if its GPUs are free; or the item `force_id`, now,
    with `devices` ("[0, 1]") when given. Returns the queue."""
    cfg = core.load()
    with _LOCK:
        data = _load()
        _interrupted(data["items"])
        waiting = [it for it in data["items"] if it["status"] == "waiting" and (force_id or not it.get("manual"))]
        if force_id:
            targets = [it for it in waiting if it["id"] == force_id][:1]
        elif data["paused"]:
            targets = []
        else:
            seen, targets, local = set(data["paused_lines"]), [], here(cfg)
            for it in waiting:                               # the first of each machine's line (this one: also
                key = line_of(it, local)                     # the items queued for the server it is), not paused
                if key not in seen:
                    seen.add(key)
                    targets.append(it)
        line_notes = {}
        if not targets:
            data["note"] = "paused" if data["paused"] and waiting else ""
            data["line_notes"] = line_notes
            _save(data)
            return data
        notes, refused = [], None
        local = here(cfg)
        for target in targets:
            key = line_of(target, local)
            try:
                gone = target.get("server") and not remote.connected(remote.server(cfg, target["server"]))
            except ValueError as err:                        # a server no longer in the settings
                target.update(status="failed", output=str(err))
                continue
            if gone:
                why = f"{target['server']}: not connected (Connect in Servers): its items wait"
                notes.append(why)                            # waits: started when the connection is back
                line_notes[key] = why
                refused = why if force_id else refused
                continue
            gpu_list, note = _devices_for(cfg, data["items"], target, bool(force_id), devices)
            if note:
                notes.append(note)
                line_notes[key] = note
            if gpu_list is WAIT:
                continue
            try:
                if target.get("server"):
                    _launch_remote(cfg, target, gpu_list)
                else:
                    _launch(cfg, target, gpu_list)
            except Exception as err:  # pylint: disable=broad-except
                target.update(status="failed", output=f"{type(err).__name__}: {err}")
        data["note"] = " · ".join(notes)
        data["line_notes"] = line_notes
        _save(data)
    if refused:
        raise ValueError(refused)
    return data


def _min_free_mib(gib):
    """MiB from a number of GiB (None or empty: None, free GPUs only)."""
    if gib in (None, ""):
        return None
    try:
        need = float(gib)
    except (TypeError, ValueError):
        need = 0
    if not need > 0:
        raise ValueError("minimum free memory: a number of GiB above 0, or empty for free GPUs only")
    return int(need * 1024)


def act(action, item_id=None, devices=None, value=None):
    """remove | up | down | retry | start (now, `devices` optional) | manual | auto | min_free (`value`: GiB, empty for
    free GPUs only) | gpus (`value`: "2" any two free GPUs, "[0, 2]" exactly those) for an item; pause | resume (every
    line) | pause_line | resume_line (`value`: the line, "" this machine) | clear (finished items; of the line `value`
    when given) for the queue."""
    with _LOCK:
        data = _load()
        items = data["items"]
        i = next((k for k, it in enumerate(items) if it["id"] == item_id), None)
        cfg = core.load()
        local = here(cfg)
        if action in ("pause", "resume"):                   # every line: this machine, each server, those with items
            every = {"", *(line_of({"server": sv["name"]}, local) for sv in core.active_servers(cfg)),
                     *(line_of(it, local) for it in items)}
            data["paused_lines"] = sorted(every) if action == "pause" else []
        elif action in ("pause_line", "resume_line"):       # value: the line ("" this machine, else a server)
            lines = set(data["paused_lines"]) - {str(value or "")}
            data["paused_lines"] = sorted(lines | ({str(value or "")} if action == "pause_line" else set()))
        elif action == "clear":                             # value: a line, else every line
            data["items"] = [it for it in items if it["status"] in ("waiting", "starting")
                             or (value is not None and line_of(it, local) != str(value))]
        elif i is None:
            raise ValueError("no such item in the queue")
        elif action == "remove":
            if items[i]["status"] == "starting":
                raise ValueError("this item is starting: wait a few seconds")
            items.pop(i)
        elif action in ("up", "down"):                   # past the started items, to the next waiting one of its line
            order = [k for k, it in enumerate(items) if it["status"] == "waiting"
                     and line_of(it, local) == line_of(items[i], local)]
            if i in order:
                p = order.index(i) + (-1 if action == "up" else 1)
                if 0 <= p < len(order):
                    j = order[p]
                    items[i], items[j] = items[j], items[i]
        elif action in ("manual", "auto"):
            items[i]["manual"] = action == "manual"
        elif action == "min_free":
            if items[i]["status"] != "waiting" or items[i]["mode"] == "none":
                raise ValueError("only a waiting item with a devices variable can change its memory")
            items[i]["min_free_mib"] = _min_free_mib(value)
        elif action == "gpus":                              # value: "2" (any 2 free GPUs) or "[0, 2]" (exactly)
            if items[i]["status"] != "waiting" or items[i]["mode"] == "none":
                raise ValueError("only a waiting item with a devices variable can change its GPUs")
            text = str(value or "").strip()
            if not re.fullmatch(r"\d+|\[\s*\d+(\s*,\s*\d+)*\s*\]", text) or text in ("0",):
                raise ValueError("GPUs: a number (any that many free GPUs, e.g. 2) or a list (exactly those, e.g. [0, 2])")
            idx, n = parse_devices(text)
            items[i].update(mode="fixed" if idx is not None else "auto", fixed=sorted(set(idx)) if idx else None,
                            count=len(set(idx)) if idx else n)
        elif action == "retry":
            items[i].update(status="waiting", output="", devices=None, gpus=[], path=None)
        elif action != "start":
            raise ValueError(f"unknown action '{action}'")
        _save(data)
    if action == "start":
        return step(force_id=item_id, devices=devices)
    _WAKE.set()
    return _load()


def _backfill(data):
    """Requeued items made before their options were found back: found now (once)."""
    cfg = core.load()
    with _LOCK:
        fresh = _load()
        for it in fresh["items"]:
            if it.get("requeued") and not it.get("options"):
                try:
                    _fill_options(cfg, it)
                except (ValueError, KeyError):
                    it["options"] = [{"block": "XP", "option": "not in the settings"}]
        _save(fresh)
    data["items"] = fresh["items"]


def view(with_gpus=False):
    """The queue for the page (scripts left out), with the GPUs of this machine when asked."""
    data = _load()
    if any(it.get("requeued") and not it.get("options") for it in data["items"]):
        _backfill(data)
    cfg = core.load()
    local = here(cfg)
    out = {"paused": data["paused"], "note": data["note"], "poll_s": POLL_S, "reserve_s": RESERVE_S, "here": local,
           "paused_lines": data["paused_lines"], "line_notes": data["line_notes"],
           "items": [{**{k: v for k, v in it.items() if k != "script"}, "line": line_of(it, local)} for it in data["items"]]}
    if with_gpus:
        out["gpus"], out["gpus_note"] = gpu_states(data["items"], local)
        out["server_gpus"] = {}
        for name in dict.fromkeys(line_of(it, local) for it in data["items"] if line_of(it, local) and it["status"] == "waiting"):
            states, note = server_gpu_states(cfg, data["items"], name)
            out["server_gpus"][name] = {"gpus": states, "note": note}
    return out


def start_thread():
    """Check the queue every POLL_S seconds (and when it changes), for as long as the app runs."""
    global _STARTED  # pylint: disable=global-statement
    if _STARTED:
        return
    _STARTED = True

    def loop():
        while True:
            _WAKE.wait(POLL_S)
            _WAKE.clear()
            try:
                step()
            except Exception:  # pylint: disable=broad-except  # e.g. settings being edited: try again later
                pass
    threading.Thread(target=loop, daemon=True, name="xp-queue").start()
