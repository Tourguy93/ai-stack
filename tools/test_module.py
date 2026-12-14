#!/usr/bin/env python3
"""Run a module's fixtures: every script step, in order, on a copy of each fixture.

A fixture is fixtures/<case>/ with:
  work/      the instance work dir as it stands before the first script step
             (in/, work/, state/, config.json; tool-step outputs already present)
  expected/  files the scripts must produce, compared as JSON (records only)
Exit code 0 = all cases pass. Used by the shared CI workflow and by the maintainer.
"""
import argparse, glob, json, os, shutil, subprocess, sys, tempfile
import yaml, jsonschema


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("module_dir")
    ap.add_argument("--schemas", required=True)
    ap.add_argument("--fixtures", help="extra fixture dir (private cases from the config repo)")
    a = ap.parse_args()
    m = yaml.safe_load(open(os.path.join(a.module_dir, "module.yaml")))
    scripts = [s for s in m["steps"] if s["kind"] == "script"]
    roots = [os.path.join(a.module_dir, "fixtures")] + ([a.fixtures] if a.fixtures else [])
    cases = sorted(c for r in roots for c in glob.glob(os.path.join(r, "*")) if os.path.isdir(c))
    if not cases:
        print("no fixtures"); sys.exit(1)
    fails = 0
    for case in cases:
        tmp = tempfile.mkdtemp()
        w = os.path.join(tmp, "work")
        shutil.copytree(os.path.join(case, "work"), w)
        for sub in ("in", "work", "out", "state"):
            os.makedirs(os.path.join(w, sub), exist_ok=True)
        date = open(os.path.join(case, "date")).read().strip() if os.path.exists(os.path.join(case, "date")) else "2026-12-15"
        msg = "ok"
        for s in scripts:
            r = subprocess.run([sys.executable, "-I", os.path.join(a.module_dir, s["run"]), "--work", w, "--date", date],
                               capture_output=True, text=True)
            if r.returncode:
                msg = f"step {s['id']} failed: {(r.stdout + r.stderr).strip()[-400:]}"; break
        if msg == "ok":
            for port, schema in (m.get("outputs") or {}).items():
                p = os.path.join(w, "out", f"{port}.json")
                if not os.path.exists(p):
                    msg = f"port {port} not produced"; break
                name, ver = schema.split("/")
                try:
                    jsonschema.validate(json.load(open(p))["records"],
                                        json.load(open(os.path.join(a.schemas, name, f"{ver}.json"))))
                except jsonschema.ValidationError as e:
                    msg = f"port {port} fails {schema}: {e.message}"; break
        if msg == "ok":
            for exp in glob.glob(os.path.join(case, "expected", "**", "*.json"), recursive=True):
                rel = os.path.relpath(exp, os.path.join(case, "expected"))
                got = os.path.join(w, rel)
                if not os.path.exists(got):
                    msg = f"expected {rel} missing"; break
                e, g = json.load(open(exp)), json.load(open(got))
                rec = lambda x: x.get("records", x) if isinstance(x, dict) else x
                if rec(e) != rec(g):
                    msg = f"{rel} differs from expected"; break
        print(f"{'PASS' if msg == 'ok' else 'FAIL'}  {os.path.basename(case)}  {msg if msg != 'ok' else ''}")
        fails += msg != "ok"
        shutil.rmtree(tmp)
    print(f"{len(cases) - fails}/{len(cases)} fixtures passed")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
