"""Marks on the cells of the Results table: "a result is coming".

- Launches: every launch made here (Launch, or an item of the queue when it starts; on this machine or a server) is
  recorded with its XP and the option of each of its blocks (.launches.json next to the settings). The dimensions of
  the Results come from the blocks (a dimension's values are the options of its block), so a launch marks the cells
  of the options it ran (each value of a list block looped over).
- Queued: the items of the queue not started yet (waiting, starting), read from the queue itself (.queue.json):
  once started, an item is recorded as a launch.
- By hand: a cell marked (or a launch mark cleared) in the page, per XP and selection (.cell-marks.json). A clear
  hides only the launches (and queue items) made before it: a launch after it marks the cell again.

The page shows a mark on a cell that has no run yet: when the runs are in the database read, the mark is no longer
shown (it is not deleted: the same cell of another database may still miss them).
"""
import itertools
import json
import os
import re
import threading
from datetime import datetime

import core

KEEP = 3000                                     # launches kept (the oldest are dropped)
_LOCK = threading.Lock()


def _path(name):
    return core.state_path(name)


def _read(name, default):
    try:
        return json.loads(_path(name).read_text())
    except (OSError, ValueError):
        return default


def _write(name, data):
    tmp = _path(name).with_name(_path(name).name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    os.replace(tmp, _path(name))


def options_of(cfg, sel):
    """{block id: [option names it runs]}: the option chosen, the values selected in a list block, or all of them
    when its "all" option (a loop over its values) is chosen."""
    xp = core.xp_of(cfg, sel["xp"])
    chosen = sel.get("blocks") or {}
    out = {}
    for b in xp["blocks"]:
        if b.get("kind") == "fixed":
            continue
        values = [r["name"] for r in b["rows"] if not r.get("loop_all")]
        c = chosen.get(b["id"])
        if isinstance(c, list):
            out[b["id"]] = [v for v in c if v in values]
        elif any(r.get("loop_all") and r["name"] == c for r in b["rows"]):
            out[b["id"]] = values                                   # all (N): a loop over every value
        else:
            out[b["id"]] = [c if any(r["name"] == c for r in b["rows"]) else (b["rows"][0]["name"] if b["rows"] else "")]
    return out


def record_launch(cfg, sel, server=None, where=""):
    """Remember a launch: what it will put in the Results (its XP and options)."""
    try:
        rec = {"xp": sel["xp"], "options": options_of(cfg, sel), "server": server or "",
               "when": datetime.now().strftime("%Y-%m-%d %H:%M"), "where": where}
    except (ValueError, KeyError):
        return
    with _LOCK:
        data = _read(".launches.json", [])
        data.append(rec)
        _write(".launches.json", data[-KEEP:])


def _key(xp, selection):
    return f"{xp}\u0000{selection or ''}"


def _compatible(a, b):
    """Two cells that can be the same: equal on the dimensions they both have (one may leave some out)."""
    return all(a[k] == b[k] for k in a.keys() & b.keys())


RUN_ID = re.compile(r"^[0-9a-f]{32}$")


def for_results(cfg, sel, conf, parents=None):
    """{marks: [{cell: {dimension: value}, kind: launch | queued | manual, server, when, where}], cleared: [{cell, when}]} of the
    selection. A launch's cell has every dimension that comes from a block, arranged in the table or not (the page
    compares the dimensions both cells have: a dimension left out of the arrangement matches any value). A dimension
    that does not come from a block (e.g. the adapters of the checkpoint a test loads) is set when the launch loops over
    run ids (a list block whose values are run ids) and `parents` ({run id: {dimension: value}}, results.parent_labels)
    knows them for that run id; else it is left out (any value). A mark on a value left out of the table (Values
    Kept) is dropped. A cleared cell hides the launch and queued marks it covers made before it (a clear saved before
    clears had a time hides them all)."""
    hide = {k: set(v) for k, v in (conf["layout"].get("hide") or {}).items()}
    by_block = [(d["name"], d["block"]) for d in conf["dimensions"] if d.get("block")]
    manual = _read(".cell-marks.json", {}).get(_key(sel["xp"], conf.get("selection")), {})
    shown = lambda cell: not any(v in hide.get(k, ()) for k, v in cell.items())   # noqa: E731
    parents = parents or {}
    try:
        xp_blocks = core.xp_of(cfg, sel["xp"])["blocks"]
    except (ValueError, KeyError):
        xp_blocks = []
    # list blocks whose values are run ids (not dimensions themselves): option name -> run id
    id_blocks = {b["id"]: {(it.get("label") or it["value"]): str(it["value"]) for it in b.get("items") or []}
                 for b in xp_blocks if b.get("kind") == "list" and b["id"] not in {bid for _, bid in by_block}
                 and any(RUN_ID.match(str(it.get("value", ""))) for it in b.get("items") or [])}

    def cells(opts):
        if not by_block:
            return []
        combos = [dict(zip([n for n, _ in by_block], c)) for c in
                  itertools.product(*[[v for v in opts.get(bid) or [] if v not in hide.get(n, ())] for n, bid in by_block])]
        for bid, ids in id_blocks.items():                 # per run id looped over: the values its runs have
            chosen = opts.get(bid)
            if not chosen:
                continue
            # a run id without any run read yet: its values are not known, those dimensions stay open (any value)
            extra = [parents.get(ids.get(name, name)) or {} for name in chosen]
            combos = [{**c, **e} for c in combos for e in extra if shown(e)]
        out, seen = [], set()
        for c in combos:                                   # once each (several run ids can give the same values)
            k = json.dumps(c, sort_keys=True)
            if k not in seen:
                seen.add(k)
                out.append(c)
        return out

    out = []
    for rec in _read(".launches.json", []):
        if rec.get("xp") == sel["xp"]:
            out += [{"cell": c, "kind": "launch", "server": rec.get("server") or "this machine",
                     "when": rec.get("when", ""), "where": rec.get("where", "")} for c in cells(rec.get("options") or {})]
    try:
        queue = json.loads(core.state_path(".queue.json").read_text()).get("items") or []
    except (OSError, ValueError, AttributeError):
        queue = []
    for it in queue:
        if it.get("xp") != sel["xp"] or it.get("status") not in ("waiting", "starting"):
            continue
        try:
            opts = options_of(cfg, {"xp": it["xp"], "blocks": it.get("blocks") or {}})
        except (ValueError, KeyError):
            continue
        out += [{"cell": c, "kind": "queued", "server": it.get("server") or "this machine",
                 "when": (it.get("created") or "")[:16].replace("T", " "), "where": it.get("status")} for c in cells(opts)]
    out += [{"cell": c["cell"], "kind": "manual", "when": c.get("when", "")}
            for c in manual.get("marked", []) if shown(c["cell"])]
    return {"marks": out, "cleared": [_clear(c) for c in manual.get("cleared", [])]}


def _clear(c):
    """A stored clear as {cell, when}: stored before clears had a time, a bare cell (it hides every launch)."""
    return c if isinstance(c.get("cell"), dict) else {"cell": c, "when": "9999"}


def set_mark(sel, selection, cell, on):
    """Mark a cell by hand (on), or clear it (off: its hand marks, and the launch marks it covers). The marks and
    clears of the cell, also made with other dimensions arranged, are replaced."""
    if not isinstance(cell, dict) or not cell:
        raise ValueError("cell: {dimension: value}")
    cell = {str(k): str(v) for k, v in cell.items()}
    key = _key(sel["xp"], selection)
    same = lambda c: _compatible(c, cell)                     # noqa: E731  (a mark made with other dimensions arranged)
    with _LOCK:
        data = _read(".cell-marks.json", {})
        m = data.setdefault(key, {"marked": [], "cleared": []})
        m["marked"] = [c for c in m["marked"] if not same(c["cell"])]
        m["cleared"] = [c for c in m["cleared"] if not same(_clear(c)["cell"])]
        if on:
            m["marked"].append({"cell": cell, "when": datetime.now().strftime("%Y-%m-%d %H:%M")})
        else:
            m["cleared"].append({"cell": cell, "when": datetime.now().strftime("%Y-%m-%d %H:%M")})
        _write(".cell-marks.json", data)
