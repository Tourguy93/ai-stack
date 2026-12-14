#!/usr/bin/env python3
"""ai-stack runner: validates the wiring, plans a run and executes module steps.

Deterministic parts (validation, planning, script steps, schema checks, committing
outputs to the store) happen here. Tool and judgement steps are handed back to the
agent as a JSON action; the agent performs them and calls `done`.

Usage:
  runner.py validate
  runner.py plan <target-instance>
  runner.py next <target-instance>         -> prints the next action as JSON
  runner.py done <instance> <step>         -> marks an agent step as finished
  runner.py fail <instance> <step> <why>   -> records a failed agent step

Common options: --config DIR --modules DIR --store DIR --schemas DIR --run ID
"""
import argparse, datetime as dt, glob, json, os, re, shutil, subprocess, sys
import yaml, jsonschema

TZ = dt.timezone(dt.timedelta(hours=1))  # Europe/Brussels winter time; PoC simplification


def now():
    return dt.datetime.now(TZ)


def load_yaml(p):
    with open(p) as f:
        return yaml.safe_load(f)


def die(msg, code=2):
    print(json.dumps({"action": "error", "message": msg}, indent=2))
    sys.exit(code)


# ---------------------------------------------------------------- loading
class Stack:
    def __init__(self, a):
        self.a = a
        self.wiring = load_yaml(os.path.join(a.config, "wiring.yaml"))
        self.mods = {}
        for path in glob.glob(os.path.join(a.modules, "*", "module.yaml")):
            m = load_yaml(path)
            m["_dir"] = os.path.dirname(path)
            self.mods[m["name"]] = m
        self.inst = self.wiring["instances"]

    def module_of(self, iid):
        spec = self.inst[iid]["module"]
        name, _, ver = spec.partition("@")
        m = self.mods.get(name)
        if not m:
            raise KeyError(f"{iid}: module {name} not found")
        if ver and not str(m["version"]).startswith(ver):
            raise KeyError(f"{iid}: wiring pins {name}@{ver} but {m['version']} is installed")
        return m

    def config_of(self, iid):
        p = self.inst[iid].get("config")
        if not p:
            return {}
        return load_yaml(os.path.join(self.a.config, p)) or {}


# ---------------------------------------------------------------- validation
def validate(st):
    errs, writers, edges = [], {}, []
    for iid, I in st.inst.items():
        try:
            m = st.module_of(iid)
        except KeyError as e:
            errs.append(str(e)); continue
        for port, schema in (m.get("outputs") or {}).items():
            b = (I.get("out") or {}).get(port)
            if not b:
                errs.append(f"{iid}.{port} (output) is not bound"); continue
            writers.setdefault(b, []).append((iid, port, schema))
        req = (m.get("config_schema") or {}).get("required", [])
        cfg = st.config_of(iid)
        for k in req:
            if k not in cfg:
                errs.append(f"{iid}: config is missing required key '{k}'")
    for b, ws in writers.items():
        if len(ws) > 1:
            errs.append(f"two writers for {b}: " + ", ".join(w[0] for w in ws))
    for iid, I in st.inst.items():
        try:
            m = st.module_of(iid)
        except KeyError:
            continue
        for port, schema in (m.get("inputs") or {}).items():
            b = (I.get("in") or {}).get(port)
            if b is None:
                errs.append(f"{iid}.{port} is not bound"); continue
            want = schema.rstrip("[]")
            for x in (b if isinstance(b, list) else [b]):
                if x.startswith("src:"):
                    if not want.startswith("external:"):
                        errs.append(f"{iid}.{port} wants {want} but {x} is an external source")
                    continue
                ws = writers.get(x)
                if not ws:
                    errs.append(f"{iid}.{port} reads {x}, which nothing writes"); continue
                w = ws[0]
                if w[2] != want:
                    errs.append(f"{iid}.{port} wants {want} but {w[0]}.{w[1]} gives {w[2]}")
                edges.append((w[0], iid))
    return errs, edges


def upstream(target, edges):
    need, todo = {target}, [target]
    while todo:
        t = todo.pop()
        for a, b in edges:
            if b == t and a not in need:
                need.add(a); todo.append(a)
    order, done = [], set()
    def visit(n):
        if n in done: return
        for a, b in edges:
            if b == n and a in need: visit(a)
        done.add(n); order.append(n)
    for n in sorted(need): visit(n)
    return order


# ---------------------------------------------------------------- store helpers
def latest(store, binding):
    files = sorted(glob.glob(os.path.join(store, binding, "*.json")))
    return files[-1] if files else None


def age_ok(path, fresh_for):
    if not path or not fresh_for:
        return False
    with open(path) as f:
        meta = json.load(f).get("meta", {})
    if meta.get("status") == "failed":
        return False
    gen = dt.datetime.fromisoformat(meta["generated"])
    num, unit = int(fresh_for[:-1]), fresh_for[-1]
    span = dt.timedelta(hours=num) if unit == "h" else dt.timedelta(days=num)
    return now() - gen < span


def is_fresh(st, iid):
    I, m = st.inst[iid], st.module_of(iid)
    outs = [(I.get("out") or {}).get(p) for p in (m.get("outputs") or {})]
    outs = [o for o in outs if o and not o.startswith("page:")]
    return bool(outs) and all(age_ok(latest(st.a.store, o), I.get("fresh_for")) for o in outs)


def schema_validate(st, schema_name, doc):
    name, ver = schema_name.split("/")
    path = os.path.join(st.a.schemas, name, f"{ver}.json")
    with open(path) as f:
        sch = json.load(f)
    jsonschema.validate(doc.get("records"), sch)


# ---------------------------------------------------------------- run state
def run_dir(st):
    d = os.path.join(st.a.store, "runs", st.a.run)
    os.makedirs(d, exist_ok=True)
    return d


def progress(st):
    p = os.path.join(run_dir(st), "progress.json")
    if os.path.exists(p):
        with open(p) as f:
            return json.load(f)
    return {"run": st.a.run, "started": now().isoformat(), "instances": {}}


def save_progress(st, pr):
    with open(os.path.join(run_dir(st), "progress.json"), "w") as f:
        json.dump(pr, f, indent=2)


def work_dir(st, iid):
    return os.path.join(st.a.store, "work", st.a.run, iid)


def prepare(st, iid):
    """Copy bound inputs, config and private state into the instance's work dir."""
    I, m = st.inst[iid], st.module_of(iid)
    w = work_dir(st, iid)
    for sub in ("in", "work", "out", "state"):
        os.makedirs(os.path.join(w, sub), exist_ok=True)
    for port, b in (I.get("in") or {}).items():
        if isinstance(b, list):
            os.makedirs(os.path.join(w, "in", port), exist_ok=True)
            for i, x in enumerate(b):
                src = latest(st.a.store, x)
                if src:
                    shutil.copy(src, os.path.join(w, "in", port, f"{i:02d}.json"))
        elif not b.startswith("src:"):
            src = latest(st.a.store, b)
            if src:
                shutil.copy(src, os.path.join(w, "in", f"{port}.json"))
    with open(os.path.join(w, "config.json"), "w") as f:
        json.dump(st.config_of(iid), f, indent=2)
    for base, p in latest_state(st, iid).items():
        shutil.copy(p, os.path.join(w, "state", base))
    return w


def latest_state(st, iid):
    """State is append-only: every update is a new file <name>--<stamp>.json.
    The newest file per name wins; an undated legacy <name>.json counts as oldest."""
    best = {}
    for p in glob.glob(os.path.join(st.a.store, "state", iid, "*.json")):
        fn = os.path.basename(p)
        stem, _, stamp = fn[:-5].partition("--")
        base = stem + ".json"
        if base not in best or stamp > best[base][0]:
            best[base] = (stamp, p)
    return {b: p for b, (s, p) in best.items()}


def commit(st, iid, pr):
    """Validate every output port against its schema and write it to the store."""
    I, m = st.inst[iid], st.module_of(iid)
    w = work_dir(st, iid)
    stamp = now().strftime("%Y-%m-%dT%H%M") + "-" + st.a.run
    written = []
    for port, schema in (m.get("outputs") or {}).items():
        src = os.path.join(w, "out", f"{port}.json")
        if not os.path.exists(src):
            return f"output port '{port}' was not produced"
        with open(src) as f:
            doc = json.load(f)
        try:
            schema_validate(st, schema, doc)
        except jsonschema.ValidationError as e:
            return f"output '{port}' fails {schema}: {e.message}"
        doc["meta"] = {"schema": schema, "instance": iid, "module": f"{m['name']}@{m['version']}",
                       "run": st.a.run, "generated": now().isoformat(), "status": "ok"}
        dest_dir = os.path.join(st.a.store, I["out"][port])
        if I["out"][port].startswith("page:"):
            continue
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, f"{stamp}.json")
        with open(dest, "w") as f:
            json.dump(doc, f, indent=2, ensure_ascii=False)
        written.append(os.path.relpath(dest, st.a.store))
    # state: append-only. A changed state file becomes a new dated file; nothing is overwritten.
    sdir = os.path.join(st.a.store, "state", iid)
    before = latest_state(st, iid)
    for p in glob.glob(os.path.join(w, "state", "*.json")):
        base = os.path.basename(p)
        old = before.get(base)
        if old and open(old, "rb").read() == open(p, "rb").read():
            continue
        os.makedirs(sdir, exist_ok=True)
        dest = os.path.join(sdir, f"{base[:-5]}--{stamp}.json")
        shutil.copy(p, dest)
        written.append(os.path.relpath(dest, st.a.store))
    pr["instances"][iid]["written"] = written
    return None


def run_script(st, iid, step):
    m = st.module_of(iid)
    w = work_dir(st, iid)
    cmd = [sys.executable, "-I", os.path.join(m["_dir"], step["run"]), "--work", w,
           "--date", os.environ.get("RUN_DATE", now().date().isoformat())]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    return r.returncode, (r.stdout + r.stderr)[-2000:]


# ---------------------------------------------------------------- commands
def cmd_next(st, target):
    errs, edges = validate(st)
    if errs:
        die("wiring invalid: " + "; ".join(errs))
    pr = progress(st)
    for iid in upstream(target, edges):
        rec = pr["instances"].setdefault(iid, {"status": "pending", "steps": {}})
        if rec["status"] in ("done", "reused", "failed"):
            continue
        if rec["status"] == "pending":
            if iid != target and is_fresh(st, iid):
                rec["status"] = "reused"; save_progress(st, pr); continue
            prepare(st, iid)
            rec["status"] = "running"
        m = st.module_of(iid)
        for step in m["steps"]:
            s = rec["steps"].setdefault(step["id"], {"status": "pending"})
            if s["status"] == "done":
                continue
            if step["kind"] == "script":
                code, out = run_script(st, iid, step)
                s["attempts"] = s.get("attempts", 0) + 1
                if code == 0:
                    s["status"] = "done"; save_progress(st, pr); continue
                s["status"] = "failed"; s["error"] = out
                rec["status"] = "failed"; save_progress(st, pr)
                print(json.dumps({"action": "repair", "instance": iid, "module": m["name"],
                                  "module_dir": m["_dir"], "step": step["id"], "script": step["run"],
                                  "work": work_dir(st, iid), "error": out,
                                  "allowed_paths": ["scripts/", "templates/"],
                                  "hint": "Run the maintainer skill in repair mode on a branch; "
                                          "after a fix, `reset` this instance and call `next` again."}, indent=2))
                return
            # tool, judgement or human: hand to the agent
            s["status"] = "waiting"; save_progress(st, pr)
            act = {"action": step["kind"], "instance": iid, "module": m["name"], "step": step["id"],
                   "does": step["does"], "work": work_dir(st, iid),
                   "reads": step.get("reads", []), "writes": step.get("writes", []),
                   "config": st.config_of(iid), "params": st.inst[iid].get("params", {})}
            for key in ("instructions", "rubric"):
                if step.get(key):
                    act[key] = os.path.join(m["_dir"], step[key])
            print(json.dumps(act, indent=2, ensure_ascii=False))
            return
        err = commit(st, iid, pr)
        if err:
            rec["status"] = "failed"; rec["error"] = err; save_progress(st, pr)
            print(json.dumps({"action": "repair", "instance": iid, "module": m["name"],
                              "module_dir": m["_dir"], "step": "commit", "error": err}, indent=2))
            return
        rec["status"] = "done"; rec["finished"] = now().isoformat(); save_progress(st, pr)
    pr["finished"] = now().isoformat(); save_progress(st, pr)
    summary = {k: v["status"] for k, v in pr["instances"].items()}
    print(json.dumps({"action": "complete", "run": st.a.run, "instances": summary}, indent=2))


def cmd_done(st, iid, step, failed=None):
    pr = progress(st)
    s = pr["instances"][iid]["steps"][step]
    if failed:
        s["status"] = "failed"; s["error"] = failed; pr["instances"][iid]["status"] = "failed"
    else:
        m = st.module_of(iid)
        spec = next(x for x in m["steps"] if x["id"] == step)
        missing = [p for p in spec.get("writes", []) if not os.path.exists(os.path.join(work_dir(st, iid), p))]
        if missing:
            die(f"step {iid}.{step} claims done but did not write: {missing}")
        s["status"] = "done"
    save_progress(st, pr)
    print(json.dumps({"ok": True, "instance": iid, "step": step, "status": s["status"]}))


def cmd_reset(st, iid):
    pr = progress(st)
    pr["instances"].pop(iid, None)
    save_progress(st, pr)
    print(json.dumps({"ok": True, "reset": iid}))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--modules", required=True)
    ap.add_argument("--store", required=True)
    ap.add_argument("--schemas", required=True)
    ap.add_argument("--run", default=now().strftime("r%Y%m%d%H%M"))
    ap.add_argument("cmd")
    ap.add_argument("args", nargs="*")
    a = ap.parse_args()
    st = Stack(a)
    if a.cmd == "validate":
        errs, edges = validate(st)
        print(json.dumps({"valid": not errs, "errors": errs, "bindings": len(edges)}, indent=2))
        sys.exit(1 if errs else 0)
    if a.cmd == "plan":
        errs, edges = validate(st)
        if errs: die("; ".join(errs))
        order = upstream(a.args[0], edges)
        print(json.dumps([{"instance": i, "fresh": is_fresh(st, i)} for i in order], indent=2))
        return
    if a.cmd == "next": return cmd_next(st, a.args[0])
    if a.cmd == "done": return cmd_done(st, a.args[0], a.args[1])
    if a.cmd == "fail": return cmd_done(st, a.args[0], a.args[1], failed=" ".join(a.args[2:]))
    if a.cmd == "reset": return cmd_reset(st, a.args[0])
    die(f"unknown command {a.cmd}")


if __name__ == "__main__":
    main()
