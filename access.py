"""Who may use the launcher: a secret token, and the pages allowed to call it from another address.

The page may be served by the launcher itself or by another site (GitHub Pages): either way it sends the token in the
X-Athanor-Token header of every /api/ request. Without it, anyone who reaches the port (another user of the server, or
any web page open in your browser while an ssh tunnel is up) could launch scripts as you.

    token       a random secret in a file only you can read (<settings folder>/.launcher/token, created at the first
                start; $ATHANOR_TOKEN_FILE to put it elsewhere). Read again when it changes: replacing the file (start.sh
                token --new) takes effect without a restart.
    tickets     what a URL can carry where a header cannot be sent (an <img>, a link opened in a new tab, the MLflow
                frame): `<expiry>.<signature>`, made from the token, valid TICKET_S, accepted only for reading (GET of
                the artifact files) and to open the MLflow UI. They do not reveal the token.
    origins     the other sites allowed to call the API from a browser (CORS): $ATHANOR_ORIGINS (comma separated), else
                the GitHub Pages address of the repository the launcher is checked out from (https://<owner>.github.io).
"""
import hashlib
import hmac
import os
import re
import secrets
import time
from pathlib import Path

HEADER = "X-Athanor-Token"
COOKIE = "athanor_mlflow"
TICKET_S = 12 * 3600
HERE = Path(__file__).resolve().parent

_STATE = {"path": None, "mtime": None, "token": ""}


def configure(config_path):
    """Where the token is: $ATHANOR_TOKEN_FILE, else .launcher/token next to the settings. Created when missing."""
    path = Path(os.environ.get("ATHANOR_TOKEN_FILE") or Path(config_path).resolve().parent / ".launcher" / "token")
    _STATE["path"] = path
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        ignore = path.parent / ".gitignore"                 # the settings may be in the project's git: never the token
        if not ignore.exists():
            ignore.write_text("*\n")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_urlsafe(32) + "\n")
    return path


def token():
    path = _STATE["path"]
    if path is None:
        raise RuntimeError("access.configure() was not called")
    mtime = path.stat().st_mtime_ns
    if mtime != _STATE["mtime"]:
        _STATE["token"], _STATE["mtime"] = path.read_text().strip(), mtime
    if len(_STATE["token"]) < 16:
        raise RuntimeError(f"the token in {path} is too short (16 characters at least)")
    return _STATE["token"]


def check_token(value):
    return bool(value) and hmac.compare_digest(str(value).encode(), token().encode())


def _sign(expiry):
    return hmac.new(token().encode(), f"ticket:{expiry}".encode(), hashlib.sha256).hexdigest()[:32]


def new_ticket():
    expiry = int(time.time()) + TICKET_S
    return {"ticket": f"{expiry}.{_sign(expiry)}", "expires": expiry}


def check_ticket(value):
    m = re.fullmatch(r"(\d{1,12})\.([0-9a-f]{32})", str(value or ""))
    return bool(m) and int(m.group(1)) > time.time() and hmac.compare_digest(m.group(2), _sign(int(m.group(1))))


def pages_origin():
    """https://<owner>.github.io for the GitHub repository in .git/config, else ''."""
    url = _git_remote()
    m = re.search(r"github\.com[:/]([A-Za-z0-9-]+)/", url)
    return f"https://{m.group(1).lower()}.github.io" if m else ""


def origins():
    extra = [o.strip().rstrip("/") for o in os.environ.get("ATHANOR_ORIGINS", "").split(",") if o.strip()]
    return set(extra) if extra else {o for o in [pages_origin()] if o}


def _git_dir():
    git = HERE / ".git"
    if git.is_file():                                       # a worktree or a submodule: "gitdir: <path>"
        git = (HERE / git.read_text().split(":", 1)[1].strip()).resolve()
    return git


def _git_remote():
    try:
        text = (_git_dir() / "config").read_text()
    except OSError:
        return ""
    m = re.search(r'\[remote "origin"\][^\[]*?url\s*=\s*(\S+)', text)
    return m.group(1) if m else ""


def commit():
    """The commit the launcher's code is at (read from .git, no git command needed), else ''."""
    git = _git_dir()
    try:
        head = (git / "HEAD").read_text().strip()
        if not head.startswith("ref:"):
            return head
        ref = head.split(None, 1)[1]
        if (git / ref).exists():
            return (git / ref).read_text().strip()
        for line in (git / "packed-refs").read_text().splitlines():
            if line.endswith(" " + ref):
                return line.split()[0]
    except OSError:
        pass
    return ""
