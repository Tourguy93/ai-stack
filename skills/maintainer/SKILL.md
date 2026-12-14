---
name: maintainer
description: Repairs a failed ai-stack module script on a branch, or reviews a module's observations to propose improvements, always proven by fixtures and limited to the module's scripts and templates. Use when the ai-stack runner returns a repair action, or when asked to review an ai-stack module.
---

# ai-stack maintainer

## Repair mode (runner returned `"action": "repair"`)

1. **Classify** the error before touching code:
   - temporary (timeout, HTTP 5xx, connector hiccup) -> retry once, no code change;
   - bad input (an upstream file is malformed) -> report against the upstream instance, no change here;
   - environment (missing package) -> install only if `module.yaml` lists it;
   - drift (the source changed its format, a parser no longer matches) -> repair.
2. **Reproduce**: copy the failing `work` folder into a new fixture case
   `fixtures/<date>-<short-name>/work` and write the output you expect under `expected/`.
   If the input holds personal data, put the case in
   `ai-stack-config/tests/<instance>/` instead, never in the module repository.
3. **Branch** `repair/<module>-<date>` in the module repository.
4. **Fix** only files under `scripts/` and `templates/`. Never change ports, schemas,
   the config format, other modules or the wiring. No new hosts, tools or packages.
5. **Prove**: `python3 tools/test_module.py <module> --schemas schemas [--fixtures <private cases>]`
   must pass on all old cases and the new one.
6. **Release**: bump the patch version in `module.yaml`, add a `## <version>` entry to
   `CHANGELOG.md`, commit as `fix(<module>): <what> [auto-repair]` with the error and
   test result in the body, then `python3 tools/check_change.py --base main --allowed scripts/ templates/ fixtures/ --bump patch`.
   On a remote, open a pull request; CI repeats the checks and auto-merges a passing patch.
   Locally, merge to main and tag `<module>@<version>`, then bump `modules.lock`.
7. **Resume**: `$R reset <instance>` then `$R next <target>`.

After two failed attempts: stop, leave the branch, write `issues/<date>-<instance>.md`
with the error, what was tried and the diff.

## Improve mode (weekly, per module)

Read the instance's `state/<instance>/observations.json` and recent run logs.
Route each finding: environment fact -> state (automatic); repeated identical judgement
-> propose a config rule or a script (owner approves); faster method with identical
output -> patch (fixtures identical, metric better); different output -> minor version
proposal; design change -> issue. At most two proposals per module per week; skip ideas
listed as rejected in state.
