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

import core
import gpus

SCRIPT = ("ids=$(docker ps -q --no-trunc 2>/dev/null); echo '@@INSPECT'; "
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
    compose project comes from. (text, how)"""
    uid = str(user or "").split(":")[0]
    if uid.isdigit() and uid != "0":
        return users.get(uid, uid), "its user"
    folder = labels.get("devcontainer.local_folder") or labels.get("com.docker.compose.project.working_dir") or ""
    m = re.search(r"/(?:home|isilon|users?|data/projects)/([A-Za-z][\w.-]*)", folder)
    if m:
        return m.group(1), f"its folder {folder}"
    if uid and not uid.isdigit():
        return uid, "its user (in the container)"
    return "", "unknown (runs as root)"


def parse(text, prefix):
    """[{id, name, type, image, owner, owner_how, started, age_s, xp, devices, ports, status}] from SCRIPT's output."""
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
        owner, how = _owner(conf.get("User"), labels, users)
        ports = sorted({f"{b.get('HostPort')}→{p}" for p, bs in ((c.get("NetworkSettings") or {}).get("Ports") or {}).items()
                        for b in bs or [] if b.get("HostPort")})
        devices = next((v for k, v in env.items() if k.startswith(prefix) and k.upper().endswith("DEVICES")), "") \
            if kind == "xp" else ""
        out.append({"id": (c.get("Id") or "")[:12], "name": name, "type": kind, "image": image, "owner": owner,
                    "owner_how": how, "started": (state.get("StartedAt") or "")[:19].replace("T", " "),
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
    places = [{"server": here or "This machine", "here": True, "target": None}] + \
             [{"server": s["name"], "here": False, "target": s} for s in servers if s["name"] != here]

    def ask(p):
        try:
            if p["target"] is None:
                r = subprocess.run(["bash", "-c", SCRIPT], capture_output=True, text=True, timeout=30, check=False)
                text = r.stdout
            else:
                text = gpus.ssh(p["target"], SCRIPT, timeout=30)
            if "@@INSPECT" not in text:
                raise ValueError("docker did not answer")
            return {"server": p["server"], "here": p["here"], "ok": True, "error": "", "containers": parse(text, prefix)}
        except (ValueError, OSError, subprocess.TimeoutExpired) as err:
            return {"server": p["server"], "here": p["here"], "ok": False, "error": str(err), "containers": []}
    with ThreadPoolExecutor(max_workers=8) as pool:
        out = list(pool.map(ask, places))
    return {"servers": out, "types": list(TYPES), "when": datetime.now().strftime("%H:%M:%S")}
