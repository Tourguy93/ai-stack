#!/usr/bin/env python3
"""Check that a change stays inside its limits before it may auto-merge.

  check_change.py --base <git ref> --allowed scripts/ templates/ --bump patch

Fails when files outside the allowed paths changed (module.yaml and CHANGELOG.md
are always allowed, for the version bump and its line), when the version in
module.yaml did not rise by exactly the allowed level, or when CHANGELOG.md has
no entry for the new version.
"""
import argparse, subprocess, sys
import yaml


def git(*a):
    return subprocess.run(["git", *a], capture_output=True, text=True, check=True).stdout


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    ap.add_argument("--allowed", nargs="+", required=True)
    ap.add_argument("--bump", choices=["patch", "minor", "major"], default="patch")
    a = ap.parse_args()
    changed = [f for f in git("diff", "--name-only", a.base, "HEAD").split() if f]
    always = {"module.yaml", "CHANGELOG.md"}
    outside = [f for f in changed if f not in always and not any(f.startswith(p) for p in a.allowed)]
    old = yaml.safe_load(git("show", f"{a.base}:module.yaml"))
    new = yaml.safe_load(open("module.yaml"))
    o = [int(x) for x in str(old["version"]).split(".")]
    n = [int(x) for x in str(new["version"]).split(".")]
    want = {"patch": [o[0], o[1], o[2] + 1], "minor": [o[0], o[1] + 1, 0], "major": [o[0] + 1, 0, 0]}[a.bump]
    errs = []
    if outside:
        errs.append("changed outside allowed paths: " + ", ".join(outside))
    if n != want:
        errs.append(f"version {old['version']} -> {new['version']}, expected {'.'.join(map(str, want))}")
    for k in ("inputs", "outputs", "config_schema"):
        if old.get(k) != new.get(k):
            errs.append(f"module.yaml '{k}' changed: that is a design change, not a {a.bump}")
    if f"## {new['version']}" not in open("CHANGELOG.md").read():
        errs.append(f"CHANGELOG.md has no '## {new['version']}' entry")
    for e in errs:
        print("FAIL", e)
    if not errs:
        print(f"OK  {len(changed)} files, {old['version']} -> {new['version']}, all inside {a.allowed}")
    sys.exit(1 if errs else 0)


if __name__ == "__main__":
    main()
