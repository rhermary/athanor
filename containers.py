"""The containers running on each server (Containers, under GPUs in the side panel): every user's, with their type.

Types: database (Postgres and the like, e.g. launcher-db, a devcontainer's db), athanor (this launcher and its MLflow
UI: launcher-app-*, launcher-mlflow-ui-*), devcontainer (VS Code dev containers), xp (a job of the project: its
variables carry the project's prefix, or it runs tasks.run), other (anything else).

Read-only: docker inspect of the running containers, here (this machine and the server it is) and on each other
server over ssh, as the GPU view reads them (its own short-lived connection). Nothing of a container's environment
leaves the server except the XP name and the devices of a job.
"""
import json
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import actions
import core
import gpus
import remote

SCRIPT = ('echo "@@ME $(id -u) $(id -un)"; ids=$(docker ps -q --no-trunc 2>/dev/null); echo \'@@INSPECT\'; '
          '[ -n "$ids" ] && docker inspect $ids; echo; echo \'@@PASSWD\'; getent passwd | cut -d: -f1,3; exit 0')
DB_IMAGE = re.compile(r"(^|/)(postgres|postgis|mysql|mariadb|mongo|redis|timescale\w*|pgvector\w*)(:|$)", re.I)
DB_NAME = re.compile(r"(^|[-_])(db|database|postgres|psql)([-_]\d+)?$", re.I)
TYPES = ("database", "athanor", "devcontainer", "xp", "other")


def _age(started):
    try:
        t = datetime.strptime(started[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None
    return max(0, int(datetime.now(timezone.utc).timestamp() - t.timestamp()))


def _kind(name, image, labels, env_keys, cmd, prefix):
    if "launcher.db" in labels or DB_IMAGE.search(image) or DB_NAME.search(name):
        return "database"
    if name.startswith("launcher-"):
        return "athanor"
    if any(k.startswith(("devcontainer.", "dev.containers.")) for k in labels) or "devcontainer" in name \
            or image.startswith("vsc-"):
        return "devcontainer"
    if any(k.startswith(prefix) for k in env_keys) or "tasks.run" in cmd:
        return "xp"
    return "other"


def _owner(user, labels, users):
    """Who the container is for: its user (a UID named on the server), else the home folder its devcontainer or
    compose project comes from. (text, how, uid or "")"""
    uid = str(user or "").split(":")[0]
    if uid.isdigit() and uid != "0":
        return users.get(uid, uid), "its user", uid
    folder = labels.get("devcontainer.local_folder") or labels.get("com.docker.compose.project.working_dir") or ""
    m = re.search(r"/(?:home|isilon|users?|data/projects)/([A-Za-z][\w.-]*)", folder)
    if m:
        return m.group(1), f"its folder {folder}", ""
    if uid and not uid.isdigit():
        return uid, "its user (in the container)", ""
    return "", "unknown (runs as root)", ""


def parse(text, prefix, me_names=()):
    """[{id, name, type, image, owner, owner_how, mine, started, age_s, xp, devices, ports, status}] from SCRIPT's
    output. mine: its user is yours (the UID ssh runs as there), or its owner is one of your names there (`me_names`,
    and the one `id -un` gives)."""
    me = re.search(r"@@ME (\d+) (\S+)", text)
    my_uid, names = (me.group(1), {me.group(2), *me_names}) if me else ("", set(me_names))
    body, _, passwd = text.partition("@@PASSWD")
    raw = body.split("@@INSPECT", 1)[-1].strip()
    try:
        items = json.loads(raw) if raw else []
    except ValueError:
        items = []
    users = {}
    for ln in passwd.splitlines():
        if ":" in ln:
            n, u = ln.strip().rsplit(":", 1)
            users.setdefault(u, n)
    out = []
    for c in items:
        conf, state = c.get("Config") or {}, c.get("State") or {}
        name = (c.get("Name") or "").lstrip("/")
        labels = conf.get("Labels") or {}
        env = dict(e.split("=", 1) for e in conf.get("Env") or [] if "=" in e)
        cmd = " ".join(conf.get("Cmd") or [])
        image = conf.get("Image") or ""
        kind = _kind(name, image, labels, env.keys(), cmd, prefix)
        owner, how, uid = _owner(conf.get("User"), labels, users)
        mine = (uid and uid == my_uid) or (not uid and owner in names)
        if uid and uid == my_uid and me_names:
            owner = next(iter(me_names))                  # your name on the server (not the launcher's container's)
        ports = sorted({f"{b.get('HostPort')}→{p}" for p, bs in ((c.get("NetworkSettings") or {}).get("Ports") or {}).items()
                        for b in bs or [] if b.get("HostPort")})
        devices = next((v for k, v in env.items() if k.startswith(prefix) and k.upper().endswith("DEVICES")), "") \
            if kind == "xp" else ""
        out.append({"id": (c.get("Id") or "")[:12], "name": name, "type": kind, "image": image, "owner": owner,
                    "owner_how": how, "mine": bool(mine), "started": (state.get("StartedAt") or "")[:19].replace("T", " "),
                    "age_s": _age(state.get("StartedAt")), "status": state.get("Status") or "",
                    "xp": (env.get(f"{prefix}SETTINGS__EXPERIMENT") or "") if kind == "xp" else "",
                    "devices": devices, "ports": ports,
                    "compose": labels.get("com.docker.compose.project") or ""})
    order = {t: i for i, t in enumerate(TYPES)}
    return sorted(out, key=lambda x: (order[x["type"]], x["name"]))


def listing(cfg):
    """{servers: [{server, here, ok, error, containers}], when}: this machine (and the server it is) read here, each
    other server over ssh, in parallel."""
    prefix = cfg["project"]["env_prefix"]
    servers = core.active_servers(cfg)
    me = gpus.identify(servers)
    here = me.get("server")
    here_sv = next((s for s in servers if s["name"] == here), None)
    places = [{"server": here or "This machine", "here": True, "target": None, "me": (here_sv or {}).get("user")}] + \
             [{"server": s["name"], "here": False, "target": s, "me": s.get("user")} for s in servers if s["name"] != here]

    def ask(p):
        try:
            if p["target"] is None:
                r = subprocess.run(["bash", "-c", SCRIPT], capture_output=True, text=True, timeout=30, check=False)
                text = r.stdout
            else:
                text = gpus.ssh(p["target"], SCRIPT, timeout=30)
            if "@@INSPECT" not in text:
                raise ValueError("docker did not answer")
            return {"server": p["server"], "here": p["here"], "ok": True, "error": "",
                    "containers": parse(text, prefix, [p["me"]] if p["me"] else [])}
        except (ValueError, OSError, subprocess.TimeoutExpired) as err:
            return {"server": p["server"], "here": p["here"], "ok": False, "error": str(err), "containers": []}
    with ThreadPoolExecutor(max_workers=8) as pool:
        out = list(pool.map(ask, places))
    return {"servers": out, "types": list(TYPES), "when": datetime.now().strftime("%H:%M:%S")}


def stop_steps(cfg, server, cid):
    """(where, steps) stopping container `cid` of `server` (its name as listing gives it): read again first, it must
    be yours and still run. Not the launcher itself (start.sh stop). Over the Connect connection for another server,
    like the Stop of Jobs (logged)."""
    if not re.fullmatch(r"[0-9a-f]{12,64}", str(cid or "")):
        raise ValueError(f"not a container id: '{cid}'")
    place = next((s for s in listing(cfg)["servers"] if s["server"] == server), None)
    if place is None or not place["ok"]:
        raise ValueError(f"{server}: its containers cannot be read now")
    c = next((x for x in place["containers"] if x["id"] == str(cid)[:12]), None)
    if c is None:
        raise ValueError(f"no container {cid} runs on {server} any more")
    if not c["mine"]:
        raise ValueError(f"{c['name']} is not yours ({c['owner'] or 'owner unknown'}): it is not stopped from here")
    if place["here"] and c["name"].startswith("launcher-app-"):
        raise ValueError("that is this launcher: stop it with start.sh stop")
    cmd = f"docker stop --time 30 {c['id']}"
    if place["here"]:
        argv = ["bash", "-c", cmd]
    else:
        sv = remote.server(cfg, server)
        if not remote.connected(sv):
            raise ValueError(f"{server} is not connected: click Connect in Servers first")
        argv = remote.ssh_argv(sv, cmd)
    return server, [actions.step(f"stop the container {c['name']} ({c['type']}, {c['id']}) on {server}", argv, timeout=60)]
