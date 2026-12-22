"""Lend your ssh agent to the launcher's container: listen on a unix socket in a folder the container sees (on a disk
shared with the host, e.g. /data) and connect each client to the agent's socket (in this machine's /tmp, which the
container does not see). Started and stopped by start.sh.

    agent_relay.py LISTEN_SOCKET AGENT_SOCKET

The listening socket is created with mode 600, in a folder start.sh makes with mode 700. Runs until killed.

When the agent stops answering (the VS Code window it came from was closed: VS Code gives each window its own
/tmp/vscode-ssh-auth-<id>.sock; or the ssh -A session: /tmp/ssh-<id>/agent.<pid>), the other agents of those kinds are
tried, newest first, and the first one that answers is used from then on. start.sh agent points it at a given one.

Every STATUS_S seconds (and when it changes agent) it writes LISTEN_SOCKET.json, for the launcher's SSH Connections
dialog: the machine it runs on, the agent it uses, and every agent of those kinds that answers, with its keys (type,
SHA256 fingerprint, comment) and where it comes from (a VS Code window; an ssh -A session and the address it came
from). Only the keys' public part is read.
"""
import base64
import glob
import hashlib
import json
import os
import socket
import struct
import sys
import threading
import time


def _pipe(src, dst):
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        for s in (src, dst):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


class Agent:
    """The agent's socket: the one given, else (when its agent does not answer) another one of the same kind. A socket
    can accept connections with no agent behind it (VS Code keeps the socket of a closed window): an agent answers
    "list your keys" (SSH_AGENTC_REQUEST_IDENTITIES, 11) with the list (SSH_AGENT_IDENTITIES_ANSWER, 12)."""
    CHECK_S = 30                                            # an agent that answered is trusted that long

    # the agents a relay may fall back on: VS Code's (one per window) and OpenSSH's forwarded ones (ssh -A: one per
    # session), of this user (the others' cannot be opened)
    PATTERNS = ("/tmp/vscode-ssh-auth-*.sock", "/tmp/ssh-*/agent.*")

    def __init__(self, path):
        self.path, self.checked, self.changed = path, 0.0, False

    @staticmethod
    def _answers(path):
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(3)
        try:
            s.connect(path)
            s.sendall(struct.pack(">IB", 1, 11))
            head = s.recv(5)
            return len(head) == 5 and head[4] == 12
        except OSError:
            return False
        finally:
            s.close()

    def _open(self, path):
        s = socket.socket(socket.AF_UNIX)
        try:
            s.connect(path)
        except OSError:
            s.close()
            return None
        return s

    def connect(self):
        """A connection to an agent that answers (the current one when it does), or None."""
        if time.time() - self.checked < self.CHECK_S or self._answers(self.path):
            self.checked = time.time()
            return self._open(self.path)
        others = [p for pat in self.PATTERNS for p in glob.glob(pat) if p != self.path]
        others.sort(key=lambda p: os.stat(p).st_mtime if os.path.exists(p) else 0, reverse=True)
        for p in others[:400]:
            if self._answers(p):
                self.changed = True
                print(f"agent_relay: the agent of {self.path} does not answer: using {p}", file=sys.stderr, flush=True)
                self.path, self.checked = p, time.time()
                return self._open(p)
        return None


STATUS_S = 20


def _keys(path):
    """[{type, fingerprint, comment}] of the agent at `path` (its answer to "list your keys"), or None."""
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(3)
    try:
        s.connect(path)
        s.sendall(struct.pack(">IB", 1, 11))
        data = b""
        while len(data) < 4 or len(data) < 4 + struct.unpack(">I", data[:4])[0]:
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
    except OSError:
        return None
    finally:
        s.close()
    if len(data) < 9 or data[4] != 12:
        return None
    out, i, n = [], 9, struct.unpack(">I", data[5:9])[0]

    def string(at):
        size = struct.unpack(">I", data[at:at + 4])[0]
        return data[at + 4:at + 4 + size], at + 4 + size
    try:
        for _ in range(n):
            blob, i = string(i)
            comment, i = string(i)
            kind = blob[4:4 + struct.unpack(">I", blob[:4])[0]]          # the blob starts with the key type
            fp = base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
            out.append({"type": kind.decode(errors="replace"), "fingerprint": f"SHA256:{fp}",
                        "comment": comment.decode(errors="replace")})
    except (struct.error, IndexError):
        pass
    return out


def _tcp_peers(pid):
    """[{local, remote}] of the established TCP connections of process `pid` (an ssh -A session: `remote` is where it
    came from; an ssh client: the server)."""
    inodes = set()
    try:
        for fd in os.listdir(f"/proc/{pid}/fd"):
            link = os.readlink(f"/proc/{pid}/fd/{fd}")
            if link.startswith("socket:["):
                inodes.add(link[8:-1])
    except OSError:
        return []

    def addr(hexa):
        ip, port = hexa.split(":")
        raw = bytes.fromhex(ip)
        if len(raw) == 4:
            text = socket.inet_ntop(socket.AF_INET, raw[::-1])
        else:
            text = socket.inet_ntop(socket.AF_INET6, b"".join(raw[k:k + 4][::-1] for k in range(0, 16, 4)))
            text = text[7:] if text.startswith("::ffff:") else text
        return f"{text}:{int(port, 16)}"
    out = []
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            lines = open(table, encoding="ascii").read().splitlines()[1:]
        except OSError:
            continue
        for ln in lines:
            f = ln.split()
            if len(f) > 9 and f[9] in inodes and f[3] == "01":          # established
                out.append({"local": addr(f[1]), "remote": addr(f[2])})
    return out


def _origin(path):
    if os.path.basename(path).startswith("vscode-ssh-auth-"):
        return {"kind": "vscode", "text": "lent by VS Code through its remote connection to this machine"}
    pid = path.rsplit(".", 1)[-1]
    peers = _tcp_peers(pid) if pid.isdigit() else []
    return {"kind": "ssh", "pid": int(pid) if pid.isdigit() else None, "peers": peers,
            "text": f"lent by an ssh -A login (sshd pid {pid})" + (f" from {peers[0]['remote']}" if peers else "")}


def write_status(listen, agent, started):
    """LISTEN_SOCKET.json: what the launcher's SSH Connections dialog shows of the agents."""
    seen = []
    paths = [p for pat in Agent.PATTERNS for p in glob.glob(pat)]
    paths.sort(key=lambda p: os.stat(p).st_mtime if os.path.exists(p) else 0, reverse=True)
    real = set()
    for p in dict.fromkeys([agent.path] + paths[:400]):
        if os.path.realpath(p) in real:                     # a link to an agent already listed
            continue
        keys = _keys(p)
        if keys is None and p != agent.path:
            continue
        real.add(os.path.realpath(p))
        try:
            since = time.strftime("%Y-%m-%d %H:%M", time.localtime(os.lstat(p).st_mtime))
        except OSError:
            since = ""
        seen.append({"path": p, "real": os.path.realpath(p), "answers": keys is not None, "keys": keys or [],
                     "since": since, "used": p == agent.path, **_origin(p)})
    out = {"host": socket.gethostname(), "container": os.path.exists("/.dockerenv"), "pid": os.getpid(),
           "started": started, "listen": listen, "agent": agent.path,
           "updated": time.strftime("%Y-%m-%d %H:%M:%S"), "every_s": STATUS_S, "agents": seen}
    tmp = f"{listen}.json.tmp"
    old = os.umask(0o177)
    try:
        with open(tmp, "w", encoding="utf8") as f:
            json.dump(out, f, indent=1)
        os.replace(tmp, f"{listen}.json")
    except OSError:
        pass
    finally:
        os.umask(old)


def _status_loop(listen, agent, started):
    while True:
        try:
            write_status(listen, agent, started)
        except Exception as err:  # pylint: disable=broad-except  # never stops the relay
            print(f"agent_relay: status: {type(err).__name__}: {err}", file=sys.stderr, flush=True)
        for _ in range(STATUS_S * 2):
            if agent.changed:
                agent.changed = False
                break
            time.sleep(0.5)


def main(argv):
    """Entry point.

    Args:
        argv: the listening socket and the agent's socket.

    Returns:
        The exit code (2 for a bad command line; otherwise it runs until killed).
    """
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    path, agent = argv[0], Agent(argv[1])
    if os.path.exists(path):
        os.unlink(path)
    listener = socket.socket(socket.AF_UNIX)
    old = os.umask(0o177)
    try:
        listener.bind(path)
    finally:
        os.umask(old)
    listener.listen(16)
    threading.Thread(target=_status_loop, args=(path, agent, time.strftime("%Y-%m-%d %H:%M")), daemon=True).start()
    while True:
        client, _ = listener.accept()
        upstream = agent.connect()
        if upstream is None:                                # no agent answers: the client sees it fail
            client.close()
            continue
        threading.Thread(target=_pipe, args=(client, upstream), daemon=True).start()
        threading.Thread(target=_pipe, args=(upstream, client), daemon=True).start()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
