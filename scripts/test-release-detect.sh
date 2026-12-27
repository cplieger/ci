#!/usr/bin/env bash
# Probe for release.yaml's two-branch state machine: the extracted detect steps,
# scripts/release-state.sh on fixture histories (pending promotions, numbering, receipts and repair, the dev
# barrier, renumber) with stub gh, curl and docker that refuse any argv they do
# not expect, and the wiring of release.yaml and the caller template.
# CLIFF_BIN=/path/to/git-cliff skips the download.
# shellcheck disable=SC2016 # expected values quote workflow expressions and markdown
set -euo pipefail
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null
export GIT_AUTHOR_NAME=probe GIT_AUTHOR_EMAIL=probe@example.invalid
export GIT_COMMITTER_NAME=probe GIT_COMMITTER_EMAIL=probe@example.invalid
unset GITHUB_TOKEN GH_TOKEN

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# Every job runs beside the ci source, whose gha-log.sh its steps source.
export CI_TOOLS="$ROOT/scripts"
RELEASE_YAML="$ROOT/.github/workflows/release.yaml"
TEMPLATE="$ROOT/.github/workflow-templates/release.yml"
RS="$ROOT/scripts/release-state.sh"
COMPUTE="$ROOT/actions/git-cliff-version/compute.sh"
SURFACE_ACTION="$ROOT/actions/publish-surface/action.yml"
WORK="$(mktemp -d /tmp/release-detect-probe.XXXXXX)"
# go leaves its module cache read-only.
trap 'kill "${RPX:-}" 2>/dev/null || true; chmod -R u+w "$WORK" 2>/dev/null; rm -rf "$WORK"' EXIT

PASS=0
fail() {
  echo "FAIL: $*" >&2
  exit 1
}
chk() { # label actual expected
  if [ "$2" = "$3" ]; then
    PASS=$((PASS + 1))
    echo "ok: $1 -> $2"
  else
    fail "$1: expected '$3', got '$2'"
  fi
}
chk_has() { # label haystack needle
  case "$2" in
    *"$3"*)
      PASS=$((PASS + 1))
      echo "ok: $1"
      ;;
    *) fail "$1: output does not contain '$3'
--- output ---
$2" ;;
  esac
}
chk_lacks() { # label haystack needle
  case "$2" in
    *"$3"*) fail "$1: output contains '$3'
--- output ---
$2" ;;
    *)
      PASS=$((PASS + 1))
      echo "ok: $1"
      ;;
  esac
}

if [ -n "${CLIFF_BIN:-}" ]; then
  CLIFF="$CLIFF_BIN"
else
  CLIFF=$(bash "$ROOT/scripts/install-tool.sh" "$WORK/cliff-bin" git-cliff)
fi
"$CLIFF" --version >/dev/null || fail "git-cliff binary unusable"

# ── Extract the subjects ─────────────────────────────────────────────────────
python3 - "$RELEASE_YAML" "$TEMPLATE" "$WORK" "$SURFACE_ACTION" <<'PY'
import json, os, re, sys, yaml

new, tmpl, out, surface = sys.argv[1:]
jobs = yaml.safe_load(open(new))["jobs"]

def step(js, job, name):
    return next(s for s in js[job]["steps"] if s.get("name") == name)

for name, f in (("Select channel", "channel"), ("Select version", "select")):
    open(f"{out}/{f}.sh", "w").write(step(jobs, "detect", name)["run"])
open(f"{out}/select-env.txt", "w").write(" ".join(sorted(step(jobs, "detect", "Select version")["env"])))
open(f"{out}/channel-env.json", "w").write(json.dumps(step(jobs, "detect", "Select channel").get("env", {})))
vp = step(jobs, "receipts", "Record completion receipts")
open(f"{out}/receipt-step.sh", "w").write(vp["run"])

facts = {}
d = {s.get("name"): s for s in jobs["detect"]["steps"]}
for name in ("Find pending promotions", "Install git-cliff for promotion numbering", "Number pending promotions",
             "Compute version (cliff)", "Read release receipts"):
    facts[f"if:{name}"] = d[name].get("if", "")
facts["cliff-with"] = d["Compute version (cliff)"]["with"]
facts["names"] = [s.get("name") for s in jobs["detect"]["steps"]]
facts["pending-env"] = d["Find pending promotions"].get("env", {})
facts["channel-continue"] = f'{str(d["Select channel"].get("continue-on-error", False)).lower()} {str(jobs["detect"].get("continue-on-error", False)).lower()}'
facts["detect-status-ifs"] = [s.get("name") for s in jobs["detect"]["steps"][facts["names"].index("Select channel") + 1:]
                              if re.search(r"always\(\)|failure\(\)|cancelled\(\)", str(s.get("if", "")))]
for job in ("repair-notes", "repair-assets", "repair-release", "repair-publish", "repair", "resolve", "barrier", "renumber", "renumber-tag", "renumber-ts", "renumber-npm", "renumber-subpackages", "docker", "go", "ts", "subpackage", "go-nested", "verify-publish", "receipts"):
    facts[f"needs:{job}"] = jobs[job].get("needs")
    facts[f"jobif:{job}"] = " ".join(str(jobs[job].get("if", "")).split())
    facts[f"perms:{job}"] = jobs[job].get("permissions")
facts["lanecliff-with"] = step(jobs, "go-nested", "Compute lane version (cliff)")["with"]
facts["renumber-cliff-with"] = step(jobs, "renumber", "Compute lane version (cliff)")["with"]
facts["renumber-ts-cliff-with"] = step(jobs, "renumber-ts", "Compute version (cliff)")["with"]
open(f"{out}/lane-select.sh", "w").write(step(jobs, "go-nested", "Select lane version")["run"])
facts["gn-steps"] = [s.get("name") for s in jobs["go-nested"]["steps"]]
gns = {s.get("name"): s for s in jobs["go-nested"]["steps"]}
rs = jobs.get("resolve", {"steps": []})
facts["resolve-steps"] = [s.get("name") for s in rs["steps"]]
facts["resolve-strategy"] = rs.get("strategy")
rss = {s.get("name"): s for s in rs["steps"]}
gnr = rss.get("Check the lane resolves", {"run": "exit 99"})
open(f"{out}/gn-resolve.sh", "w").write(gnr["run"])
facts["gn-resolve"] = {"id": gnr.get("id", ""), "if": gnr.get("if", ""), "continue": gnr.get("continue-on-error", False),
                       **gnr.get("env", {})}
gnh = rss.get("Record the verdict", {"run": "exit 99"})
open(f"{out}/gn-held.sh", "w").write(gnh["run"])
facts["gn-held"] = {"id": gnh.get("id", ""), "if": gnh.get("if", ""), **gnh.get("env", {})}
gnu = rss.get("Hand the verdict on", {})
facts["gn-held-upload"] = {"if": gnu.get("if", ""), **gnu.get("with", {})}
# Each consumer of a lane's verdict, by job: its three steps' ifs, env and the fetch.
for job, key in (("go-nested", "gn"), ("lane-halves", "lh"), ("renumber-halves", "rh")):
    vs = {s.get("name"): s for s in jobs.get(job, {"steps": []})["steps"]}
    vr = vs.get("Read the lane's verdict", {"run": "exit 99"})
    open(f"{out}/{key}-verdict.sh", "w").write(vr["run"])
    vn = vs.get("Name the lane's verdict", {"run": "exit 99"})
    open(f"{out}/{key}-vname.sh", "w").write(vn["run"])
    facts[f"{key}-verdict"] = {"id": vr.get("id", ""), "if": vr.get("if", ""), "name-if": vn.get("if", ""),
                               "fetch": vs.get("Fetch the lane's verdict", {}).get("with", {}),
                               "fetch-if": vs.get("Fetch the lane's verdict", {}).get("if", ""), **vr.get("env", {})}
facts["gn-publish-ifs"] = {n: gns.get(n, {}).get("if", "") for n in (
    "Check the half's npm versions", "Generate lane release notes", "Tag + GitHub Release (lane)")}
gna = gns.get("API compatibility (gorelease)", {"run": "exit 99"})
open(f"{out}/gn-api.sh", "w").write(gna["run"])
open(f"{out}/go-api.sh", "w").write(step(jobs, "go", "API compatibility (gorelease)")["run"])
facts["gn-api"] = {"if": gna.get("if", ""), "wd": gna.get("working-directory", ""),
                   "continue": gna.get("continue-on-error", False), **gna.get("env", {})}
facts["gn-strategy"] = jobs["go-nested"].get("strategy")
facts["move-after-local-action"] = sorted(n for n, j in jobs.items() if any(
    "mv .cplieger-ci" in str(s.get("run", "")) and any(str(p.get("uses", "")).startswith("./.cplieger-ci/") for p in j["steps"][:i])
    for i, s in enumerate(j.get("steps", []))))
# Every go-nested step after the API check that runs although an earlier step failed.
gnn = facts["gn-steps"]
facts["gn-after-api-status"] = ["<no API step>"] if "API compatibility (gorelease)" not in gnn else [
    n for n in gnn[gnn.index("API compatibility (gorelease)") + 1:]
    if re.search(r"always\(\)|failure\(\)|cancelled\(\)", str(gns[n].get("if", "")))]
# Each step that tags a nested lane or publishes its half, its if evaluated as
# the runner would under each verdict the lane's check can hand on.
def ev_step(expr, vals):
    py = []
    for t in re.findall(r"\$\{\{|\}\}|[a-z]+(?:\.[A-Za-z0-9_-]+)+|'[^']*'|==|!=|&&|\|\||!|\(|\)|\S+", str(expr)):
        if t in ("${{", "}}"):
            continue
        if t in vals:
            py.append(repr(vals[t]))
        elif t.startswith("'"):
            py.append(repr(t[1:-1]))
        elif t in ("==", "!=", "(", ")"):
            py.append(t)
        elif t in ("&&", "||", "!"):
            py.append({"&&": " and ", "||": " or ", "!": " not "}[t])
        else:
            raise SystemExit(f"unsupported token {t!r} in {expr!r}")
    return eval("".join(py)) if py else True
facts["publish-under"] = {}
for job, names, verdict in (
        ("go-nested", ("Check the half's npm versions", "Generate lane release notes", "Tag + GitHub Release (lane)"), "steps.verdict.outputs.held"),
        ("lane-halves", ("Find the lane's tag",), "steps.verdict.outputs.held"),
        ("renumber", ("Compute lane version (cliff)", "Hand the version on"), "steps.resolve.outputs.held"),
        ("renumber-halves", ("Select the half",), "steps.verdict.outputs.held")):
    js = {s.get("name"): s for s in jobs[job]["steps"]}
    for n in names:
        facts["publish-under"][f"{job}: {n}"] = " ".join(
            f"{h or 'none'}:{'runs' if ev_step(js.get(n, {}).get('if', ''), {verdict: h, 'steps.lane.outputs.release': 'true', 'needs.detect.outputs.channel': 'stable', 'steps.target.outputs.commit': 'c0ffee', 'matrix.key': 'alpha'}) else 'skips'}"
            for h in ("true", "false", ""))
facts["gn-api-under"] = " ".join(
    f"{r}/{h or 'none'}:{'runs' if ev_step(gna.get('if', ''), {'steps.lane.outputs.release': r, 'steps.verdict.outputs.held': h}) else 'skips'}"
    for r in ("true", "false") for h in ("true", "false", ""))
rns = {s.get("name"): s for s in jobs["renumber"]["steps"]}
open(f"{out}/rn-resolve.sh", "w").write(rns.get("Check the lane resolves", {"run": "exit 99"})["run"])
facts["rn-resolve"] = {n: {"id": rns.get(n, {}).get("id", ""), "if": rns.get(n, {}).get("if", ""), **rns.get(n, {}).get("env", {}),
                           **rns.get(n, {}).get("with", {})}
                       for n in ("Setup Go", "Check the lane resolves", "Record the verdict", "Hand the verdict on")}
open(f"{out}/rn-held.sh", "w").write(rns.get("Record the verdict", {"run": "exit 99"})["run"])
bs = {s.get("name"): s for s in jobs["barrier"]["steps"]}
facts["barrier-fetch"] = bs.get("Fetch the lanes' verdicts", {}).get("with", {})
facts["barrier-steps"] = [s.get("name") for s in jobs["barrier"]["steps"]]
facts["barrier-outputs"] = jobs["barrier"].get("outputs", {})
facts["barrier-hold-id"] = bs.get("Hold for dev", {}).get("id", "")
rl = d.get("Find the lanes to resolve", {})
facts["resolvelanes"] = {"id": rl.get("id", ""), "if": rl.get("if", ""), "run": " ".join(rl.get("run", "").split()), **rl.get("env", {})}
facts["resolvelanes-order"] = bool(rl) and facts["names"].index("Find the lane halves to publish") < facts["names"].index(
    "Find the lanes to resolve") < facts["names"].index("Select version")
gnf = next((s for s in jobs["go-nested"]["steps"] if s.get("name") == "Check the half's npm versions"), {"run": "exit 99"})
open(f"{out}/gn-free.sh", "w").write(gnf["run"])
facts["gn-free-if"] = gnf.get("if", "")
facts["gn-free-env"] = gnf.get("env", {})
facts["lane-select-env"] = step(jobs, "go-nested", "Select lane version")["env"]
facts["vp-steps"] = [s.get("name") for s in jobs["verify-publish"]["steps"]]
facts["receipts-step-ifs"] = [s.get("if", "") for s in jobs["receipts"]["steps"]]
facts["repair-if"] = {s.get("name"): s.get("if", "") for s in jobs["repair"]["steps"]}
facts["repair-env"] = step(jobs, "repair", "Read back and record the receipt")["env"]
facts["repair-cosign"] = step(jobs, "repair", "Install Cosign")["run"]
facts["barrier-env"] = step(jobs, "barrier", "Hold for dev")["env"]
open(f"{out}/barrier-step.sh", "w").write(step(jobs, "barrier", "Hold for dev")["run"])
facts["barrier-timeout"] = jobs["barrier"]["timeout-minutes"]
facts["detect-timeout"] = jobs["detect"]["timeout-minutes"]
facts["npm-wait-timeouts"] = " ".join(str(jobs[j]["timeout-minutes"]) for j in ("verify-publish", "renumber-npm", "repair"))
facts["renumber-timeout"] = max(max(jobs["renumber"]["timeout-minutes"] + jobs["renumber-tag"]["timeout-minutes"],
                                   jobs["renumber-ts"]["timeout-minutes"] + jobs["renumber-npm"]["timeout-minutes"]
                                   ) + jobs["renumber-subpackages"]["timeout-minutes"],
                               jobs["renumber"]["timeout-minutes"] + jobs["renumber-tag"]["timeout-minutes"]
                               + jobs.get("renumber-halves", {}).get("timeout-minutes", 0))
notes = {
    "go": step(jobs, "go", "Generate release notes"),
    "ts": step(jobs, "ts", "Generate release notes"),
    "lane": step(jobs, "go-nested", "Generate lane release notes"),
    "repair": step(jobs, "repair-notes", "Render the missing Release notes"),
    "pending": d["Find pending promotions"],
    "number": d["Number pending promotions"],
    "publish": d["Add pending promotions to the publication"],
}
facts["token-free"] = {k: sorted(set(s.get("env", {})) & {"GH_TOKEN", "GITHUB_TOKEN"}) for k, s in notes.items()}
facts["renders"] = {k: "render-notes.sh" in s["run"] for k, s in notes.items() if k not in ("pending", "number", "publish")}
# Every notes site hands render-notes.sh detect's lane list, which decides
# whose breaking marker the notes carry; dropping it silently reverts a lane's
# notes to path-based attribution while its version keeps the new one.
facts["notes-lanes"] = {
    k: ('--go-lanes "$GO_LANES_JSON"' in s["run"]
        and s.get("env", {}).get("GO_LANES_JSON") == "${{ needs.detect.outputs.go_modules }}")
    for k, s in notes.items() if k not in ("pending", "number", "publish")}
facts["outputs"] = jobs["detect"]["outputs"]
facts["if:publish"] = " ".join(d["Add pending promotions to the publication"].get("if", "").split())
facts["select-env"] = step(jobs, "detect", "Select version")["env"]
facts["if:ahead"] = " ".join(d["Drop dev builds of stable code"].get("if", "").split())
facts["ahead-env"] = d["Drop dev builds of stable code"]["env"]
facts["ahead-order"] = facts["names"].index("Detect changed paths") < facts["names"].index(
    "Drop dev builds of stable code") < facts["names"].index("Select version")
facts["publish-after"] = facts["names"].index("Detect changed paths") < facts["names"].index(
    "Add pending promotions to the publication") < facts["names"].index("Select version")
open(f"{out}/type.sh", "w").write(d["Detect type + subpackages"]["run"])
open(f"{out}/gomodules.sh", "w").write(d["Detect nested Go modules"]["run"])
facts["gomodules-env"] = d["Detect nested Go modules"].get("env", {})
facts["cliff-scopes"] = sorted(
    "|".join((name, s.get("with", {}).get("go-lanes", ""), s.get("with", {}).get("repo-type", "")))
    for name, j in jobs.items() for s in j.get("steps", [])
    if s.get("uses") == "./.cplieger-ci/actions/git-cliff-version")
facts["gomodules-order"] = facts["names"].index("Check out the ci source") < facts["names"].index("Detect nested Go modules")
hd = d.get("Hold back lanes that pin a dev version", {})
facts["hold-if"] = " ".join(hd.get("if", "").split())
facts["hold-env"] = hd.get("env", {})
facts["hold-run"] = " ".join(hd.get("run", "").split())
facts["hold-order"] = bool(hd) and facts["names"].index("Add pending promotions to the publication") < facts["names"].index(
    "Hold back lanes that pin a dev version") < facts["names"].index("Find the lane halves to publish")
facts["out:go_modules_to_release"] = jobs["detect"]["outputs"]["go_modules_to_release"]
hv = d.get("Find the lane halves to publish", {})
facts["halves-if"] = " ".join(hv.get("if", "").split())
facts["halves-env"] = hv.get("env", {})
facts["halves-order"] = bool(hv) and facts["names"].index("Add pending promotions to the publication") < facts["names"].index(
    "Find the lane halves to publish") < facts["names"].index("Select version")
lh = jobs.get("lane-halves", {"steps": []})
facts["lh-needs"] = lh.get("needs")
facts["lh-if"] = " ".join(str(lh.get("if", "")).split())
lh_vals = {"cancelled()": False, "needs.detect.outputs.halves_to_publish": '["alpha"]'}
facts["lh-under"] = " ".join(f"{r}:{'runs' if ev_step(lh.get('if', ''), lh_vals | {'needs.go-nested.result': r}) else 'skips'}"
                             for r in ("success", "failure", "skipped", "cancelled"))
facts["lh-perms"] = lh.get("permissions")
facts["lh-strategy"] = lh.get("strategy")
facts["lh-steps"] = [s.get("name") for s in lh["steps"]]
lhp = next((s for s in lh["steps"] if s.get("name") == "Publish the lane's TS half"), {"run": "exit 99"})
open(f"{out}/half-publish.sh", "w").write(lhp["run"])
lht = next((s for s in lh["steps"] if s.get("name") == "Find the lane's tag"), {"run": "exit 99"})
open(f"{out}/half-tag.sh", "w").write(lht["run"])
facts["lh-tag-if"] = lht.get("if", "")
facts["lh-publish-if"] = str(lhp.get("if", ""))
facts["lh-env"] = lhp.get("env", {})
facts["lh-wd"] = lhp.get("working-directory", "")
facts["renumber-steps"] = [s.get("name") for s in jobs["renumber"]["steps"]]
facts["renumber-if"] = {s.get("name"): s.get("if", "") for s in jobs["renumber"]["steps"]}
facts["renumber-tag-steps"] = [s.get("name") for s in jobs["renumber-tag"]["steps"]]
facts["renumber-tag-if"] = {s.get("name"): s.get("if", "") for s in jobs["renumber-tag"]["steps"]}
facts["renumber-tag-env"] = {s.get("name"): s.get("env", {}) for s in jobs["renumber-tag"]["steps"]}
facts["renumber-upload"] = step(jobs, "renumber", "Upload the handoff")["with"]
facts["renumber-fetch"] = step(jobs, "renumber-tag", "Fetch the handoff")["with"]
open(f"{out}/renumber-write.sh", "w").write(step(jobs, "renumber", "Write the handoff")["run"])
open(f"{out}/renumber-read.sh", "w").write(step(jobs, "renumber-tag", "Read the handoff")["run"])
facts["repair-release-steps"] = [s.get("name") for s in jobs["repair-release"]["steps"]]
facts["repair-upload"] = step(jobs, "repair-notes", "Hand the notes on")["with"]
facts["repair-fetch"] = step(jobs, "repair-release", "Fetch the notes")["with"]
facts["repair-render-out"] = "--out \"$RUNNER_TEMP/notes/NOTES.md\"" in step(jobs, "repair-notes", "Render the missing Release notes")["run"]
pub = step(jobs, "repair-release", "Publish the missing Release")
facts["repair-publish-run"] = pub["run"]
open(f"{out}/repair-release-publish.sh", "w").write(pub["run"])
facts["repair-release-publish"] = {"if": pub.get("if", ""), **pub["env"]}
fa = step(jobs, "repair-release", "Fetch the assets")
facts["repair-fetch-assets"] = {"if": fa.get("if", ""), **fa["with"]}
facts["repair-assets-call"] = {"uses": jobs["repair-assets"]["uses"], "matrix": jobs["repair-assets"]["strategy"]["matrix"],
                               **jobs["repair-assets"]["with"]}
for job in ("repair-notes", "repair-release"):
    open(f"{out}/{job}-check.sh", "w").write(step(jobs, job, "Check the Release")["run"])
facts["repair-steps"] = [s.get("name") for s in jobs["repair"]["steps"]]
open(f"{out}/repair-complete.sh", "w").write(step(jobs, "repair-publish", "Complete the subpackages")["run"])
open(f"{out}/repair-readback.sh", "w").write(step(jobs, "repair", "Read back and record the receipt")["run"])
facts["repair-complete-env"] = step(jobs, "repair-publish", "Complete the subpackages")["env"]
facts["repair-publish-steps"] = [s.get("name") for s in jobs["repair-publish"]["steps"]]
facts["repair-publish-matrix"] = jobs["repair-publish"]["strategy"]["matrix"]["include"]
gate = step(jobs, "repair", "Require the Release and the subpackages")
open(f"{out}/repair-gate.sh", "w").write(gate["run"])
facts["repair-gate-env"] = gate["env"]
open(f"{out}/renumber-step.sh", "w").write(step(jobs, "renumber-tag", "Renumber")["run"])
open(f"{out}/renumber-npm-step.sh", "w").write(step(jobs, "renumber-npm", "Renumber")["run"])
open(f"{out}/renumber-ts-step.sh", "w").write(step(jobs, "renumber-ts", "Hand the version on")["run"])
facts["renumber-matrix-outputs"] = "outputs" in jobs["renumber"]
facts["renumber-outputs"] = jobs["renumber-ts"]["outputs"]
facts["renumber-ts-steps"] = [s.get("name") for s in jobs["renumber-ts"]["steps"]]
facts["renumber-npm-steps"] = [s.get("name") for s in jobs["renumber-npm"]["steps"]]
facts["renumber-npm-env"] = step(jobs, "renumber-npm", "Renumber")["env"]
facts["renumber-npm-target-env"] = step(jobs, "renumber-npm", "Check out the numbered build")["env"]
facts["rsub-steps"] = [s.get("name") for s in jobs["renumber-subpackages"]["steps"]]
facts["rsub-if"] = {s.get("name"): s.get("if", "") for s in jobs["renumber-subpackages"]["steps"]}
facts["rsub-env"] = {s.get("name"): s.get("env", {}) for s in jobs["renumber-subpackages"]["steps"]}
open(f"{out}/rsub-publish.sh", "w").write(step(jobs, "renumber-subpackages", "Publish the subpackages")["run"])
rh = jobs.get("renumber-halves", {"steps": []})
facts["rh-needs"] = rh.get("needs")
facts["rh-perms"] = rh.get("permissions")
facts["rh-strategy"] = rh.get("strategy")
facts["rh-steps"] = [s.get("name") for s in rh["steps"]]
facts["rh-if"] = {s.get("name"): s.get("if", "") for s in rh["steps"]}
facts["rh-env"] = {s.get("name"): s.get("env", {}) for s in rh["steps"]}
open(f"{out}/rh-publish.sh", "w").write(next((s for s in rh["steps"] if s.get("name") == "Publish the half"), {"run": "exit 99"})["run"])

# Every job that executes the repository's cliff config (git-cliff, the compute
# action or render-notes.sh), and which of them hold OIDC.
def runs_config(s):
    return any(k in (s.get("run") or "") + str(s.get("uses") or "") for k in ("git-cliff", "render-notes.sh"))
census = []
for wf in ("release.yaml", "docker-release.yaml"):
    w = yaml.safe_load(open(new.replace("release.yaml", wf)))
    for name, job in w["jobs"].items():
        perms = job.get("permissions", w.get("permissions")) or {}
        if perms.get("id-token") == "write" and any(runs_config(s) for s in job.get("steps", [])):
            census.append(f"{wf}:{name}")
facts["oidc-config"] = sorted(census)
# A step can reach every later step of its job through GITHUB_PATH or
# GITHUB_ENV, so a job that runs the cliff config is judged by every scope it
# holds, not by which step is handed the token.
def write_config(w):
    hits = []
    for name, job in w["jobs"].items():
        perms = job.get("permissions", w.get("permissions")) or {}
        if "write" in perms.values() and any(runs_config(s) for s in job.get("steps", [])):
            hits.append(name)
    return hits
facts["write-config"] = sorted(f"{wf}:{n}" for wf in ("release.yaml", "docker-release.yaml")
                               for n in write_config(yaml.safe_load(open(new.replace("release.yaml", wf)))))

# A job condition evaluated as the runner would, for the operators these use.
def ev(expr, res, outs, job_outs=None):
    py = []
    for t in re.findall(r"\$\{\{|\}\}|always\(\)|cancelled\(\)|needs\.[A-Za-z0-9_-]+\.(?:result|outputs\.[A-Za-z0-9_]+)"
                        r"|'[^']*'|==|!=|&&|\|\||!|\(|\)|\S+", str(expr)):
        if t in ("${{", "}}"):
            continue
        if t in ("always()", "cancelled()"):
            py.append(str(t == "always()"))
        elif t.startswith("needs."):
            _, j, kind, *rest = t.split(".")
            if kind == "result":
                py.append(repr(res[j]))
            elif j == "detect":
                py.append(repr(outs.get(rest[0], "")))
            elif job_outs is not None and j in job_outs:
                py.append(repr(job_outs[j].get(rest[0], "")))
            else:
                raise SystemExit(f"unsupported output read {t} in {expr!r}")
        elif t.startswith("'"):
            py.append(repr(t[1:-1]))
        elif t in ("==", "!=", "(", ")"):
            py.append(t)
        elif t in ("&&", "||", "!"):
            py.append({"&&": " and ", "||": " or ", "!": " not "}[t])
        else:
            raise SystemExit(f"unsupported token {t!r} in {expr!r}")
    return eval("".join(py))
# Every job that can write a registry, a tag or a Release on a normal stable
# run. The repair jobs are the repair itself, and the renumber jobs need
# mode=renumber.
EXEMPT = {"repair-notes", "repair-assets", "repair-release", "repair-publish", "renumber", "renumber-tag", "renumber-ts", "renumber-npm",
          "renumber-subpackages", "renumber-halves"}
writers = [n for n, j in jobs.items() if n not in EXEMPT and (
    str(j.get("uses", "")).endswith("docker-release.yaml")
    or {k for k, v in (j.get("permissions") or {}).items() if v == "write"} & {"id-token", "packages", "contents"})]
facts["stable-writers"] = writers
# A job whose condition has no status function runs as success(): only when
# every job it needs succeeded. A claim job that ran takes its claim (a
# refused one is test-docker-release.sh's); a claim result in gates is one
# whose claim step wrote claimed=true before the job ended so.
def simulate(gates, outs):
    res = {"detect": "success", **gates}
    job_outs = {"claim": {"claimed": "true"} if "claim" in gates else {}}
    for n in writers:
        if n in gates:
            continue
        cond = jobs[n].get("if", "")
        needs = jobs[n].get("needs", [])
        needs = [needs] if isinstance(needs, str) else needs
        if re.search(r"always\(\)|cancelled\(\)", str(cond)):
            runs = ev(cond, res, outs, job_outs)
        else:
            runs = all(res.get(d) == "success" for d in needs) and ev(cond, res, outs, job_outs)
        res[n] = "success" if runs else "skipped"
        if n == "claim" and runs:
            job_outs["claim"] = {"claimed": "true"}
    return " ".join(n for n in writers if res[n] == "success")
sim = {}
for t in ("docker", "go", "ts"):
    outs = {"type": t, "channel": "stable", "mode": "normal", "release": "true", "root_changed": "true", "subpackages_to_publish": '["web"]', "go_modules_to_release": '["yamlenv"]', "halves_to_publish": '["yamlenv"]'}
    for r, b in (("success", "success"), ("skipped", "skipped"), ("failure", "skipped"), ("skipped", "failure"), ("cancelled", "skipped")):
        sim[f"{t} repair={r} barrier={b}"] = simulate({"repair": r, "barrier": b}, outs)
outs = {"type": "ts", "channel": "stable", "mode": "normal", "release": "true", "root_changed": "false", "subpackages_to_publish": '["web"]', "go_modules_to_release": "[]", "halves_to_publish": "[]"}
sim["ts subpackage only"] = simulate({"repair": "skipped", "barrier": "skipped"}, outs)
for t in ("docker", "ts"):
    outs = {"type": t, "channel": "stable", "mode": "normal", "release": "true", "root_changed": "true", "subpackages_to_publish": '["web"]', "go_modules_to_release": "[]", "halves_to_publish": "[]"}
    sim[f"{t} claim=failure"] = simulate({"repair": "skipped", "barrier": "skipped", "claim": "failure"}, outs)
for r in ("true", "false"):
    outs = {"type": "none", "channel": "stable", "mode": "normal", "release": r, "root_changed": "true", "subpackages_to_publish": "[]", "go_modules_to_release": '["alpha", "beta"]', "halves_to_publish": '["alpha"]'}
    sim[f"none release={r}"] = simulate({"repair": "skipped", "barrier": "skipped"}, outs)
outs["halves_to_publish"] = "[]"
sim["none no halves"] = simulate({"repair": "skipped", "barrier": "skipped"}, outs)
outs["mode"], outs["halves_to_publish"] = "renumber", '["alpha"]'
sim["none renumber"] = simulate({"repair": "skipped", "barrier": "skipped"}, outs)
facts["gate-sim"] = sim
rsub = {}
for tag_r, npm_r, mode, subs in (("success", "skipped", "renumber", '["web"]'), ("skipped", "success", "renumber", '["web"]'),
                                 ("failure", "skipped", "renumber", '["web"]'), ("success", "failure", "renumber", '["web"]'),
                                 ("success", "skipped", "normal", '["web"]'), ("success", "skipped", "renumber", "[]")):
    res = {"detect": "success", "renumber-tag": tag_r, "renumber-npm": npm_r}
    rsub[f"{tag_r} {npm_r} {mode} {subs}"] = ev(jobs["renumber-subpackages"]["if"], res, {"mode": mode, "subpackages": subs})
facts["rsub-gate"] = rsub
facts["rh-gate"] = [ev(rh["if"], {"detect": "success", "renumber-tag": tag_r}, {"mode": mode, "go_halves": halves}) if "if" in rh else None
                    for tag_r, mode, halves in (("success", "renumber", '["alpha"]'), ("skipped", "renumber", '["alpha"]'),
                                                ("failure", "renumber", '["alpha"]'), ("success", "normal", '["alpha"]'),
                                                ("success", "renumber", "[]"))]
# A matrix job's same-named outputs are last-writer-wins across its legs, so
# no job may read a value off one.
mcons = []
for wf in ("release.yaml", "docker-release.yaml"):
    path = new.replace("release.yaml", wf)
    w = yaml.safe_load(open(path))
    matrixed = {n for n, j in w["jobs"].items() if "matrix" in (j.get("strategy") or {})}
    mcons += [f"{wf}:{n}" for n in sorted(set(re.findall(r"needs\.([A-Za-z0-9_-]+)\.outputs", open(path).read())) & matrixed)]
facts["matrix-output-reads"] = mcons
sp_new = step(jobs, "subpackage", "Publish subpackage to npm + JSR")
open(f"{out}/subpkg-new.sh", "w").write(sp_new["run"])
facts["subpkg-env"] = sp_new["env"]
facts["subpkg-steps"] = [s.get("name") for s in jobs["subpackage"]["steps"]]
facts["docker-with"] = jobs["docker"]["with"]
dr = yaml.safe_load(open(new.replace("release.yaml", "docker-release.yaml")))
facts["dr-receipt-if"] = " ".join(str(dr["jobs"]["receipt"]["if"]).split())
facts["dr-defer"] = dr.get("on", dr.get(True))["workflow_call"]["inputs"]["defer-receipt"]
src, surf = open(new).read(), open(surface).read()
facts["jsr-pins"] = sorted(set(re.findall(r"JSR_VERSION[=:] *([0-9.]+)", src)))
facts["surface-jsr-pins"] = sorted(set(re.findall(r"JSR_VERSION[=:] *([0-9.]+)", surf)))
facts["jsr-pin-sites"] = len(re.findall(r"# renovate: datasource=npm depName=jsr\n *JSR_VERSION[=:] *[0-9.]+", src + surf))

t = yaml.safe_load(open(tmpl))
trig = t.get("on", t.get(True))
facts["tmpl-push"] = trig["push"]["branches"]
facts["tmpl-inputs"] = sorted(trig["workflow_dispatch"]["inputs"])
facts["tmpl-mode"] = trig["workflow_dispatch"]["inputs"]["mode"]
facts["tmpl-with"] = "with" in t["jobs"]["release"]
facts["tmpl-uses"] = bool(re.fullmatch(r"cplieger/ci/\.github/workflows/release\.yaml@[0-9a-f]{40}",
                                       t["jobs"]["release"]["uses"])) and "# v3\n" in open(tmpl).read()
facts["tmpl-perms"] = t["jobs"]["release"]["permissions"]
for key, job, name in (("go", "go", "Tag + GitHub Release"), ("ts", "ts", "GitHub Release"),
                       ("lane", "go-nested", "Tag + GitHub Release (lane)")):
    open(f"{out}/publish-{key}.sh", "w").write(step(jobs, job, name)["run"])
    names = [s.get("name") for s in jobs[job]["steps"]]
    ci_src = step(jobs, job, "Check out the ci source")
    facts[f"publish-tools:{key}"] = "|".join((
        step(jobs, job, name)["env"].get("CI_TOOLS", ""), ci_src["with"]["path"],
        str(names.index("Check out the ci source") < names.index(name)), ci_src.get("if", "")))
    move = next((s for s in jobs[job]["steps"] if str(s.get("name", "")).startswith("Move the ci source")), None)
    order = [] if move is None else [names.index("Check out the ci source"), names.index(move["name"])] + [
        names.index(n) for n in ("API compatibility (gorelease)", "Verify the claim") if n in names] + [names.index(name)]
    facts[f"publish-move:{key}"] = "none" if move is None else "|".join((
        str(order == sorted(order)),
        move.get("if", ""), str('mv .cplieger-ci "$RUNNER_TEMP/cplieger-ci"' in move["run"])))
facts["release-view-sites"] = " ".join(str(open(new.replace("release.yaml", wf)).read().count("gh release view"))
                                       for wf in ("release.yaml", "docker-release.yaml"))
facts["repair-tag-callers"] = sorted(n for n, j in jobs.items()
                                     if str(j.get("uses", "")).endswith("docker-release.yaml") and "repair-tag" in (j.get("with") or {}))
facts["dr-repair-assets-if"] = " ".join(str(dr["jobs"]["repair-assets"]["if"]).split())
json.dump(facts, open(f"{out}/facts.json", "w"))
PY
fact() { jq -r "$1" "$WORK/facts.json"; }
# A copy of the ci scripts whose DEV_ONLY_REPOS is {'devonly-app'}, so no check
# depends on which real repositories are dev-only.
DEVONLY_TOOLS="$WORK/devonly-tools"
cp -a "$ROOT/scripts" "$DEVONLY_TOOLS"
python3 - "$DEVONLY_TOOLS/release_channels.py" <<'PY2'
import re, sys
p = sys.argv[1]
text, n = re.subn(r"^DEV_ONLY_REPOS = frozenset\(\{[^}]*\}\)$", "DEV_ONLY_REPOS = frozenset({'devonly-app'})",
                  open(p).read(), flags=re.M)
assert n == 1, f"{p}: {n} DEV_ONLY_REPOS lines rewritten"
open(p, "w").write(text)
PY2

# ── Select channel: the caller refusal, the channel and the mode ────────────
channel_out() { # <ref> <default branch> <mode> [private] [fork] -> the step's outputs, or EXIT=n; env REPO_NAME (app), TOOLS
  local rc=0
  : >"$WORK/out"
  GITHUB_REF="$1" DEFAULT_BRANCH="$2" INPUT_MODE="$3" REPO_PRIVATE="${4:-false}" REPO_FORK="${5:-false}" \
    REPO_NAME="${REPO_NAME-app}" GITHUB_OUTPUT="$WORK/out" CI_TOOLS="${TOOLS:-$ROOT/scripts}" \
    bash "$WORK/channel.sh" >"$WORK/channel.err" 2>&1 || rc=$?
  cat "$WORK/out"
  [ "$rc" -eq 0 ] || echo "EXIT=$rc"
}
REFUSAL="::error::release.yaml publishes only from a public, non-fork repository whose default branch is dev"
refused_caller() { # <default branch> <private> <fork>
  chk "C1 a caller with default branch '$1', private $2, fork $3 is refused before any output" \
    "$(channel_out refs/heads/main "$1" "" "$2" "$3" | tr '\n' ' ')" "EXIT=1 "
  chk_has "C1 naming what it needs and what it saw" "$(cat "$WORK/channel.err")" \
    "$REFUSAL (this one: default branch ${1:-<unknown>}, private $2, fork $3)"
}
refused_caller main false false
refused_caller master false false
refused_caller dev true false
refused_caller dev false true
refused_caller "" false false
chk "C2 a public dev-default repo's main push is stable" "$(channel_out refs/heads/main dev "" | tr '\n' ' ')" \
  "channel=stable dev_only=false mode=normal "
chk "C2 its dev push is dev" "$(channel_out refs/heads/dev dev normal | tr '\n' ' ')" "channel=dev dev_only=false mode=normal "
chk "C2 renumber on dev" "$(channel_out refs/heads/dev dev renumber | tr '\n' ' ')" "channel=dev dev_only=false mode=renumber "
for ref in refs/heads/feature/probe refs/heads/maint/v2 refs/tags/v1.2.3 refs/pull/7/merge ""; do
  chk "C2 a run on '${ref:-<unset>}' is refused before any output" "$(channel_out "$ref" dev "" | tr '\n' ' ')" "EXIT=1 "
  chk_has "C2 naming the two refs it accepts" "$(cat "$WORK/channel.err")" \
    "::error::release.yaml publishes only from refs/heads/dev (the dev channel) or refs/heads/main (the stable channel), not ${ref:-<unknown>}."
done
chk "C2 so no later detect step runs: Select channel and detect never continue on error" \
  "$(fact '."channel-continue"')" "false false"
chk "C2 and no later detect step runs on a failed one" "$(fact '."detect-status-ifs" | join(" ")')" ""
chk "C3 renumber on main is refused" "$(channel_out refs/heads/main dev renumber | tail -1)" "EXIT=1"
chk_has "C3 as a dev-only mode" "$(cat "$WORK/channel.err")" "mode=renumber renumbers dev builds"
chk "C3 an unknown mode is refused" "$(channel_out refs/heads/dev dev junk | tail -1)" "EXIT=1"
chk_has "C3 by name" "$(cat "$WORK/channel.err")" "unknown mode 'junk'"
chk "C4 the mode is read off the event, never inputs" "$(jq -r .INPUT_MODE "$WORK/channel-env.json")" \
  '${{ github.event.inputs.mode }}'
chk "C4 release.yaml reads no inputs.mode but the event's" \
  "$(grep -o '[a-z.]*inputs\.mode' "$RELEASE_YAML" | sort -u | tr '\n' ' ')" "github.event.inputs.mode "
chk "C4 the refusal reads the default branch" "$(jq -r .DEFAULT_BRANCH "$WORK/channel-env.json")" \
  '${{ github.event.repository.default_branch }}'
chk "C4 and the repository's visibility and fork flag" \
  "$(jq -r '.REPO_PRIVATE + " " + .REPO_FORK' "$WORK/channel-env.json")" \
  '${{ github.event.repository.private }} ${{ github.event.repository.fork }}'
chk "C4 and the repository's name" "$(jq -r .REPO_NAME "$WORK/channel-env.json")" '${{ github.event.repository.name }}'
chk "C4 every detect step but the two checkouts and Setup Python follows Select channel" \
  "$(fact '.names[2] + " " + (.names | index("Select channel") | tostring)')" "Setup Python 3"
DEVONLY_MAIN="::error::release.yaml publishes nothing from refs/heads/main of devonly-app, a dev-only repository (DEV_ONLY_REPOS in scripts/release_channels.py of the ci repository), which publishes dev pre-releases only. Push or dispatch on dev."
chk "C9 a dev-only repository's main run is refused before any output" \
  "$(REPO_NAME=devonly-app TOOLS="$DEVONLY_TOOLS" channel_out refs/heads/main dev "" | tr '\n' ' ')" "EXIT=1 "
chk_has "C9 naming the repository and its dev-only listing" "$(cat "$WORK/channel.err")" "$DEVONLY_MAIN"
chk "C9 its dev push is dev, marked dev-only" \
  "$(REPO_NAME=devonly-app TOOLS="$DEVONLY_TOOLS" channel_out refs/heads/dev dev "" | tr '\n' ' ')" "channel=dev dev_only=true mode=normal "
chk "C9 renumber on its dev" \
  "$(REPO_NAME=devonly-app TOOLS="$DEVONLY_TOOLS" channel_out refs/heads/dev dev renumber | tr '\n' ' ')" "channel=dev dev_only=true mode=renumber "
chk "C9 a repository outside the set keeps its stable channel" \
  "$(TOOLS="$DEVONLY_TOOLS" channel_out refs/heads/main dev "" | tr '\n' ' ')" "channel=stable dev_only=false mode=normal "
chk "C9 an empty repository name is refused before any output" "$(REPO_NAME='' channel_out refs/heads/dev dev "" | tr '\n' ' ')" "EXIT=1 "
chk_has "C9 by the dev-only verb's usage line" "$(cat "$WORK/channel.err")" "release_channels.py dev-only <repository name>"
chk "C9 the pending step reads the channel step's dev-only flag" "$(fact '."pending-env".DEV_ONLY')" \
  '${{ steps.channel.outputs.dev_only }}'

# ── Select version: the release decision ─────────────────────────────────────
select_out() { # <channel> <mode> <root_changed> <subs> <anchor> <base> [repo type] [cliff's release] -> outputs on one line
  : >"$WORK/out"
  CHANNEL="$1" MODE="$2" ROOT_CHANGED="$3" SUBPACKAGES_TO_PUBLISH="$4" ANCHOR_SHA="$5" GITHUB_SHA=head \
    BASE="$6" DEV_VERSION="${6:+$6-dev.1}" LATEST=v1.2.0 REPO_TYPE="${7:-go}" CLIFF_RELEASE="${8:-true}" \
    GITHUB_OUTPUT="$WORK/out" bash "$WORK/select.sh" >/dev/null 2>&1 || echo "EXIT=$?" >>"$WORK/out"
  tr '\n' ' ' <"$WORK/out"
}
chk "C5 a stable shipped change releases the base" "$(select_out stable normal true '[]' older v1.3.0)" \
  "version=v1.3.0 release=true base=v1.3.0 dev_version=v1.3.0-dev.1 "
chk "C5 a dev shipped change releases the dev version" "$(select_out dev normal true '[]' older v1.3.0)" \
  "version=v1.3.0-dev.1 release=true base=v1.3.0 dev_version=v1.3.0-dev.1 "
chk "C5 a changed subpackage alone releases" "$(select_out stable normal false '["web"]' older v1.3.0 | cut -d' ' -f2)" "release=true"
chk "C5 nothing shipped releases nothing" "$(select_out stable normal false '[]' older v1.3.0 | cut -d' ' -f2)" "release=false"
chk "C5 a commit already tagged on its channel releases nothing" "$(select_out stable normal true '["web"]' head v1.3.0 | cut -d' ' -f2)" "release=false"
chk "C5 an empty base is refused" "$(select_out stable normal true '[]' older "")" "EXIT=1 "
chk "C5 a branch that releases no version yet releases nothing" "$(select_out stable normal true '[]' "" "" go false)" \
  "version= release=false base= dev_version= "
chk "C5 whose word is the compute step's" "$(fact '."select-env".CLIFF_RELEASE')" '${{ steps.cliff.outputs.release }}'
chk "C6 renumber publishes nothing" "$(select_out dev renumber true '[]' older v1.3.0 | cut -d' ' -f2)" "release=false"
chk "C6 renumber still names the dev version" "$(select_out dev renumber true '[]' older v1.3.0 | cut -d' ' -f1)" "version=v1.3.0-dev.1"
chk_has "C6 Select version reads the mode" "$(cat "$WORK/select-env.txt")" "MODE"
chk "C7 detect has 5 minutes" "$(fact '."detect-timeout"')" "5"
# A root with no Dockerfile, jsr.json or go.mod ships nothing of its own: its
# nested lanes release in go-nested, so the root computes no version.
chk "C8 a root-less repo computes no root version" "$(fact '."if:Compute version (cliff)"')" \
  "\${{ steps.type.outputs.type != 'none' }}"
chk_has "C8 Select version reads the repo type" "$(cat "$WORK/select-env.txt")" "REPO_TYPE"
chk "C8 so a root-less stable run releases nothing at the root" "$(select_out stable normal true '[]' older "" none)" \
  "version= release=false base= dev_version= "
chk "C8 nor a root-less dev run" "$(select_out dev normal true '[]' older "" none)" \
  "version= release=false base= dev_version= "
chk "C8 a root-less repo with a root subpackage is refused: no root version exists to publish it at" \
  "$(select_out stable normal false '["web"]' older "" none)" "EXIT=1 "
chk "C8 a typed root still refuses an empty base" "$(select_out dev normal true '[]' older "" docker)" "EXIT=1 "

# ── Stubs ────────────────────────────────────────────────────────────────────
BIN="$WORK/bin"
export GH_DIR="$WORK/gh" GH_LOG="$WORK/gh.log" CURL_DIR="$WORK/curl" DOCKER_LOG="$WORK/docker.log"
export COSIGN_DIR="$WORK/cosign" NPM_DIR="$WORK/npm"
mkdir -p "$BIN" "$GH_DIR" "$CURL_DIR" "$COSIGN_DIR" "$NPM_DIR"
cat >"$BIN/gh" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >>"$GH_LOG"
[ "${1:-}" = api ] || { echo "stub: unexpected gh $*" >&2; exit 22; }
shift
jqf="" ep="" method=GET fields=0 paginate=0 hdr="" fl="" inc=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --jq) jqf=$2; shift 2 ;;
    -X) method=$2; shift 2 ;;
    -H) hdr=$2; shift 2 ;;
    -i) inc=1; shift ;;
    -f | -F) fields=1 fl="$fl $2"; shift 2 ;;
    --paginate) paginate=1; shift ;;
    *) ep=${1#https://api.github.com/}; shift ;;
  esac
done
if [ "$method" = GET ] && [ "$fields" = 1 ]; then method=POST; fi
serve() { if [ -n "$jqf" ]; then jq -r "$jqf" "$1"; else cat "$1"; fi; }
nf() { echo "gh: Not Found (HTTP 404)" >&2; exit 1; }
# A listing GitHub pages as FILE, FILE.p2, FILE.p3 ..., keyed by its path with
# per_page and page removed, so both readers reach the same fixture. `-i` on an
# absolute URL answers page `pg` with a status line, headers and a Link to the
# next page; --paginate follows that Link only where gh's linkRE
# (`<([^>]+)>;\s*rel="([^"]+)"`, cli/cli pkg/cmd/api/pagination.go) matches,
# so $GH_DIR/link-unquoted, which drops the quotes RFC 8288 makes optional,
# hides every later page from gh's pager. `shape <file>` is each page's body.
pg=1
case "$ep" in *"&page="*) pg=${ep##*&page=} pg=${pg%%&*} ;; esac
key=${ep/&page=$pg/}
key=${key//&per_page=100/}
key=${key//per_page=100&/}
key=${key//per_page=100/}
key=${key%\?}
sep='?'
case "$key" in *'?'*) sep='&' ;; esac
paged() { # <page-1 file> <shape command...>
  local first=$1 f n q=""
  shift
  [ -f "$GH_DIR/link-unquoted" ] || q='"'
  if [ "$inc" = 1 ]; then
    f=$first
    [ "$pg" = 1 ] || f="$first.p$pg"
    [ -f "$f" ] || { echo "stub: no page $pg of $key" >&2; exit 22; }
    printf 'HTTP/2.0 200 OK\n'
    n=$((pg + 1))
    [ ! -f "$first.p$n" ] || printf 'Link: <https://api.github.com/%s%sper_page=100&page=%s>; rel=%snext%s\r\n' "$key" "$sep" "$n" "$q" "$q"
    printf '\r\n'
    "$@" "$f"
    return
  fi
  f=$first n=1
  while :; do
    if [ -n "$jqf" ]; then "$@" "$f" | jq -r "$jqf"; else "$@" "$f"; fi
    n=$((n + 1))
    [ "$paginate" = 1 ] && [ -n "$q" ] && [ -f "$first.p$n" ] || break
    f="$first.p$n"
  done
}
# A run page carries the total_count GitHub's envelope documents: the file's
# own, else the runs of every page of the listing that pass `filter`.
runs_shape() { # <filter> <file>
  local first=${2%.p[0-9]*} all
  all=$(cat "$first" "$first".p[0-9]* 2>/dev/null | jq -s "[.[].workflow_runs[] | $1] | length")
  jq -c --argjson all "$all" ".workflow_runs |= map($1) | .total_count //= \$all" "$2"
}
# `gh api -i` prints the status line, the headers and a blank line first. A
# continuation page is reachable ONLY through the opaque token the Link header
# advertises, so a reader that builds &page=N instead reaches no second page.
answer_paged() { # <next token or ''> <body file>
  if [ "$inc" = 1 ]; then
    printf 'HTTP/2.0 200 OK\n'
    if [ -n "${LINK_OVERRIDE:-}" ]; then
      printf 'Link: <%s>; rel="next"\r\n' "$LINK_OVERRIDE"
    elif [ -n "$1" ]; then
      lnk=${ep%%&after=*}
      printf 'Link: <https://api.github.com/%s&after=%s>; rel="next"\r\n' "${lnk%&page=1}" "$1"
    fi
    printf '\r\n'
  fi
  cat "$2"
}
R=repos/o/app
case "$method $ep" in
  "GET $R/commits/"*"/statuses?per_page=100"*)
    [ ! -f "$GH_DIR/fail-statuses" ] || { echo "gh: HTTP 502" >&2; exit 1; }
    sha=${ep#"$R"/commits/}
    f="$GH_DIR/statuses-${sha%%/*}.json"
    [ -f "$f" ] || { echo '[]' >"$GH_DIR/empty.json"; f="$GH_DIR/empty.json"; }
    paged "$f" cat ;;
  # The first page spelled with its parameters reordered, served as the server
  # would serve it, so only the walker's own cycle check can end that walk.
  "GET $R/pulls?base=main&direction=desc&per_page=100&sort=updated&state=closed")
    answer_paged "" "$GH_DIR/pulls.json" ;;
  "GET $R/pulls?state=closed&base="*"&sort=updated&direction=desc&per_page=100"*)
    case "$ep" in
      *"&per_page=100&page=1") ;;
      *"&page="*) echo "stub: closed pulls asked for a constructed page: $ep" >&2; exit 22 ;;
    esac
    b=${ep#*&base=}
    b=${b%%&*}
    case "$b" in main) bf="$GH_DIR/pulls.json" ;; dev) bf="$GH_DIR/pulls-dev.json" ;; *) echo "stub: base $b" >&2; exit 22 ;; esac
    # A listing slow enough to matter, for the scan deadline's own cases.
    [ ! -f "$GH_DIR/slow-main" ] || [ "$b" != main ] || sleep 2
    [ ! -f "$GH_DIR/slow-dev" ] || [ "$b" != dev ] || sleep 4
    tok=""
    case "$ep" in *"&after="*) tok=${ep##*&after=} ;; esac
    f=$bf
    [ -z "$tok" ] || f="$bf.$tok"
    if [ ! -f "$f" ]; then
      # No fixture is an empty listing, but a token the Link header handed out
      # must resolve: an unserved continuation would hide a reader's mistake.
      [ -z "$tok" ] || { echo "stub: no closed-pulls page '$tok' of $b" >&2; exit 22; }
      echo '[]' >"$GH_DIR/empty-pulls.json"
      f="$GH_DIR/empty-pulls.json"
      answer_paged "" "$f"
      exit 0
    fi
    nxt=p2
    [ -z "$tok" ] || nxt="p$((${tok#p} + 1))"
    [ -f "$bf.$nxt" ] || nxt=""
    answer_paged "$nxt" "$f" ;;
  "GET $R/releases/tags/"*)
    [ ! -f "$GH_DIR/fail-release" ] || { echo "gh: HTTP 502" >&2; exit 1; }
    tag=${ep#"$R"/releases/tags/}
    [ -f "$GH_DIR/release-${tag//\//%}" ] || nf
    echo '{}' ;;
  "POST $R/statuses/"*) [ ! -f "$GH_DIR/fail-post" ] || exit 1 ;;
  # A dispatch answers with the run $GH_DIR/on-dispatch (renumber) or
  # $GH_DIR/on-rebuild (normal) names in $GH_DIR/dispatched-id, else with none.
  # API version 2026-03-10 always answers with the run; the default version
  # answers 204, an empty body, unless return_run_details is true.
  "POST $R/actions/workflows/release.yaml/dispatches")
    details=0
    case "$fl" in *" return_run_details=true"*) details=1 fl=${fl/ return_run_details=true/} ;; esac
    case "$fl" in
      " ref=dev inputs[mode]=renumber") hook=on-dispatch ;;
      " ref=dev") hook=on-rebuild ;;
      *) echo "stub: unexpected dispatch fields$fl" >&2; exit 22 ;;
    esac
    if [ -x "$GH_DIR/$hook" ]; then "$GH_DIR/$hook"; fi
    id=$(cat "$GH_DIR/dispatched-id" 2>/dev/null || true)
    rm -f "$GH_DIR/dispatched-id"
    [ "$hdr" = "X-GitHub-Api-Version: 2026-03-10" ] || [ "$details" = 1 ] || exit 0
    jq -n --arg id "$id" 'if $id == "" then {} else {workflow_run_id: ($id | tonumber)} end' | jq -r "$jqf" ;;
  # Without $GH_DIR/head-runs.json, dev's head has its own finished push run.
  # $GH_DIR/head-runs-later.json replaces it after HEAD_BUSY_CALLS reads (1),
  # running $GH_DIR/on-head-later once when first served.
  "GET $R/actions/workflows/release.yaml/runs?branch=dev&"*"head_sha="*)
    [ ! -f "$GH_DIR/fail-head-runs" ] || { echo "gh: HTTP 502" >&2; exit 1; }
    if [ "$pg" = 1 ]; then
      n=$(($(cat "$GH_DIR/head-calls" 2>/dev/null || echo 0) + 1))
      echo "$n" >"$GH_DIR/head-calls"
    fi
    n=$(cat "$GH_DIR/head-calls")
    f="$GH_DIR/head-runs.json"
    if [ -f "$GH_DIR/head-runs-later.json" ] && [ "$n" -gt "${HEAD_BUSY_CALLS:-1}" ]; then
      f="$GH_DIR/head-runs-later.json"
      if [ -x "$GH_DIR/on-head-later" ]; then
        "$GH_DIR/on-head-later"
        rm "$GH_DIR/on-head-later"
      fi
    fi
    [ -f "$f" ] || { echo '{"workflow_runs":[{"id":60,"status":"completed","conclusion":"success","event":"push"}]}' >"$GH_DIR/head-default.json"; f="$GH_DIR/head-default.json"; }
    paged "$f" runs_shape . ;;
  # One poll queries requested first, so that query counts the polls; each
  # status query sees only the runs in that status, as GitHub's filter serves
  # them. With $GH_DIR/runs-seq ("<from query> <file>" lines) the served file
  # changes between single queries instead, counted in runs-queries. A later
  # page of one query counts nothing and reads the file its first page read.
  "GET $R/actions/workflows/release.yaml/runs?branch=dev&"*"status="*)
    [ ! -f "$GH_DIR/hang-runs" ] || exec sleep 600
    st=${key##*&status=}
    if [ "$st" = requested ] && [ "$pg" = 1 ]; then
      echo "$(($(cat "$GH_DIR/runs-calls" 2>/dev/null || echo 0) + 1))" >"$GH_DIR/runs-calls"
    fi
    n=$(cat "$GH_DIR/runs-calls" 2>/dev/null || echo 0)
    if [ "$n" -le "${GH_BUSY_CALLS:-0}" ]; then f="$GH_DIR/runs-busy.json"; else f="$GH_DIR/runs-idle.json"; fi
    # $GH_DIR/on-idle runs once, when the busy runs first read as finished.
    if [ "$f" = "$GH_DIR/runs-idle.json" ] && [ -x "$GH_DIR/on-idle" ]; then
      "$GH_DIR/on-idle"
      rm "$GH_DIR/on-idle"
    fi
    if [ -f "$GH_DIR/runs-seq" ]; then
      q=$(cat "$GH_DIR/runs-queries" 2>/dev/null || echo 0)
      if [ "$pg" = 1 ]; then
        q=$((q + 1))
        echo "$q" >"$GH_DIR/runs-queries"
      fi
      f=$(awk -v q="$q" '$1 <= q { f = $2 } END { print f }' "$GH_DIR/runs-seq")
    fi
    paged "$f" runs_shape "select(.status == \"$st\")" ;;
  # A run's verdict artifacts, $GH_DIR/artifacts-<run>.json (none without
  # one), and an artifact's zip, $GH_DIR/artifact-<id>.zip.
  "GET $R/actions/runs/"*"/artifacts?name="*)
    [ ! -f "$GH_DIR/fail-artifacts" ] || { echo "gh: HTTP 502" >&2; exit 1; }
    id=${ep#"$R"/actions/runs/}
    f="$GH_DIR/artifacts-${id%%/*}.json"
    [ -f "$f" ] || { echo '{"artifacts":[]}' >"$GH_DIR/artifacts-none.json"; f="$GH_DIR/artifacts-none.json"; }
    serve "$f" ;;
  "GET $R/actions/artifacts/"*"/zip")
    id=${ep#"$R"/actions/artifacts/}
    cat "$GH_DIR/artifact-${id%%/*}.zip" ;;
  "GET $R/actions/runs/"*) serve "$GH_DIR/run-${ep##*/}.json" ;;
  "GET $R/git/ref/tags/"*)
    tag=${ep#"$R"/git/ref/tags/}
    [ -f "$GH_DIR/tag-${tag//\//%}" ] || nf
    cat "$GH_DIR/tag-${tag//\//%}" ;;
  "POST $R/git/refs")
    [ ! -f "$GH_DIR/fail-ref" ] || exit 1
    if [ -f "$GH_DIR/refuse-ref-once" ]; then
      rm "$GH_DIR/refuse-ref-once"
      echo "gh: Reference update failed (HTTP 422)" >&2
      exit 1
    fi ;;
  "DELETE $R/git/refs/tags/"*) ;;
  *) echo "stub: unexpected gh $method $ep" >&2; exit 22 ;;
esac
SH
cat >"$BIN/curl" <<'SH'
#!/usr/bin/env bash
out="" url="" head=0 nofail=0 fmt=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    -o) out=$2; shift 2 ;;
    -w) fmt=$2; shift 2 ;;
    -H | --connect-timeout | --max-time | --retry) shift 2 ;;
    -fsSI) head=1; shift ;;
    -sSI) head=1 nofail=1; shift ;;
    -sS | -sSL) nofail=1; shift ;;
    http*) url=$1; shift ;;
    *) shift ;;
  esac
done
printf '%s\n' "$url" >>"$CURL_DIR/log"
emit() { if [ -n "$out" ] && [ "$out" != /dev/null ]; then printf '%s' "$1" >"$out"; else printf '%s' "$1"; fi; }
# Without -f an HTTP error is an answer, not a failure: a status line or -w's code.
answer() { # <code> [body]
  emit "${2:-}"
  if [ -n "$fmt" ]; then printf '%b' "${fmt//'%{http_code}'/$1}"; fi
  exit 0
}
# $CURL_DIR/retried-503 prints the 503 a retried read answered first, as curl --retry does.
manifest() { # <file prefix>
  ref=${url##*/manifests/}
  [ "$head" = 1 ] || exit 22
  [ "$nofail" != 1 ] || [ ! -f "$CURL_DIR/retried-503" ] || printf 'HTTP/2 503\r\nDocker-Content-Digest: sha256:stale\r\n\r\n'
  if [ -f "$CURL_DIR/$1-$ref" ]; then
    printf 'HTTP/2 200\r\nDocker-Content-Digest: %s\r\n\r\n' "$(cat "$CURL_DIR/$1-$ref")"
  elif [ "$nofail" = 1 ] && [ -f "$CURL_DIR/status-$ref" ]; then
    printf 'HTTP/2 %s\r\n\r\n' "$(cat "$CURL_DIR/status-$ref")"
  elif [ "$nofail" = 1 ]; then
    printf 'HTTP/2 404\r\n\r\n'
  else
    exit 22
  fi
}
case "$url" in
  https://ghcr.io/token\?scope=repository:o/app:pull | https://ghcr.io/token\?scope=repository:o/app/dashboard:pull \
    | https://ghcr.io/token\?scope=repository:o/app/dashboard-messages:pull \
    | "https://auth.docker.io/token?service=registry.docker.io&scope=repository:o/app:pull") answer 200 '{"token":"stub"}' ;;
  # $CURL_DIR/runner-private refuses the runner package's anonymous token, as GHCR does for a private package.
  https://ghcr.io/token\?scope=repository:o/app-runner:pull)
    if [ -f "$CURL_DIR/runner-private" ]; then
      [ "$nofail" = 1 ] || exit 22
      answer 403 '{"errors":[{"code":"DENIED"}]}'
    fi
    answer 200 '{"token":"stub"}'
    ;;
  https://ghcr.io/v2/o/app/manifests/*) manifest manifest ;;
  https://ghcr.io/v2/o/app-runner/manifests/*) manifest runner-manifest ;;
  https://ghcr.io/v2/o/app/dashboard/manifests/*) manifest dash-manifest ;;
  https://ghcr.io/v2/o/app/dashboard-messages/manifests/*) manifest dashm-manifest ;;
  https://registry-1.docker.io/v2/o/app/manifests/*) manifest hub-manifest ;;
  *)
    # $CURL_DIR/docs holds "<url> <body>" lines, $CURL_DIR/down URLs that do not connect.
    if grep -qxF "$url" "$CURL_DIR/down" 2>/dev/null; then exit 7; fi
    doc=$(awk -v u="$url" '$1 == u { sub(/^[^ ]+ /, ""); print; exit }' "$CURL_DIR/docs" 2>/dev/null)
    if [ -n "$doc" ]; then
      answer 200 "$doc"
    elif grep -qxF "$url" "$CURL_DIR/ok" 2>/dev/null; then
      if [ "$nofail" = 1 ]; then answer 200 '{}'; fi
      emit '{}'
    elif [ "$nofail" = 1 ]; then
      answer 404 '{"error":"Not found"}'
    else
      exit 22
    fi
    ;;
esac
SH
cat >"$BIN/docker" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >>"$DOCKER_LOG"
[ "$1 $2 $3" = "buildx imagetools create" ] && [ "$4" = --metadata-file ] && [ "$6" = -t ] && [ "$#" -eq 8 ] ||
  { echo "stub: unexpected docker $*" >&2; exit 22; }
printf '{"containerimage.descriptor":{"digest":"%s"}}' "${DOCKER_DIGEST:-${8##*@}}" >"$5"
SH
# Verifies a signature only against the identity release-state.sh must
# require, and only for a "<digest> <commit>" line in $COSIGN_DIR/signed
# ($COSIGN_DIR/attested for an SPDX SBOM attestation), answering a mismatch
# as cosign does. $COSIGN_DIR/flaky holds a count of calls to fail first, and
# $COSIGN_DIR/down fails every call, with a transport error.
cat >"$BIN/cosign" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >>"$COSIGN_DIR/log"
id='--certificate-oidc-issuer https://token.actions.githubusercontent.com --certificate-identity-regexp ^https://github\.com/cplieger/ci/\.github/workflows/docker-release\.yaml@ --certificate-github-workflow-repository o/app --certificate-github-workflow-sha'
case "$*" in
  "verify $id "*) n=10 f=signed ;;
  "verify-attestation --type spdxjson $id "*) n=12 f=attested ;;
  *) echo "stub: unexpected cosign $*" >&2; exit 22 ;;
esac
[ "$#" -eq "$n" ] || exit 22
flaky=$(cat "$COSIGN_DIR/flaky" 2>/dev/null || echo 0)
if [ -f "$COSIGN_DIR/down" ] || [ "$flaky" -gt 0 ]; then
  echo "$((flaky - 1))" >"$COSIGN_DIR/flaky"
  printf 'Error: getting signatures: Get "https://ghcr.io/v2/": read: connection reset by peer\nerror during command execution: getting signatures: connection reset by peer\n' >&2
  exit 1
fi
ref=${*: -1} sha=${*: -2:1}
grep -qxF "${ref##*@} $sha" "$COSIGN_DIR/$f" 2>/dev/null && exit 0
printf 'Error: no matching signatures: expected GitHub Workflow SHA not found in certificate\nmain.go:74: error during command execution: no matching signatures: expected GitHub Workflow SHA not found in certificate\n' >&2
exit 1
SH
# npm: `publish` makes the package readable at the curl stub unless
# $NPM_DIR/silent exists; what npm already serves is the curl stub's.
cat >"$BIN/npm" <<'SH'
#!/usr/bin/env bash
printf 'npm %s\n' "$*" >>"$GH_LOG"
case "$*" in
  "pkg set version="*) echo "${3#version=}" >"$NPM_DIR/version" ;;
  "publish --access public --tag dev")
    [ -f "$NPM_DIR/silent" ] || echo "https://registry.npmjs.org/$(jq -r .name package.json)/$(cat "$NPM_DIR/version")" >>"$CURL_DIR/ok" ;;
  *) echo "stub: unexpected npm $*" >&2; exit 22 ;;
esac
SH
chmod 755 "$BIN/gh" "$BIN/curl" "$BIN/docker" "$BIN/cosign" "$BIN/npm"
python3 "$ROOT/scripts/gh_stub.py" "$BIN" --walks
export PATH="$BIN:$PATH" GITHUB_REPOSITORY=o/app GITHUB_SERVER_URL=https://gh GITHUB_RUN_ID=7 READBACK_SLEEP=0 POLL_SECONDS=0

# ── Fixture: a two-branch Go repo with a nested lane ─────────────────────────
O="$WORK/origin"
git init -q -b main "$O"
commit_in() { # <repo> <message> [file=content ...]
  local repo="$1" msg="$2" kv
  shift 2
  for kv in "$@"; do
    mkdir -p "$(dirname "$repo/${kv%%=*}")"
    printf '%s\n' "${kv#*=}" >"$repo/${kv%%=*}"
    git -C "$repo" add "${kv%%=*}"
  done
  git -C "$repo" commit -q --allow-empty -m "$msg"
  git -C "$repo" rev-parse HEAD
}
promote() { # <T> [subject] -> R on main: tree T's, parents [main, T]
  local m r
  m=$(git -C "$O" rev-parse main)
  r=$(GIT_COMMITTER_DATE=2026-10-01T12:00:00Z git -C "$O" commit-tree "$1^{tree}" -p "$m" -p "$1" -m "${2:-release: promote dev into main}")
  git -C "$O" checkout -q main
  git -C "$O" merge -q --ff-only "$r"
  echo "$r"
}
cp "$ROOT/configs/cliff-stable.toml" "$O/cliff.toml"
C0=$(commit_in "$O" "feat: initial" .gitignore=cliff.toml go.mod='module example.com/app' main.go=v1 go.sum=a \
  yamlenv/go.mod='module example.com/app/yamlenv' yamlenv/y.go=v1)
git -C "$O" tag v1.0.0 "$C0"
git -C "$O" tag yamlenv/v1.0.0 "$C0"
git -C "$O" checkout -q -b dev
D1=$(commit_in "$O" "feat: root api" main.go=v2)
git -C "$O" tag v1.1.0-dev.1 "$D1"
R1=$(promote "$D1")

export REPO_TYPE=go SUBPACKAGES_JSON='[]' GO_LANES_JSON='["yamlenv"]'
pending_at() { # <dir> <channel> -> the state JSON; outputs in $WORK/out
  : >"$WORK/out"
  (cd "$1" && CHANNEL="$2" GITHUB_OUTPUT="$WORK/out" bash "$RS" pending) >"$WORK/pending.log" 2>&1 \
    || fail "pending failed: $(cat "$WORK/pending.log")"
  sed -n 's/^state=//p' "$WORK/out"
}
outkey() { sed -n "s/^$1=//p" "$WORK/out" | head -1; }
kind_at() { # <dir> <state> [repo type] -> the root's kind line the barrier writes from pending's state after its wait; refused on a failure, its log in WORK/kind.log
  local o="$WORK/kind-out"
  : >"$o"
  (cd "$1" && STATE="$2" REPO_TYPE="${3:-go}" GITHUB_OUTPUT="$o" bash "$RS" kind-note) >"$WORK/kind.log" 2>&1 || {
    echo refused
    return 0
  }
  sed -n 's/^kind_note=//p' "$o"
}
lane() { jq -r --arg k "$1" ".[\$k].$2" <<<"$3"; }
# A git whose tag listing number FAIL_TAG_READ alone fails, so a case pins the
# one reader whose failure it injects.
TAG_GIT="$WORK/tag-git"
mkdir -p "$TAG_GIT"
cat >"$TAG_GIT/git" <<SH
#!/usr/bin/env bash
if [ "\$1" = for-each-ref ]; then
  n=\$((\$(cat "$TAG_GIT/n" 2>/dev/null || echo 0) + 1))
  echo "\$n" >"$TAG_GIT/n"
  [ "\$n" -ne "\${FAIL_TAG_READ:?}" ] || { echo "stub: tag listing \$n fails" >&2; exit 91; }
fi
exec "$(command -v git)" "\$@"
SH
chmod 755 "$TAG_GIT/git"
failing_tag_read() { # <N> <command...>
  rm -f "$TAG_GIT/n"
  FAIL_TAG_READ="$1" PATH="$TAG_GIT:$PATH" "${@:2}"
}
# A git whose call number FAIL_GIT_N among those whose argv matches the glob
# FAIL_GIT alone fails; git_calls is how many matched, so a case pins both the
# call it fails and that the run stopped there.
GIT_FAIL="$WORK/git-fail"
mkdir -p "$GIT_FAIL"
cat >"$GIT_FAIL/git" <<SH
#!/usr/bin/env bash
if [[ "\$*" == \${FAIL_GIT:?} ]]; then
  n=\$((\$(cat "$GIT_FAIL/n" 2>/dev/null || echo 0) + 1))
  echo "\$n" >"$GIT_FAIL/n"
  [ "\$n" -ne "\${FAIL_GIT_N:?}" ] || { echo "stub: git \$* fails" >&2; exit 92; }
fi
exec "$(command -v git)" "\$@"
SH
chmod 755 "$GIT_FAIL/git"
# A selector that matches fewer calls than N injects no failure at all, so the
# command under test succeeds and the case records a pass for behaviour it never
# exercised. Each wrapper checks its own count, so no case has to pin it.
selected() { # <stub label> <counter file> <argv glob> <N>
  local got
  got=$(cat "$2" 2>/dev/null || echo 0)
  [ "$got" -ge "$4" ] && return 0
  echo "stub: ${1} ${3} matched ${got} call(s), needed ${4}: this case injected no failure" >&2
  return 91
}
failing_git() { # <argv glob> <N> <command...>
  local rc=0
  rm -f "$GIT_FAIL/n"
  FAIL_GIT="$1" FAIL_GIT_N="$2" PATH="$GIT_FAIL:$PATH" "${@:3}" || rc=$?
  selected git "$GIT_FAIL/n" "$1" "$2" || return $?
  return "$rc"
}
git_calls() { cat "$GIT_FAIL/n" 2>/dev/null || echo 0; }
# The same for jq: call FAIL_JQ_N among those whose argv matches FAIL_JQ fails.
JQ_FAIL="$WORK/jq-fail"
mkdir -p "$JQ_FAIL"
cat >"$JQ_FAIL/jq" <<SH
#!/usr/bin/env bash
if [[ "\$*" == \${FAIL_JQ:?} ]]; then
  n=\$((\$(cat "$JQ_FAIL/n" 2>/dev/null || echo 0) + 1))
  echo "\$n" >"$JQ_FAIL/n"
  [ "\$n" -ne "\${FAIL_JQ_N:?}" ] || { echo "stub: jq \$* fails" >&2; exit 5; }
fi
exec "$(command -v jq)" "\$@"
SH
chmod 755 "$JQ_FAIL/jq"
failing_jq() { # <argv glob> <N> <command...>
  local rc=0
  rm -f "$JQ_FAIL/n"
  FAIL_JQ="$1" FAIL_JQ_N="$2" PATH="$JQ_FAIL:$PATH" "${@:3}" || rc=$?
  selected jq "$JQ_FAIL/n" "$1" "$2" || return $?
  return "$rc"
}
jq_calls() { cat "$JQ_FAIL/n" 2>/dev/null || echo 0; }

chk "P0 R1 has the reconciliation shape" "$(. "$ROOT/scripts/reconciliation.sh" && cd "$O" && is_reconciliation "$R1" && echo yes)" "yes"
s=$(pending_at "$O" stable)
chk "P1 at R a root promotion is pending for the root" "$(lane . commit "$s")" "$R1"
chk "P1 and in this run's range" "$(lane . in_range "$s")|$(outkey root_in_range)|$(outkey in_range_any)" "true|true|true"
chk "P1 the root kind line names the promoted dev build" "$(kind_at "$O" "$s")" 'Promoted from `v1.1.0-dev.1`'
chk "P1 which pending writes itself for a Go root, whose dev tags need no proof" "$(outkey root_kind_note)|$(lane . kind_note "$s")" \
  'Promoted from `v1.1.0-dev.1`|Promoted from `v1.1.0-dev.1`'
s_img=$(REPO_TYPE=docker pending_at "$O" stable)
chk "P1 and leaves to the barrier, which reads the proofs after its wait, for an image root with a promotion pending" "$(outkey root_kind_note)|$(lane . kind_note "$s_img")" "|"
chk "P2 a root-only R leaves the nested lane non-pending" "$(lane yamlenv commit "$s")|$(lane yamlenv in_range "$s")" "|false"
chk "P2 and the lane's kind line is the main-built one" "$(lane yamlenv kind_note "$s")" \
  'Built from `main` between promotions'
chk "P3 the lane matrix lists the root and the lane" "$(outkey lanes)" '[{"key":".","lane":""},{"key":"yamlenv","lane":"yamlenv"}]'
s=$(REPO_TYPE=none pending_at "$O" stable)
chk "P3 a root-less repo's state and lane matrix hold its lanes only" "$(jq -c 'keys' <<<"$s")|$(outkey lanes)|$(outkey root_in_range)" \
  '["yamlenv"]|[{"key":"yamlenv","lane":"yamlenv"}]|false'

S1=$(commit_in "$O" "fix(deps): update module example.org/x" go.sum=b)
s=$(pending_at "$O" stable)
chk "P4 at a later S the promotion is still pending" "$(lane . commit "$s")|$(lane . in_range "$s")" "$R1|true"
chk "P4 and S's kind line says it was built from main" "$(kind_at "$O" "$s")" \
  'Built from `main`, including the promotion of `v1.1.0-dev.1`'
S4_STATE=$s
pending_failing() { # <N> -> ran|refused, a stable pending run at S1 whose tag listing N fails
  (cd "$O" && failing_tag_read "$1" env CHANNEL=stable GITHUB_OUTPUT="$WORK/out" bash "$RS" pending) >"$WORK/pending.log" 2>&1 \
    && echo ran || echo refused
}
kind_failing() { # <N> -> the kind line, or refused, at S1 when the barrier's tag listing N fails for an image root
  failing_tag_read "$1" kind_at "$O" "$S4_STATE" docker
}
# The Go root lists its stable tags (1), its dev tags for the kind line (2),
# then the stable tags below its highest (3).
chk "P11 a stable tag list git cannot read stops the run" "$(pending_failing 1)" "refused"
chk_has "P11 and names the lane" "$(cat "$WORK/pending.log")" "cannot read lane .'s stable tags"
chk "P12 a dev tag list git cannot read for the kind line stops the run" "$(pending_failing 2)" "refused"
chk_has "P12 and names the lane" "$(cat "$WORK/pending.log")" "cannot find lane .'s promoted dev build for its kind line"
chk "P12 and an image root's barrier" "$(kind_failing 1)" "refused"
chk_has "P12 naming the root" "$(cat "$WORK/kind.log")" "cannot find the root's promoted dev build for its kind line"
chk "P13 so does the stable tag list below the highest stable" "$(pending_failing 3)" "refused"
chk_has "P13 and names the lane" "$(cat "$WORK/pending.log")" "cannot read lane .'s stable tags"
pending_git_failing() { # <argv glob> <N> -> ran|refused, a stable pending run at S1 whose Nth matching git call fails
  (cd "$O" && failing_git "$1" "$2" env CHANNEL=stable GITHUB_OUTPUT="$WORK/out" bash "$RS" pending) >"$WORK/pending.log" 2>&1 \
    && echo ran || echo refused
}
chk "P14 a history git cannot walk to the kind line's dev build stops the run" \
  "$(pending_git_failing 'rev-list --topo-order *' 1)|$(git_calls)" "refused|1"
chk_has "P14 and names the lane" "$(cat "$WORK/pending.log")" "cannot find lane .'s promoted dev build for its kind line"
chk "P14 and an image root's barrier" \
  "$(failing_git 'rev-list --topo-order *' 1 kind_at "$O" "$S4_STATE" docker)|$(git_calls)" "refused|1"
chk_has "P14 naming the root" "$(cat "$WORK/kind.log")" "cannot find the root's promoted dev build for its kind line"
# With no dev tag to look for, only kind_note sees git fail to read R's second parent.
git -C "$O" tag -d v1.1.0-dev.1 >/dev/null
got=$(pending_git_failing 'rev-parse *^2' 1)
got_kind=$(failing_git 'rev-parse *^2' 1 kind_at "$O" "$S4_STATE" docker)
git -C "$O" tag v1.1.0-dev.1 "$D1"
chk "P15 a promoted commit git cannot read stops the run" "$got|$(git_calls)" "refused|1"
chk_has "P15 and names the lane" "$(cat "$WORK/pending.log")" "cannot find lane .'s promoted dev build for its kind line"
chk "P15 and an image root's barrier" "$got_kind" "refused"
chk_has "P15 naming the root" "$(cat "$WORK/kind.log")" "cannot find the root's promoted dev build for its kind line"
# An image or TS root's dev tag is a claim, so the kind line names the nearest
# tagged build only when it is proven: an unproven or handed-off claim never
# shipped the build it names.
git -C "$O" tag v1.1.0-dev.2 "$D1"
chk "P20 an image's kind line names the nearest tagged build only when it is proven, else the commit" \
  "$(kind_at "$O" "$S4_STATE" docker)" 'Built from `main`, including the promotion of `dev` at `'"${D1:0:12}"'`'
printf '[{"context":"release/tag/v1.1.0-dev.1","state":"success"}]\n' >"$GH_DIR/statuses-$D1.json"
chk "P20 and names the highest proven one, not a higher unproven claim at the same commit" \
  "$(kind_at "$O" "$S4_STATE" docker)|$(kind_at "$O" "$S4_STATE" ts)" \
  'Built from `main`, including the promotion of `v1.1.0-dev.1`|Built from `main`, including the promotion of `v1.1.0-dev.1`'
printf '[{"context":"ci/build","state":"success"}]\n' >"$GH_DIR/statuses-$D1.json"
printf '[{"context":"release/tag/v1.1.0-dev.1","state":"success"}]\n' >"$GH_DIR/statuses-$D1.json.p2"
touch "$GH_DIR/link-unquoted"
chk "P20 a proof behind an unquoted next link of the statuses, which gh's pager stops at, is read" \
  "$(kind_at "$O" "$S4_STATE" docker)" 'Built from `main`, including the promotion of `v1.1.0-dev.1`'
rm "$GH_DIR/statuses-$D1.json.p2" "$GH_DIR/link-unquoted"
printf '[{"context":"release/handoff/v1.1.0-dev.1","state":"success"}]\n' >"$GH_DIR/statuses-$D1.json"
chk "P20 a handed-off claim is not a proof" "$(kind_at "$O" "$S4_STATE" docker)" \
  'Built from `main`, including the promotion of `dev` at `'"${D1:0:12}"'`'
chk "P20 a Go root's dev tag is its publication, so it needs no receipt" "$(kind_at "$O" "$S4_STATE" go)" \
  'Built from `main`, including the promotion of `v1.1.0-dev.2`'
touch "$GH_DIR/fail-statuses"
chk "P20 statuses GitHub cannot read stop the barrier rather than guess" "$(kind_at "$O" "$S4_STATE" docker)" "refused"
rm "$GH_DIR/fail-statuses" "$GH_DIR/statuses-$D1.json"
chk "P20 a state that is not pending's, malformed or without the root, stops the barrier rather than writing a line" \
  "$(kind_at "$O" '{' docker)|$(grep -c 'STATE is not the pending step' "$WORK/kind.log")|$(kind_at "$O" '{}' docker)|$(grep -c 'STATE is not the pending step' "$WORK/kind.log")" \
  "refused|1|refused|1"
# A proven build below the promoted commit's unproven claims lacks the
# promoted change, so the line names the commit, not that build.
git -C "$O" tag v1.1.0-dev.0 "$C0"
printf '[{"context":"release/tag/v1.1.0-dev.0","state":"success"}]\n' >"$GH_DIR/statuses-$C0.json"
chk "P20 a proven build below the promoted commit's unproven claims is never named" \
  "$(kind_at "$O" "$S4_STATE" docker)" 'Built from `main`, including the promotion of `dev` at `'"${D1:0:12}"'`'
rm "$GH_DIR/statuses-$C0.json"
git -C "$O" tag -d v1.1.0-dev.0 >/dev/null
git -C "$O" tag -d v1.1.0-dev.2 >/dev/null
chk "P16 a lane list that is not JSON stops the run" \
  "$( (cd "$O" && CHANNEL=stable GO_LANES_JSON='["yamlenv"' GITHUB_OUTPUT="$WORK/out" bash "$RS" pending) >"$WORK/pending.log" 2>&1 && echo ran || echo refused)" \
  "refused"
chk_has "P16 and says so" "$(cat "$WORK/pending.log")" "is not a JSON array of lane dirs"
chk "P17 a promotion list git cannot read stops the run" "$(pending_git_failing 'rev-parse --verify --quiet *' 1)|$(git_calls)" "refused|1"
chk_has "P17 and names the lane" "$(cat "$WORK/pending.log")" "cannot tell which of lane .'s promotions on HEAD is pending"
# C0 is checked once for main's promotions past v1.0.0, then once for those up to it.
chk "P18 so does a promotion list git cannot read up to the stable tag" \
  "$(pending_git_failing "rev-parse --verify --quiet ${C0}^{commit}" 2)|$(git_calls)" "refused|2"
chk_has "P18 and names the tag" "$(cat "$WORK/pending.log")" "cannot tell which of lane .'s promotions up to v1.0.0 it published"
chk "P19 a highest stable tag whose ancestry git cannot tell stops the run" \
  "$(pending_git_failing 'merge-base --is-ancestor *' 1)|$(git_calls)" "refused|1"
chk_has "P19 and says git cannot tell, not that HEAD lacks it" "$(cat "$WORK/pending.log")" \
  "git cannot tell whether $C0 is an ancestor of $S1"

W="$WORK/work"
git clone -q "$O" "$W"
git -C "$W" checkout -q dev
s=$(pending_at "$W" dev)
chk "P5 a dev run sees the promotion pending on main" "$(lane . commit "$s")|$(lane . in_range "$s")" "$R1|false"
chk "P5 and writes no kind line" "$(lane . kind_note "$s")|$(lane yamlenv kind_note "$s")" "|"
chk "P5 and names the root's pending commit" "$(outkey root_commit)" "$R1"
dev_floor_at() { # <dir> <pending-version> <pending-commit> -> base|range_from of a root dev compute.sh run
  : >"$WORK/cout"
  (cd "$1" && CHANNEL=dev PENDING_VERSION="$2" PENDING_COMMIT="$3" GO_LANES_JSON='["yamlenv"]' REPO_TYPE=go CLIFF_BIN="$CLIFF" \
    GITHUB_OUTPUT="$WORK/cout" bash "$COMPUTE") >"$WORK/compute.log" 2>&1 || fail "compute.sh failed: $(cat "$WORK/compute.log")"
  printf '%s|%s' "$(sed -n 's/^base=//p' "$WORK/cout")" "$(sed -n 's/^range_from=//p' "$WORK/cout")"
}
commit_in "$W" "fix: a dev fix past the promotion" main.go=v3 >/dev/null
chk "N6 a dev build above a pending promotion reads its change level from that promotion" \
  "$(dev_floor_at "$W" v1.1.0 "$R1")" "v1.2.0|$R1"
git -C "$W" update-ref -d refs/remotes/origin/main
chk "P6 a dev run without origin/main is refused" \
  "$( (cd "$W" && CHANNEL=dev GITHUB_OUTPUT="$WORK/out" bash "$RS" pending) >/dev/null 2>&1 && echo ran || echo refused)" "refused"
: >"$WORK/out"
s=$( (cd "$W" && DEV_ONLY=true CHANNEL=dev GITHUB_OUTPUT="$WORK/out" bash "$RS" pending) >"$WORK/pending.log" 2>&1 && echo ran || echo refused)
chk "P6b a dev-only repository's dev run needs no origin/main and finds nothing pending" \
  "$s|$(outkey any)|$(outkey root_commit)|$(outkey root_in_range)|$(outkey in_range_any)" "ran|false||false|false"
chk_has "P6b and says so for each lane" "$(cat "$WORK/pending.log")" "pending promotion <none>"
chk "P6b an explicit DEV_ONLY=false without origin/main is still refused" \
  "$( (cd "$W" && DEV_ONLY=false CHANNEL=dev GITHUB_OUTPUT="$WORK/out" bash "$RS" pending) >/dev/null 2>&1 && echo ran || echo refused)" "refused"

# ── Numbering and the version arithmetic it feeds ────────────────────────────
number() { # <state> -> the state with versions; outputs in $WORK/out
  : >"$WORK/out"
  (cd "$O" && STATE="$1" CLIFF_SCRIPT="$COMPUTE" CLIFF_BIN="$CLIFF" GO_LANES_JSON='["yamlenv"]' REPO_TYPE=go \
    GITHUB_OUTPUT="$WORK/out" bash "$RS" number) >"$WORK/number.log" 2>&1 || fail "number failed: $(cat "$WORK/number.log")"
  sed -n 's/^state=//p' "$WORK/out"
}
s=$(number "$(pending_at "$O" stable)")
chk "N1 the root promotion is numbered from its feature" "$(outkey root_version)" "v1.1.0"
chk "N1 a lane with nothing pending gets no version" "$(lane yamlenv version "$s")" ""
compute_at() { # <pending-in-range> -> the stable version compute.sh selects at main's head
  : >"$WORK/cout"
  (cd "$O" && CHANNEL=stable PENDING_IN_RANGE="$1" GO_LANES_JSON='["yamlenv"]' REPO_TYPE=go CLIFF_BIN="$CLIFF" \
    GITHUB_OUTPUT="$WORK/cout" bash "$COMPUTE") >/dev/null 2>&1 || fail "compute.sh failed"
  sed -n 's/^base=//p' "$WORK/cout"
}
chk "N2 the pending range the state reports publishes the promotion's version" "$(compute_at "$(lane . in_range "$s")")" "v1.1.0"
chk "N2 the same main run with nothing pending is capped at a patch" "$(compute_at false)" "v1.0.1"
git -C "$O" tag v1.1.0 "$S1"
rm -rf "$WORK/stale"
git clone -q "$O" "$WORK/stale"
git -C "$WORK/stale" checkout -q --detach "$R1"
chk "P10 a stable run behind the highest stable tag is refused" \
  "$( (cd "$WORK/stale" && CHANNEL=stable GITHUB_OUTPUT="$WORK/out" bash "$RS" pending) >"$WORK/stale.log" 2>&1 && echo ran || echo refused)" "refused"
chk_has "P10 naming the tag it is behind" "$(cat "$WORK/stale.log")" "the highest stable tag v1.1.0 is on $S1, which HEAD does not contain"

git -C "$O" checkout -q dev
D2=$(commit_in "$O" "fix(yamlenv): parse anchors" yamlenv/y.go=v2)
git -C "$O" tag yamlenv/v1.0.1-dev.1 "$D2"
D3=$(commit_in "$O" "fix(deps): update module example.org/x" go.sum=b)
R2=$(promote "$D3")
s=$(pending_at "$O" stable)
chk "P7 a nested-only R leaves the root non-pending" "$(lane . commit "$s")|$(lane . in_range "$s")" "|false"
chk "P7 and the root's kind line is the main-built one" "$(kind_at "$O" "$s")" \
  'Built from `main` between promotions'
chk "P7 and names no root pending commit" "$(outkey root_commit)" ""
s_img=$(REPO_TYPE=docker pending_at "$O" stable)
chk "P7 an image root with no promotion pending takes pending's main-built line, which names no dev build" \
  "$(outkey root_kind_note)|$(lane . kind_note "$s_img")" \
  'Built from `main` between promotions|Built from `main` between promotions'
chk "P8 a nested-only R is the lane's pending promotion" "$(lane yamlenv commit "$s")|$(lane yamlenv in_range "$s")" "$R2|true"
chk "P8 with the lane's dev build in its kind line" "$(lane yamlenv kind_note "$s")" 'Promoted from `yamlenv/v1.0.1-dev.1`'
# in_list's own read of the lane list, selected by its argv rather than by a
# position among every jq call carrying the lane name: path-significance.sh
# names the lane too, so counting those moves this target whenever the lane
# loop stops running it once per lane. The two matches are R1's and R2's.
got=$( (cd "$O" && failing_jq '*--arg v yamlenv --argjson a *' 2 env CHANNEL=stable GITHUB_OUTPUT="$WORK/out" bash "$RS" pending) >"$WORK/pending.log" 2>&1 \
  && echo ran || echo refused)
chk "P20 a lane list jq cannot read for the lane's promotion stops the run, not read as unaffected" "$got" "refused"
chk_has "P20 naming what it could not read" "$(cat "$WORK/pending.log")" "cannot read go_modules_to_release of ${R2}^1..${R2} '[\"yamlenv\"]' as a JSON array"
chk_has "P20 and the lane" "$(cat "$WORK/pending.log")" "cannot tell which of lane yamlenv's promotions on HEAD is pending"
s=$(number "$s")
chk "N3 a fixes-only lane promotion is numbered the next lane minor" "$(lane yamlenv version "$s")" "yamlenv/v1.1.0"
chk "N3 and the root gets no version" "$(outkey root_version)" ""
rm -rf "$WORK/work-n5"
git clone -q "$O" "$WORK/work-n5"
git -C "$WORK/work-n5" checkout -q dev
chk "N7 a root dev build with nothing pending reads from H's commit, past the nested-only promotion newer than it" \
  "$(dev_floor_at "$WORK/work-n5" "" "")" "v1.2.0|$S1"

# ── Publication: a pending promotion publishes its lanes on its own ──────────
publish_at() { # <dir> <root_changed> <subs> <mods> <state> [channel] -> outputs in $WORK/out; EXIT=n on failure
  : >"$WORK/out"
  (cd "$1" && CHANNEL="${6:-stable}" STATE="$5" ROOT_CHANGED="$2" SUBPACKAGES_TO_PUBLISH="$3" GO_MODULES_TO_RELEASE="$4" \
    GITHUB_OUTPUT="$WORK/out" bash "$RS" publish) >"$WORK/publish.log" 2>&1 || echo "EXIT=$?"
}
publish_sets() { echo "$(outkey root_changed)|$(outkey subpackages_to_publish)|$(outkey go_modules_to_release)"; }
chk "Q1 a pending nested lane is added to the lane releases" "$(publish_at "$O" false '[]' '[]' "$s")$(publish_sets)" 'false|[]|["yamlenv"]'
chk "Q1 once" "$(publish_at "$O" true '[]' '["yamlenv"]' "$s")$(publish_sets)" 'true|[]|["yamlenv"]'
chk "Q1 never on a dev run" "$(publish_at "$O" false '[]' '[]' "$s" dev)" "EXIT=1"
chk "Q5 a state that is not JSON publishes nothing" "$(publish_at "$O" false '[]' '[]' '{"."')" "EXIT=1"
chk_has "Q5 and says so" "$(cat "$WORK/publish.log")" "STATE is not the pending step's state"
chk "Q6 a root entry whose stable commit jq cannot list publishes nothing" \
  "$(publish_at "$O" false '[]' '[]' "{\".\":{\"in_range\":true,\"commit\":\"$R1\",\"h_commit\":{},\"h_tag\":\"\"}}")" "EXIT=1"
chk_has "Q6 and says so" "$(cat "$WORK/publish.log")" "cannot list the root's promotions past its stable tag up to $R1"
chk "N4 nor is one numbered" \
  "$( (cd "$O" && STATE='{"."' CLIFF_SCRIPT="$COMPUTE" GITHUB_OUTPUT="$WORK/out" bash "$RS" number) >"$WORK/number.log" 2>&1 && echo ran || echo refused)" \
  "refused"
chk_has "N4 and says so" "$(cat "$WORK/number.log")" "STATE is not the pending step's state"

# A first promotion whose release failed before any tag, then a docs-only S:
# S's own diff ships nothing, so only the pending promotion can publish it.
G="$WORK/tagless"
git init -q -b main "$G"
cp "$ROOT/configs/cliff-stable.toml" "$G/cliff.toml"
commit_in "$G" "chore: initial" .gitignore=cliff.toml go.mod='module example.com/g' main.go=v1 >/dev/null
git -C "$G" checkout -q -b dev
GT=$(commit_in "$G" "feat: first api" main.go=v2)
git -C "$G" checkout -q main
GR=$(git -C "$G" commit-tree "$GT^{tree}" -p main -p "$GT" -m "release: promote dev into main")
git -C "$G" merge -q --ff-only "$GR"
GS=$(commit_in "$G" "docs: describe the api" README.md=api)
: >"$WORK/out"
(cd "$G" && REPO_TYPE=go GO_LANES_JSON='[]' CHANNEL=stable GITHUB_OUTPUT="$WORK/out" bash "$RS" pending) >/dev/null 2>&1 \
  || fail "pending failed in the tagless fixture"
GSTATE=$(outkey state)
chk "Q2 the failed promotion is pending at the docs-only S" "$(lane . commit "$GSTATE")|$(lane . in_range "$GSTATE")" "$GR|true"
: >"$WORK/out"
(cd "$G" && BEFORE="$GR" HEAD="$GS" ANCHOR_SHA="" CHANNEL=stable REPO_TYPE=go SUBPACKAGES_JSON='[]' GO_LANES_JSON='[]' \
  GITHUB_OUTPUT="$WORK/out" GITHUB_STEP_SUMMARY=/dev/null bash "$ROOT/scripts/path-significance.sh") >/dev/null 2>&1 \
  || fail "path-significance failed in the tagless fixture"
chk "Q2 S's own diff ships nothing" "$(outkey root_changed)" "false"
q_out=$(REPO_TYPE=go GO_LANES_JSON='[]' publish_at "$G" false '[]' '[]' "$GSTATE")
chk "Q3 the pending promotion makes the root publish" "$q_out$(publish_sets)" 'true|[]|[]'
q_rc=$(outkey root_changed)
chk "Q3 and Select version releases S" "$(select_out stable normal "$q_rc" '[]' "" v1.0.0 | cut -d' ' -f2)" "release=true"

# Two promotions past the root's stable tag, the first's run failed: R1 changed
# only the web subpackage, R2 only the root. R2's run owes both.
U="$WORK/two-promotions"
git init -q -b main "$U"
cp "$ROOT/configs/cliff-stable.toml" "$U/cliff.toml"
U0=$(commit_in "$U" "chore: initial" .gitignore=cliff.toml go.mod='module example.com/u' main.go=v1 \
  web/jsr.json='{"name":"@o/web"}' web/package.json='{"name":"@o/web"}' web/index.ts=v1)
git -C "$U" checkout -q -b dev
UT1=$(commit_in "$U" "feat(web): add api" web/index.ts=v2)
git -C "$U" checkout -q main
UR1=$(git -C "$U" commit-tree "$UT1^{tree}" -p main -p "$UT1" -m "release: promote dev into main")
git -C "$U" merge -q --ff-only "$UR1"
git -C "$U" checkout -q dev
UT2=$(commit_in "$U" "feat: root behaviour" main.go=v2)
git -C "$U" checkout -q main
UR2=$(git -C "$U" commit-tree "$UT2^{tree}" -p main -p "$UT2" -m "release: promote dev into main")
git -C "$U" merge -q --ff-only "$UR2"
u_publish() { # -> root_changed|subpackages_to_publish of a stable run at UR2 triggered by UR2's push
  : >"$WORK/out"
  (cd "$U" && REPO_TYPE=go SUBPACKAGES_JSON='["web"]' GO_LANES_JSON='[]' CHANNEL=stable GITHUB_OUTPUT="$WORK/out" \
    bash "$RS" pending) >/dev/null 2>&1 || fail "pending failed in the two-promotion fixture"
  local st
  st=$(outkey state)
  : >"$WORK/out"
  (cd "$U" && BEFORE="$UR1" HEAD="$UR2" ANCHOR_SHA="" CHANNEL=stable REPO_TYPE=go SUBPACKAGES_JSON='["web"]' GO_LANES_JSON='[]' \
    GITHUB_OUTPUT="$WORK/out" GITHUB_STEP_SUMMARY=/dev/null bash "$ROOT/scripts/path-significance.sh") >/dev/null 2>&1 \
    || fail "path-significance failed in the two-promotion fixture"
  local trig_rc trig_subs
  trig_rc=$(outkey root_changed) trig_subs=$(outkey subpackages_to_publish)
  REPO_TYPE=go SUBPACKAGES_JSON='["web"]' GO_LANES_JSON='[]' publish_at "$U" "$trig_rc" "$trig_subs" '[]' "$st" >/dev/null
  echo "$(lane . commit "$st")|$trig_subs|$(outkey root_changed)|$(outkey subpackages_to_publish)"
}
chk "Q4 tagless: R2 is the pending promotion and its own push names no subpackage" "$(u_publish | cut -d'|' -f1,2)" "$UR2|[]"
chk "Q4 tagless: the run publishes the root and the subpackage R1 changed" "$(u_publish | cut -d'|' -f3,4)" 'true|["web"]'
git -C "$U" tag v1.0.0 "$U0"
chk "Q4 with a stable tag below both: the same" "$(u_publish | cut -d'|' -f3,4)" 'true|["web"]'
git -C "$U" tag v1.1.0 "$UR1"
chk "Q4 a promotion its own run published is not owed again" "$(u_publish | cut -d'|' -f3,4)" 'true|[]'

# ── Ahead: a dev build of a library lane must ship past its stable ──────────
# The same update landed on main (cutting a stable) and then on dev: dev's build
# would be numbered the next minor and rank above an equal-code stable.
K="$WORK/ahead"
git init -q -b main "$K"
commit_in "$K" "chore: initial" go.mod='module example.com/k' main.go=v1 \
  yamlenv/go.mod='module example.com/k/yamlenv' yamlenv/y.go=v1 >/dev/null
git -C "$K" tag v1.0.0
git -C "$K" tag yamlenv/v1.0.0
git -C "$K" branch dev
commit_in "$K" "fix(deps): update dependency go" go.mod='module example.com/k go 1.27.2' \
  yamlenv/y.go=v2 >/dev/null
git -C "$K" tag v1.0.1
git -C "$K" tag yamlenv/v1.0.1
git -C "$K" checkout -q dev
commit_in "$K" "chore(deps): update dependency go (dev)" go.mod='module example.com/k go 1.27.2' \
  yamlenv/y.go=v2 .github/workflows/ci.yaml=synced >/dev/null
ahead_at() { # <type> <root_changed> <subs to publish> <mods> [subpackages] [channel] -> root|subs|mods, or EXIT=n
  : >"$WORK/out"
  (cd "$K" && CHANNEL="${6:-dev}" REPO_TYPE="$1" ROOT_CHANGED="$2" SUBPACKAGES_TO_PUBLISH="$3" \
    GO_MODULES_TO_RELEASE="$4" SUBPACKAGES_JSON="${5:-[]}" GO_LANES_JSON='["yamlenv"]' GITHUB_OUTPUT="$WORK/out" \
    bash "$RS" ahead) >"$WORK/ahead.log" 2>&1 || {
      echo "EXIT=$?"
      return 0
    }
  echo "$(outkey root_changed)|$(outkey subpackages_to_publish)|$(outkey go_modules_to_release)"
}
chk "A1 a go root and lane shipping their stables' code cut no dev build" "$(ahead_at go true '[]' '["yamlenv"]')" 'false|[]|[]'
chk_has "A1 and the run says why" "$(cat "$WORK/ahead.log")" "lane .: HEAD ships the code of v1.0.1"
chk "A2 a ts root without subpackages is a library too" "$(ahead_at ts true '[]' '[]')" 'false|[]|[]'
chk "A3 an image root keeps its build, which a promotion re-tags" "$(ahead_at docker true '[]' '["yamlenv"]')" 'true|[]|[]'
chk "A4 a root and the subpackages sharing its version, all at the stable's code, cut no dev build" \
  "$(ahead_at go true '["web"]' '[]' '["web"]')" 'false|[]|[]'
chk "A4 nor does a subpackage-only change equal to the stable" "$(ahead_at ts false '["web"]' '[]' '["web"]')" 'false|[]|[]'
chk "A5 a lane the run does not release stays out" "$(ahead_at go false '[]' '[]')" 'false|[]|[]'
chk "A6 a stable run is refused" "$(ahead_at go true '[]' '[]' '[]' stable)" "EXIT=1"
chk "A14 a tag list git cannot read stops the run" "$(GIT_DIR="$WORK/no-repo" ahead_at go true '[]' '[]')" "EXIT=1"
chk_has "A14 and names the lane" "$(cat "$WORK/ahead.log")" "cannot read lane .'s stable tags"
chk "A15 a dev tag list git cannot read stops the run" "$(failing_tag_read 2 ahead_at go true '[]' '[]')" "EXIT=1"
chk_has "A15 and names the lane" "$(cat "$WORK/ahead.log")" "cannot read lane .'s dev tags"
chk "A16 a lane set that is not JSON stops the run" "$(ahead_at go false '[]' '["yamlenv"')" "EXIT=1"
chk_has "A16 and says so" "$(cat "$WORK/ahead.log")" "GO_MODULES_TO_RELEASE '[\"yamlenv\"' is not a JSON array of lane dirs"
# Dev first: a dev build of an earlier update outranks the stable and lacks
# this one, so consumers on it need a newer dev build.
git -C "$K" tag v1.1.0-dev.1 dev~1
git -C "$K" tag yamlenv/v1.1.0-dev.1 dev~1
chk "A11 a lane with a dev tag above its stable keeps its build" "$(ahead_at go true '[]' '["yamlenv"]')" 'true|[]|["yamlenv"]'
chk "A11 and so does a root sharing its version with subpackages" \
  "$(ahead_at go true '["web"]' '[]' '["web"]')" 'true|["web"]|[]'
# A TS root's claim at HEAD, never proven, ranks above the stable too, so the
# build that resumes it (compute.sh's RESUME) is kept, not dropped.
git -C "$K" tag v1.1.0-dev.2 dev
chk "A18 a TS root holding an unproven claim at HEAD above its stable keeps its build" "$(ahead_at ts true '[]' '[]')" 'true|[]|[]'
git -C "$K" tag -d v1.1.0-dev.2 >/dev/null
git -C "$K" tag -d v1.1.0-dev.1 yamlenv/v1.1.0-dev.1 >/dev/null
git -C "$K" tag v1.0.1-dev.1 dev~1
git -C "$K" tag yamlenv/v1.0.1-dev.1 dev~1
chk "A12 a dev tag at the stable's own core ranks below it and keeps nothing" \
  "$(ahead_at go true '[]' '["yamlenv"]')" 'false|[]|[]'
git -C "$K" tag -d v1.0.1-dev.1 yamlenv/v1.0.1-dev.1 >/dev/null
git -C "$K" checkout -q --detach dev
commit_in "$K" "feat(web): widget" web/w.ts=v1 >/dev/null
chk "A13 a subpackage change past the stable keeps the shared version's build" \
  "$(ahead_at go false '["web"]' '[]' '["web"]')" 'false|["web"]|[]'
git -C "$K" checkout -q dev
commit_in "$K" "feat: root api" main.go=v2 >/dev/null
chk "A7 a shipped root change past the stable builds" "$(ahead_at go true '[]' '["yamlenv"]')" 'true|[]|[]'
commit_in "$K" "feat(yamlenv): anchors" yamlenv/y.go=v3 >/dev/null
chk "A8 a shipped lane change past its stable builds" "$(ahead_at go true '[]' '["yamlenv"]')" 'true|[]|["yamlenv"]'
# in_list's own read, as at P20: the lane name alone also matches the jq call
# path-significance.sh makes per lane, so a count over those moves this target.
chk "A17 a lane list jq cannot read stops the run, not dropping the lane's build" \
  "$(failing_jq '*--arg v yamlenv --argjson a *' 1 ahead_at go true '[]' '["yamlenv"]')" "EXIT=1"
chk_has "A17 naming what it could not read" "$(cat "$WORK/ahead.log")" "cannot read go_modules_to_release of yamlenv/v1.0.1..HEAD"
git -C "$K" tag -d yamlenv/v1.0.0 yamlenv/v1.0.1 >/dev/null
git -C "$K" tag -d v1.0.0 v1.0.1 >/dev/null
git -C "$K" checkout -q --detach dev~2
chk "A9 with no stable tag the equal-code build of A1 is cut" "$(ahead_at go true '[]' '["yamlenv"]')" 'true|[]|["yamlenv"]'

git -C "$O" checkout -q -b impostor "$S1"
WRONG=$(git -C "$O" commit-tree "$D3^{tree}" -p "$S1" -p "$D3" -m "Merge branch 'dev'")
git -C "$O" merge -q --ff-only "$WRONG"
s=$(pending_at "$O" stable)
chk "P9 a merge with another subject is no promotion" "$(lane . commit "$s")|$(lane yamlenv commit "$s")" "|"
git -C "$O" checkout -q main

# ── Receipts and the repair they owe ─────────────────────────────────────────
git -C "$O" tag yamlenv/v1.1.0 "$R2"
STATE_R2=$(pending_at "$O" stable)
chk "R0 the lane's repair kind line is its promotion's" "$(lane yamlenv repair_kind_note "$STATE_R2")" \
  'Promoted from `yamlenv/v1.0.1-dev.1`'
chk "R0 a Go root's is main-built with the promotion it carried" "$(lane . repair_kind_note "$STATE_R2")|$(lane . repair_commit "$STATE_R2")" \
  'Built from `main`, including the promotion of `v1.1.0-dev.1`|'"$R1"
chk "R0 an image root's is left to receipts, which hold a token" \
  "$(lane . repair_kind_note "$(REPO_TYPE=docker pending_at "$O" stable)")" ""
printf '[{"context":"release/complete/v1.1.0","state":"success"}]\n' >"$GH_DIR/statuses-$S1.json"
printf '[{"context":"release/complete/yamlenv/v1.1.0","state":"pending"},{"context":"release/tag/yamlenv/v1.1.0","state":"success"}]\n' >"$GH_DIR/statuses-$R2.json"
cat >"$GH_DIR/pulls.json" <<JSON
[
  {"updated_at": "2026-10-01T10:00:00Z", "merged_at": "2026-10-01T10:00:00Z", "head": {"ref": "renovate/main-golang-x-net"}, "labels": [{"name": "security"}], "merge_commit_sha": "aaa1000000000000000000000000000000000000"},
  {"updated_at": "2026-10-01T10:00:00Z", "merged_at": "2026-10-01T10:00:00Z", "head": {"ref": "fix/tls"}, "labels": [{"name": "security"}], "merge_commit_sha": "bbb2000000000000000000000000000000000000"},
  {"updated_at": "2026-10-01T10:00:00Z", "merged_at": null, "head": {"ref": "renovate/main-golang-x-crypto"}, "labels": [{"name": "security"}], "merge_commit_sha": "ccc3000000000000000000000000000000000000"},
  {"updated_at": "2026-10-01T10:00:00Z", "merged_at": "2026-10-01T10:00:00Z", "head": {"ref": "renovate/main-weekly"}, "labels": [{"name": "dependencies"}], "merge_commit_sha": "ddd4000000000000000000000000000000000000"}
]
JSON
receipts() { # -> the repairs JSON; outputs in $WORK/out
  : >"$WORK/out"
  (cd "$O" && STATE="$STATE_R2" GITHUB_OUTPUT="$WORK/out" bash "$RS" receipts) >"$WORK/receipts.log" 2>&1 || {
    echo "EXIT"
    return 0
  }
  outkey repairs
}
r=$(receipts)
chk "R1 only the tag without its receipt is repaired" "$(jq -r '[.[].tag] | join(" ")' <<<"$r")" "yamlenv/v1.1.0"
chk "R1 at its own commit, on the lane site" "$(jq -r '.[0] | "\(.commit) \(.site) \(.lane) \(.key)"' <<<"$r")" "$R2 lane yamlenv yamlenv"
chk "R1 with its kind line" "$(jq -r '.[0].kind_note' <<<"$r")" 'Promoted from `yamlenv/v1.0.1-dev.1`'
mv "$GH_DIR/statuses-$S1.json" "$GH_DIR/statuses-$S1.json.p2"
printf '[{"context":"ci/build","state":"success"}]\n' >"$GH_DIR/statuses-$S1.json"
touch "$GH_DIR/link-unquoted"
r=$(receipts)
mv "$GH_DIR/statuses-$S1.json.p2" "$GH_DIR/statuses-$S1.json"
rm "$GH_DIR/link-unquoted"
chk "R1 a receipt behind an unquoted next link of the statuses, which gh's pager stops at, is read" \
  "$(jq -r '[.[].tag] | join(" ")' <<<"$r")" "yamlenv/v1.1.0"
chk "R24 a lane's repair owes no image assets" "$(outkey repair_images)" "[]"
chk "R26 a state that is not JSON repairs nothing" "$(STATE_R2='{"."' receipts)" "EXIT"
chk_has "R26 and says so" "$(cat "$WORK/receipts.log")" "STATE is not the pending step's state"
# Receipts skip a lane with no stable tag; the notes floor reads every lane.
chk "R29 a lane entry the notes floor cannot read repairs nothing" \
  "$(STATE_R2=$(jq -c '. + {"x": {"h_tag": "", "h_commit": {}}}' <<<"$STATE_R2") receipts)" "EXIT"
chk_has "R29 and says so" "$(cat "$WORK/receipts.log")" "could not date the notes ranges of this run"
cp "$GH_DIR/statuses-$S1.json" "$WORK/statuses-s1.saved"
echo '[]' >"$GH_DIR/statuses-$S1.json"
r=$(REPO_TYPE=docker receipts)
chk "R24 an image repo repairing its root and a lane hands only the image's to repair-assets" \
  "$(jq -r '[.[].site] | sort | join(" ")' <<<"$r")|$(outkey repair_images | jq -r '[.[] | "\(.site) \(.tag) \(.commit)"] | join(",")')" \
  "docker lane|docker v1.1.0 $S1"
chk "R24 the root's repair kind line names its promotion's dev build only once proven" \
  "$(jq -r '.[] | select(.key == ".") | .kind_note' <<<"$r")" 'Built from `main`, including the promotion of `dev` at `'"${D1:0:12}"'`'
printf '[{"context":"release/tag/v1.1.0-dev.1","state":"success"}]\n' >"$GH_DIR/statuses-$D1.json"
r=$(REPO_TYPE=docker receipts)
chk "R24 and names the proven one" "$(jq -r '.[] | select(.key == ".") | .kind_note' <<<"$r")" \
  'Built from `main`, including the promotion of `v1.1.0-dev.1`'
rm "$GH_DIR/statuses-$D1.json"
mv "$WORK/statuses-s1.saved" "$GH_DIR/statuses-$S1.json"
chk "R2 only merged Renovate security PRs are marked" "$(outkey security_shas)" "aaa1000000000000000000000000000000000000"
cat >"$GH_DIR/pulls-dev.json" <<JSON
[
  {"updated_at": "2026-10-01T10:00:00Z", "merged_at": "2026-10-01T10:00:00Z", "head": {"ref": "renovate/dev-golang-x-net"}, "labels": [{"name": "security"}], "merge_commit_sha": "eee5000000000000000000000000000000000000"},
  {"updated_at": "2026-10-01T10:00:00Z", "merged_at": "2026-10-01T10:00:00Z", "head": {"ref": "renovate/dev-weekly"}, "labels": [{"name": "dependencies"}], "merge_commit_sha": "fff6000000000000000000000000000000000000"},
  {"updated_at": "2026-10-01T10:00:00Z", "merged_at": "2026-10-01T10:00:00Z", "head": {"ref": "renovate/dev-golang-x-net"}, "labels": [{"name": "security"}], "merge_commit_sha": "aaa1000000000000000000000000000000000000"}
]
JSON
r=$(receipts)
chk "R2 a security PR merged into dev is marked too, each SHA once" "$(outkey security_shas)" "aaa1000000000000000000000000000000000000 eee5000000000000000000000000000000000000"
mv "$GH_DIR/pulls-dev.json" "$GH_DIR/pulls-dev.json.p2"
jq -n '[range(100) | {merged_at: "2099-01-02T10:00:00Z", updated_at: "2099-01-02T10:00:00Z", head: {ref: "fix/d\(.)"}, labels: [], merge_commit_sha: ("d" + (. + 1000 | tostring) + "00000000000000000000000000000000000")}]' >"$GH_DIR/pulls-dev.json"
r=$(receipts)
chk "R2 a dev security PR behind 100 newer closures is still marked" "$(outkey security_shas)" "aaa1000000000000000000000000000000000000 eee5000000000000000000000000000000000000"
rm "$GH_DIR/pulls-dev.json" "$GH_DIR/pulls-dev.json.p2"
cp "$GH_DIR/pulls.json" "$GH_DIR/pulls.saved"
jq -n '[range(100) | {merged_at: "2099-01-02T10:00:00Z", updated_at: "2099-01-02T10:00:00Z", head: {ref: "fix/n\(.)"}, labels: [], merge_commit_sha: ("f" + (. + 1000 | tostring) + "00000000000000000000000000000000000")}]' >"$GH_DIR/pulls.json"
cp "$GH_DIR/pulls.saved" "$GH_DIR/pulls.json.p2"
r=$(receipts)
chk "R2 a security PR behind 100 newer closures is still marked" "$(outkey security_shas)" "aaa1000000000000000000000000000000000000"
cp "$GH_DIR/pulls.json" "$GH_DIR/pulls.filler"
jq -n '[range(3) | {merged_at: "2099-01-02T10:00:00Z", updated_at: "2099-01-02T10:00:00Z", head: {ref: "fix/s\(.)"}, labels: [], merge_commit_sha: ("c" + (. + 1000 | tostring) + "00000000000000000000000000000000000")}]' >"$GH_DIR/pulls.json"
r=$(receipts)
chk "R2 a security PR behind a page shorter than 100 is still marked" "$(outkey security_shas)" "aaa1000000000000000000000000000000000000"
# R2b: the Link header is the only end, and the only route to a later page, so
# an empty page advertising one is followed to the merges behind it.
: >"$GH_LOG"
echo '[]' >"$GH_DIR/pulls.json"
r=$(receipts)
chk "R2b an empty page advertising a next page is followed" "$(outkey security_shas)" "aaa1000000000000000000000000000000000000"
chk "R2b and the advertised token is what it asks for" "$(grep -c '&after=p2$' "$GH_LOG" || true)" "1"
# R2c: a next target off the API base would send this run's token elsewhere, and
# reading it as the end would publish a prefix of the listing as the whole of it.
for target in "https://evil.example/repos/o/app/pulls?state=closed" \
  "http://api.github.com/repos/o/app/pulls?state=closed" \
  "https://user:pw@api.github.com/repos/o/app/pulls?state=closed" \
  "https://api.github.com/https://evil.example/steal?t=1" \
  "/https://evil.example/steal?t=1" \
  "https://api.github.com/-X?page=2" \
  "https://api.github.com/" \
  "/"; do
  chk "R2c a next page off the API base fails the read ($target)" \
    "$(LINK_OVERRIDE=$target receipts)" "EXIT"
done
chk "R2d a next page the read already took fails it" \
  "$(LINK_OVERRIDE="https://api.github.com/repos/o/app/pulls?state=closed&base=main&sort=updated&direction=desc&per_page=100&page=1" receipts)" "EXIT"
chk_has "R2d and the operator sees the repeated target as the cause" "$(cat "$WORK/receipts.log")" \
  "was already read in this listing"
# R2d: the first page is a page this walk has read, so a target cycling back to
# it is refused before it is requested rather than on the lap after.
: >"$GH_LOG"
chk "R2d the first page is refused as a repeat without a second request for it" \
  "$(LINK_OVERRIDE="https://api.github.com/repos/o/app/pulls?state=closed&base=main&sort=updated&direction=desc&per_page=100&page=1" receipts)|$(grep -c 'pulls?state=closed&base=main' "$GH_LOG" || true)" \
  "EXIT|1"
# R2d: a target is compared as spelled, since a cursor's parameter order can
# be the server's to read: the same parameters in another order are requested,
# and the cycle they start is refused on the next lap.
: >"$GH_LOG"
chk "R2d a target spelled with its query parameters in another order is another page" \
  "$(LINK_OVERRIDE="https://api.github.com/repos/o/app/pulls?base=main&direction=desc&per_page=100&sort=updated&state=closed" receipts)|$(grep -c 'pulls?base=main' "$GH_LOG" || true)" \
  "EXIT|1"
chk_has "R2d and its repeat names the target as the cause" "$(cat "$WORK/receipts.log")" \
  "pulls?base=main&direction=desc&per_page=100&sort=updated&state=closed was already read"
chk "R2e a listing longer than the page cap fails the read" \
  "$(SECURITY_PAGE_CAP=1 receipts)" "EXIT"
chk_has "R2e and the operator sees the cap as the cause" "$(cat "$WORK/receipts.log")" \
  "::error::the closed pull requests of main were not read whole: ghrest.py: repos/o/app/pulls?state=closed&base=main&sort=updated&direction=desc: 1 pages did not reach the end"
chk "R2f a listing that outlasts the deadline fails the read" \
  "$(SECURITY_SCAN_SECONDS=0 receipts)" "EXIT"
chk_has "R2f and the operator sees the budget as the cause" "$(cat "$WORK/receipts.log")" \
  "::error::the closed pull requests of main did not end within 0s"
mv "$GH_DIR/pulls.filler" "$GH_DIR/pulls.json"
jq '.[-1].updated_at = "2000-01-01T00:00:00Z"' "$GH_DIR/pulls.json" >"$GH_DIR/pulls.old" && mv "$GH_DIR/pulls.old" "$GH_DIR/pulls.json"
: >"$GH_LOG"
r=$(receipts)
chk "R2 a page ending before every notes range stops the read" "$(outkey security_shas)|$(grep -c '&after=p2$' "$GH_LOG" || true)" "|0"
# R2h: a next target the walker refuses is never handed to gh. `gh api` takes
# any argument holding '://' as the whole request URL, expands {owner} and
# {repo}, and picks its own host, so such a target must not reach it at all.
for target in "https://api.github.com/https://evil.example/steal?t=1" \
  "/https://evil.example/steal?t=1" \
  "https://api.github.com/repos/{owner}/app/pulls?state=closed&base=main&sort=updated&direction=desc&after=p2" \
  "https://api.github.com///evil.example/steal?t=1"; do
  : >"$GH_LOG"
  chk "R2h a refused next target is not requested ($target)" \
    "$(LINK_OVERRIDE=$target receipts)|$(grep -c 'evil\|{owner}' "$GH_LOG" || true)" "EXIT|0"
  chk_has "R2h and the walker names it as the cause ($target)" "$(cat "$WORK/receipts.log")" "were not read whole: ghrest.py:"
done
# R2g: one scan budget covers both bases, so a slow main leaves dev the rest of
# it and the control, not the job timeout, stops the read.
: >"$GH_DIR/slow-main"
chk "R2g one scan budget covers main and dev together" "$(SECURITY_SCAN_SECONDS=1 receipts)" "EXIT"
rm -f "$GH_DIR/slow-main"
# R2g: the deadline bounds the request in flight, not only the next one's
# start: a terminal dev page that answers after the budget publishes nothing.
: >"$GH_DIR/slow-dev"
started=$SECONDS
chk "R2g a dev page answering past the budget fails the read" "$(SECURITY_SCAN_SECONDS=2 receipts)" "EXIT"
chk "R2g and its request is cut at the budget, not waited out" "$((SECONDS - started < 4))" "1"
chk_has "R2g and the operator sees the budget as the cause" "$(cat "$WORK/receipts.log")" \
  "the closed pull requests of dev were not read whole"
rm -f "$GH_DIR/slow-dev"
# R2i: a page that is not an array of pull requests fails the read rather than
# ending it: `{}` and an empty body would otherwise select nothing and stop.
cp "$GH_DIR/pulls.json" "$GH_DIR/pulls.kept"
cp "$GH_DIR/pulls.json.p2" "$GH_DIR/pulls.p2.kept"
jq '.[-1].updated_at = "2099-01-02T10:00:00Z"' "$GH_DIR/pulls.kept" >"$GH_DIR/pulls.json"
for page2 in '{}' '' '[{"merged_at": null}]' '[1]'; do
  printf '%s' "$page2" >"$GH_DIR/pulls.json.p2"
  chk "R2i a page two of '$page2' fails the read" "$(receipts)" "EXIT"
done
cp "$GH_DIR/pulls.p2.kept" "$GH_DIR/pulls.json.p2"
for row in 'del(.updated_at)' '.labels = {}' '.labels = [{"name": 1}]' '.head = "x"' '.merge_commit_sha = "aaa1"' '.merged_at = 5'; do
  jq ".[0] |= ($row)" "$GH_DIR/pulls.p2.kept" >"$GH_DIR/pulls.json.p2"
  chk "R2i a page-two row with $row fails the read" "$(receipts)" "EXIT"
done
chk_has "R2i and the operator sees the malformed row as the cause" "$(cat "$WORK/receipts.log")" \
  "is not the pull request object GitHub documents"
# R2j: GitHub leaves merge_commit_sha null until the merge commit exists, so a
# merged security row without one fails the read rather than publishing `null`;
# an unmerged row's null is the documented shape and is not marked.
jq '.[0].merge_commit_sha = null' "$GH_DIR/pulls.p2.kept" >"$GH_DIR/pulls.json.p2"
chk "R2j a merged security PR with no merge commit SHA fails the read" "$(receipts)|$(outkey security_shas)" "EXIT|"
chk_has "R2j and the operator sees the missing SHA as the cause" "$(cat "$WORK/receipts.log")" \
  "a merged Renovate security pull request into main has no merge commit SHA"
jq '.[2].merge_commit_sha = null' "$GH_DIR/pulls.p2.kept" >"$GH_DIR/pulls.json.p2"
r=$(receipts)
chk "R2j an unmerged security PR with no merge commit SHA is not marked" "$(outkey security_shas)" "aaa1000000000000000000000000000000000000"
mv "$GH_DIR/pulls.p2.kept" "$GH_DIR/pulls.json.p2"
mv "$GH_DIR/pulls.kept" "$GH_DIR/pulls.json"
r=$(STATE_R2=$(jq -c '.yamlenv.h_tag = "" | .yamlenv.h_commit = ""' <<<"$STATE_R2") receipts)
chk "R2 a lane with no stable tag reads every page" "$(outkey security_shas)" "aaa1000000000000000000000000000000000000"
# Dated history: a repaired lane's notes start at the tag below it.
F="$WORK/dated"
git init -q -b main "$F"
FA=$(GIT_COMMITTER_DATE=2026-01-01T00:00:00Z commit_in "$F" "feat: a" a=1)
FB=$(GIT_COMMITTER_DATE=2026-06-01T00:00:00Z commit_in "$F" "feat: b" a=2)
git -C "$F" tag v1.0.0 "$FA"
git -C "$F" tag v1.1.0 "$FB"
jq '.[-1].updated_at = "2026-03-01T00:00:00Z"' "$GH_DIR/pulls.json" >"$GH_DIR/pulls.old" && mv "$GH_DIR/pulls.old" "$GH_DIR/pulls.json"
dated_receipts() { # -> security_shas of a receipts run over the dated fixture
  : >"$WORK/out"
  (cd "$F" && REPO_TYPE=go GO_LANES_JSON='[]' GITHUB_OUTPUT="$WORK/out" \
    STATE="{\".\": {\"h_tag\": \"v1.1.0\", \"h_commit\": \"$FB\", \"repair_kind_note\": \"\"}}" bash "$RS" receipts) >/dev/null 2>&1 \
    || echo EXIT
  outkey security_shas
}
chk "R14 a repaired version's notes reach back to the tag below it" "$(dated_receipts)" "aaa1000000000000000000000000000000000000"
printf '[{"context":"release/complete/v1.1.0","state":"success"}]\n' >"$GH_DIR/statuses-$FB.json"
chk "R14 a receipted version's notes start at the version itself" "$(dated_receipts)" ""
mv "$GH_DIR/pulls.saved" "$GH_DIR/pulls.json"
rm "$GH_DIR/pulls.json.p2"
touch "$GH_DIR/fail-statuses"
chk "R3 an unreadable status list fails rather than guessing" "$(receipts)" "EXIT"
chk "R3 and writes no repairs" "$(grep -c '^repairs=' "$WORK/out" || true)" "0"
rm "$GH_DIR/fail-statuses"

# Seam: a promotion whose dev range holds a Renovate security merge; the
# receipts output, handed on as release.yaml does, marks that update alone.
SS="$WORK/security-seam"
git init -q -b main "$SS"
cp "$ROOT/configs/cliff-stable.toml" "$SS/cliff.toml"
seam_mod() { printf 'module example.com/app\n\ngo 1.26\n\nrequire (\n\texample.com/a %s\n\texample.com/b %s\n)\n' "$1" "$2"; }
SSB=$(commit_in "$SS" "feat: initial" .gitignore=cliff.toml go.mod="$(seam_mod v1.0.0 v1.0.0)" main.go=v1)
git -C "$SS" tag v1.0.0 "$SSB"
git -C "$SS" checkout -q -b dev
SSEC=$(commit_in "$SS" "fix(deps): update module example.com/a to v1.0.1 (#5)" go.mod="$(seam_mod v1.0.1 v1.0.0)")
SDEP=$(commit_in "$SS" "fix(deps): update module example.com/b to v1.1.0 (#6)" go.mod="$(seam_mod v1.0.1 v1.1.0)")
commit_in "$SS" "feat: add export (#7)" main.go=v2 >/dev/null
SSR=$(git -C "$SS" commit-tree "dev^{tree}" -p main -p dev -m "release: promote dev into main")
cat >"$GH_DIR/pulls-dev.json" <<JSON
[
  {"updated_at": "2026-10-01T10:00:00Z", "merged_at": "2026-10-01T10:00:00Z", "head": {"ref": "renovate/dev-example-a"}, "labels": [{"name": "security"}], "merge_commit_sha": "$SSEC"},
  {"updated_at": "2026-10-01T10:00:00Z", "merged_at": "2026-10-01T10:00:00Z", "head": {"ref": "renovate/dev-example-b"}, "labels": [{"name": "dependencies"}], "merge_commit_sha": "$SDEP"}
]
JSON
printf '[{"context":"release/complete/v1.0.0","state":"success"}]\n' >"$GH_DIR/statuses-$SSB.json"
: >"$WORK/out"
(cd "$SS" && REPO_TYPE=go GO_LANES_JSON='[]' GITHUB_OUTPUT="$WORK/out" \
  STATE="{\".\": {\"h_tag\": \"v1.0.0\", \"h_commit\": \"$SSB\", \"repair_kind_note\": \"\"}}" bash "$RS" receipts) \
  >"$WORK/seam.log" 2>&1 || fail "seam receipts failed: $(cat "$WORK/seam.log")"
SECURITY_SHAS=$(outkey security_shas)
chk_has "R21 the dev security merge reaches the receipts output" "$SECURITY_SHAS" "$SSEC"
tr ' ' '\n' <<<"$SECURITY_SHAS" >"$WORK/seam-shas"
(cd "$SS" && CLIFF_BIN="$CLIFF" bash "$ROOT/scripts/render-notes.sh" --repo o/app \
  --release-commit "$SSR" --site go --version v1.1.0 --go-lanes '[]' --security-shas "$WORK/seam-shas" \
  --out "$WORK/seam-notes") >"$WORK/seam.log" 2>&1 || fail "seam render failed: $(cat "$WORK/seam.log")"
chk "R21 and render-notes marks its update as a security update" \
  "$(grep -cxF -- '- `example.com/a` v1.0.0 to v1.0.1 (Go, security update)' "$WORK/seam-notes" || true)" "1"
chk "R21 but not the unrelated update beside it" \
  "$(grep -cxF -- '- `example.com/b` v1.0.0 to v1.1.0 (Go)' "$WORK/seam-notes" || true)" "1"
rm "$GH_DIR/pulls-dev.json"

receipt() { # <tag> <commit> -> runs the receipt subcommand; prints EXIT=n on failure
  : >"$GH_LOG"
  (cd "$O" && bash "$RS" receipt "$1" "$2") >"$WORK/receipt.log" 2>&1 || echo "EXIT=$?"
}
chk "R4 no Release means no receipt" "$(receipt yamlenv/v1.1.0 "$R2")" "EXIT=1"
chk "R4 and no status is posted" "$(grep -c 'statuses/' "$GH_LOG" || true)" "0"
touch "$GH_DIR/release-yamlenv%v1.1.0"
chk "R5 a published Release gets its receipt" "$(receipt yamlenv/v1.1.0 "$R2")" ""
chk "R5 posted on the tag's commit under the completion context" \
  "$(grep -c "^api -X POST repos/o/app/statuses/$R2 -f state=success -f context=release/complete/yamlenv/v1.1.0 " "$GH_LOG")" "1"
chk "R5 after the Release read" "$(head -1 "$GH_LOG")" "api repos/o/app/releases/tags/yamlenv/v1.1.0"

readback() { # <site> <tag> [lane], in $RB_DIR (default the origin)
  : >"$CURL_DIR/log"
  : >"$COSIGN_DIR/log"
  (cd "${RB_DIR:-$O}" && IMAGE=o/app bash "$RS" readback "$@") >"$WORK/readback.log" 2>&1 && echo ok || echo refused
}
chk "R6 a lane readback the proxy cannot answer fails" "$(readback lane yamlenv/v1.1.0 yamlenv)" "refused"
chk "R6 after the shared wait's fourteen tries" "$(grep -c 'proxy.golang.org/example.com/app/yamlenv/@v/v1.1.0.info' "$CURL_DIR/log")" "14"
echo "https://proxy.golang.org/example.com/app/yamlenv/@v/v1.1.0.info" >"$CURL_DIR/ok"
chk "R6 a lane readback the proxy answers passes" "$(readback lane yamlenv/v1.1.0 yamlenv)" "ok"
chk "R28 a subpackage list that is not JSON reads back nothing" "$(SUBPACKAGES='["web"' readback lane yamlenv/v1.1.0 yamlenv)" "refused"
chk_has "R28 and says so" "$(cat "$WORK/readback.log")" "is not a JSON array of subpackage dirs"
TSR="$WORK/ts-readback"
git init -q -b main "$TSR"
mkdir -p "$TSR/web"
printf '{"name":"@o/app"}\n' >"$TSR/package.json"
printf '{"name":"@o/web"}\n' >"$TSR/web/package.json"
git -C "$TSR" add package.json web/package.json
git -C "$TSR" commit -qm "feat: ts fixture"
git -C "$TSR" tag v1.4.0
cp "$CURL_DIR/ok" "$WORK/ok.saved"
chk "R30 a TS readback npm does not serve fails" "$(RB_DIR=$TSR readback ts v1.4.0)" "refused"
chk_has "R30 after npm's 1200 s scan bound" "$(cat "$WORK/readback.log")" \
  "npm @o/app@1.4.0: absent after 24 attempt(s) and 1200s of waiting"
echo https://registry.npmjs.org/@o/app/1.4.0 >>"$CURL_DIR/ok"
chk "R30 a TS readback JSR does not serve fails" "$(RB_DIR=$TSR readback ts v1.4.0)" "refused"
chk_has "R30 after the default 600 s, not npm's scan bound" "$(cat "$WORK/readback.log")" \
  "jsr @o/app@1.4.0: absent after 14 attempt(s) and 600s of waiting"
echo https://jsr.io/@o/app/1.4.0_meta.json >>"$CURL_DIR/ok"
chk "R30 one npm serves, with a subpackage npm does not, fails" "$(SUBPACKAGES='["web"]' RB_DIR=$TSR readback ts v1.4.0)" "refused"
chk_has "R30 after the subpackage's own 1200 s scan bound" "$(cat "$WORK/readback.log")" \
  "npm @o/web@1.4.0: absent after 24 attempt(s) and 1200s of waiting"
echo https://registry.npmjs.org/@o/web/1.4.0 >>"$CURL_DIR/ok"
chk "R30 one npm serves, with a subpackage JSR does not, fails" "$(SUBPACKAGES='["web"]' RB_DIR=$TSR readback ts v1.4.0)" "refused"
chk_has "R30 after the subpackage's default 600 s, not npm's scan bound" "$(cat "$WORK/readback.log")" \
  "jsr @o/web@1.4.0: absent after 14 attempt(s) and 600s of waiting"
echo https://jsr.io/@o/web/1.4.0_meta.json >>"$CURL_DIR/ok"
chk "R30 and passes once npm and JSR serve both" "$(SUBPACKAGES='["web"]' RB_DIR=$TSR readback ts v1.4.0)" "ok"
mkdir -p "$TSR/priv"
printf '{"name":"@o/priv","private":true}\n' >"$TSR/priv/package.json"
git -C "$TSR" add priv/package.json
git -C "$TSR" commit -qm "feat: private subpackage"
git -C "$TSR" tag v1.5.0
printf '%s\n' https://registry.npmjs.org/@o/app/1.5.0 https://jsr.io/@o/app/1.5.0_meta.json >>"$CURL_DIR/ok"
chk "K3 a private subpackage is not read back, as no registry receives it" \
  "$(SUBPACKAGES='["priv"]' RB_DIR=$TSR readback ts v1.5.0)|$(grep -c '@o/priv' "$CURL_DIR/log" || true)" "ok|0"
chk "K3 while a public one beside it still is" "$(SUBPACKAGES='["priv","web"]' RB_DIR=$TSR readback ts v1.5.0)" "refused"
chk_has "K3 naming the public one" "$(cat "$WORK/readback.log")" "npm @o/web@1.5.0: absent after"
mv "$WORK/ok.saved" "$CURL_DIR/ok"
chk "R7 an image readback with no manifest fails" "$(readback docker v1.1.0)" "refused"
IMG_A="sha256:$(printf 'a%.0s' $(seq 64))"
IMG_E="sha256:$(printf 'e%.0s' $(seq 64))"
echo "$IMG_A" >"$CURL_DIR/manifest-v1.1.0"
chk "R7 a GHCR tag no release run signed is refused" "$(readback docker v1.1.0)" "refused"
chk_has "R7 naming the commit it was not signed at" "$(cat "$WORK/readback.log")" \
  "which no docker-release.yaml run at $S1, an ancestor whose image it carries, or a later main commit below the next stable tag signed"
echo "$IMG_A $R1" >"$COSIGN_DIR/signed"
chk "R7 a digest signed at another commit is refused" "$(readback docker v1.1.0)" "refused"
echo "$IMG_A $S1" >"$COSIGN_DIR/signed"
chk "R7 a built tag signed at its own commit reads back from GHCR" "$(readback docker v1.1.0)" "ok"
chk "R7 asking cosign for this repository's run at that commit" "$(cat "$COSIGN_DIR/log")" \
  "verify --certificate-oidc-issuer https://token.actions.githubusercontent.com --certificate-identity-regexp ^https://github\.com/cplieger/ci/\.github/workflows/docker-release\.yaml@ --certificate-github-workflow-repository o/app --certificate-github-workflow-sha $S1 ghcr.io/o/app@$IMG_A"
# A stable tag published before its repository released from dev, re-pushed
# from a later main commit that released nothing.
echo "$IMG_A $R2" >"$COSIGN_DIR/signed"
chk "R13 a tag re-pushed from a later main commit reads back" "$(readback docker v1.1.0)" "ok"
chk "R13 asking for the tag's commit first, then the later one" \
  "$(sed 's/.*--certificate-github-workflow-sha \([0-9a-f]*\) .*/\1/' "$COSIGN_DIR/log" | tr '\n' ' ')" "$S1 $R2 "
echo "$IMG_A $D3" >"$COSIGN_DIR/signed"
chk "R13 a signature from a dev commit is refused" "$(readback docker v1.1.0)" "refused"
FP="$WORK/first-parent"
git clone -q "$O" "$FP"
SIDE=$(git -C "$FP" commit-tree "$S1^{tree}" -p "$S1" -m "fix: side work")
MERGE=$(git -C "$FP" commit-tree "$R2^{tree}" -p "$R2" -p "$SIDE" -m "Merge side")
git -C "$FP" checkout -q --detach "$MERGE"
echo "$IMG_A $SIDE" >"$COSIGN_DIR/signed"
chk "R13 a descendant reached through a second parent is refused" "$(RB_DIR=$FP readback docker v1.1.0)" "refused"
echo "$IMG_A $MERGE" >"$COSIGN_DIR/signed"
chk "R13 the first-parent commit that merged it reads back" "$(RB_DIR=$FP readback docker v1.1.0)" "ok"
git -C "$O" tag v1.2.0 "$R2"
echo "$IMG_A $R2" >"$COSIGN_DIR/signed"
chk "R13 a signature at the next stable tag's commit is refused" "$(readback docker v1.1.0)" "refused"
chk "R13 and nothing past the window is asked" "$(wc -l <"$COSIGN_DIR/log" | tr -d ' ')" "1"
chk "R27 a tag list git cannot read in the window is refused, not walked past" \
  "$(failing_git 'tag --points-at *' 1 readback docker v1.1.0)|$(git_calls)|$(wc -l <"$COSIGN_DIR/log" | tr -d ' ')" "refused|1|0"
chk_has "R27 and says it cannot tell" "$(cat "$WORK/readback.log")" "cannot tell which commits could have signed v1.1.0's image"
chk "R27 as is a main history git cannot walk" \
  "$(failing_git 'rev-list --first-parent --ancestry-path *' 1 readback docker v1.1.0)|$(git_calls)" "refused|1"
chk_has "R27 and says so" "$(cat "$WORK/readback.log")" "cannot tell which commits could have signed v1.1.0's image"
git -C "$O" tag -d v1.2.0 >/dev/null
echo "$IMG_A $S1" >"$COSIGN_DIR/signed"
chk "R29 a tag commit whose ancestry git cannot tell is refused, not read as off main" \
  "$(failing_git 'merge-base --is-ancestor *' 1 readback docker v1.1.0)|$(git_calls)" "refused|1"
chk_has "R29 and says git cannot tell" "$(cat "$WORK/readback.log")" "git cannot tell whether $S1 is an ancestor of HEAD"
# The release digest, the signature check and the signing window each ask
# whether the tag's commit is a promotion.
chk "R29 as is a tag commit git cannot tell is a promotion, for its digest" \
  "$(failing_git 'rev-list --parents -n1 *' 1 readback docker v1.1.0)|$(git_calls)" "refused|1"
chk_has "R29 and says so" "$(cat "$WORK/readback.log")" "cannot tell whether $S1 is a promotion commit"
chk "R29 for its signature" "$(failing_git 'rev-list --parents -n1 *' 2 readback docker v1.1.0)|$(git_calls)" "refused|2"
chk "R29 and for its signing window" "$(failing_git 'rev-list --parents -n1 *' 3 readback docker v1.1.0)|$(git_calls)" "refused|3"
chk_has "R29 and says so" "$(cat "$WORK/readback.log")" "cannot tell whether $S1 is a promotion commit"
echo 1 >"$COSIGN_DIR/flaky"
chk "R15 a transient cosign failure at the signing commit is retried" "$(readback docker v1.1.0)" "ok"
chk "R15 by asking that commit again" "$(grep -c -- "-sha $S1 " "$COSIGN_DIR/log")" "2"
touch "$COSIGN_DIR/down"
chk "R15 a cosign that never answers is refused" "$(readback docker v1.1.0)" "refused"
chk_has "R15 naming cosign's own error, not a missing signature" "$(cat "$WORK/readback.log")" \
  "cosign could not verify ghcr.io/o/app@$IMG_A at $S1: error during command execution: getting signatures: connection reset by peer"
chk "R15 after five tries, without walking on to a later commit" "$(grep -c -- "-sha $S1 " "$COSIGN_DIR/log")|$(wc -l <"$COSIGN_DIR/log" | tr -d ' ')" "5|5"
rm "$COSIGN_DIR/down" "$COSIGN_DIR/flaky"
chk "R11 GHCR right but Docker Hub missing is refused" "$(REGISTRIES=ghcr,dockerhub readback docker v1.1.0)" "refused"
chk_has "R11 naming the registry" "$(cat "$WORK/readback.log")" "docker.io/o/app:v1.1.0 at $IMG_A does not answer"
echo "$IMG_E" >"$CURL_DIR/hub-manifest-v1.1.0"
chk "R11 Docker Hub at another digest is refused" "$(REGISTRIES=ghcr,dockerhub readback docker v1.1.0)" "refused"
echo "$IMG_A" >"$CURL_DIR/hub-manifest-v1.1.0"
chk "R11 both registries at the signed digest pass" "$(REGISTRIES=ghcr,dockerhub readback docker v1.1.0)" "ok"

# A main release that re-tagged its first-parent ancestor's build reads back
# at that build's signature, never past a commit that owed its own image.
AN="$WORK/ancestor"
git init -q -b main "$AN"
A0=$(commit_in "$AN" "feat: initial" main.go=v1 web/package.json='{"name":"@o/web","dependencies":{"a":"1.0.0"}}')
A1=$(commit_in "$AN" "docs: readme" README.md=a)
git -C "$AN" tag v1.0.1 "$A1"
A2=$(commit_in "$AN" "fix(deps): update dependency a to v1.0.1" web/package.json='{"name":"@o/web","dependencies":{"a":"1.0.1"}}')
git -C "$AN" tag v1.0.2 "$A2"
echo "$IMG_A" >"$CURL_DIR/manifest-v1.0.1"
echo "$IMG_A" >"$CURL_DIR/manifest-v1.0.2"
echo "$IMG_A $A0" >"$COSIGN_DIR/signed"
anc() { EXCLUDE_RE='^docs/' SUBPACKAGES_JSON="${1}" RB_DIR=$AN readback docker "$2"; }
chk "R22 a tag whose digest was signed at the ancestor it re-tagged reads back" "$(anc '["web"]' v1.0.1)" "ok"
chk "R22 asking the tag's commit, then that ancestor" \
  "$(sed 's/.*--certificate-github-workflow-sha \([0-9a-f]*\) .*/\1/' "$COSIGN_DIR/log" | tr '\n' ' ')" "$A1 $A0 "
chk "R22 a release owed to a subpackage manifest is refused an ancestor's signature" "$(anc '["web"]' v1.0.2)" "refused"
chk "R22 where an undeclared package.json would have carried it" "$(anc '[]' v1.0.2)" "ok"
chk "R22 without the exclusion list only the tag's own window is asked" "$(EXCLUDE_RE='' RB_DIR=$AN readback docker v1.0.1)" "refused"
echo "$IMG_A $S1" >"$COSIGN_DIR/signed"
# A promotion's tag reads back at its trailer digest, and its dashboard at a
# digest the promotion's own run signed.
P="$WORK/promo"
git init -q -b main "$P"
commit_in "$P" "feat: initial" a=1 >/dev/null
git -C "$P" checkout -q -b dev
PT=$(commit_in "$P" "feat: a dashboard" grafana-dashboard.json='{"uid":"x"}')
git -C "$P" checkout -q main
PR=$(git -C "$P" commit-tree "$PT^{tree}" -p main -p "$PT" -m "release: promote dev into main" -m "Promoted-Digest: $IMG_E")
git -C "$P" merge -q --ff-only "$PR"
git -C "$P" tag v2.0.0 "$PR"
DASH="sha256:$(printf 'd%.0s' $(seq 64))"
echo "$DASH" >"$CURL_DIR/dash-manifest-v2.0.0"
printf '%s\n' "$IMG_A $PR" "$DASH $PR" "$IMG_E $PT" >"$COSIGN_DIR/signed"
echo "$IMG_E $PT" >"$COSIGN_DIR/attested"
echo "$IMG_A" >"$CURL_DIR/manifest-v2.0.0"
chk "R12 a promotion's tag at a digest other than its trailer's is refused, signed or not" "$(RB_DIR=$P readback docker v2.0.0)" "refused"
chk_has "R12 naming the trailer digest" "$(cat "$WORK/readback.log")" "ghcr.io/o/app:v2.0.0 at $IMG_E does not answer"
echo "$IMG_E" >"$CURL_DIR/manifest-v2.0.0"
chk "R12 the trailer digest and a dashboard signed at R read back" "$(RB_DIR=$P readback docker v2.0.0)" "ok"
chk "R12 the trailer digest's signature and SBOM are asked of the promoted commit, never of R" \
  "$(grep -c -- "-sha $PT ghcr.io/o/app@$IMG_E\$" "$COSIGN_DIR/log")|$(grep -c -- "-sha $PR ghcr.io/o/app@$IMG_E\$" "$COSIGN_DIR/log" || true)" "2|0"
# A dev run pushes its sha- tag before it signs and attests, so a digest GHCR
# serves can be one nothing vouches for; a promotion re-tags without either.
printf '%s\n' "$DASH $PR" >"$COSIGN_DIR/signed"
chk "R23 a promoted digest its dev build never signed is not complete" "$(RB_DIR=$P readback docker v2.0.0)" "refused"
chk_has "R23 naming the missing signature" "$(cat "$WORK/readback.log")" "ghcr.io/o/app@$IMG_E carries no signature"
printf '%s\n' "$DASH $PR" "$IMG_E $PT" >"$COSIGN_DIR/signed"
: >"$COSIGN_DIR/attested"
chk "R23 nor one it signed and never attested" "$(RB_DIR=$P readback docker v2.0.0)" "refused"
chk_has "R23 naming the missing attestation" "$(cat "$WORK/readback.log")" "carries no SPDX SBOM attestation"
printf '%s\n' "$DASH $PR" "$IMG_E $PR" >"$COSIGN_DIR/signed"
echo "$IMG_E $PR" >"$COSIGN_DIR/attested"
chk "R23 nor one signed and attested at R, which never built it" "$(RB_DIR=$P readback docker v2.0.0)" "refused"
echo "$IMG_E $PT" >"$COSIGN_DIR/attested"
PC=$(commit_in "$P" "chore(sync): update shared files" .editorconfig=x)
printf '%s\n' "$DASH $PC" "$IMG_E $PT" >"$COSIGN_DIR/signed"
chk "R13 a dashboard re-pushed from a later main commit reads back" "$(RB_DIR=$P readback docker v2.0.0)" "ok"
chk "R30 a tree git cannot list the dashboards of is refused, not read as holding none" \
  "$(RB_DIR=$P failing_git "ls-tree -z --full-tree $PR" 1 readback docker v2.0.0)|$(git_calls)" "refused|1"
chk_has "R30 and says so" "$(cat "$WORK/readback.log")" "cannot list the dashboards v2.0.0 ships at $PR"
chk "R30 as are a promotion's trailers git cannot read" \
  "$(RB_DIR=$P failing_git 'interpret-trailers --parse' 1 readback docker v2.0.0)|$(git_calls)" "refused|1"
chk_has "R30 naming the trailers, not a missing trailer" "$(cat "$WORK/readback.log")" \
  "cannot read the Promoted-Digest trailers of v2.0.0's promotion $PR"
chk "R27 a dashboard whose window git cannot list the tags of is refused" \
  "$(RB_DIR=$P failing_git 'tag --points-at *' 1 readback docker v2.0.0)|$(git_calls)" "refused|1"
chk_has "R27 and says it cannot tell" "$(cat "$WORK/readback.log")" "cannot tell which commits could have signed v2.0.0's dashboard"
printf '%s\n' "$DASH $R1" "$IMG_E $PT" >"$COSIGN_DIR/signed"
chk "R12 a dashboard no run at R signed is refused" "$(RB_DIR=$P readback docker v2.0.0)" "refused"
rm "$CURL_DIR/dash-manifest-v2.0.0"
chk "R12 no published dashboard is refused" "$(RB_DIR=$P readback docker v2.0.0)" "refused"
chk_has "R12 naming the dashboard" "$(cat "$WORK/readback.log")" "ghcr.io/o/app/dashboard:v2.0.0 is ''"
# A second dashboard reads back as its own package, signed in the same window.
git -C "$P" checkout -q dev
PT2=$(commit_in "$P" "feat: a messages dashboard" grafana-dashboard-messages.json='{"uid":"m"}')
git -C "$P" checkout -q main
PR2=$(git -C "$P" commit-tree "$PT2^{tree}" -p main -p "$PT2" -m "release: promote dev into main" -m "Promoted-Digest: $IMG_E")
git -C "$P" merge -q --ff-only "$PR2"
git -C "$P" tag v2.1.0 "$PR2"
DASHM="sha256:$(printf 'e%.0s' $(seq 64))"
echo "$DASH" >"$CURL_DIR/dash-manifest-v2.1.0"
echo "$DASHM" >"$CURL_DIR/dashm-manifest-v2.1.0"
echo "$IMG_E" >"$CURL_DIR/manifest-v2.1.0"
printf '%s\n' "$DASH $PR2" "$DASHM $PR2" "$IMG_E $PT2" >"$COSIGN_DIR/signed"
echo "$IMG_E $PT2" >"$COSIGN_DIR/attested"
chk "R31 a tag shipping two dashboards reads back with both signed at R" "$(RB_DIR=$P readback docker v2.1.0)" "ok"
chk_has "R31 the second as its own package" "$(cat "$WORK/readback.log")" "ok: ghcr.io/o/app/dashboard-messages:v2.1.0 -> $DASHM"
printf '%s\n' "$DASH $PR2" "$IMG_E $PT2" >"$COSIGN_DIR/signed"
chk "R31 a second dashboard no run at R signed is refused" "$(RB_DIR=$P readback docker v2.1.0)" "refused"
printf '%s\n' "$DASH $PR2" "$DASHM $PR2" "$IMG_E $PT2" >"$COSIGN_DIR/signed"
rm "$CURL_DIR/dashm-manifest-v2.1.0"
chk "R31 a second dashboard never published is refused" "$(RB_DIR=$P readback docker v2.1.0)" "refused"
chk_has "R31 naming it" "$(cat "$WORK/readback.log")" "ghcr.io/o/app/dashboard-messages:v2.1.0 is ''"

# The verify-publish step: a receipt per lane that published, none without a Release.
git -C "$O" checkout -q main
vp_receipts() { # <go result> -> runs the extracted step at main's head
  : >"$GH_LOG"
  (cd "$O" && CI_TOOLS="$ROOT/scripts" VERSION="${VERSION_TAG:-v1.1.0}" GO_LANES_JSON='["yamlenv"]' GO_RESULT="$1" TS_RESULT=skipped \
    DOCKER_RESULT="${DOCKER_RESULT:-skipped}" SUBPACKAGE_RESULT="${SUBPACKAGE_RESULT:-skipped}" \
    GITHUB_SHA="$(git -C "$O" rev-parse HEAD)" GO_NESTED_RESULT="${GO_NESTED_RESULT:-success}" \
    bash "$WORK/receipt-step.sh") >"$WORK/vp.log" 2>&1 || echo "EXIT=$?"
}
chk "R8 the lane tag at HEAD is receipted once its Release exists" "$(vp_receipts skipped)" ""
chk "R8 under its own context" "$(grep -c "statuses/$R2 -f state=success -f context=release/complete/yamlenv/v1.1.0 " "$GH_LOG")" "1"
chk "R9 a root publish without a Release fails the step" "$(vp_receipts success)" "EXIT=1"
chk "R9 and posts no root receipt" "$(grep -c 'context=release/complete/v1.1.0 ' "$GH_LOG" || true)" "0"
# A root that handed its tag off left none: its receipt belongs to the run on
# the new head, and only a moved branch makes a missing tag a handoff.
RCPT_GH="$WORK/rcpt-gh"
mkdir -p "$RCPT_GH"
cat >"$RCPT_GH/gh" <<'SH'
#!/bin/sh
case "$*" in
  *"/git/ref/heads/main"*) [ -n "$RCPT_HEAD" ] || exit 1; printf '%s\n' "$RCPT_HEAD"; exit 0 ;;
esac
printf '%s\n' "$*" >>"$GH_LOG"
exit 0
SH
chmod 755 "$RCPT_GH/gh"
python3 "$ROOT/scripts/gh_stub.py" "$RCPT_GH"
vp_handoff() { # <branch head> -> exit status|root receipts for v9.9.9, an untagged version
  : >"$GH_LOG"
  (cd "$O" && PATH="$RCPT_GH:$PATH" RCPT_HEAD="$1" CI_TOOLS="$ROOT/scripts" VERSION=v9.9.9 GO_LANES_JSON='[]' GO_RESULT=success \
    TS_RESULT=skipped DOCKER_RESULT=skipped SUBPACKAGE_RESULT=skipped GO_NESTED_RESULT=skipped GITHUB_REPOSITORY=o/r \
    GITHUB_REF_NAME=main GITHUB_SHA="$(git -C "$O" rev-parse HEAD)" bash "$WORK/receipt-step.sh") >"$WORK/vp.log" 2>&1 \
    && echo "0|$(grep -c 'release/complete/v9.9.9' "$GH_LOG" || true)" || echo "$?|$(grep -c 'release/complete/v9.9.9' "$GH_LOG" || true)"
}
chk "R9 a root handed off to a newer head records no receipt and passes" \
  "$(vp_handoff dddddddddddddddddddddddddddddddddddddddd)" "0|0"
chk_has "R9 and says whose receipt it is" "$(cat "$WORK/vp.log")" "::warning::v9.9.9 was handed off to main's new head"
chk "R9 a root with no tag and its branch still here fails" "$(vp_handoff "$(git -C "$O" rev-parse HEAD)")" "1|0"
chk "R9 as does one whose branch head is unreadable" "$(vp_handoff "")" "1|0"
# An image whose version subpackages share is receipted here, once they published.
git -C "$O" tag v9.0.0 HEAD
touch "$GH_DIR/release-v9.0.0"
vp_root() { # <docker result> <subpackage result> -> root receipts posted for v9.0.0
  VERSION_TAG=v9.0.0 DOCKER_RESULT="$1" SUBPACKAGE_RESULT="$2" GO_NESTED_RESULT=skipped vp_receipts skipped >/dev/null
  grep -c "statuses/$(git -C "$O" rev-parse HEAD) -f state=success -f context=release/complete/v9.0.0 " "$GH_LOG" || true
}
chk "R16 an image whose subpackages published is receipted after them, at HEAD" "$(vp_root success success)" "1"
chk "R16 an image whose subpackages did not publish is not" "$(vp_root success skipped)|$(vp_root success failure)" "0|0"
chk "R16 nor one this run did not build" "$(vp_root skipped success)" "0"
git -C "$O" tag -d v9.0.0 >/dev/null
git -C "$O" tag v9.0.0 "$C0"
chk "R16 nor a version this run did not tag" "$(vp_root success success)" "0"
git -C "$O" tag -d v9.0.0 >/dev/null
rm "$GH_DIR/release-v9.0.0"

# ── A root release's TS subpackages, repaired at the root tag's commit ───────
BIN2="$WORK/bin2"
mkdir -p "$BIN2"
export SP_LOG="$WORK/sp.log"
# npm and npx as the subpackage publish calls them; a publish makes the
# version readable at the curl stub, recording the tree it published from.
cat >"$BIN2/npm" <<'SH'
#!/usr/bin/env bash
printf 'npm %s @%s\n' "$*" "${PWD##*/}" >>"$SP_LOG"
case "$*" in
  "pkg get name") jq -c .name package.json ;;
  "pkg set version="*) echo "${3#version=}" >"$SP_LOG.version" ;;
  "view "*" version") grep -qxF "https://registry.npmjs.org/${2%@*}/${2##*@}" "$CURL_DIR/ok" 2>/dev/null ;;
  "publish --access public" | "publish --access public --tag dev")
    printf 'published %s\n' "$(cat mod.ts)" >>"$SP_LOG"
    echo "https://registry.npmjs.org/$(jq -r .name package.json)/$(cat "$SP_LOG.version")" >>"$CURL_DIR/ok" ;;
  "publish --dry-run --access public" | "publish --dry-run --access public --tag dev") ;;
  "install --no-save") ;;
  *) echo "stub: unexpected npm $*" >&2; exit 22 ;;
esac
SH
cat >"$BIN2/npx" <<'SH'
#!/usr/bin/env bash
printf 'npx %s @%s\n' "$*" "${PWD##*/}" >>"$SP_LOG"
case "$*" in
  "-y jsr@"*" publish --allow-dirty") echo "https://jsr.io/$(jq -r .name jsr.json)/$(jq -r .version jsr.json)_meta.json" >>"$CURL_DIR/ok" ;;
  "-y jsr@"*" publish --dry-run --allow-dirty") ;;
  *) echo "stub: unexpected npx $*" >&2; exit 22 ;;
esac
SH
chmod 755 "$BIN2/npm" "$BIN2/npx"
H="$WORK/hybrid"
git init -q -b main "$H"
H0=$(commit_in "$H" "feat: initial" go.mod='module example.com/h' main.go=v1 web/mod.ts=v1 \
  web/jsr.json='{"name":"@o/web","version":"0.0.0"}' web/package.json='{"name":"@o/web","version":"0.0.0"}')
git -C "$H" tag v1.0.0 "$H0"
H1=$(commit_in "$H" "feat(web): add" web/mod.ts=v2)
git -C "$H" tag v1.1.0 "$H1"
H2=$(commit_in "$H" "fix: root only" main.go=v2)
git -C "$H" tag v1.2.0 "$H2"
git -C "$H" checkout -q -b dev
HT=$(commit_in "$H" "feat(web): promoted" web/mod.ts=v3)
git -C "$H" checkout -q main
HR=$(git -C "$H" commit-tree "$HT^{tree}" -p main -p "$HT" -m "release: promote dev into main")
git -C "$H" merge -q --ff-only "$HR"
HS=$(commit_in "$H" "fix(web): restore" web/mod.ts=v2)
git -C "$H" tag v1.3.0 "$HS"
commit_in "$H" "feat(web): newer, untagged" web/mod.ts=v9 >/dev/null
hrepair() { # <h_tag> <h_commit> -> the subpackages the root repair owes
  : >"$WORK/out"
  (cd "$H" && REPO_TYPE=go GO_LANES_JSON='[]' GITHUB_OUTPUT="$WORK/out" \
    STATE="{\".\": {\"h_tag\": \"$1\", \"h_commit\": \"$2\", \"repair_kind_note\": \"\"}}" bash "$RS" receipts) \
    >"$WORK/hrepair.log" 2>&1 || {
      echo EXIT
      return 0
    }
  outkey repairs | jq -r '.[0].subpackages'
}
chk "R17 a root repair owes the subpackages its range changed" "$(hrepair v1.1.0 "$H1")" '["web"]'
chk "R17 and none when the range changed the root only" "$(hrepair v1.2.0 "$H2")" '[]'
chk "R17 every subpackage for a first release" "$(hrepair v1.0.0 "$H0")" '["web"]'
chk "R17 a promotion's own change counts though a later commit undid it" "$(hrepair v1.3.0 "$HS")" '["web"]'
publishes() { # <h_tag> <h_commit> -> the tags of the repairs the OIDC job completes
  hrepair "$1" "$2" >/dev/null
  outkey repair_publishes | jq -r '[.[].tag] | join(" ")'
}
chk "R17 the publishing job receives a repair owing subpackages" "$(publishes v1.1.0 "$H1")" "v1.1.0"
chk "R17 and no repair owing none" "$(publishes v1.2.0 "$H2")" ""
# A root repair lists the stable tags for its subpackages (1), then for its notes floor (2).
chk "R25 a stable tag list git cannot read for the subpackages fails the run" "$(failing_tag_read 1 hrepair v1.1.0 "$H1")" "EXIT"
chk_has "R25 and says so" "$(cat "$WORK/hrepair.log")" "could not tell which subpackages v1.1.0 publishes"
chk "R25 as does one for the notes floor" "$(failing_tag_read 2 hrepair v1.1.0 "$H1")" "EXIT"
chk_has "R25 and says so" "$(cat "$WORK/hrepair.log")" "could not date the notes ranges of this run"
chk "R25 as does a promotion list git cannot read for the subpackages" \
  "$(failing_git 'rev-parse --verify --quiet *' 1 hrepair v1.1.0 "$H1")|$(git_calls)" "EXIT|1"
chk_has "R25 and says which" "$(cat "$WORK/hrepair.log")" "could not tell which subpackages v1.1.0 publishes"
HC="$WORK/hybrid-clone"
git clone -q "$H" "$HC"
HCURL="$WORK/hcurl"
mkdir -p "$HCURL"
echo "https://proxy.golang.org/example.com/h/@v/v1.1.0.info" >"$HCURL/ok"
touch "$GH_DIR/release-v1.1.0"
hreadback() { # <subpackages JSON> -> the extracted repair readback step for v1.1.0, ok or refused
  : >"$GH_LOG"
  (cd "$HC" && CURL_DIR="$HCURL" CI_TOOLS="$ROOT/scripts" SITE=go LANE="" TAG=v1.1.0 COMMIT="$H1" SUBPACKAGES="$1" \
    IMAGE=o/h REGISTRIES="" bash "$WORK/repair-readback.sh") >"$WORK/hreadback.log" 2>&1 && echo ok || echo refused
}
receipted() { grep -c "statuses/$H1 -f state=success -f context=release/complete/v1.1.0 " "$GH_LOG" || true; }
chk "R18 a root that owes no subpackage is receipted on its own readback" "$(hreadback '[]')|$(receipted)" "ok|1"
chk "R18 a release interrupted after its root tag is not receipted" "$(hreadback '["web"]')|$(receipted)" "refused|0"
chk_has "R18 naming the subpackage" "$(cat "$WORK/hreadback.log")" "npm @o/web@1.1.0 does not answer"
rm -rf "$WORK/rt"
mkdir -p "$WORK/rt"
: >"$SP_LOG"
(cd "$HC" && PATH="$BIN2:$PATH" CURL_DIR="$HCURL" RUNNER_TEMP="$WORK/rt" CI_TOOLS="$ROOT/scripts" TAG=v1.1.0 COMMIT="$H1" \
  SUBPACKAGES='["web"]' JSR_VERSION="$(fact '."repair-complete-env".JSR_VERSION')" bash "$WORK/repair-complete.sh") \
  >"$WORK/hcomplete.log" 2>&1 || fail "the repair's subpackage step failed: $(cat "$WORK/hcomplete.log")"
chk "R19 the repair publishes the subpackage from the tag's own tree, on stable" \
  "$(grep -E '^(npm publish|published|npx)' "$SP_LOG" | tr '\n' ';')" \
  "npm publish --access public @web;published v2;npx -y jsr@$(fact '."jsr-pins"[0]') publish --allow-dirty @web;"
chk "R19 under the root version" "$(cat "$SP_LOG.version")" "1.1.0"
chk "R19 then reads it back and records the receipt" "$(hreadback '["web"]')|$(receipted)" "ok|1"
sed -i '/jsr.io/d' "$HCURL/ok"
chk "R18 a subpackage missing from JSR is not receipted either" "$(hreadback '["web"]')|$(receipted)" "refused|0"
rm "$GH_DIR/release-v1.1.0"

# The subpackage job publishes through the shared script.
sp_run() { # <channel> <npm has it: y|n> <jsr has it: y|n> [version] -> the npm and npx calls, then jsr.json
  local d c
  d=$(mktemp -d "$WORK/sp.XXXXXX")
  c="$d/curl"
  mkdir -p "$d/web" "$c"
  printf '%s\n' '{"name":"@o/web","version":"0.0.0"}' >"$d/web/jsr.json"
  printf '%s\n' '{"name":"@o/web","version":"0.0.0"}' >"$d/web/package.json"
  echo v5 >"$d/web/mod.ts"
  : >"$c/ok"
  [ "$2" = n ] || echo "https://registry.npmjs.org/@o/web/2.0.0" >>"$c/ok"
  [ "$3" = n ] || echo 'https://jsr.io/@o/web/meta.json {"versions":{"2.0.0":{}}}' >"$c/docs"
  : >"$SP_LOG"
  (cd "$d/web" && PATH="$BIN2:$PATH" CURL_DIR="$c" VERSION="${4:-v2.0.0}" CHANNEL="$1" CI_TOOLS="$ROOT/scripts" \
    JSR_VERSION="$(fact '."subpkg-env".JSR_VERSION')" bash "$WORK/subpkg-new.sh") >/dev/null 2>&1 || echo "EXIT=$?"
  cat "$SP_LOG" "$d/web/jsr.json"
}
chk_has "R20 a stable publish reaches npm" "$(sp_run stable n n)" "npm publish --access public @web"
chk_has "R20 and JSR" "$(sp_run stable n n)" "npx -y jsr@$(fact '."jsr-pins"[0]') publish --allow-dirty @web"
chk_lacks "R20 a version both registries hold is published to neither" "$(sp_run stable y y)" "publish"
chk_lacks "R20 and the shared script runs to the end" "$(sp_run stable n n)$(sp_run dev n n)" "EXIT="
chk_has "R20 a root version publishes as itself" "$(sp_run stable n n v2.0.0)|$(cat "$SP_LOG.version")" '"version": "2.0.0"
}|2.0.0'
chk_has "R20 a lane tag publishes at the lane's version" "$(sp_run stable n n alpha/v2.0.0)|$(cat "$SP_LOG.version")" '"version": "2.0.0"
}|2.0.0'

# ── A nested lane's TS half: <lane>/web, at the lane's version ───────────────
L="$WORK/lanes"
git init -q -b main "$L"
L0=$(commit_in "$L" "feat: initial" go.work='go 1.26' alpha/go.mod='module example.com/l/alpha' alpha/a.go=v1 \
  alpha/web/go.mod='module web-ignore' alpha/web/mod.ts=v1 alpha/web/jsr.json='{"name":"@o/alpha","version":"0.0.0"}' \
  alpha/web/package.json='{"name":"@o/alpha","version":"0.0.0","devDependencies":{"x":"1"}}' \
  beta/go.mod='module example.com/l/beta' beta/b.go=v1 \
  web/jsr.json='{"name":"@o/web","version":"0.0.0"}' web/package.json='{"name":"@o/web","version":"0.0.0"}')
disc() { # <repo> -> subpackages|go_modules|go_halves of the extracted detect steps, or EXIT=n
  : >"$WORK/out"
  (cd "$1" && GITHUB_OUTPUT="$WORK/out" bash "$WORK/type.sh" \
    && GITHUB_OUTPUT="$WORK/out" CI_TOOLS="$ROOT/scripts" bash "$WORK/gomodules.sh") \
    >"$WORK/disc.log" 2>&1 || {
      echo "EXIT=$?"
      return 0
    }
  echo "$(outkey subpackages)|$(outkey go_modules)|$(outkey go_halves)"
}
chk "H1 a lane's web/ package is its TS half, and a first-level one stays a root subpackage" "$(disc "$L")" \
  '["web"]|["alpha","beta"]|["alpha"]'
chk "H11 discovery runs the ci source's scripts, so the checkout comes first" "$(fact '."gomodules-order"')" "true"
# shellcheck disable=SC2016 # literal workflow expressions
chk "H11 with that copy's scripts" "$(fact '."gomodules-env" | tojson')" \
  '{"CI_TOOLS":"${{ github.workspace }}/.cplieger-ci/scripts"}'
# shellcheck disable=SC2016 # literal workflow expressions
chk "H11 every compute reads detect's lane list, and every one that can number the root its type too" \
  "$(fact '."cliff-scopes" | join(" ")')" \
  'detect|${{ steps.gomodules.outputs.go_modules }}|${{ steps.type.outputs.type }} detect|${{ steps.gomodules.outputs.go_modules }}|${{ steps.type.outputs.type }} go-nested|${{ needs.detect.outputs.go_modules }}| renumber-ts|${{ needs.detect.outputs.go_modules }}|${{ needs.detect.outputs.type }} renumber|${{ needs.detect.outputs.go_modules }}|${{ needs.detect.outputs.type }} repair-notes|${{ needs.detect.outputs.go_modules }}|${{ needs.detect.outputs.type }}'
root_scope() { # <repo> <disc output> <type> -> the dirs the root's version leaves out, for the lanes disc found
  (cd "$1" && GO_LANES_JSON="$(cut -d'|' -f2 <<<"$2")" REPO_TYPE="$3" bash "$ROOT/scripts/go-modules.sh" boundaries HEAD) | tr '\n' ' '
}
# A path belongs to its nearest ancestor go.mod's module, so the root leaves
# out every nested module its artifact does not ship.
NX="$WORK/nested-excludes"
git init -q -b main "$NX"
commit_in "$NX" "feat: initial" go.mod='module example.com/nx' main.go=v1 \
  alpha/go.mod='module example.com/nx/alpha' alpha/a.go=v1 \
  alpha/internal/gen/go.mod='module example.com/nx/alpha/internal/gen' alpha/internal/gen/g.go=v1 \
  internal/gen/go.mod='module example.com/nx/internal/gen' internal/gen/g.go=v1 \
  tools/go.mod='module tools-ignore' tools/run.sh=v1 \
  tools/gen/go.mod='module example.com/nx/tools/gen' tools/gen/g.go=v1 \
  web/go.mod='module web-ignore' web/jsr.json='{"name":"@o/web","version":"0.0.0"}' \
  node_modules/flatted/go.mod='module github.com/vendored/flatted' node_modules/flatted/f.go=v1 >/dev/null
NXD=$(disc "$NX")
chk "H11 a go root's lanes skip the internal and sentinel modules" "$NXD" '["web"]|["alpha","tools/gen"]|[]'
chk "H11 and its version leaves out every nested module but the subpackage's sentinel" \
  "$(root_scope "$NX" "$NXD" go)" 'alpha alpha/internal/gen internal/gen node_modules/flatted tools tools/gen '
chk "H11 a docker root keeps a module outside every lane, its image built from the tree" \
  "$(root_scope "$NX" "$NXD" docker)" 'alpha alpha/internal/gen tools/gen '
mkdir -p "$L/beta/web"
printf '{}\n' >"$L/beta/web/jsr.json"
printf '{}\n' >"$L/beta/web/package.json"
chk "H1 only a tracked web/ package counts" "$(disc "$L" | cut -d'|' -f3)" '["alpha"]'
rm -r "$L/beta/web"
LG="$WORK/lanes-nopkg"
git init -q -b main "$LG"
commit_in "$LG" "feat: initial" gamma/go.mod='module example.com/g/gamma' gamma/g.go=v1 \
  gamma/web/jsr.json='{"name":"@o/g","version":"0.0.0"}' >/dev/null
chk "H1 a half with a jsr.json and no package.json is refused" "$(disc "$LG")" "EXIT=1"
chk_has "H1 naming it" "$(cat "$WORK/disc.log")" "::error::gamma/web/jsr.json has no package.json beside it"
lane_clone() { # <commit> -> a fresh clone of the lanes fixture, detached at the commit
  local c
  c=$(mktemp -d "$WORK/lc.XXXXXX")
  git clone -q --no-checkout "$L" "$c"
  git -C "$c" checkout -q --detach "$1"
  printf '%s' "$c"
}
halves_at() { # <commit> <channel> <lanes to release> [halves] -> halves_to_publish, or EXIT=n
  local c
  c=$(lane_clone "$1")
  : >"$WORK/out"
  (cd "$c" && CHANNEL="$2" GO_MODULES_TO_RELEASE="$3" GO_HALVES_JSON="${4:-[\"alpha\"]}" GITHUB_OUTPUT="$WORK/out" \
    bash "$RS" halves) >"$WORK/halves.log" 2>&1 || {
      echo "EXIT=$?"
      return 0
    }
  outkey halves_to_publish
}
chk "H2 a lane's first build publishes its half" "$(halves_at "$L0" dev '["alpha","beta"]')" '["alpha"]'
git -C "$L" tag alpha/v1.0.0-dev.1 "$L0"
L1=$(commit_in "$L" "fix(alpha): go only" alpha/a.go=v2)
chk "H2 a Go-only change since the lane's dev build publishes no half" "$(halves_at "$L1" dev '["alpha"]')" '[]'
git -C "$L" tag alpha/v1.0.0-dev.2 "$L1"
L2=$(commit_in "$L" "feat(alpha): web" alpha/web/mod.ts=v2)
chk "H2 a change under web/ publishes it" "$(halves_at "$L2" dev '["alpha"]')" '["alpha"]'
chk "H2 only when its lane releases" "$(halves_at "$L2" dev '["beta"]')" '[]'
chk "H2 and only for a lane with a half" "$(halves_at "$L2" dev '["alpha","beta"]' '[]')" '[]'
git -C "$L" tag alpha/v1.0.0-dev.3 "$L2"
L3=$(commit_in "$L" "chore(alpha): dev tooling" alpha/web/README.md=docs \
  alpha/web/package.json='{"name":"@o/alpha","version":"0.0.0","devDependencies":{"x":"2"}}')
chk "H2 a devDependencies bump or a doc under web/ ships nothing" "$(halves_at "$L3" dev '["alpha"]')" '[]'
L4=$(commit_in "$L" "feat(alpha): runtime dependency" \
  alpha/web/package.json='{"name":"@o/alpha","version":"0.0.0","dependencies":{"y":"1"},"devDependencies":{"x":"2"}}')
chk "H2 a runtime dependency under web/ ships" "$(halves_at "$L4" dev '["alpha"]')" '["alpha"]'
git -C "$L" tag alpha/v1.0.0-dev.4 "$L4"
chk "H2 a lane already tagged at HEAD publishes nothing" "$(halves_at "$L4" dev '["alpha"]')" '[]'
chk "H3 a stable run measures from the lane's stable tag, never a dev one" "$(halves_at "$L4" stable '["alpha"]')" '["alpha"]'
git -C "$L" tag alpha/v1.0.0 "$L4"
git -C "$L" checkout -q -b dev
LT=$(commit_in "$L" "feat(alpha): promoted web" alpha/web/mod.ts=v3)
git -C "$L" checkout -q main
LR=$(git -C "$L" commit-tree "$LT^{tree}" -p "$L4" -p "$LT" -m "release: promote dev into main")
git -C "$L" merge -q --ff-only "$LR"
LS=$(commit_in "$L" "fix(alpha): restore" alpha/web/mod.ts=v2 alpha/a.go=v3)
chk "H3 a promotion's own change to the half counts though a later commit undid it" \
  "$(halves_at "$LS" stable '["alpha"]')" '["alpha"]'
chk "H3 the net range alone shows no change" "$(halves_at "$LS" dev '["alpha"]')" '[]'
git -C "$L" tag alpha/v1.1.0 "$LS"
chk "H3 a stable lane tagged at HEAD publishes nothing" "$(halves_at "$LS" stable '["alpha"]')" '[]'
chk "H4 a lane list that is not JSON fails the run" "$(halves_at "$LS" stable 'alpha')" "EXIT=1"
chk "H4 as does a channel that is neither" "$(halves_at "$LS" '' '["alpha"]')" "EXIT=1"
# The branch head the lane-tag lookup reads; GH_HEAD unset is the clone's HEAD.
HGH="$WORK/hgh"
mkdir -p "$HGH"
cat >"$HGH/gh" <<'SH'
#!/bin/sh
case "$*" in
  *"/git/ref/heads/"*) printf '%s\n' "$GH_HEAD"; exit 0 ;;
esac
echo "gh stub: unexpected $*" >&2
exit 64
SH
chmod 755 "$HGH/gh"
python3 "$ROOT/scripts/gh_stub.py" "$HGH"
hpub() { # <commit> <channel> -> the version published|the npm and npx publish calls, HANDOFF, or EXIT=n
  local c reg head tag
  c=$(lane_clone "$1")
  reg=$(mktemp -d "$WORK/hreg.XXXXXX")
  : >"$reg/ok"
  : >"$SP_LOG"
  : >"$WORK/hout"
  rm -f "$SP_LOG.version"
  head=$(git -C "$c" rev-parse HEAD)
  (cd "$c" && PATH="$HGH:$BIN2:$PATH" GITHUB_OUTPUT="$WORK/hout" GITHUB_REPOSITORY=o/r GITHUB_REF_NAME=dev GITHUB_SHA="$head" \
    GH_HEAD="${GH_HEAD:-$head}" GO_NESTED_RESULT="${GO_NESTED_RESULT:-success}" LANE=alpha CHANNEL="$2" CI_TOOLS="$ROOT/scripts" RUNNER_TEMP="${HELD_TEMP:-$WORK/no-hold}" bash "$WORK/half-tag.sh") >"$WORK/hpub.log" 2>&1 || {
      echo "EXIT=$?"
      return 0
    }
  tag=$(sed -n 's/^tag=//p' "$WORK/hout")
  if [ -z "$tag" ]; then
    echo HANDOFF
    return 0
  fi
  (cd "$c/$(fact '."lh-wd"' | sed 's/\${{ matrix.lane }}/alpha/')" && PATH="$BIN2:$PATH" CURL_DIR="$reg" LANE=alpha CHANNEL="$2" \
    VERSION="$tag" CI_TOOLS="$ROOT/scripts" JSR_VERSION="$(fact '."lh-env".JSR_VERSION')" bash "$WORK/half-publish.sh") \
    >>"$WORK/hpub.log" 2>&1 || {
      echo "EXIT=$?"
      return 0
    }
  echo "$(cat "$SP_LOG.version")|$(grep -E '^(npm publish|npx)' "$SP_LOG" | tr '\n' ';')"
}
git -C "$L" tag alpha/v1.1.0-dev.1 "$LS"
chk "H5 a stable lane publishes its half at its stable tag, to npm then JSR" "$(hpub "$LS" stable)" \
  "1.1.0|npm publish --access public @web;npx -y jsr@$(fact '."jsr-pins"[0]') publish --allow-dirty @web;"
chk "H5 a dev lane at its dev tag, under the dev dist-tag" "$(hpub "$L4" dev)" \
  "1.0.0-dev.4|npm publish --access public --tag dev @web;"
git -C "$L" tag alpha/v1.0.0-dev.10 "$L4"
chk "H5 the highest dev tag at HEAD, by version" "$(hpub "$L4" dev | cut -d'|' -f1)" "1.0.0-dev.10"
chk "H5 a lane with no tag of the channel at HEAD is refused" "$(hpub "$L3" dev)" "EXIT=1"
chk_has "H5 naming the lane" "$(cat "$WORK/hpub.log")" "::error::lane alpha has no dev tag at"
chk_has "H5 saying go-nested released it" "$(cat "$WORK/hpub.log")" ", though go-nested released it."
chk "H5 a lane with no tag after a failed go-nested is refused too" "$(GO_NESTED_RESULT=failure hpub "$L3" dev)" "EXIT=1"
chk_has "H5 pointing at the lane's own leg" "$(cat "$WORK/hpub.log")" \
  ", and go-nested failed, so its TS half is not published: when the lane's own leg there failed, that leg says why."
chk "H5 a lane with no tag after its branch moved hands its half off" \
  "$(GH_HEAD=dddddddddddddddddddddddddddddddddddddddd hpub "$L3" dev)" "HANDOFF"
chk "H5 the publish runs only with the lane's tag" "$(fact '."lh-publish-if"')" "\${{ steps.lanetag.outputs.tag != '' }}"
kpub() { # <channel> <version> <private: true|false> -> the publish calls|registry reads|versions recorded, or EXIT=n
  local d reg
  d=$(mktemp -d "$WORK/kpub.XXXXXX")
  reg=$(mktemp -d "$WORK/kreg.XXXXXX")
  : >"$reg/ok"
  : >"$reg/log"
  : >"$SP_LOG"
  rm -f "$SP_LOG.version"
  echo v1 >"$d/mod.ts"
  echo '{"name":"@o/priv","version":"0.0.0"}' >"$d/jsr.json"
  jq -nc --argjson p "$3" '{name: "@o/priv", version: "0.0.0", private: $p}' >"$d/package.json"
  (cd "$d" && PATH="$BIN2:$PATH" CURL_DIR="$reg" VERSION="$2" CHANNEL="$1" JSR_VERSION="$(fact '."jsr-pins"[0]')" \
    bash "$ROOT/scripts/publish-subpackage.sh") >"$WORK/kpub.log" 2>&1 || {
      echo "EXIT=$?"
      return 0
    }
  echo "$(grep -E '^(npm (publish|view|install)|npx)' "$SP_LOG" | sed 's/ @kpub\..*//' | tr '\n' ';')|$(awk 'END{print NR}' "$reg/log")|$(cat "$SP_LOG.version") $(jq -r .version "$d/jsr.json")|$(awk 'END{print NR}' "$reg/ok")"
}
chk "K1 a private package on dev is a dry run under the dev dist-tag, at its version, reading no registry" \
  "$(kpub dev alpha/v1.2.0-dev.3 true)" "npm publish --dry-run --access public --tag dev;|0|1.2.0-dev.3 1.2.0-dev.3|0"
chk "K1 on stable a dry run to npm then JSR, with its dependencies installed for JSR" \
  "$(kpub stable v1.4.0 true)" "npm publish --dry-run --access public;npm install --no-save;npx -y jsr@$(fact '."jsr-pins"[0]') publish --dry-run --allow-dirty;|0|1.4.0 1.4.0|0"
chk_has "K1 saying it is a dry run" "$(cat "$WORK/kpub.log")" "::notice::@o/priv is private, so its publish is a dry run"
chk "K2 a public package still checks npm and JSR and publishes for real" \
  "$(kpub stable v1.4.0 false)" "npm view @o/priv@1.4.0 version;npm publish --access public;npm install --no-save;npx -y jsr@$(fact '."jsr-pins"[0]') publish --allow-dirty;|1|1.4.0 1.4.0|2"
chk "H6 detect finds the halves once the publication is final, before the release decision" \
  "$(fact '."halves-order"')|$(fact '."halves-if"')" "true|\${{ steps.gomodules.outputs.go_halves != '[]' }}"
chk "H6 from the final lane list and the discovered halves" \
  "$(fact '."halves-env".GO_MODULES_TO_RELEASE')|$(fact '."halves-env".GO_HALVES_JSON')|$(fact '."halves-env".CHANNEL')" \
  '${{ steps.hold.outputs.go_modules_to_release || steps.publish.outputs.go_modules_to_release || steps.ahead.outputs.go_modules_to_release || steps.changes.outputs.go_modules_to_release }}|${{ steps.gomodules.outputs.go_halves }}|${{ steps.channel.outputs.channel }}'
chk "HB1 a stable run holds back the lanes that pin a dev version, after the pending promotions join and before the halves" \
  "$(fact '."hold-order"')|$(fact '."hold-if"')|$(fact '."hold-run"')" \
  "true|\${{ steps.channel.outputs.channel == 'stable' && steps.gomodules.outputs.go_modules != '[]' }}|set -euo pipefail bash \"\$CI_TOOLS/release-state.sh\" hold"
chk "HB1 from the pending-joined lane list and every discovered lane" \
  "$(fact '."hold-env".GO_MODULES_TO_RELEASE')|$(fact '."hold-env".GO_LANES_JSON')|$(fact '."hold-env".CHANNEL')" \
  '${{ steps.publish.outputs.go_modules_to_release || steps.changes.outputs.go_modules_to_release }}|${{ steps.gomodules.outputs.go_modules }}|${{ steps.channel.outputs.channel }}'
chk "HB1 and the held list is what detect hands the lane jobs" "$(fact '."out:go_modules_to_release"')" \
  '${{ steps.hold.outputs.go_modules_to_release || steps.publish.outputs.go_modules_to_release || steps.ahead.outputs.go_modules_to_release || steps.changes.outputs.go_modules_to_release }}'
chk "H6 and hands them on" "$(fact '.outputs.go_halves')|$(fact '.outputs.halves_to_publish')" \
  "\${{ steps.gomodules.outputs.go_halves }}|\${{ steps.halves.outputs.halves_to_publish || '[]' }}"
chk "H7 the half publishes after its lane's tag, one leg per lane" \
  "$(fact '."lh-needs" | join(" ")')|$(fact '."lh-if"')|$(fact '."lh-strategy" | tojson')" \
  "detect barrier go-nested|!cancelled() && (needs.go-nested.result == 'success' || needs.go-nested.result == 'failure') && needs.detect.outputs.halves_to_publish != '[]'|{\"fail-fast\":false,\"matrix\":{\"lane\":\"\${{ fromJSON(needs.detect.outputs.halves_to_publish) }}\"}}"
chk "H7 after a failed go-nested leg too, so a refused lane costs its siblings' halves nothing" "$(fact '."lh-under"')" \
  "success:runs failure:runs skipped:skips cancelled:skips"
chk "H7 with OIDC and no write scope, since it runs the package's scripts" "$(fact '."lh-perms" | tojson')" \
  '{"contents":"read","id-token":"write"}'
chk "H7 through the shared script, in the half's directory" \
  "$(fact '."lh-steps" | join(",")')|$(grep -c 'publish-subpackage.sh' "$WORK/half-publish.sh")|$(fact '."lh-wd"')" \
  "Checkout,Setup Node.js,Check out the ci source,Setup Python,Name the lane's verdict,Fetch the lane's verdict,Read the lane's verdict,Find the lane's tag,Publish the lane's TS half|1|\${{ matrix.lane }}/web"
git -C "$L" checkout -q main
LG=$(commit_in "$L" "fix(alpha): go only, stable" alpha/a.go=v4)
git -C "$L" tag alpha/v1.1.1 "$LG"
git -C "$L" tag beta/v1.0.0 "$L0"
lrepair() { # <key> <h_tag> <h_commit> -> the subpackages the lane's repair owes, or EXIT
  : >"$WORK/out"
  (cd "$L" && REPO_TYPE=none GO_LANES_JSON='["alpha","beta"]' GITHUB_OUTPUT="$WORK/out" \
    STATE="{\"$1\": {\"h_tag\": \"$2\", \"h_commit\": \"$3\", \"repair_kind_note\": \"\"}}" bash "$RS" receipts) \
    >"$WORK/lrepair.log" 2>&1 || {
      echo EXIT
      return 0
    }
  outkey repairs | jq -r '.[0] | "\(.site) \(.subpackages)"'
}
chk "H8 an unreceipted lane tag owes its half when the range changed it" "$(lrepair alpha alpha/v1.1.0 "$LS")" 'lane ["alpha/web"]'
chk "H8 its first stable tag owes it" "$(lrepair alpha alpha/v1.0.0 "$L4")" 'lane ["alpha/web"]'
chk "H8 a Go-only release owes none" "$(lrepair alpha alpha/v1.1.1 "$LG")" 'lane []'
chk "H8 nor does a lane with no half" "$(lrepair beta beta/v1.0.0 "$L0")" 'lane []'
chk "H8 the publishing job receives the repair that owes it" \
  "$(lrepair alpha alpha/v1.1.0 "$LS" >/dev/null && outkey repair_publishes | jq -r '[.[] | "\(.tag) \(.lane)"] | join(",")')" \
  "alpha/v1.1.0 alpha"
chk "H8 a stable tag list git cannot read for the half fails the run" "$(failing_tag_read 1 lrepair alpha alpha/v1.1.0 "$LS")" "EXIT"
chk_has "H8 and says so" "$(cat "$WORK/lrepair.log")" "cannot read lane alpha's stable tags"
LC=$(lane_clone "$LG")
cp "$CURL_DIR/ok" "$WORK/ok.saved"
printf '%s\n' https://proxy.golang.org/example.com/l/alpha/@v/v1.1.0.info >"$CURL_DIR/ok"
chk "H9 a lane repair whose half npm does not serve is refused" \
  "$(SUBPACKAGES='["alpha/web"]' RB_DIR=$LC readback lane alpha/v1.1.0 alpha)" "refused"
chk_has "H9 naming the half at the lane's version" "$(cat "$WORK/readback.log")" "npm @o/alpha@1.1.0"
printf '%s\n' https://registry.npmjs.org/@o/alpha/1.1.0 https://jsr.io/@o/alpha/1.1.0_meta.json >>"$CURL_DIR/ok"
chk "H9 and reads back once npm and JSR serve it" "$(SUBPACKAGES='["alpha/web"]' RB_DIR=$LC readback lane alpha/v1.1.0 alpha)" "ok"
mv "$WORK/ok.saved" "$CURL_DIR/ok"
rm -rf "$WORK/rt"
mkdir -p "$WORK/rt" "$WORK/lcurl"
: >"$WORK/lcurl/ok"
: >"$SP_LOG"
(cd "$LC" && PATH="$BIN2:$PATH" CURL_DIR="$WORK/lcurl" RUNNER_TEMP="$WORK/rt" CI_TOOLS="$ROOT/scripts" TAG=alpha/v1.1.0 \
  COMMIT="$LS" SUBPACKAGES='["alpha/web"]' JSR_VERSION="$(fact '."repair-complete-env".JSR_VERSION')" bash "$WORK/repair-complete.sh") \
  >"$WORK/lcomplete.log" 2>&1 || fail "the repair's half step failed: $(cat "$WORK/lcomplete.log")"
chk "H9 the repair publishes the half from the lane tag's tree at the lane's version" \
  "$(grep -E '^(npm publish|published|npx)' "$SP_LOG" | tr '\n' ';')|$(cat "$SP_LOG.version")" \
  "npm publish --access public @web;published v2;npx -y jsr@$(fact '."jsr-pins"[0]') publish --allow-dirty @web;|1.1.0"
chk "H10 verify-publish waits on the halves, and a failed one leaves its lane unreceipted for the repair" \
  "$(fact '."needs:verify-publish" | index("lane-halves") != null')|$(fact '."needs:receipts" | index("lane-halves") != null')|$(fact '."jobif:receipts"' | grep -c "!contains(needs.\*.result, 'failure')")" \
  "true|true|1"

# ── A nested lane's resolve check: held back rather than tagged unbuildable ──
# go reaches this fixture's own modules only through the checkout's .git, as
# release-state.sh resolve points it there; GOPROXY=off makes any other fetch
# an error, never a download. No checksum database knows the fixture's modules,
# so GONOSUMDB names them, as a runner's setting would.
command -v go >/dev/null || fail "GR: the resolve check runs go, which is not on PATH"
GOWORK=off GOFLAGS='' go build -C "$ROOT/scripts/go-zip-check" -o "$WORK/lane-checks/go-zip-check" . \
  || fail "GR fixture: scripts/go-zip-check does not build"
RGO=(GOMODCACHE="$WORK/gomod" GOCACHE="$WORK/gocache" GOPATH="$WORK/gopath" GOENV=off GOPROXY=off GOFLAGS= GOTOOLCHAIN=local
  GOPRIVATE= GONOPROXY= GONOSUMDB=github.com/o/r
  GO_ZIP_CHECK="$WORK/lane-checks/go-zip-check")
RV="$WORK/resolve"
git init -q -b main "$RV"
rv_mod() { printf 'module github.com/o/r/%s\n\ngo 1.22\n\nrequire %s' "$1" "$2"; }
rv_go() { printf 'package %s\n\nimport "%s"\n\nvar X = %s' "$1" "$2" "$3"; }
commit_in "$RV" "feat(liba): add liba and libb" liba/go.mod=$'module github.com/o/r/liba\n\ngo 1.22' \
  liba/a.go=$'package liba\n\nfunc New() int { return 1 }\n\nfunc Old() int { return 0 }' \
  libb/go.mod=$'module github.com/o/r/libb\n\ngo 1.22' libb/b.go=$'package libb\n\nfunc B() int { return 1 }' >/dev/null
git -C "$RV" tag liba/v1.0.0
git -C "$RV" tag libb/v1.0.0
commit_in "$RV" "feat(liba): drop Old" liba/a.go=$'package liba\n\nfunc New() int { return 1 }' >/dev/null
git -C "$RV" tag liba/v1.1.0
# Head only: liba gains Newer and libb raises its path to /v2, neither tagged.
commit_in "$RV" "feat: liba's Newer and libb's v2 path" \
  liba/a.go=$'package liba\n\nfunc New() int { return 1 }\n\nfunc Newer() int { return 2 }' \
  libb/go.mod=$'module github.com/o/r/libb/v2\n\ngo 1.22' >/dev/null
commit_in "$RV" "feat: the consumers" \
  go.work=$'go 1.22\n\nuse (\n\t./future\n\t./good\n\t./liba\n\t./libb\n\t./ported\n\t./raise\n\t./removed\n)' \
  good/go.mod="$(rv_mod good 'github.com/o/r/liba v1.1.0')" good/c.go="$(rv_go good github.com/o/r/liba 'liba.New()')" \
  future/go.mod="$(rv_mod future 'github.com/o/r/liba v1.2.0')" future/c.go="$(rv_go future github.com/o/r/liba 'liba.Newer()')" \
  raise/go.mod="$(rv_mod raise 'github.com/o/r/libb/v2 v2.0.0')" raise/c.go="$(rv_go raise github.com/o/r/libb/v2 'libb.B()')" \
  removed/go.mod="$(rv_mod removed 'github.com/o/r/liba v1.1.0')" removed/c.go="$(rv_go removed github.com/o/r/liba 'liba.Old()')" \
  ported/go.mod="$(rv_mod ported 'github.com/o/r/liba v1.1.0')" ported/c.go="$(rv_go ported github.com/o/r/liba 'liba.Newer()')" \
  tool/go.mod="$(rv_mod tool 'github.com/o/r/liba v1.1.0')" \
  tool/main.go="$(rv_go main github.com/o/r/liba 'liba.New()')"$'\n\nfunc main() { _ = X }' \
  liba/internal/gen/go.mod="$(rv_mod liba/internal/gen 'github.com/o/r/liba v0.0.0')"$'\n\nreplace github.com/o/r/liba => ../..' \
  liba/internal/gen/g.go="$(rv_go gen github.com/o/r/liba 'liba.Newer()')" \
  untidy/go.mod="$(rv_mod untidy 'github.com/o/r/liba v1.1.0')" untidy/c.go="$(rv_go untidy github.com/o/r/liba 'liba.New()')" \
  outside/go.mod="$(rv_mod outside 'example.invalid/x v1.0.0')" outside/c.go="$(rv_go outside example.invalid/x 'x.X')" >/dev/null
(cd "$RV/good" && env "${RGO[@]}" GOWORK=off GOPRIVATE=github.com/o/r GIT_CONFIG_COUNT=1 \
  GIT_CONFIG_KEY_0="url.file://$RV/.git.insteadOf" GIT_CONFIG_VALUE_0=https://github.com/o/r go mod tidy) \
  >"$WORK/rv-tidy.log" 2>&1 || fail "GR fixture: go mod tidy failed: $(cat "$WORK/rv-tidy.log")"
for d in future removed ported tool; do cp "$RV/good/go.sum" "$RV/$d/go.sum"; done
commit_in "$RV" "chore: go.sum" good/go.sum="$(cat "$RV/good/go.sum")" future/go.sum="$(cat "$RV/good/go.sum")" \
  removed/go.sum="$(cat "$RV/good/go.sum")" ported/go.sum="$(cat "$RV/good/go.sum")" tool/go.sum="$(cat "$RV/good/go.sum")" >/dev/null
resolve() { # <lane> [VAR=value ...] -> rc|held|code of release-state.sh resolve at the fixture's head, its log in WORK/resolve.log; a checkout the run changed adds what changed
  local rc=0 lane=$1 before after
  shift
  : >"$WORK/resolve.out"
  before=$(git -C "$RV" status --porcelain --ignored)
  (cd "$RV" && env "${RGO[@]}" "$@" GITHUB_OUTPUT="$WORK/resolve.out" bash "$RS" resolve "$lane" o/r) >"$WORK/resolve.log" 2>&1 || rc=$?
  after=$(git -C "$RV" status --porcelain --ignored)
  echo "$rc|$(sed -n 's/^held=//p' "$WORK/resolve.out")|$(sed -n 's/^code=//p' "$WORK/resolve.out")$([ "$before" = "$after" ] || echo "|checkout changed: $after")"
}
live_build() { # <dir> -> the exit code of go build ./... there under the fixture's go.work
  local rc=0
  (cd "$RV/$1" && env -u GOWORK "${RGO[@]}" go build ./...) >"$WORK/live.log" 2>&1 || rc=$?
  echo "$rc"
}
chk "GR1 a lane whose pins resolve and whose code builds against them is not held" "$(resolve good)" "0|false|"
chk_has "GR1 and says it builds" "$(cat "$WORK/resolve.log")" \
  "- lane good: its module graph resolves and its packages build at this commit with GOWORK=off"
chk "GR1 a lane that is one main package builds and leaves the checkout as it was" \
  "$(resolve tool)|$(git -C "$RV" status --porcelain)" "0|false||"
chk "GR2 a lane pinning a sibling version no tag publishes is held, and the leg passes" "$(resolve future)" \
  "0|true|resolve.version-missing"
chk_has "GR2 naming the pin and its remedy" "$(cat "$WORK/resolve.log")" \
  "::warning::[resolve.version-missing] lane future: held back, because its go.mod pins github.com/o/r/liba@v1.2.0, a version no tag publishes yet"
chk_has "GR2 which is never to repin in the sibling's commit" "$(cat "$WORK/resolve.log")" \
  "Such a pin is never written in the commit that changes the sibling: this lane publishes from the first later change that pins the tagged version."
chk "GR2 a lane pinning a sibling's raised path before its first tag is held the same way" "$(resolve raise)" \
  "0|true|resolve.version-missing"
chk_has "GR2 naming the raised path" "$(cat "$WORK/resolve.log")" \
  "lane raise: held back, because its go.mod pins github.com/o/r/libb/v2@v2.0.0, a version no tag publishes yet"
chk "GR3 a lane calling a symbol its pinned sibling version removed is held" "$(resolve removed)" \
  "0|true|resolve.code-mismatch"
chk_has "GR3 naming what go reports" "$(cat "$WORK/resolve.log")" \
  "::warning::[resolve.code-mismatch] lane removed: held back, because its code does not build against the sibling versions its go.mod pins ("
chk_has "GR3 with the missing symbol" "$(cat "$WORK/resolve.log")" "undefined: liba.Old"
chk_has "GR3 and both readings, since go reports them alike" "$(cat "$WORK/resolve.log")" \
  "go's output cannot tell a sibling's API change from an error in this lane's own code"
chk_has "GR3 the removal inside the same path, ported in its commit" "$(cat "$WORK/resolve.log")" \
  "If a sibling removed or changed it inside the same module path, port this lane in the same commit as that change."
chk_has "GR3 the untagged change, repinned only later" "$(cat "$WORK/resolve.log")" \
  "do not repin it in that commit: the repin comes in a later change, once the sibling's tag exists"
# resolve_go, the go invocation the check makes, read out of release-state.sh.
sed -n '/^resolve_go() {/,/^}/p' "$RS" >"$WORK/resolve-go.sh"
[ "$(grep -c '^resolve_go() {' "$WORK/resolve-go.sh")" = 1 ] || fail "GR4 fixture: no resolve_go in $RS"
gen_rc=0
(cd "$RV" && env "${RGO[@]}" bash -c '. "$1" && resolve_go liba/internal/gen "$2" github.com/o/r build -o /dev/null ./...' \
  _ "$WORK/resolve-go.sh" "$RV") >"$WORK/gen-in.log" 2>&1 || gen_rc=$?
chk "GR4 the check's go builds a module whose relative replace resolves only inside the checkout, in place" \
  "$gen_rc|$(git -C "$RV" status --porcelain)" "0|"
chk "GR4 while the check holds that module, since a consumer ignores its replace" "$(resolve liba/internal/gen)" \
  "0|true|resolve.local-directive"
chk_has "GR4 naming the replace" "$(cat "$WORK/resolve.log")" \
  "::warning::[resolve.local-directive] lane liba/internal/gen: held back, because its go.mod carries replace github.com/o/r/liba => ../.."
mkdir -p "$WORK/gen-out/internal"
cp -R "$RV/liba/internal/gen" "$WORK/gen-out/internal/gen"
gen_rc=0
(cd "$WORK/gen-out/internal/gen" && env "${RGO[@]}" GOWORK=off go build ./...) >"$WORK/gen-out.log" 2>&1 || gen_rc=$?
chk "GR4 which a copy of the module alone cannot build" "$([ "$gen_rc" -ne 0 ] && echo refused)" "refused"
chk_has "GR4 since its replace names a folder only the checkout holds" "$(cat "$WORK/gen-out.log")" \
  "$WORK/gen-out/go.mod: no such file or directory"
chk "GR5 the fixture's go.work builds the lanes a consumer cannot" \
  "$(live_build ported) $(live_build future) $(live_build raise)" "0 0 0"
chk "GR5 the check holds a lane ported to its sibling's untagged head" "$(resolve ported)" "0|true|resolve.code-mismatch"
chk_has "GR5 for the symbol only that head has" "$(cat "$WORK/resolve.log")" "undefined: liba.Newer"
chk "GR5 even when the caller names the go.work" "$(resolve ported GOWORK="$RV/go.work")" "0|true|resolve.code-mismatch"
chk "GR6 a lane whose go.sum lacks a pinned version that exists is held" "$(resolve untidy)" "0|true|resolve.sum-incomplete"
chk_has "GR6 with the edit that repairs it" "$(cat "$WORK/resolve.log")" \
  "::warning::[resolve.sum-incomplete] lane untidy: held back, because its go.sum lacks an entry for a version its go.mod pins"
chk "GR6 a caller's -mod=mod neither lets go write the entry nor passes the lane" \
  "$(resolve untidy GOFLAGS=-mod=mod)|$(git -C "$RV" status --porcelain)" "0|true|resolve.sum-incomplete|"
chk "GR7 a go failure the check cannot read fails the leg and holds nothing" "$(resolve outside)" "1||"
chk_has "GR7 saying so" "$(cat "$WORK/resolve.log")" \
  "::error::[resolve.unclassified] lane outside: go failed in a way this check cannot read"
chk "GR8 detect lists every lane this run may tag and every nested lane the barrier plans, after the holds" \
  "$(fact '.resolvelanes | "\(.id)|\(.if)|\(.run)|\(.GO_MODULES_TO_RELEASE)|\(.STATE)"')|$(fact '."resolvelanes-order"')|$(fact '.outputs.resolve_lanes')" \
  "resolvelanes|\${{ steps.channel.outputs.mode != 'renumber' && steps.gomodules.outputs.go_modules != '[]' }}|set -euo pipefail bash \"\$CI_TOOLS/release-state.sh\" resolve-lanes|$(fact '.outputs.go_modules_to_release')|\${{ steps.number.outputs.state || steps.pending.outputs.state }}|true|\${{ steps.resolvelanes.outputs.resolve_lanes || '[]' }}"
rlanes() { # <modules> <state> -> resolve-lanes' answer, or EXIT=n
  : >"$WORK/out"
  (GITHUB_OUTPUT="$WORK/out" GO_MODULES_TO_RELEASE="$1" STATE="$2" bash "$RS" resolve-lanes) >"$WORK/rlanes.log" 2>&1 || {
    echo "EXIT=$?"
    return 0
  }
  outkey resolve_lanes
}
chk "GR8 the lanes are those released and those in range, the root left out, each once" \
  "$(rlanes '["beta","alpha"]' '{".":{"in_range":true},"alpha":{"in_range":true},"gamma":{"in_range":true},"delta":{"in_range":false}}')|$(rlanes '[]' '')" \
  '["alpha","beta","gamma"]|[]'
chk "GR8 a list that is not one fails detect" "$(rlanes '{"a":1}' '{}')|$(rlanes '[]' 'nope')" "EXIT=1|EXIT=1"
chk "GR8 one resolve leg per lane, read-only, before the barrier and go-nested" \
  "$(fact '."resolve-strategy" | tojson')|$(fact '."perms:resolve" | tojson')|$(fact '."needs:resolve"')|$(fact '."jobif:resolve"')|$(fact '."needs:barrier" | join(" ")')|$(fact '."needs:go-nested" | join(" ")')" \
  "{\"fail-fast\":false,\"matrix\":{\"dir\":\"\${{ fromJSON(needs.detect.outputs.resolve_lanes) }}\"}}|{\"contents\":\"read\"}|detect|\${{ needs.detect.outputs.resolve_lanes != '' && needs.detect.outputs.resolve_lanes != '[]' }}|detect resolve|detect repair barrier resolve"
chk "GR8 checking the lane, then recording and handing its verdict on" \
  "$(fact '."resolve-steps" | join(",")')" \
  "Checkout,Check out the ci source,Setup Go,Build the module zip checker,Setup Python,Check the lane resolves,Record the verdict,Hand the verdict on"
chk "GR8 its failure failing the leg" \
  "$(fact '."gn-resolve" | "\(.id)|\(.if)|\(.continue)|\(.DIR)|\(.REPO)"')" \
  "resolve||false|\${{ matrix.dir }}|\${{ github.repository }}"
chk "GR8 go-nested reads the verdict after the module path and before anything that publishes" \
  "$(fact '."gn-steps" | [index("Verify lane module path"), index("Name the lane'"'"'s verdict"), index("Fetch the lane'"'"'s verdict"), index("Read the lane'"'"'s verdict"), index("Check the half'"'"'s npm versions"), index("Generate lane release notes"), index("Tag + GitHub Release (lane)")] | . == sort and all(. != null)')|$(fact '."gn-steps" | index("Check the lane resolves")')" \
  "true|null"
: >"$WORK/out"
(cd "$RV" && env "${RGO[@]}" GITHUB_OUTPUT="$WORK/out" CI_TOOLS="$ROOT/scripts" DIR=removed REPO=o/r bash "$WORK/gn-resolve.sh") \
  >"$WORK/gn-resolve.log" 2>&1 || fail "GR9 the resolve step failed on a held lane: $(cat "$WORK/gn-resolve.log")"
chk "GR9 the step passes on a held lane and hands its verdict on" "$(outkey held)|$(outkey code)" "true|resolve.code-mismatch"
for n in "Check the half's npm versions" "Generate lane release notes" "Tag + GitHub Release (lane)"; do
  chk_has "GR9 only an explicit verdict that the lane resolves runs '$n'" "$(fact ".\"gn-publish-ifs\"[\"$n\"]")" \
    "steps.verdict.outputs.held == 'false'"
done
chk "GR10 the verdict is recorded and handed on whenever the check passed, held or not" \
  "$(fact '."gn-held" | "\(.id)|\(.if)|\(.HELD)|\(.CODE)"')|$(fact '."gn-held-upload" | "\(.if)|\(.name)|\(.path)|\(.overwrite)"')" \
  "held||\${{ steps.resolve.outputs.held }}|\${{ steps.resolve.outputs.code }}||\${{ steps.held.outputs.artifact }}|\${{ runner.temp }}/held/held.json|true"
RVH=$(git -C "$RV" rev-parse HEAD)
hold_at() { # <dir> <held> <code> [lane] -> the artifact Record the verdict names, its record in <dir>/held/held.json
  : >"$WORK/out"
  (cd "$RV" && GITHUB_OUTPUT="$WORK/out" RUNNER_TEMP="$1" CI_TOOLS="$ROOT/scripts" DIR="${4:-alpha}" HELD="$2" CODE="$3" bash "$WORK/gn-held.sh") \
    >"$WORK/gn-held.log" 2>&1 || fail "GR10 Record the verdict failed: $(cat "$WORK/gn-held.log")"
  outkey artifact
}
art=$(hold_at "$WORK/hold-on" "$(outkey held)" "$(outkey code)")
hold_at "$WORK/hold-off" false "" >/dev/null
chk "GR10 as the lane, the commit it checked, whether held, and the code" \
  "$(jq -c . "$WORK/hold-on/held/held.json")|$(jq -c . "$WORK/hold-off/held/held.json")" \
  "{\"lane\":\"alpha\",\"commit\":\"$RVH\",\"held\":true,\"code\":\"resolve.code-mismatch\"}|{\"lane\":\"alpha\",\"commit\":\"$RVH\",\"held\":false,\"code\":\"\"}"
for k in gn lh rh; do
  : >"$WORK/out"
  (GITHUB_OUTPUT="$WORK/out" CI_TOOLS="$ROOT/scripts" LANE=alpha DIR=alpha bash "$WORK/$k-vname.sh") >/dev/null 2>&1 \
    || fail "GR11 $k: Name the lane's verdict failed"
  chk "GR11 $k fetches the artifact the lane's resolve leg wrote" \
    "$(outkey artifact)|$(fact ".\"$k-verdict\".fetch | \"\(.pattern)|\(.path)\"")|$(fact ".\"$k-verdict\".id")" \
    "$art|\${{ steps.vname.outputs.artifact }}|\${{ runner.temp }}/verdict|verdict"
done
chk "GR11 go-nested and lane-halves read the verdict for the commit they publish, the barrier's holds beside it" \
  "$(fact '."gn-verdict" | "\(.if)|\(.DIR)|\(.BARRIER_HELD)"')|$(fact '."lh-verdict" | "\(.if)|\(.LANE)|\(.BARRIER_HELD)"')|$(grep -c '"$GITHUB_SHA"' "$WORK/gn-verdict.sh" "$WORK/lh-verdict.sh" | tr '\n' ' ')" \
  "\${{ steps.lane.outputs.release == 'true' }}|\${{ matrix.dir }}|\${{ needs.barrier.outputs.held }}||\${{ matrix.lane }}|\${{ needs.barrier.outputs.held }}|$WORK/gn-verdict.sh:1 $WORK/lh-verdict.sh:1 "
verdict_at() { # <verdict file or ''> <commit> [BARRIER_HELD] -> held|code of lane-halves' verdict step, or EXIT=n
  local t
  t=$(mktemp -d "$WORK/vt.XXXXXX")
  mkdir -p "$t/verdict"
  [ -z "$1" ] || cp "$1" "$t/verdict/held.json"
  : >"$WORK/out"
  (GITHUB_OUTPUT="$WORK/out" RUNNER_TEMP="$t" CI_TOOLS="$ROOT/scripts" LANE=alpha GITHUB_SHA="$2" BARRIER_HELD="${3:-}" \
    bash "$WORK/lh-verdict.sh") >"$WORK/verdict.log" 2>&1 || {
      echo "EXIT=$?"
      return 0
    }
  echo "$(outkey held)|$(outkey code)"
}
chk "GR11 a lane held back at its commit publishes no half, saying why" \
  "$(verdict_at "$WORK/hold-on/held/held.json" "$RVH")|$(grep -c 'lane alpha: held back at this commit \[resolve.code-mismatch\]' "$WORK/verdict.log")" \
  "true|resolve.code-mismatch|1"
chk "GR11 one that resolves publishes" "$(verdict_at "$WORK/hold-off/held/held.json" "$RVH")" "false|"
chk "GR11 unless the barrier held it back" \
  "$(verdict_at "$WORK/hold-off/held/held.json" "$RVH" '{"alpha":"resolve.version-missing","beta":"x"}')|$(grep -c 'held back by the barrier \[resolve.version-missing\]' "$WORK/verdict.log")" \
  "true|resolve.version-missing|1"
hold_at "$WORK/hold-beta" false "" beta >/dev/null
chk "GR11 no verdict, another commit's, or another lane's fails the leg rather than publishing" \
  "$(verdict_at "" "$RVH")|$(verdict_at "$WORK/hold-off/held/held.json" "$L3")|$(verdict_at "$WORK/hold-beta/held/held.json" "$RVH")" \
  "EXIT=1|EXIT=1|EXIT=1"
printf '{"lane":"alpha","commit":"%s","held":"false","code":""}\n' "$RVH" >"$WORK/hold-bad.json"
chk "GR11 as does a verdict whose fields are not their types, or a barrier list that is no object" \
  "$(verdict_at "$WORK/hold-bad.json" "$RVH")|$(verdict_at "$WORK/hold-off/held/held.json" "$RVH" '["alpha"]')" "EXIT=1|EXIT=1"
chk "GR11 lane-halves looks for the lane's tag only on a verdict that it resolves" "$(fact '."lh-tag-if"')" \
  "\${{ steps.verdict.outputs.held == 'false' }}"
chk "GR11 and a lane that resolves still needs its tag" "$(hpub "$L3" dev)" "EXIT=1"
chk_has "GR11 as before" "$(cat "$WORK/hpub.log")" "::error::lane alpha has no dev tag at"
# libc/v2.0.0 is tagged while libc's go.mod still names the v1 path, and
# badpath/v1.0.0 on a go.mod naming another path: tags that exist, cut wrong.
commit_in "$RV" "feat: libc and badpath" libc/go.mod=$'module github.com/o/r/libc\n\ngo 1.22' \
  libc/c.go=$'package libc\n\nfunc C() int { return 1 }' \
  badpath/go.mod=$'module github.com/o/r/not-badpath\n\ngo 1.22' badpath/p.go=$'package badpath\n\nfunc P() int { return 1 }' >/dev/null
git -C "$RV" tag libc/v2.0.0
git -C "$RV" tag badpath/v1.0.0
commit_in "$RV" "feat: more consumers" \
  miscut/go.mod="$(rv_mod miscut 'github.com/o/r/libc/v2 v2.0.0')" miscut/c.go="$(rv_go miscut github.com/o/r/libc/v2 'libc.C()')" \
  wrongpath/go.mod="$(rv_mod wrongpath 'github.com/o/r/badpath v1.0.0')" wrongpath/go.sum="$(cat "$RV/good/go.sum")" \
  wrongpath/c.go="$(rv_go wrongpath github.com/o/r/badpath 'badpath.P()')" \
  masked/go.mod="$(rv_mod masked 'github.com/o/r/liba v1.1.0')"$'\n\nreplace github.com/o/r/liba => ../liba' \
  masked/go.sum="$(cat "$RV/good/go.sum")" masked/c.go="$(rv_go masked github.com/o/r/liba 'liba.Newer()')" \
  verrep/go.mod="$(rv_mod verrep 'github.com/o/r/liba v1.2.0')"$'\n\nreplace (\n\tgithub.com/o/r/liba => github.com/o/r/liba v1.1.0\n)' \
  verrep/go.sum="$(cat "$RV/good/go.sum")" verrep/c.go="$(rv_go verrep github.com/o/r/liba 'liba.New()')" \
  excluded/go.mod="$(rv_mod excluded 'github.com/o/r/liba v1.1.0')"$'\n\nexclude (\n\tgithub.com/o/r/liba v1.1.0\n)' \
  excluded/go.sum="$(cat "$RV/good/go.sum")" excluded/c.go="$(rv_go excluded github.com/o/r/liba 'liba.New()')" \
  unpinned/go.mod="$(rv_mod unpinned 'github.com/o/r/liba v1.1.0')" unpinned/go.sum="$(cat "$RV/good/go.sum")" \
  unpinned/c.go="$(rv_go unpinned github.com/o/r/libb/v2 'libb.B()')" \
  untidy3/go.mod="$(rv_mod untidy3 'github.com/o/r/liba v1.1.0')" untidy3/go.sum="$(cat "$RV/good/go.sum")" \
  untidy3/c.go="$(rv_go untidy3 example.invalid/y 'y.Y')" \
  vcs/go.mod="$(rv_mod vcs 'github.com/google/uuid v1.6.0')" vcs/c.go="$(rv_go vcs github.com/google/uuid 'uuid.New()')" \
  mixed/go.mod="$(rv_mod mixed $'(\n\tgithub.com/o/r/liba v1.2.0\n\texample.invalid/x v1.0.0\n)')" \
  mixed/c.go="$(rv_go mixed github.com/o/r/liba 'liba.New()')"$'\n\nimport _ "example.invalid/x"' \
  zipless/go.mod="$(rv_mod zipless 'github.com/o/r/liba v1.1.0')" zipless/go.sum="$(grep '/go.mod ' "$RV/good/go.sum")" \
  zipless/c.go="$(rv_go zipless github.com/o/r/liba 'liba.New()')" >/dev/null
chk "GR12 a lane pinning a sibling tag cut from another major path is held, not told to wait for a tag" \
  "$(resolve miscut)" "0|true|resolve.tag-path-mismatch"
chk_has "GR12 naming the pin and go's reason" "$(cat "$WORK/resolve.log")" \
  "::warning::[resolve.tag-path-mismatch] lane miscut: held back, because its go.mod pins github.com/o/r/libc/v2@v2.0.0, a tag that exists but was cut from another module path (go: github.com/o/r/libc/v2@v2.0.0: invalid version: libc/go.mod has non-.../v2 module path"
chk_has "GR12 and the repair, a new version" "$(cat "$WORK/resolve.log")" \
  "A published version cannot change: the sibling retracts it and publishes a version cut from the path this lane imports"
chk "GR12 the same when its go.sum lacks the entry, and the check writes none" \
  "$(resolve wrongpath)|$(git -C "$RV" status --porcelain)" "0|true|resolve.tag-path-mismatch|"
chk_has "GR12 naming the path the tag's go.mod declares" "$(cat "$WORK/resolve.log")" \
  "(go mod download github.com/o/r/badpath@v1.0.0: its go.mod declares module github.com/o/r/not-badpath)"
chk "GR13 a lane importing a sibling's raised path its go.mod does not require is held with that case alone" \
  "$(resolve unpinned)|$(grep -c 'cannot tell a sibling' "$WORK/resolve.log")" "0|true|resolve.require-missing|0"
chk_has "GR13 naming the import and its remedy" "$(cat "$WORK/resolve.log")" \
  "::warning::[resolve.require-missing] lane unpinned: held back, because it imports github.com/o/r/libb/v2, which no module its go.mod requires provides ("
chk_has "GR13 which is never written in the sibling's commit" "$(cat "$WORK/resolve.log")" \
  "so it is never written in the commit that changes the sibling: once the sibling's tag exists, a later change adds the require"
chk "GR13 another repository's package it does not require is held with go mod tidy as the repair" \
  "$(resolve untidy3)|$(grep -c 'cannot tell a sibling' "$WORK/resolve.log")" "0|true|resolve.require-missing|0"
chk_has "GR13 saying so" "$(cat "$WORK/resolve.log")" \
  "lane untidy3: held back, because it imports example.invalid/y, which no module its go.mod requires provides (c.go:3:8: cannot find module providing package example.invalid/y: import lookup disabled by -mod=readonly). Run go mod tidy in untidy3 with GOWORK=off"
for l in "masked|replace github.com/o/r/liba => ../liba" "verrep|replace github.com/o/r/liba => github.com/o/r/liba v1.1.0" \
  "excluded|exclude github.com/o/r/liba v1.1.0"; do
  chk "GR16 a lane whose go.mod carries a directive consumers ignore is held: ${l%%|*}" "$(resolve "${l%%|*}")" \
    "0|true|resolve.local-directive"
  chk_has "GR16 naming it: ${l%%|*}" "$(cat "$WORK/resolve.log")" \
    "::warning::[resolve.local-directive] lane ${l%%|*}: held back, because its go.mod carries ${l#*|}. go applies replace and exclude only to the module it builds, and a consumer ignores them"
done
chk "GR17 a lane whose own pin is untagged and whose other fetch fails fails the leg rather than holding" \
  "$(resolve mixed)" "1||"
chk_has "GR17 quoting the line no hold explains" "$(cat "$WORK/resolve.log")" \
  "::error::[resolve.unclassified] lane mixed: go failed in a way this check cannot read (go: module lookup disabled by GOPROXY=off)"
chk "GR17 a go.sum lacking only a pin's zip hash is held as untidy, the build's own line for it explained" \
  "$(resolve zipless)" "0|true|resolve.sum-incomplete"
chk_has "GR17 quoting it" "$(cat "$WORK/resolve.log")" \
  "(c.go:3:8: missing go.sum entry for module providing package github.com/o/r/liba (imported by github.com/o/r/zipless); to add: go get github.com/o/r/zipless)"
# resolve_class, read out of release-state.sh, on logs go prints.
sed -n '/^resolve_own() {/,/^}/p;/^resolve_class() {/,/^}/p' "$RS" >"$WORK/resolve-class.sh"
[ "$(grep -c '^resolve_class() {' "$WORK/resolve-class.sh")" = 1 ] || fail "GR17 fixture: no resolve_class in $RS"
rclass() { # <phase's compile code> <log line>... -> code|quote|pins
  printf '%s\n' "${@:2}" >"$WORK/class.log"
  bash -c '. "$1" && resolve_class "$2" github.com/o/r "$3"' _ "$WORK/resolve-class.sh" "$WORK/class.log" "$1" | paste -sd'|'
}
cm=resolve.code-mismatch
nf='go: github.com/o/r/liba@v1.2.0: invalid version: unknown revision liba/v1.2.0'
ms='go: github.com/o/r/liba@v1.1.0: missing go.sum entry for go.mod file; to add it:'
chk "GR17 an own missing tag beside another module's 503 is no hold" \
  "$(rclass '' "$nf" 'go: example.com/z@v1.0.0: reading https://proxy.golang.org/example.com/z/@v/v1.0.0.mod: 503 Service Unavailable')" \
  "resolve.unclassified|go: example.com/z@v1.0.0: reading https://proxy.golang.org/example.com/z/@v/v1.0.0.mod: 503 Service Unavailable|"
chk "GR17 nor is an unknown revision that git's own failure gave" \
  "$(rclass '' "$nf: git ls-remote -q --end-of-options https://github.com/o/r in /x: exit status 128" | cut -d'|' -f1)" "resolve.unclassified"
chk "GR17 nor an own go.mod that go could not read off the disk" \
  "$(rclass '' 'go: github.com/o/r/liba@v1.1.0: parsing go.mod: open /m/cache/download/github.com/o/r/liba/@v/v1.1.0.mod: no space left on device' | cut -d'|' -f1)" \
  "resolve.unclassified"
chk "GR17 nor a missing go.sum line with a timeout indented under it" \
  "$(rclass '' "$ms" $'\tgo mod download github.com/o/r/liba' $'\tdial tcp 142.250.0.1:443: i/o timeout' | cut -d'|' -f1)" "resolve.unclassified"
chk "GR17 nor a package header over a full disk, or alone" \
  "$(rclass "$cm" '# github.com/o/r/good' 'compile: writing output: write $WORK/b001/_pkg_.a: no space left on device' | cut -d'|' -f1)|$(rclass "$cm" '# github.com/o/r/good' | cut -d'|' -f1)" \
  "resolve.unclassified|resolve.unclassified"
chk "GR17 nor a compile error outside the build" "$(rclass '' '# github.com/o/r/good' './c.go:5:14: undefined: liba.Old' | cut -d'|' -f1)" "resolve.unclassified"
chk "GR17 nor one outside a package's header" "$(rclass "$cm" './c.go:5:14: undefined: liba.Old' | cut -d'|' -f1)" "resolve.unclassified"
chk "GR17 nor compile errors beside an outage's line, or beside a line of no known shape" \
  "$(rclass "$cm" '# github.com/o/r/good' './c.go:5:14: undefined: liba.Old' 'go: example.com/z@v1.0.0: reading https://proxy.golang.org/example.com/z/@v/v1.0.0.mod: 503 Service Unavailable' | cut -d'|' -f1)|$(rclass "$cm" '# github.com/o/r/good' './c.go:5:9: undefined: lib.Gone' 'something the classifier does not know' | cut -d'|' -f1)" \
  "resolve.unclassified|resolve.unclassified"
chk "GR17 a header over a line it cannot read quotes that line, not the header" \
  "$(rclass "$cm" '# github.com/o/r/good' 'compile: writing output: write $WORK/b001/_pkg_.a: no space left on device')" \
  "resolve.unclassified|compile: writing output: write \$WORK/b001/_pkg_.a: no space left on device|"
chk "GR17 the lane's own syntax error or unused variable is held too, being a compile error" \
  "$(rclass "$cm" '# github.com/o/r/good' './c.go:5:9: syntax error: unexpected x' | cut -d'|' -f1)|$(rclass "$cm" '# github.com/o/r/good' './c.go:4:2: declared and not used: x' | cut -d'|' -f1)" \
  "$cm|$cm"
# go 1.27.5's own logs of builds that do not compile, one per section: mostly
# consumers that build against a sibling at one version and fail at another,
# plus an error in a lane's own code.
held=$ROOT/scripts/testdata/resolve-compile/held.txt
[ "$(grep -c '^-- [^ ]* --$' "$held")" -ge 169 ] || fail "GR17 fixture: fewer than 169 logs in $held"
while IFS= read -r name; do
  awk -v n="-- $name --" '$0 == n { on = 1; next } /^-- [^ ]* --$/ { on = 0 } on' "$held" >"$WORK/held.log"
  got=$(bash -c '. "$1" && resolve_class "$2" github.com/o/r "$3"' _ "$WORK/resolve-class.sh" "$WORK/held.log" "$cm" | paste -sd'|')
  first=$(sed -n 2p "$WORK/held.log")
  case "${got#*|}" in
    "$first"*) got="${got%%|*}|quoted" ;;
  esac
  chk "GR17 a build that does not compile at its pins is held, its first error quoted: $name" "$got" "$cm|quoted"
done < <(sed -n 's/^-- \([^ ]*\) --$/\1/p' "$held")
chk "GR17 a path go.mod declares otherwise is a mis-cut tag, quoted whole" \
  "$(rclass '' 'go: github.com/o/r/badpath@v1.0.0: parsing go.mod:' $'\tmodule declares its path as: github.com/o/r/not-badpath' $'\t        but was required as: github.com/o/r/badpath')" \
  "resolve.tag-path-mismatch|go: github.com/o/r/badpath@v1.0.0: parsing go.mod: module declares its path as: github.com/o/r/not-badpath but was required as: github.com/o/r/badpath|github.com/o/r/badpath@v1.0.0"
chk "GR17 a changed signature under its package's header is a code mismatch, every error quoted" \
  "$(rclass "$cm" '# github.com/o/r/good' './c.go:5:9: not enough arguments in call to liba.New' $'\thave ()' $'\twant (int)' './c.go:6:2: undefined: liba.Old')" \
  "resolve.code-mismatch|./c.go:5:9: not enough arguments in call to liba.New have () want (int); ./c.go:6:2: undefined: liba.Old|"
chk "GR17 two untagged pins hold with both named, their missing go.sum lines theirs" \
  "$(rclass '' "$nf" 'go: github.com/o/r/liba@v1.2.0: missing go.sum entry for go.mod file; to add it:' $'\tgo mod download github.com/o/r/liba' \
    'go: github.com/o/r/libb/v2@v2.0.0: invalid version: unknown revision libb/v2.0.0')" \
  "resolve.version-missing|$nf; go: github.com/o/r/libb/v2@v2.0.0: invalid version: unknown revision libb/v2.0.0|github.com/o/r/liba@v1.2.0, github.com/o/r/libb/v2@v2.0.0"
chk "GR17 while a missing go.sum line for another version is no part of that hold" \
  "$(rclass '' "$nf" "$ms" $'\tgo mod download github.com/o/r/liba' | cut -d'|' -f1)" "resolve.unclassified"
# go is wrapped so one of its commands is cut short, fails, or prints garbage.
REALGO=$(command -v go)
mkdir -p "$WORK/rv-wrap"
rv_wrap() { # <the go args to intercept, as one string> <the shell run instead>
  printf '%s\n' '#!/usr/bin/env bash' "if [ \"\$*\" = '$1' ] || [ \"\${*:1:3}\" = '$1' ]; then $2; fi" "exec '$REALGO' \"\$@\"" >"$WORK/rv-wrap/go"
  chmod +x "$WORK/rv-wrap/go"
}
rv_wrap 'build -o /dev/null' "printf '# github.com/o/r/good\n./c.go:5:14: undefined: liba.New\n' >&2; kill -9 \$\$"
chk "GR17 a build a signal stopped fails the leg, whatever it printed first" "$(resolve good PATH="$WORK/rv-wrap:$PATH")" "1||"
chk_has "GR17 naming the status" "$(cat "$WORK/resolve.log")" \
  "::error::[resolve.unclassified] lane good: go failed in a way this check cannot read (go exited with status 137, stopped by a signal)"
rv_wrap 'build -o /dev/null' 'exit 2'
chk "GR17 as does one that failed and printed nothing" "$(resolve good PATH="$WORK/rv-wrap:$PATH")" "1||"
chk_has "GR17 saying so" "$(cat "$WORK/resolve.log")" "(go exited with status 2 and printed nothing)"
for e in './c.go:5:9: syntax error: unexpected x' './c.go:4:2: declared and not used: x'; do
  rv_wrap 'build -o /dev/null' "printf '# github.com/o/r/good\\n%s\\n' '$e' >&2; exit 1"
  chk "GR17 the lane's own error is held: ${e#*: }" "$(resolve good PATH="$WORK/rv-wrap:$PATH")" "0|true|$cm"
  chk_has "GR17 saying go cannot tell it from a sibling's change" "$(cat "$WORK/resolve.log")" \
    "::warning::[resolve.code-mismatch] lane good: held back, because its code does not build against the sibling versions its go.mod pins (${e}). go's output cannot tell a sibling's API change from an error in this lane's own code"
done
rv_wrap 'mod edit -json' "echo 'go: simulated read failure' >&2; exit 1"
chk "GR18 a go.mod go mod edit cannot read fails the leg rather than reading as no directive" \
  "$(resolve masked PATH="$WORK/rv-wrap:$PATH")" "1||"
chk_has "GR18 saying so" "$(cat "$WORK/resolve.log")" \
  "::error::[resolve.unclassified] lane masked: go mod edit -json gave no go.mod this check can read"
chk_has "GR18 and go's line" "$(cat "$WORK/resolve.log")" "- go: simulated read failure"
rv_wrap 'mod edit -json' "echo '{\"Replace\": '; exit 0"
chk "GR18 as does output that is no JSON" "$(resolve masked PATH="$WORK/rv-wrap:$PATH")" "1||"
rv_wrap 'mod edit -json' 'exit 0'
chk "GR18 or no output at all" "$(resolve masked PATH="$WORK/rv-wrap:$PATH")" "1||"
rv_wrap 'mod download -json' "echo '{\"Path\":\"github.com/o/r/badpath\",\"Version\":\"v1.0.0\",\"Error\":\"verifying module: checksum mismatch\"}'; exit 1"
chk "GR18 a pinned tag's go.mod that cannot be fetched fails the leg rather than reading as untidy, the checkout as it was" \
  "$(resolve wrongpath PATH="$WORK/rv-wrap:$PATH")|$(git -C "$RV" status --porcelain)" "1|||"
chk_has "GR18 naming the pin and go's answer" "$(cat "$WORK/resolve.log")" \
  "::error::[resolve.unclassified] lane wrongpath: go cannot read the go.mod of its pin github.com/o/r/badpath@v1.0.0"
chk_has "GR18 with go's answer" "$(cat "$WORK/resolve.log")" '"Error":"verifying module: checksum mismatch"'
rv_wrap 'mod download -json' "echo '{\"Path\":\"github.com/o/r/badpath\",\"Version\":\"v1.0.0\"}'; exit 0"
chk "GR18 as does an answer that names no go.mod" "$(resolve wrongpath PATH="$WORK/rv-wrap:$PATH")" "1||"
# Lanes that build for linux/amd64 and fail from their tag, or on a target or
# tag ci's checks build them for.
commit_in "$RV" "feat: lanes the host build passes" \
  zipcase/go.mod="$(rv_mod zipcase 'github.com/o/r/liba v1.1.0')" zipcase/go.sum="$(cat "$RV/good/go.sum")" \
  zipcase/c.go="$(rv_go zipcase github.com/o/r/liba 'liba.New()')" zipcase/README.md=one zipcase/readme.md=two \
  shared/s.go=$'package zipsym\n\nfunc S() int { return 1 }' \
  zipsym/go.mod=$'module github.com/o/r/zipsym\n\ngo 1.22' zipsym/c.go=$'package zipsym\n\nvar X = S()' \
  winonly/go.mod="$(rv_mod winonly 'github.com/o/r/liba v1.1.0')" winonly/go.sum="$(cat "$RV/good/go.sum")" \
  winonly/c.go="$(rv_go winonly github.com/o/r/liba 'liba.New()')" \
  winonly/w_windows.go=$'package winonly\n\nimport "github.com/o/r/liba"\n\nvar W = liba.Old()' winonly/.go-os=windows \
  outer/go.mod="$(rv_mod outer 'github.com/o/r/liba v1.1.0')" outer/go.sum="$(cat "$RV/good/go.sum")" \
  outer/c.go="$(rv_go outer github.com/o/r/liba 'liba.New()')" outer/w_windows_test.go=$'package outer' \
  outer/inner/go.mod=$'module github.com/o/r/outer/inner\n\ngo 1.22' outer/inner/w_windows.go=$'package inner' \
  outer/inner/.go-os=windows \
  nouilane/go.mod="$(rv_mod nouilane 'github.com/o/r/liba v1.1.0')" nouilane/go.sum="$(cat "$RV/good/go.sum")" \
  nouilane/c.go="$(rv_go nouilane github.com/o/r/liba 'liba.New()')" \
  nouilane/n.go=$'//go:build noui\n\npackage nouilane\n\nimport "github.com/o/r/liba"\n\nvar N = liba.Old()' \
  tagged/go.mod="$(rv_mod tagged 'github.com/o/r/liba v1.1.0')" tagged/go.sum="$(cat "$RV/good/go.sum")" \
  tagged/c.go="$(rv_go tagged github.com/o/r/liba 'liba.New()')" tagged/.go-test-tags=' integration ' \
  tagged/t.go=$'//go:build integration\n\npackage tagged\n\nimport "github.com/o/r/liba"\n\nvar T = liba.Old()' \
  badtags/go.mod="$(rv_mod badtags 'github.com/o/r/liba v1.1.0')" badtags/go.sum="$(cat "$RV/good/go.sum")" \
  badtags/c.go="$(rv_go badtags github.com/o/r/liba 'liba.New()')" badtags/.go-test-tags='a b' >/dev/null
ln -s ../shared/s.go "$RV/zipsym/s.go"
git -C "$RV" add zipsym/s.go
git -C "$RV" commit -q -m "feat: zipsym's linked source"
chk "GR19 a lane whose committed names collide by case is held, since go cuts no module zip from its tag" \
  "$(resolve zipcase)|$(git -C "$RV" status --porcelain)" "0|true|resolve.zip-invalid|"
chk_has "GR19 naming the file and go's reason" "$(cat "$WORK/resolve.log")" \
  '::warning::[resolve.zip-invalid] lane zipcase: held back, because the module zip go cuts from its tag would refuse or leave out committed files (readme.md: case-insensitive file name collision: "README.md" and "readme.md").'
chk "GR19 a lane whose source is a link is held, since the module zip leaves the link out" "$(resolve zipsym)" \
  "0|true|resolve.zip-invalid"
chk_has "GR19 naming the link" "$(cat "$WORK/resolve.log")" "(s.go: file is a symbolic link)"
chk_has "GR19 with the repair" "$(cat "$WORK/resolve.log")" \
  "commit each file a link points to in place of the link: this lane publishes from that change."
printf '%s\n' '#!/bin/sh' 'echo "simulated read failure" >&2' 'exit 2' >"$WORK/rv-wrap/zip-fails"
chmod +x "$WORK/rv-wrap/zip-fails"
chk "GR19 a zip check that cannot read the files fails the leg" \
  "$(resolve good GO_ZIP_CHECK="$WORK/rv-wrap/zip-fails")" "1||"
chk_has "GR19 replaying its line" "$(cat "$WORK/resolve.log")" "- simulated read failure"
chk "GR19 as does a missing checker" "$(resolve good GO_ZIP_CHECK=)" "1||"
chk "GR20 a lane whose windows file does not build against its pin is held, though linux/amd64 builds" \
  "$(resolve winonly)" "0|true|resolve.code-mismatch"
chk_has "GR20 naming the build" "$(cat "$WORK/resolve.log")" \
  "lane winonly: held back, because its code does not build against the sibling versions its go.mod pins (built for windows/amd64 with CGO_ENABLED=0: ./w_windows.go:5:14: undefined: liba.Old)"
chk "GR20 a windows test file, or one in a module below the lane, adds no build" \
  "$(resolve outer)|$(grep -c 'also builds for' "$WORK/resolve.log")" "0|false||0"
chk_has "GR20 the lane building with the noui tag too" "$(cat "$WORK/resolve.log")" \
  "- lane outer: its packages also build with -tags noui"
chk "GR20 a lane whose noui file does not build is held" "$(resolve nouilane)" "0|true|resolve.code-mismatch"
chk_has "GR20 naming the tag" "$(cat "$WORK/resolve.log")" "(built with -tags noui: ./n.go:7:14: undefined: liba.Old)"
chk "GR20 so is one whose .go-test-tags file does not build" "$(resolve tagged)" "0|true|resolve.code-mismatch"
chk_has "GR20 naming its tags" "$(cat "$WORK/resolve.log")" "(built with -tags integration: ./t.go:7:14: undefined: liba.Old)"
chk "GR20 a .go-test-tags go-ci.yaml refuses fails the leg" "$(resolve badtags)" "1||"
tags_bad="badtags/.go-test-tags must hold one line of comma-separated Go build tags (letters, digits, '_' and '.'), such as integration"
chk_has "GR20 saying so" "$(cat "$WORK/resolve.log")" "- $tags_bad"
printf 'integration\n\377\376\n' >"$RV/badtags/.go-test-tags"
git -C "$RV" commit -q -am "chore: badtags' line that is not UTF-8"
chk "GR20 as does a valid tag line beside one that is not UTF-8, no tagged build run" \
  "$(resolve badtags LC_ALL=C.UTF-8)|$(grep -c 'with -tags integration' "$WORK/resolve.log")" "1|||0"
chk_has "GR20 refusing it" "$(cat "$WORK/resolve.log")" "- $tags_bad"
for v in noui integration,noui; do
  commit_in "$RV" "chore: badtags' noui" badtags/.go-test-tags="$v" >/dev/null
  chk "GR20 and one naming noui, as go-ci.yaml refuses it: $v" "$(resolve badtags)" "1||"
  chk_has "GR20 saying why: $v" "$(cat "$WORK/resolve.log")" \
    "- remove noui from badtags/.go-test-tags: the Test (noui) step runs the noui build"
done
# The lane's own .go-os names its extra builds, read as ci.yaml's detect job
# reads it.
commit_in "$RV" "feat: lanes declaring their operating systems" \
  goosnone/go.mod="$(rv_mod goosnone 'github.com/o/r/liba v1.1.0')" goosnone/go.sum="$(cat "$RV/good/go.sum")" \
  goosnone/c.go="$(rv_go goosnone github.com/o/r/liba 'liba.New()')" \
  goosnone/w_windows.go=$'package goosnone\n\nimport "github.com/o/r/liba"\n\nvar W = liba.Old()' \
  goosone/go.mod=$'module github.com/o/r/goosone\n\ngo 1.22' goosone/c.go=$'package goosone' goosone/.go-os=darwin \
  goosboth/go.mod=$'module github.com/o/r/goosboth\n\ngo 1.22' goosboth/c.go=$'package goosboth' \
  goosboth/.go-os=$'\n windows,darwin \t\n' \
  goosbad/go.mod=$'module github.com/o/r/goosbad\n\ngo 1.22' goosbad/c.go=$'package goosbad' goosbad/.go-os=linux >/dev/null
sed -n '/^resolve_builds() {/,/^}/p' "$RS" >"$WORK/resolve-builds.sh"
[ "$(grep -c '^resolve_builds() {' "$WORK/resolve-builds.sh")" = 1 ] || fail "GR24 fixture: no resolve_builds in $RS"
rbuilds() { # <lane> -> rc|builds, comma-joined, of release-state.sh's resolve_builds at the fixture's index, its stderr in WORK/rbuilds.err
  local rc=0 out
  out=$(cd "$RV" && LC_ALL=C.UTF-8 bash -c 'set -euo pipefail; . "$1"; . "$2"; resolve_builds "$3"' _ \
    "$ROOT/scripts/go-opt-in-files.sh" "$WORK/resolve-builds.sh" "$1" 2>"$WORK/rbuilds.err") || rc=$?
  echo "$rc|$(paste -sd, - <<<"$out")"
}
chk "GR24 a lane with no .go-os gets no other operating system's build, whatever its files build for" \
  "$(rbuilds goosnone)|$(rbuilds outer)" "0|-tags noui|0|-tags noui"
chk "GR24 a lane declaring one gets its amd64 and arm64 builds" "$(rbuilds goosone)" "0|darwin/amd64,darwin/arm64,-tags noui"
chk "GR24 a lane declaring both gets each, the line's blank lines and outer whitespace ignored" "$(rbuilds goosboth)" \
  "0|darwin/amd64,darwin/arm64,windows/amd64,windows/arm64,-tags noui"
chk "GR24 the lane with no .go-os is not held for its windows file" \
  "$(resolve goosnone)|$(grep -c 'also builds for' "$WORK/resolve.log")" "0|false||0"
chk "GR24 the declared builds are those the check runs" \
  "$(resolve goosboth)|$(sed -n 's/^- lane goosboth: its packages also build //p' "$WORK/resolve.log" | paste -sd, -)" \
  "0|false||for darwin/amd64 with CGO_ENABLED=0,for darwin/arm64 with CGO_ENABLED=0,for windows/amd64 with CGO_ENABLED=0,for windows/arm64 with CGO_ENABLED=0,with -tags noui"
goos_bad='goosbad/.go-os must hold one line of comma-separated GOOS names, each darwin or windows and none twice, such as windows or darwin,windows'
chk "GR24 a .go-os detect refuses fails the leg, the lane neither tagged nor held" "$(resolve goosbad)" "1||"
chk_has "GR24 naming the refusal" "$(cat "$WORK/resolve.log")" \
  "::error::[resolve.unclassified] lane goosbad: the lane's .go-os or .go-test-tags gave no list of builds this check can read"
chk_has "GR24 and the file's" "$(cat "$WORK/resolve.log")" "- $goos_bad"
for v in '' 'windows,windows' $'darwin\nwindows' 'windows darwin' 'Windows' 'windows,' '::error::injected'; do
  commit_in "$RV" "chore: goosbad's .go-os" goosbad/.go-os="$v" >/dev/null
  chk "GR24 a .go-os holding '${v//$'\n'/\\n}' is refused, the file not echoed" "$(rbuilds goosbad)|$(cat "$WORK/rbuilds.err")" "1||$goos_bad"
done
printf '\001windows\n' >"$RV/goosbad/.go-os"
git -C "$RV" commit -q -am "chore: goosbad's control byte"
chk "GR24 as is one with a control byte" "$(rbuilds goosbad)|$(cat "$WORK/rbuilds.err")" "1||$goos_bad"
for v in 'windows\n\377\n' '\377\nwindows\n'; do
  # shellcheck disable=SC2059 # the fixture bytes are the format
  printf "$v" >"$RV/goosbad/.go-os"
  git -C "$RV" commit -q -am "chore: goosbad's line that is not UTF-8"
  chk "GR24 as is one beside a line that is not UTF-8: $v" "$(rbuilds goosbad)|$(cat "$WORK/rbuilds.err")" "1||$goos_bad"
done
printf 'windows\n' >"$RV/goos.txt"
rm "$RV/goosbad/.go-os"
ln -s ../goos.txt "$RV/goosbad/.go-os"
git -C "$RV" add goos.txt goosbad/.go-os
git -C "$RV" commit -q -m "chore: goosbad's linked .go-os"
chk "GR24 and a symlinked .go-os, whatever it points to" "$(rbuilds goosbad)|$(cat "$WORK/rbuilds.err")" \
  "1||goosbad/.go-os must be a regular file, not a symlink"
chk "GR24 which fails the leg before the zip check could hold the lane for the link" \
  "$(resolve goosbad)|$(grep -c 'resolve.zip-invalid' "$WORK/resolve.log")" "1|||0"
chk_has "GR24 its error naming the refusal" "$(cat "$WORK/resolve.log")" \
  "::error::[resolve.unclassified] lane goosbad: the lane's .go-os or .go-test-tags gave no list of builds this check can read"
chk_has "GR24 and the link's" "$(cat "$WORK/resolve.log")" "- goosbad/.go-os must be a regular file, not a symlink"
commit_in "$RV" "chore: goosbad's replace" \
  goosbad/go.mod=$'module github.com/o/r/goosbad\n\ngo 1.22\n\nreplace github.com/o/r/liba => ../liba' >/dev/null
chk "GR24 as it does before a replace could hold the lane" \
  "$(resolve goosbad)|$(grep -c 'resolve.local-directive' "$WORK/resolve.log")" "1|||0"
chk_has "GR24 that error naming the refusal too" "$(cat "$WORK/resolve.log")" \
  "::error::[resolve.unclassified] lane goosbad: the lane's .go-os or .go-test-tags gave no list of builds this check can read"
rv_wrap 'list -m all' "echo \"\$GOPRIVATE|\$GONOPROXY|\$GONOSUMDB|\$(go env GONOSUMDB)\" >'$WORK/rv-env'; exit 1"
resolve good PATH="$WORK/rv-wrap:$PATH" GOPRIVATE=example.com/secret GONOPROXY=example.com/np GONOSUMDB=example.com/ns >/dev/null
chk "GR21 the runner's privacy settings stay, this repository only added to those that go direct" \
  "$(cat "$WORK/rv-env")" "example.com/secret|example.com/np,github.com/o/r|example.com/ns|example.com/ns"
resolve good PATH="$WORK/rv-wrap:$PATH" GOPRIVATE=example.com/secret GONOSUMDB= >/dev/null
chk "GR21 a GOPRIVATE alone still keeps its modules from the proxy and the checksum database" \
  "$(cat "$WORK/rv-env")" "example.com/secret|example.com/secret,github.com/o/r||example.com/secret"
mkdir -p "$WORK/emptyproxy"
chk "GR21 with the runner's GONOPROXY set, this repository's pins still come from the checkout" \
  "$(resolve good GOMODCACHE="$WORK/gomod-np" GOPROXY="file://$WORK/emptyproxy" GONOPROXY=example.com/np)" "0|false|"
# A proxy that answers 404 to every GET, and refuses a CONNECT, so git's
# fetch through it fails as a network fault does.
python3 -c 'import http.server, os, sys
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self): self.send_error(404)
    def log_message(self, *a): pass
s = http.server.HTTPServer(("127.0.0.1", 0), H)
open(sys.argv[1] + ".tmp", "w").write(str(s.server_port))
os.rename(sys.argv[1] + ".tmp", sys.argv[1])
s.serve_forever()' "$WORK/rv-proxy.port" &
RPX=$!
for _ in $(seq 50); do
  [ -f "$WORK/rv-proxy.port" ] && break
  sleep 0.1
done
[ -f "$WORK/rv-proxy.port" ] || fail "GR14 fixture: the 404 proxy did not start"
RPU="http://127.0.0.1:$(cat "$WORK/rv-proxy.port")"
chk "GR14 a proxy's 404 for another repository's version fails the leg rather than holding the lane" \
  "$(resolve vcs GOPROXY="$RPU" GOSUMDB=off)" "1||"
chk_has "GR14 quoting it" "$(cat "$WORK/resolve.log")" \
  "::error::[resolve.unclassified] lane vcs: go failed in a way this check cannot read (go: github.com/google/uuid@v1.6.0: reading $RPU/github.com/google/uuid/@v/v1.6.0.info: 404 Not Found)"
chk "GR14 so does a git fetch that fails" \
  "$(resolve vcs GOPROXY=direct GOSUMDB=off HTTPS_PROXY="$RPU" https_proxy="$RPU" NO_PROXY= no_proxy=)" "1||"
chk_has "GR14 quoting git" "$(cat "$WORK/resolve.log")" \
  "::error::[resolve.unclassified] lane vcs: go failed in a way this check cannot read (go: github.com/google/uuid@v1.6.0: invalid version: git ls-remote -q --end-of-options https://github.com/google/uuid in "
chk "GR21 the checksum database checks this repository's tags too, and one it cannot verify fails the leg" \
  "$(resolve wrongpath GOMODCACHE="$WORK/gomod-sumdb" GONOSUMDB= GOSUMDB="sum.golang.org $RPU")" "1||"
chk_has "GR21 quoting go" "$(cat "$WORK/resolve.log")" \
  "github.com/o/r/badpath@v1.0.0: verifying go.mod: using key sum.golang.org+"
chk_has "GR21 naming the pin" "$(cat "$WORK/resolve.log")" \
  "::error::[resolve.unclassified] lane wrongpath: go cannot read the go.mod of its pin github.com/o/r/badpath@v1.0.0"
kill "$RPX"
wait "$RPX" 2>/dev/null || true
RPX=
# go, its go.mod read aside, is replaced by a script that prints where git
# would fetch each URL from.
mkdir -p "$WORK/rv-bin"
printf '%s\n' '#!/usr/bin/env bash' "[ \"\$1 \$2\" != 'mod edit' ] && [ \"\$1\" != env ] || exec '$REALGO' \"\$@\"" \
  'u=(https://github.com/o/r https://github.com/o/r/x https://github.com/o/r/../../other https://github.com/o/r%2F..%2Fother)' \
  'u+=(https://github.com/o/r.git https://github.com/o/rx https://github.com/o/r-x "https://github.com/o/r x" https://github.com/o/r~)' \
  'for u in "${u[@]}"; do' \
  '  echo "$u -> $(git ls-remote --get-url "$u")"' 'done' 'exit 1' >"$WORK/rv-bin/go"
chmod +x "$WORK/rv-bin/go"
resolve good PATH="$WORK/rv-bin:$PATH" >/dev/null
chk "GR15 the checkout answers this repository's URL and no URL that only begins with it, a path below it included" \
  "$(sed -n 's/^- \(https.* -> .*\)/\1/p' "$WORK/resolve.log" | tr '\n' ' ')" \
  "https://github.com/o/r -> file://$RV/.git https://github.com/o/r/x -> https://github.com/o/r/x https://github.com/o/r/../../other -> https://github.com/o/r/../../other https://github.com/o/r%2F..%2Fother -> https://github.com/o/r%2F..%2Fother https://github.com/o/r.git -> https://github.com/o/r.git https://github.com/o/rx -> https://github.com/o/rx https://github.com/o/r-x -> https://github.com/o/r-x https://github.com/o/r x -> https://github.com/o/r x https://github.com/o/r~ -> https://github.com/o/r~ "

: >"$WORK/out"
rc=0
(cd "$RV" && env "${RGO[@]}" GITHUB_OUTPUT="$WORK/out" CI_TOOLS="$ROOT/scripts" DIR=outside REPO=o/r bash -e "$WORK/gn-resolve.sh") \
  >"$WORK/gn-resolve.log" 2>&1 || rc=$?
chk "GR22 a check that fails fails its step under the runner's shell, handing on no verdict" "$rc|$(cat "$WORK/out")" "1|"
rc=0
(cd "$RV" && GITHUB_OUTPUT="$WORK/out" RUNNER_TEMP="$WORK/hold-none" CI_TOOLS="$ROOT/scripts" DIR=alpha HELD='' CODE='' bash -e "$WORK/gn-held.sh") \
  >"$WORK/gn-held.log" 2>&1 || rc=$?
chk "GR22 a step that passed with no held output records no verdict" "$rc|$(cat "$WORK/hold-none/held/held.json" 2>/dev/null)" "5|"
: >"$WORK/hold-empty.json"
chk "GR22 an empty verdict file fails the leg rather than publishing" "$(verdict_at "$WORK/hold-empty.json" "$RVH")" "EXIT=1"
chk "GR22 every step that tags a lane or publishes its half runs on an explicit held=false alone" \
  "$(fact '."publish-under" | to_entries | map("\(.key)=\(.value)") | join("; ")')" \
  "go-nested: Check the half's npm versions=true:skips false:runs none:skips; go-nested: Generate lane release notes=true:skips false:runs none:skips; go-nested: Tag + GitHub Release (lane)=true:skips false:runs none:skips; lane-halves: Find the lane's tag=true:skips false:runs none:skips; renumber: Compute lane version (cliff)=true:skips false:runs none:skips; renumber: Hand the version on=true:skips false:runs none:skips; renumber-halves: Select the half=true:skips false:runs none:skips"
# wrongsum's go.sum holds badpath's hashes, so go reads the tag's go.mod and
# names the path it declares; addpkg imports a liba package newer than its pin.
mkdir -p "$WORK/bp-away"
(cd "$WORK/bp-away" && env "${RGO[@]}" GOWORK=off GONOPROXY=github.com/o/r GIT_CONFIG_COUNT=1 \
  GIT_CONFIG_KEY_0="url.file://$RV/.git.insteadOf" GIT_CONFIG_VALUE_0=https://github.com/o/r \
  go mod download -json github.com/o/r/badpath@v1.0.0) >"$WORK/bp.json" 2>&1 || fail "GR22 fixture: badpath's hashes: $(cat "$WORK/bp.json")"
commit_in "$RV" "feat: lanes for the remaining readings" liba/extra/e.go=$'package extra\n\nfunc E() int { return 1 }' \
  wrongsum/go.mod="$(rv_mod wrongsum 'github.com/o/r/badpath v1.0.0')" \
  wrongsum/go.sum="$(jq -r '"github.com/o/r/badpath v1.0.0 \(.Sum)\ngithub.com/o/r/badpath v1.0.0/go.mod \(.GoModSum)"' "$WORK/bp.json")" \
  wrongsum/c.go="$(rv_go wrongsum github.com/o/r/badpath 'badpath.P()')" \
  subpkg/go.mod="$(rv_mod subpkg 'github.com/o/r/liba v1.1.0')" subpkg/go.sum="$(cat "$RV/good/go.sum")" \
  subpkg/c.go="$(rv_go subpkg github.com/o/r/liba/nope 'nope.N()')" \
  addpkg/go.mod="$(rv_mod addpkg 'github.com/o/r/liba v1.1.0')" addpkg/go.sum="$(cat "$RV/good/go.sum")" \
  addpkg/c.go="$(rv_go addpkg github.com/o/r/liba/extra 'extra.E()')" >/dev/null
chk "GR22 a lane pinning a mis-cut tag whose hashes its go.sum holds is held with go's own reading" \
  "$(resolve wrongsum)" "0|true|resolve.tag-path-mismatch"
chk_has "GR22 quoting the path the tag declares" "$(cat "$WORK/resolve.log")" \
  "(go: github.com/o/r/badpath@v1.0.0: parsing go.mod: module declares its path as: github.com/o/r/not-badpath but was required as: github.com/o/r/badpath)"
mkdir -p "$WORK/rv-git"
printf '%s\n' '#!/usr/bin/env bash' 'for a; do case $a in ls-remote | fetch) echo "fatal: simulated transport failure" >&2 && exit 128 ;; esac; done' \
  "exec '$(command -v git)' \"\$@\"" >"$WORK/rv-git/git"
chmod +x "$WORK/rv-git/git"
chk "GR22 git failing to fetch this repository's own tag fails the leg rather than holding the lane" \
  "$(resolve good GOMODCACHE="$WORK/gomod-git" PATH="$WORK/rv-git:$PATH")" "1||"
chk_has "GR22 quoting git" "$(cat "$WORK/resolve.log")" \
  "go failed in a way this check cannot read (go: github.com/o/r/liba@v1.1.0: invalid version: git ls-remote -q --end-of-options https://github.com/o/r in "
chk "GR23 a lane importing a package its required sibling never had is held" "$(resolve subpkg)" "0|true|resolve.require-missing"
chk_has "GR23 told to fix the import, not to wait for a tag" "$(cat "$WORK/resolve.log")" \
  "lane subpkg: held back, because it imports github.com/o/r/liba/nope, a package this repository does not have at this commit (c.go:3:8: cannot find module providing package github.com/o/r/liba/nope: import lookup disabled by -mod=readonly). It was removed or renamed, or the import is mistyped: fix the import in subpkg, and this lane publishes from that change."
chk "GR23 a lane importing a package its sibling added after the required version is held" "$(resolve addpkg)" \
  "0|true|resolve.require-missing"
chk_has "GR23 naming the version it requires, and the later repin" "$(cat "$WORK/resolve.log")" \
  "lane addpkg: held back, because it imports github.com/o/r/liba/extra, which github.com/o/r/liba@v1.1.0, the version its go.mod requires, does not provide (c.go:3:8: cannot find module providing package github.com/o/r/liba/extra: import lookup disabled by -mod=readonly). This commit's github.com/o/r/liba has it, so the sibling added it after that version, and it is not tagged yet. Never repin in the commit that adds it"
rv_wrap 'mod edit -json liba/go.mod' "echo 'go: simulated read failure' >&2; exit 1"
chk "GR23 a sibling's go.mod that cannot be read fails the leg" "$(resolve subpkg PATH="$WORK/rv-wrap:$PATH")" "1||"
chk_has "GR23 saying so" "$(cat "$WORK/resolve.log")" \
  "::error::[resolve.unclassified] lane subpkg: the go.mod of the module holding github.com/o/r/liba/nope cannot be read"

# ── A nested lane's API check: refused inside its major rather than tagged ───
# The pinned gorelease is fetched once into its own module cache, which then
# serves the step's install offline; this fixture's modules go direct from its
# .git, so gorelease downloads each lane's base from the lane's own tag.
XEXP=$(grep -hoE 'XEXP_VERSION=v0\.0\.0-[0-9]{14}-[0-9a-f]{12}' "$RELEASE_YAML" "$ROOT"/scripts/*.sh)
chk "GA0 one gorelease pin serves the root and the lanes" "$(grep -c . <<<"$XEXP")" "1"
env GOPATH="$WORK/apigopath" GOBIN= GOMODCACHE="$WORK/apimod" GOCACHE="$WORK/gocache" GOENV=off GOFLAGS= \
  GOTOOLCHAIN=local GOWORK=off go install "golang.org/x/exp/cmd/gorelease@${XEXP#XEXP_VERSION=}" >"$WORK/api-build.log" 2>&1 \
  || fail "GA fixture: gorelease does not build: $(tail -n5 "$WORK/api-build.log")"
AP="$WORK/api"
APIGO=(GOPATH="$WORK/apigopath" GOBIN= GOMODCACHE="$WORK/apimod" GOCACHE="$WORK/gocache" GOENV=off GOFLAGS=
  GOPROXY="file://$WORK/apimod/cache/download" GOSUMDB=off GOPRIVATE=github.com/o/g GONOPROXY= GONOSUMDB=
  GIT_TERMINAL_PROMPT=0 GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0="url.file://$AP/.git.insteadOf" GIT_CONFIG_VALUE_0=https://github.com/o/g)
# The go directive this go satisfies, so the step's toolchain floor downloads nothing.
apgo=$(go env GOVERSION)
apgo=${apgo#go}
ap_mod() { printf 'module github.com/o/g/%s\n\ngo %s' "$1" "$apgo"; }
git init -q -b main "$AP"
commit_in "$AP" "feat: the lanes" go.mod=$'module github.com/o/g\n\ngo '"$apgo" \
  compat/go.mod="$(ap_mod compat)" compat/c.go=$'package compat\n\nfunc A() int { return 1 }' \
  broken/go.mod="$(ap_mod broken)" broken/b.go=$'package broken\n\nfunc A() int { return 1 }\n\nfunc Old() int { return 0 }' \
  fresh/go.mod="$(ap_mod fresh)" fresh/f.go=$'package fresh\n\nfunc F() int { return 1 }' \
  major/go.mod="$(ap_mod major)" major/m.go=$'package major\n\nfunc M() int { return 1 }' \
  tool/go.mod="$(ap_mod tool)" tool/main.go=$'package main\n\nfunc main() {}' >/dev/null
for t in v3.0.0 compat/v1.2.0 compat/v1.10.0 compat/v1.11.0-dev.1 broken/v1.0.0 major/v1.0.0 fresh/v0.1.0-dev.1 tool/v1.0.0; do
  git -C "$AP" tag "$t"
done
# go-nested leaves its ci source checked out, untracked, at the repository root.
mkdir -p "$AP/.cplieger-ci"
: >"$AP/.cplieger-ci/action.yml"
commit_in "$AP" "feat: the changes" compat/c.go=$'package compat\n\nfunc A() int { return 1 }\n\nfunc B() int { return 2 }' \
  broken/b.go=$'package broken\n\nfunc A() int { return 1 }' major/go.mod="$(ap_mod major/v2)" major/m.go='package major' >/dev/null
api_step() { # <lane> <version> -> the exit code of go-nested's API step in the lane's folder; its log in WORK/api.log, its summary in WORK/api-<lane>.md
  local rc=0 rt="$WORK/api-rt-$1"
  mkdir -p "$rt"
  : >"$WORK/api-$1.md"
  (cd "$AP/$1" && env "${APIGO[@]}" CI_TOOLS="$ROOT/scripts" DIR="$1" VERSION="$2" GOWORK=off RUNNER_TEMP="$rt" \
    GITHUB_STEP_SUMMARY="$WORK/api-$1.md" bash -e "$WORK/gn-api.sh") >"$WORK/api.log" 2>&1 || rc=$?
  echo "$rc"
}
chk "GA1 a lane adding an export under a minor passes, against its newest stable tag, the ci source left in place" \
  "$(api_step compat compat/v1.11.0)|$(head -n1 "$WORK/api-compat.md")|$(git -C "$AP" status --porcelain)|$(ls "$AP/.cplieger-ci")" \
  "0|### API compatibility: compat/v1.10.0 -> compat/v1.11.0||action.yml"
chk_has "GA1 saying gorelease accepts it" "$(cat "$WORK/api-compat.md")" \
  "gorelease accepts compat/v1.11.0 as consistent with the exported-surface changes."
chk_has "GA1 from gorelease's own report on the lane" "$(cat "$WORK/api-compat.md")" "B: added"
chk "GA2 a lane removing an export inside its major is refused" "$(api_step broken broken/v1.1.0)" "1"
chk_has "GA2 naming the version" "$(cat "$WORK/api.log")" \
  "::error::gorelease rejected broken/v1.1.0 for these exported-surface changes (report above, and in the run summary)"
chk_has "GA2 with the change in the log" "$(cat "$WORK/api.log")" "Old: removed"
chk_has "GA2 and the run summary" "$(cat "$WORK/api-broken.md")" "gorelease REJECTED broken/v1.1.0 for these changes, and this FAILS the release."
chk "GA2 so its leg tags nothing, and no fail-fast stops a sibling's leg tagging" \
  "$(fact '."gn-after-api-status" | join(",")')|$(fact '."gn-strategy"."fail-fast"')" "|false"
chk "GA3 a lane with no stable tag of its own skips, whatever its siblings and the root carry" "$(api_step fresh fresh/v0.1.0)" "0"
chk_has "GA3 saying so" "$(cat "$WORK/api.log")" \
  "::notice::lane fresh: no previous stable tag - nothing to compare, skipping API check"
chk "GA4 a lane's deliberate major bump skips" "$(api_step major major/v2.0.0)" "0"
chk_has "GA4 naming both tags" "$(cat "$WORK/api.log")" \
  "::notice::major bump major/v1.0.0 -> major/v2.0.0: a break is deliberate here, so a report carries no information and gorelease is skipped"
chk "GA5 a lane whose package is main skips" "$(api_step tool tool/v1.1.0)" "0"
chk_has "GA5 saying so" "$(cat "$WORK/api.log")" \
  "::notice::lane tool: package is main (application, not a consumed module) - skipping API check"
chk "GA6 the check runs in the lane's folder with GOWORK=off, against the stable version on both channels" \
  "$(fact '."gn-api" | "\(.wd)|\(.continue)|\(.DIR)|\(.VERSION)|\(.GOWORK)|\(.CI_TOOLS)"')" \
  "\${{ matrix.dir }}|false|\${{ matrix.dir }}|\${{ steps.lanecliff.outputs.base }}|off|\${{ github.workspace }}/.cplieger-ci/scripts"
chk "GA6 only for a lane it releases and the resolve check did not hold" "$(fact '."gn-api-under"')" \
  "true/true:skips true/false:runs true/none:skips false/true:skips false/false:skips false/none:skips"
chk "GA6 after the verdict and before anything that publishes" \
  "$(fact '."gn-steps" | [index("Read the lane'"'"'s verdict"), index("API compatibility (gorelease)"), index("Check the half'"'"'s npm versions"), index("Generate lane release notes"), index("Tag + GitHub Release (lane)")] | . == sort and all(. != null)')" \
  "true"
chk "GA7 the root and each lane run the one script" \
  "$(grep -c 'bash "$CI_TOOLS/gorelease-check.sh"' "$WORK/go-api.sh")|$(grep -c 'bash "$CI_TOOLS/gorelease-check.sh" "$DIR"' "$WORK/gn-api.sh")" "1|1"
rc=0
(cd "$AP/compat" && env "${APIGO[@]}" VERSION=v1.11.0 RUNNER_TEMP="$WORK" GITHUB_STEP_SUMMARY=/dev/null \
  bash "$ROOT/scripts/gorelease-check.sh" compat) >"$WORK/api.log" 2>&1 || rc=$?
chk "GA8 a lane's version without the lane's prefix is refused" "$rc|$(cat "$WORK/api.log")" \
  "1|::error::lane compat: VERSION v1.11.0 is not a tag of this lane"
chk "GA9 no job moves the ci source after a step running one of its actions, whose post step reloads it" \
  "$(fact '."move-after-local-action" | join(",")')" ""

# ── The dev barrier ──────────────────────────────────────────────────────────
rm -rf "$W"
git clone -q "$O" "$W"
git -C "$W" checkout -q --detach "$R1"
BARRIER_STATE=$(jq -c --arg r "$R1" '{".": {commit: $r, in_range: true, version: ""}, "yamlenv": {commit: "", in_range: false, version: ""}}' <<<'{}')
printf '{"workflow_runs":[{"id":1,"status":"in_progress","created_at":"2026-10-01T11:00:00Z"},{"id":3,"status":"in_progress","created_at":"2026-10-01T12:00:03Z"},{"id":2,"status":"in_progress","created_at":"2026-10-01T13:00:00Z"}]}\n' >"$GH_DIR/runs-busy.json"
printf '{"workflow_runs":[{"id":1,"status":"completed","created_at":"2026-10-01T11:00:00Z"},{"id":3,"status":"completed","created_at":"2026-10-01T12:00:03Z"},{"id":2,"status":"in_progress","created_at":"2026-10-01T13:00:00Z"}]}\n' >"$GH_DIR/runs-idle.json"
# R1 was written at 12:00:00; main took it, and this stable run was created, at 12:00:05.
printf '{"id":7,"created_at":"2026-10-01T12:00:05Z"}\n' >"$GH_DIR/run-7.json"
barrier() { # [state] -> runs the barrier at R1; prints EXIT=n on failure
  : >"$GH_LOG"
  rm -f "$GH_DIR/runs-calls" "$GH_DIR/runs-queries" "$GH_DIR/head-calls" "$GH_DIR/next-id"
  (cd "$W" && STATE="${1:-$BARRIER_STATE}" ROOT_VERSION=v1.1.0 WORKFLOW=release.yaml BARRIER_POLLS="${POLLS:-7}" \
    RENUMBER_POLLS="${RESERVE:-0}" bash "$RS" barrier) >"$WORK/barrier.log" 2>&1 || echo "EXIT=$?"
}
dispatched() { grep -cF 'actions/workflows/release.yaml/dispatches -f ref=dev -f inputs[mode]=renumber --jq' "$GH_LOG" || true; }
export GH_BUSY_CALLS=2
out_b=$(barrier)
chk "B1 the barrier waits for the dev run created before R" "$out_b|$(grep -c '^- waiting for dev release runs' "$WORK/barrier.log")" "|2"
chk "B1 a dev run created after R is not waited for, once two polls agree" "$(cat "$GH_DIR/runs-calls")" "4"
chk_has "B1 a dev run created between R's commit and main's update is waited for" "$(cat "$WORK/barrier.log")" \
  "waiting for dev release runs created before 2026-10-01T12:00:05Z (2)"
mv "$GH_DIR/run-7.json" "$GH_DIR/run-7.saved"
out_b=$(barrier)
mv "$GH_DIR/run-7.saved" "$GH_DIR/run-7.json"
chk "B1 an unreadable run creation time holds the publish" "$out_b|$(grep -c 'actions/workflows' "$GH_LOG" || true)" "EXIT=1|0"
chk "B2 with no dev build past the promoted commit nothing is dispatched" "$(dispatched)" "0"
GH_BUSY_CALLS=9
out_b=$(barrier)
chk "B3 a dev run that never finishes holds the publish" "$out_b" "EXIT=1"
chk_has "B3 and says why" "$(cat "$WORK/barrier.log")" "gave up waiting for dev release runs"

# The barrier waits for the dev run building the promoted commit, which posts
# that build's receipt, so the kind line its last step writes names the build.
[ ! -f "$GH_DIR/statuses-$D1.json" ] || fail "B39 needs v1.1.0-dev.1 at D1 to carry no receipt yet"
printf '#!/usr/bin/env bash\nprintf %s >"%s"\n' "'[{\"context\":\"release/tag/v1.1.0-dev.1\",\"state\":\"success\"}]'" \
  "$GH_DIR/statuses-$D1.json" >"$GH_DIR/on-idle"
chmod 755 "$GH_DIR/on-idle"
kind_before=$(kind_at "$W" "$BARRIER_STATE" docker)
out_b=$(GH_BUSY_CALLS=2 REPO_TYPE=docker IMAGE=o/app barrier)
chk "B39 an image's promoted build unproven when the stable run starts is named once the barrier's wait proves it" \
  "$kind_before|$out_b|$(kind_at "$W" "$BARRIER_STATE" docker)" \
  'Promoted from `dev` at `'"${D1:0:12}"'`||Promoted from `v1.1.0-dev.1`'
rm -f "$GH_DIR/statuses-$D1.json" "$GH_DIR/on-idle"
GH_BUSY_CALLS=0
chk "B31 a promoted commit git cannot read holds the publish" \
  "$(REPO_TYPE=docker IMAGE=o/app failing_git 'rev-parse *^2' 1 barrier)|$(dispatched)|$(git_calls)" "EXIT=1|0|1"
chk_has "B31 and names it" "$(cat "$WORK/barrier.log")" "lane .: cannot read the commit $R1 promoted"
# Every dev run has finished from here on, so a renumber dispatch waits for none.
jq '.workflow_runs[].status = "completed"' "$GH_DIR/runs-idle.json" >"$GH_DIR/runs-idle.new"
mv "$GH_DIR/runs-idle.new" "$GH_DIR/runs-idle.json"

GH_BUSY_CALLS=0
git -C "$O" tag v1.1.0-dev.2 "$D3"
make_hook() { # <conclusion> <tag to create on dev, or ''>: the renumber dispatch creates run 99, which concludes so
  cat >"$GH_DIR/on-dispatch" <<SH
#!/usr/bin/env bash
echo 99 >"$GH_DIR/dispatched-id"
echo '{"status":"completed","conclusion":"$1"}' >"$GH_DIR/run-99.json"
${2:+git -C "$O" tag "$2" "$D3"}
SH
  chmod 755 "$GH_DIR/on-dispatch"
}
make_hook success ""
SIDE=$(git -C "$O" commit-tree "$D3^{tree}" -p "$D3" -m "feat: a side-branch experiment")
git -C "$O" tag v1.3.0-dev.1 "$SIDE"
make_hook success ""
out_b=$(barrier)
chk "B28 a dev tag above the version on a commit dev does not contain releases no hold" "$out_b|$(dispatched)" "EXIT=1|1"
chk_has "B28 the renumber must leave a build on dev" "$(cat "$WORK/barrier.log")" "lane .: renumber run 99 left no dev build above v1.1.0"
git -C "$O" tag -d v1.3.0-dev.1 >/dev/null
git -C "$W" tag -d v1.3.0-dev.1 >/dev/null
make_hook success ""
out_b=$(barrier)
chk "B4 a dev build past T numbered below the version dispatches renumber" "$(dispatched)" "1"
chk "B4 and a renumber that numbers nothing above it holds the publish" "$out_b" "EXIT=1"
chk_has "B4 naming the lane" "$(cat "$WORK/barrier.log")" "lane .: renumber run 99 left no dev build above v1.1.0"
make_hook failure ""
out_b=$(barrier)
chk "B5 a failed renumber run holds the publish" "$out_b|$(dispatched)" "EXIT=1|1"
chk_has "B5 and says so" "$(cat "$WORK/barrier.log")" "renumber run 99 concluded 'failure'"
renumbered_failing() { # <N> -> EXIT=n|renumber dispatches of B6's barrier with tag listing N failing
  local got
  make_hook success v1.2.0-dev.1
  got=$(failing_tag_read "$1" barrier)
  git -C "$O" tag -d v1.2.0-dev.1 >/dev/null 2>&1 || true
  git -C "$W" tag -d v1.2.0-dev.1 >/dev/null 2>&1 || true
  echo "$got|$(dispatched)"
}
# Listings 1 and 2 are the rank and build-past reads before the renumber, 5
# and 6 the build-past and rank reads after it.
chk "B29 one git cannot read for the rank holds it" "$(renumbered_failing 1)" "EXIT=1|0"
chk_has "B29 naming the lane" "$(cat "$WORK/barrier.log")" "cannot read lane .'s dev tags"
chk "B29 as does one for the build past the promoted commit" "$(renumbered_failing 2)" "EXIT=1|0"
chk "B29 and after the renumber, one for the build past it" "$(renumbered_failing 5)" "EXIT=1|1"
chk "B29 or for the rank it left" "$(renumbered_failing 6)" "EXIT=1|1"
chk_has "B29 naming the lane" "$(cat "$WORK/barrier.log")" "cannot read lane .'s dev tags"
renumbered_git_failing() { # <argv glob> <N> -> EXIT=n|renumber dispatches|matching git calls of B6's barrier with call N failing
  local got
  make_hook success v1.2.0-dev.1
  got=$(failing_git "$1" "$2" barrier)
  git -C "$O" tag -d v1.2.0-dev.1 >/dev/null 2>&1 || true
  git -C "$W" tag -d v1.2.0-dev.1 >/dev/null 2>&1 || true
  echo "$got|$(dispatched)|$(git_calls)"
}
# Promoted-commit read 1 is the subpackage rows', 2 the rank check's, 4 the
# one after the renumber.
chk "B33 a promoted commit git cannot read for the subpackage rows holds the publish" "$(renumbered_git_failing 'rev-parse *^2' 1)" "EXIT=1|0|1"
chk_has "B33 and names it" "$(cat "$WORK/barrier.log")" "lane .: cannot read the commit $R1 promoted"
chk "B33 as does one for the rank check" "$(renumbered_git_failing 'rev-parse *^2' 2)" "EXIT=1|0|2"
chk_has "B33 and names it" "$(cat "$WORK/barrier.log")" "lane .: cannot read the commit $R1 promoted"
chk "B33 as does one after the renumber" "$(renumbered_git_failing 'rev-parse *^2' 4)" "EXIT=1|1|4"
chk_has "B33 naming it" "$(cat "$WORK/barrier.log")" "lane .: cannot read the commit $R1 promoted"
# Ancestry reads 1 to 4 are the build-past check's (D1's dev tag, then D3's),
# 5 to 8 its repeat once no dev run is unfinished, 9 to 12 its repeat after the
# renumber, and 13 the rank check of the build the renumber left.
chk "B34 a dev build whose ancestry on dev git cannot tell holds the publish, not read as off dev" \
  "$(renumbered_git_failing 'merge-base --is-ancestor *' 1)" "EXIT=1|0|1"
chk_has "B34 and says git cannot tell" "$(cat "$WORK/barrier.log")" "git cannot tell whether $D1 is an ancestor of refs/remotes/origin/dev"
chk "B34 as does one whose ancestry to the promoted commit git cannot tell" \
  "$(renumbered_git_failing 'merge-base --is-ancestor *' 2)" "EXIT=1|0|2"
chk_has "B34 and says so" "$(cat "$WORK/barrier.log")" "git cannot tell whether $D1 is an ancestor of $D1"
chk "B34 and after the renumber, the rank of the build it left" \
  "$(renumbered_git_failing 'merge-base --is-ancestor *' 13)" "EXIT=1|1|13"
chk_has "B34 saying git cannot tell, not that no build ranks above" "$(cat "$WORK/barrier.log")" \
  "git cannot tell whether $D3 is an ancestor of refs/remotes/origin/dev"
make_hook success v1.2.0-dev.1
out_b=$(barrier)
chk "B6 a renumber that ranks dev above the version releases the hold" "$out_b|$(dispatched)" "|1"
chk "B6 waiting for the new run, not an older dispatch" "$(grep -c '^api repos/o/app/actions/runs/99 ' "$GH_LOG")" "2"
rm -f "$GH_DIR/on-dispatch"
out_b=$(barrier)
chk "B7 once dev ranks above the version nothing is dispatched" "$out_b|$(dispatched)" "|0"
out_b=$(barrier '{".": {"commit": "", "in_range": false, "version": ""}}')
chk "B8 nothing pending in range holds nothing" "$out_b|$(wc -l <"$GH_LOG")" "|0"
cp "$GH_DIR/runs-busy.json" "$GH_DIR/runs-busy.saved"
cp "$GH_DIR/runs-idle.json" "$GH_DIR/runs-idle.saved"
printf '{"workflow_runs":[{"id":4,"status":"queued","created_at":"2026-10-01T12:00:05Z"}]}\n' >"$GH_DIR/runs-busy.json"
printf '{"workflow_runs":[{"id":4,"status":"completed","created_at":"2026-10-01T12:00:05Z"}]}\n' >"$GH_DIR/runs-idle.json"
GH_BUSY_CALLS=1
out_b=$(barrier)
chk "B9 a dev run created in the cutoff's own second is waited for" "$out_b|$(grep -c '^- waiting for dev release runs' "$WORK/barrier.log")" "|1"
jq -n '{workflow_runs: [range(100) | {id: (100 + .), status: "completed", created_at: "2026-10-01T10:00:00Z"}]}' >"$GH_DIR/runs-busy.json"
printf '{"workflow_runs":[{"id":5,"status":"in_progress","created_at":"2026-10-01T11:30:00Z"}]}\n' >"$GH_DIR/runs-busy.json.p2"
out_b=$(barrier)
chk "B10 an unfinished dev run on the second page is waited for" "$out_b|$(grep -c '^- waiting for dev release runs' "$WORK/barrier.log")" "|1"
rm "$GH_DIR/runs-busy.json.p2"
printf '{"workflow_runs":[{"id":5,"status":"in_progress","created_at":"2026-10-01T11:30:00Z"}]}\n' >"$GH_DIR/runs-busy.json.p2"
touch "$GH_DIR/link-unquoted"
out_b=$(barrier)
rm "$GH_DIR/runs-busy.json.p2" "$GH_DIR/link-unquoted"
chk "B10 an unfinished dev run behind an unquoted next link, which gh's pager stops at, is waited for" \
  "$out_b|$(grep -c '^- waiting for dev release runs' "$WORK/barrier.log")" "|1"
printf '{"total_count":1000,"workflow_runs":[]}\n' >"$GH_DIR/runs-busy.json"
out_b=$(barrier)
chk "B10 a status search at GitHub's 1,000-result ceiling holds the publish" "$out_b|$(dispatched)" "EXIT=1|0"
chk_has "B10 naming the ceiling" "$(cat "$WORK/barrier.log")" "runs reach the 1000-result search ceiling without an answer"
printf '{"workflow_runs":[{"id":6,"status":"waiting","created_at":"2026-10-01T11:00:00Z"},{"id":7,"status":"requested","created_at":"2026-10-01T11:00:00Z"},{"id":8,"status":"pending","created_at":"2026-10-01T11:00:00Z"}]}\n' >"$GH_DIR/runs-busy.json"
out_b=$(barrier)
chk_has "B12 waiting, requested and pending dev runs are waited for" "$out_b|$(cat "$WORK/barrier.log")" \
  "waiting for dev release runs created before 2026-10-01T12:00:05Z (3)"
chk "B12 each poll asks for the five unfinished statuses only" \
  "$(sed -n 's/.*runs?branch=dev&status=\([a-z_]*\)&per_page=100&page=1$/\1/p' "$GH_LOG" | sort -u | tr '\n' ' ')" \
  "in_progress pending queued requested waiting "
chk "B12 and never lists every dev run" "$(grep -c 'runs?branch=dev&per_page=100&page=' "$GH_LOG" || true)" "0"
chk "B12 in lifecycle order" \
  "$(sed -n 's/.*runs?branch=dev&status=\([a-z_]*\)&per_page=100&page=1$/\1/p' "$GH_LOG" | head -5 | tr '\n' ' ')" \
  "requested pending waiting queued in_progress "
# Each status is its own read, so a live run can change status between two
# reads of one poll: forward from pending to queued, or back into waiting.
seq_barrier() { # <"<from query> <status>" ...> -> runs the barrier with run 9 in each status from that query on
  local kv
  : >"$GH_DIR/runs-seq"
  for kv in "$@"; do
    printf '{"workflow_runs":[{"id":9,"status":"%s","created_at":"2026-10-01T11:00:00Z"}]}\n' "${kv#* }" >"$GH_DIR/runs-${kv%% *}.json"
    echo "${kv%% *} $GH_DIR/runs-${kv%% *}.json" >>"$GH_DIR/runs-seq"
  done
  barrier
  rm -f "$GH_DIR/runs-seq" "$GH_DIR"/runs-[0-9]*.json
}
out_b=$(seq_barrier "1 pending" "2 queued" "11 completed")
chk "B13 a run that leaves pending for queued mid-poll is still waited for" \
  "$out_b|$(grep -c '^- waiting for dev release runs created before 2026-10-01T12:00:05Z (1)$' "$WORK/barrier.log")" "|2"
out_b=$(seq_barrier "1 in_progress" "5 waiting" "11 completed")
chk "B13 a run that moves back into waiting after its status was read is met on the next poll" \
  "$out_b|$(grep -c '^- waiting for dev release runs created before 2026-10-01T12:00:05Z (1)$' "$WORK/barrier.log")" "|1"
chk "B13 and the hold ends only after two polls read zero" "$(cat "$GH_DIR/runs-calls")" "4"
mv "$GH_DIR/runs-busy.saved" "$GH_DIR/runs-busy.json"
mv "$GH_DIR/runs-idle.saved" "$GH_DIR/runs-idle.json"
GH_BUSY_CALLS=0

# An image or TS root's dev tag claims its version before the run's writes, so
# only the release/tag receipt written after them shows a published build.
DT=$(git -C "$O" rev-list -n1 v1.2.0-dev.1)
[ ! -f "$GH_DIR/statuses-$DT.json" ] || fail "B36 needs the commit of v1.2.0-dev.1 to carry no status yet"
make_hook success ""
out_b=$(REPO_TYPE=docker IMAGE=o/app barrier)
chk "B36 an image's dev tag above the version with no receipt, a claim never proven published, is no build to renumber" \
  "$out_b|$(dispatched)" "|0"
chk_has "B36 so dev holds no build past the promoted commit" "$(cat "$WORK/barrier.log")" "lane .: dev holds no build past the promoted commit"
echo '[{"context":"release/tag/v1.2.0-dev.1","state":"success"}]' >"$GH_DIR/statuses-$DT.json"
rm -f "$GH_DIR/on-dispatch"
out_b=$(REPO_TYPE=docker IMAGE=o/app barrier)
chk "B36 the same tag with its receipt releases the hold" "$out_b|$(dispatched)" "|0"
# A TS root's dev channel is npm: a git tag alone does not rank dev above.
printf '{"name":"@o/app"}\n' >"$W/package.json"
make_hook success ""
out_b=$(REPO_TYPE=ts barrier)
chk "B11 a git-only dev tag above the version does not release a TS hold" "$out_b|$(dispatched)" "EXIT=1|1"
chk_has "B11 the renumber must leave a published build" "$(cat "$WORK/barrier.log")" "lane .: renumber run 99 left no dev build above v1.1.0"
chk "B11 after npm's 1200 s scan bound before and after the renumber" \
  "$(grep -c '^- npm @o/app@1.2.0-dev.1: absent after 24 attempt(s) and 1200s of waiting$' "$WORK/barrier.log")" "2"
echo "https://registry.npmjs.org/@o/app/1.2.0-dev.1" >>"$CURL_DIR/ok"
rm -f "$GH_DIR/on-dispatch"
out_b=$(REPO_TYPE=ts barrier)
chk "B11 the same tag once npm serves it releases the hold" "$out_b|$(dispatched)" "|0"
rm "$GH_DIR/statuses-$DT.json"
out_b=$(REPO_TYPE=ts barrier)
chk "B36 as does a TS root's tag npm serves, until its receipt is gone" "$out_b|$(dispatched)" "|0"
chk_has "B36 which is no build past the promoted commit" "$(cat "$WORK/barrier.log")" "lane .: dev holds no build past the promoted commit"
rm -f "$GH_DIR/on-dispatch" "$W/package.json"

# One read budget covers every wait: what the dev runs spent, the renumber run's wait cannot.
git -C "$O" tag -d v1.2.0-dev.1 >/dev/null
git -C "$W" tag -d v1.2.0-dev.1 >/dev/null
GH_BUSY_CALLS=2
out_b=$(barrier)
chk "B14 a renumber dispatch that names no run holds the publish" "$out_b|$(dispatched)" "EXIT=1|1"
chk_has "B14 and says so" "$(cat "$WORK/barrier.log")" \
  "the renumber dispatch named no run (''), so the stable publish stays held"
make_hook success ""
echo '{"status":"in_progress","conclusion":null}' >"$GH_DIR/run-99.json"
sed -i '/run-99.json/d' "$GH_DIR/on-dispatch"
out_b=$(barrier)
rm -f "$GH_DIR/on-dispatch"
chk "B14 a renumber run that never finishes holds the publish" "$out_b|$(dispatched)" "EXIT=1|1"
chk_has "B14 and says what it waited for" "$(cat "$WORK/barrier.log")" "gave up waiting for renumber run 99"
chk "B14 the wait gets only the reads the dev-run waits left" \
  "$(cat "$GH_DIR/runs-calls")|$(grep -c '^api repos/o/app/actions/runs/99 ' "$GH_LOG")" "6|1"
# The dev-run wait stops short of the reads reserved for the renumber run.
GH_BUSY_CALLS=9
out_b=$(POLLS=8 RESERVE=3 barrier)
chk "B16 a dev-run wait gives up with the renumber reserve unspent" "$out_b|$(cat "$GH_DIR/runs-calls")|$(dispatched)" "EXIT=1|5|0"
chk_has "B16 naming the dev runs" "$(cat "$WORK/barrier.log")" "gave up waiting for dev release runs"
GH_BUSY_CALLS=3
make_hook success v1.2.0-dev.1
out_b=$(POLLS=10 RESERVE=3 barrier)
chk "B17 dev-run waits that spend their whole share leave the renumber its reserve" \
  "$out_b|$(cat "$GH_DIR/runs-calls")|$(dispatched)" "|7|1"
rm -f "$GH_DIR/on-dispatch"
git -C "$O" tag -d v1.2.0-dev.1 >/dev/null
git -C "$W" tag -d v1.2.0-dev.1 >/dev/null
GH_BUSY_CALLS=0

# Dev's push runs and the renumber run share one concurrency group, where a
# newly queued run cancels the pending one.
cp "$GH_DIR/runs-busy.json" "$GH_DIR/runs-busy.saved"
printf '{"workflow_runs":[{"id":2,"status":"in_progress","created_at":"2026-10-01T13:00:00Z"}]}\n' >"$GH_DIR/runs-busy.json"
GH_BUSY_CALLS=3
make_hook success v1.2.0-dev.1
out_b=$(POLLS=8 barrier)
chk "B22 a renumber dispatch first waits for the dev run created after R" \
  "$out_b|$(dispatched)|$(cat "$GH_DIR/runs-calls")" "|1|5"
chk_has "B22 naming why" "$(cat "$WORK/barrier.log")" \
  "waiting for every dev release run, before the renumber run joins their concurrency group (1)"
chk "B22 and dispatches only after every poll" \
  "$(awk '/status=requested/ { n++ } /dispatches -f ref=dev -f inputs\[mode\]=renumber / { print n; exit }' "$GH_LOG")" "5"
git -C "$O" tag -d v1.2.0-dev.1 >/dev/null
git -C "$W" tag -d v1.2.0-dev.1 >/dev/null
rm -f "$GH_DIR/on-dispatch"
cat >"$GH_DIR/on-idle" <<SH
#!/usr/bin/env bash
git -C "$O" tag v1.2.0-dev.1 "$D3"
SH
chmod 755 "$GH_DIR/on-idle"
out_b=$(POLLS=8 barrier)
chk "B22 a dev run that finished meanwhile ranking dev above the version leaves nothing to dispatch" \
  "$out_b|$(dispatched)|$(cat "$GH_DIR/runs-calls")" "|0|5"
git -C "$O" tag -d v1.2.0-dev.1 >/dev/null
git -C "$W" tag -d v1.2.0-dev.1 >/dev/null
GH_BUSY_CALLS=9
out_b=$(POLLS=8 RESERVE=3 barrier)
chk "B22 that wait stops short of the renumber reserve" "$out_b|$(cat "$GH_DIR/runs-calls")|$(dispatched)" "EXIT=1|5|0"
chk_has "B22 naming it" "$(cat "$WORK/barrier.log")" \
  "gave up waiting for every dev release run, before the renumber run joins their concurrency group"
mv "$GH_DIR/runs-busy.saved" "$GH_DIR/runs-busy.json"
GH_BUSY_CALLS=0

# A renumber run builds nothing and a push run can fail, so every pass that
# releases the hold needs a release run of dev's head that succeeded; a dev tag
# at the head or a dispatched renumber run is no proof of one.
DEVH=$(git -C "$O" commit-tree "$D3^{tree}" -p "$D3" -m "docs: dev's newest change")
git -C "$O" update-ref refs/heads/dev "$DEVH"
rebuilt() { grep -cF 'actions/workflows/release.yaml/dispatches -f ref=dev --jq' "$GH_LOG" || true; }
head_asked() { grep -c "runs?branch=dev&head_sha=$DEVH&per_page=100&page=1$" "$GH_LOG" || true; }
head_runs() { # <"id status conclusion event created_at" ...>; conclusion "null" while unfinished
  printf '%s\n' "$@" | jq -Rn '{workflow_runs: [inputs | split(" ") | {id: (.[0] | tonumber), status: .[1],
    conclusion: (if .[2] == "null" then null else .[2] end), event: .[3], created_at: .[4]}]}' >"$GH_DIR/head-runs.json"
}
untag() { git -C "$O" tag -d "$1" >/dev/null && git -C "$W" tag -d "$1" >/dev/null; }
# A normal dev dispatch creates run 51, then 52 and so on, at dev's head as it stands.
rebuild_run() { # <conclusion> -> the hook lines that create the next run, concluding so
  cat <<SH
id=\$(cat "$GH_DIR/next-id" 2>/dev/null || echo 51)
echo \$((id + 1)) >"$GH_DIR/next-id"
echo "\$id" >"$GH_DIR/dispatched-id"
printf '{"status":"completed","conclusion":"%s","head_sha":"%s"}\n' "$1" "\$(git -C "$O" rev-parse refs/heads/dev)" >"$GH_DIR/run-\$id.json"
SH
}
make_rebuild() { # <conclusion> [tag to create on dev's head]: a normal dev dispatch adds a run that concludes so
  {
    echo '#!/usr/bin/env bash'
    rebuild_run "$1"
    echo "${2:+git -C "$O" tag "$2" "$DEVH"}"
  } >"$GH_DIR/on-rebuild"
  chmod 755 "$GH_DIR/on-rebuild"
}
make_rebuild success
POLLS=12
CANCELLED="61 completed cancelled push 2026-10-01T12:01:00Z"
RENUMBER="99 completed success workflow_dispatch 2026-10-01T12:05:00Z"
make_hook success v1.2.0-dev.1
head_runs "$CANCELLED" "$RENUMBER"
out_b=$(barrier)
chk "B23 a dev head whose own run the renumber run cancelled gets a dev release dispatched" \
  "$out_b|$(dispatched)|$(rebuilt)" "|1|1"
chk "B23 asking about dev's head" "$(head_asked)" "1"
chk_has "B23 and says so" "$(cat "$WORK/barrier.log")" \
  "dev's head $DEVH has no push release run that succeeded or is still running, so a dev release of it was dispatched"
chk_has "B23 naming the renumber run it dispatched" "$(cat "$WORK/barrier.log")" "dispatched the renumber run 99"
chk_has "B23 naming the dev release run it dispatched" "$(cat "$WORK/barrier.log")" "dispatched the dev release run 51"
for b23 in "completed success push 2026-10-01T12:02:00Z 0" \
  "completed success workflow_dispatch 2026-10-01T11:00:00Z 1" "completed failure push 2026-10-01T12:02:00Z 1" \
  "completed success workflow_dispatch 2026-10-01T12:03:00Z 1" "completed success workflow_dispatch 2026-10-01T12:00:05Z 1"; do
  untag v1.2.0-dev.1
  make_hook success v1.2.0-dev.1
  head_runs "$CANCELLED" "62 ${b23% *}" "$RENUMBER"
  out_b=$(barrier)
  chk "B23 a head whose other run is ${b23% *}: dev releases dispatched" "$out_b|$(dispatched)|$(rebuilt)" "|1|${b23##* }"
done
untag v1.2.0-dev.1
make_hook success v1.2.0-dev.1
head_runs "$CANCELLED" "62 in_progress null push 2026-10-01T12:02:00Z" "$RENUMBER"
out_b=$(barrier)
chk "B23 a head whose push run never finishes holds the publish and gets no dev release beside it" \
  "$out_b|$(dispatched)|$(rebuilt)" "EXIT=1|1|0"
chk_has "B23 naming the run it waited for" "$(cat "$WORK/barrier.log")" \
  "gave up waiting for the push release run of dev's head $DEVH"
untag v1.2.0-dev.1
make_hook success v1.2.0-dev.1
head_runs "60 completed failure push 2026-10-01T11:30:00Z" "$CANCELLED" "$RENUMBER"
out_b=$(barrier)
chk "B23 an earlier failed run of the head is no build of it" "$out_b|$(dispatched)|$(rebuilt)" "|1|1"
untag v1.2.0-dev.1
make_hook success v1.2.0-dev.1
git -C "$O" tag yamlenv/v1.1.0-dev.7 "$DEVH"
head_runs "$CANCELLED" "63 completed failure push 2026-10-01T12:02:00Z" "$RENUMBER"
out_b=$(barrier)
untag yamlenv/v1.1.0-dev.7
chk "B23 a head carrying a lane's dev tag beside a failed root run gets a dev release dispatched" \
  "$out_b|$(dispatched)|$(rebuilt)|$(head_asked)" "|1|1|1"
untag v1.2.0-dev.1
make_hook success v1.2.0-dev.1
git -C "$O" tag v1.1.0-dev.7 "$DEVH"
head_runs "$CANCELLED" "64 completed success push 2026-10-01T12:02:00Z" "$RENUMBER"
out_b=$(barrier)
untag v1.1.0-dev.7
chk "B23 a head whose push run succeeded needs no dispatch, tagged or not" "$out_b|$(dispatched)|$(rebuilt)|$(head_asked)" "|1|0|1"
untag v1.2.0-dev.1
make_hook success v1.2.0-dev.1
head_runs "$CANCELLED" "$RENUMBER"
printf '{"workflow_runs":[{"id":65,"status":"completed","conclusion":"success","event":"push","created_at":"2026-10-01T12:02:00Z"}]}\n' >"$GH_DIR/head-runs.json.p2"
touch "$GH_DIR/link-unquoted"
out_b=$(barrier)
rm "$GH_DIR/head-runs.json.p2" "$GH_DIR/link-unquoted"
chk "B23 a head whose successful push run is behind an unquoted next link needs no dispatch" \
  "$out_b|$(dispatched)|$(rebuilt)|$(head_asked)" "|1|0|1"
untag v1.2.0-dev.1
make_hook success v1.2.0-dev.1
printf '{"total_count":1000,"workflow_runs":[]}\n' >"$GH_DIR/head-runs.json"
out_b=$(barrier)
chk "B23 a head's run search at GitHub's 1,000-result ceiling holds the publish" "$out_b|$(rebuilt)" "EXIT=1|0"
chk_has "B23 naming the ceiling" "$(cat "$WORK/barrier.log")" "runs reach the 1000-result search ceiling without an answer"
head_runs "$CANCELLED" "$RENUMBER"
untag v1.2.0-dev.1
make_hook success v1.2.0-dev.1
touch "$GH_DIR/fail-head-runs"
out_b=$(barrier)
rm "$GH_DIR/fail-head-runs"
chk "B23 runs that cannot be listed hold the publish" "$out_b|$(rebuilt)" "EXIT=1|0"
chk_has "B23 naming the head and the remedy" "$(cat "$WORK/barrier.log")" "could not list the dev release runs of $DEVH. Rerun this run."
rm -f "$GH_DIR/on-dispatch"
out_b=$(barrier)
chk "B23 the rerun, dev already ranking above, still dispatches the head's dev release" \
  "$out_b|$(dispatched)|$(rebuilt)|$(head_asked)" "|0|1|1"
chk_has "B23 the rerun releases the hold on the renumbered rank" "$(cat "$WORK/barrier.log")" "lane .: dev already ranks above v1.1.0"
rm "$GH_DIR/head-runs.json"
out_b=$(barrier)
chk "B23 a rerun whose head has its own finished run dispatches nothing" "$out_b|$(dispatched)|$(rebuilt)|$(head_asked)" "|0|0|1"
untag v1.2.0-dev.1
make_rebuild failure
head_runs "$CANCELLED" "$RENUMBER"
rm -f "$GH_DIR/on-dispatch"
git -C "$O" tag v1.2.0-dev.1 "$D3"
out_b=$(barrier)
untag v1.2.0-dev.1
chk "B23 a dispatched dev release of the head that fails holds the publish" "$out_b|$(dispatched)|$(rebuilt)" "EXIT=1|0|1"
chk_has "B23 naming that run" "$(cat "$WORK/barrier.log")" "of dev's head $DEVH concluded 'failure', so the stable publish stays held"

# An unproven image claim at dev's head whose push run failed is no build to
# renumber: the dev release the barrier dispatches for the head finishes it.
git -C "$O" tag v1.2.0-dev.1 "$DEVH"
head_runs "65 completed failure push 2026-10-01T12:02:00Z"
make_hook success ""
{
  echo '#!/usr/bin/env bash'
  rebuild_run success
  echo "echo '[{\"context\":\"release/tag/v1.2.0-dev.1\",\"state\":\"success\"}]' >\"$GH_DIR/statuses-$DEVH.json\""
} >"$GH_DIR/on-rebuild"
out_b=$(REPO_TYPE=docker IMAGE=o/app barrier)
chk "B37 an unproven claim at dev's head past the promoted commit gets a dev release dispatched, not a renumber" \
  "$out_b|$(dispatched)|$(rebuilt)" "|0|1"
chk_has "B37 first finding no build to renumber" "$(cat "$WORK/barrier.log")" "lane .: dev holds no build past the promoted commit"
chk_has "B37 then the finished claim ranking dev above" "$(cat "$WORK/barrier.log")" "lane .: dev already ranks above v1.1.0"
rm -f "$GH_DIR/statuses-$DEVH.json" "$GH_DIR/on-dispatch"
untag v1.2.0-dev.1
make_rebuild failure
head_runs "$CANCELLED" "$RENUMBER"

# The dispatch answers with its own run, and another dispatch of the workflow
# (a renumber, a manual run) can replace it in dev's concurrency group.
{
  echo '#!/usr/bin/env bash'
  rebuild_run cancelled
  printf '%s\n' "printf '{\"status\":\"completed\",\"conclusion\":\"success\",\"head_sha\":\"%s\"}\n' $DEVH >\"$GH_DIR/run-\$((id + 1)).json\"" \
    "echo \$((id + 2)) >\"$GH_DIR/next-id\""
} >"$GH_DIR/on-rebuild"
chmod 755 "$GH_DIR/on-rebuild"
git -C "$O" tag v1.2.0-dev.1 "$D3"
out_b=$(barrier)
untag v1.2.0-dev.1
chk "B27 a dev release replaced by a later dispatch that succeeds holds the publish" \
  "$out_b|$(dispatched)|$(($(rebuilt) > 1))" "EXIT=1|0|1"
chk_has "B27 dispatching the head's dev release again" "$(cat "$WORK/barrier.log")" \
  "dev release run 51 was cancelled; settling dev's head again"
chk_has "B27 until the reads run out" "$(cat "$WORK/barrier.log")" "gave up waiting for dev release run"
chk "B27 never reading the other dispatch's run" "$(grep -c '^api repos/o/app/actions/runs/52 ' "$GH_LOG" || true)" "0"
{
  echo '#!/usr/bin/env bash'
  echo "c=success; if [ -f \"$GH_DIR/cancel-once\" ]; then rm \"$GH_DIR/cancel-once\"; c=cancelled; fi"
  rebuild_run '$c'
} >"$GH_DIR/on-rebuild"
chmod 755 "$GH_DIR/on-rebuild"
touch "$GH_DIR/cancel-once"
git -C "$O" tag v1.2.0-dev.1 "$D3"
out_b=$(barrier)
untag v1.2.0-dev.1
chk "B27 a cancelled dev release is dispatched again, and its success releases the hold" "$out_b|$(dispatched)|$(rebuilt)" "|0|2"
chk_has "B27 after the cancelled run" "$(cat "$WORK/barrier.log")" "dev release run 51 was cancelled; settling dev's head again"
NEWH=$(git -C "$O" commit-tree "$DEVH^{tree}" -p "$DEVH" -m "fix: a newer dev change")
{
  echo '#!/usr/bin/env bash'
  rebuild_run cancelled
  echo "git -C \"$O\" update-ref refs/heads/dev $NEWH"
  printf '%s\n' "echo '{\"workflow_runs\":[{\"id\":70,\"status\":\"completed\",\"conclusion\":\"success\",\"event\":\"push\",\"created_at\":\"2026-10-01T12:20:00Z\"}]}' >\"$GH_DIR/head-runs.json\""
} >"$GH_DIR/on-rebuild"
chmod 755 "$GH_DIR/on-rebuild"
git -C "$O" tag v1.2.0-dev.1 "$D3"
out_b=$(barrier)
untag v1.2.0-dev.1
git -C "$O" update-ref refs/heads/dev "$DEVH"
head_runs "$CANCELLED" "$RENUMBER"
chk "B27 a dev release cancelled by a newer dev push settles on that push's run" "$out_b|$(dispatched)|$(rebuilt)" "|0|1"
chk "B27 asking about the new head" "$(grep -c "runs?branch=dev&head_sha=$NEWH&per_page=100&page=1$" "$GH_LOG" || true)" "2"
{
  echo '#!/usr/bin/env bash'
  echo "git -C \"$O\" update-ref refs/heads/dev $NEWH"
  rebuild_run success
} >"$GH_DIR/on-rebuild"
chmod 755 "$GH_DIR/on-rebuild"
git -C "$O" tag v1.2.0-dev.1 "$D3"
out_b=$(barrier)
untag v1.2.0-dev.1
git -C "$O" update-ref refs/heads/dev "$DEVH"
chk "B27 a dev release that built a head newer than the one fetched settles the head it built" \
  "$out_b|$(dispatched)|$(rebuilt)" "|0|1"
# A push run of dev's head created after the cutoff is not waited for by the
# cutoff poll, and no dev tag shows its build yet: the hold waits for it, then
# ranks dev again.
untag v1.1.0-dev.2
b26() { # <later conclusion> -> runs the barrier with dev's head push run unfinished for two reads, then so
  head_runs "62 in_progress null push 2026-10-01T12:02:00Z"
  head_runs "62 completed $1 push 2026-10-01T12:02:00Z"
  mv "$GH_DIR/head-runs.json" "$GH_DIR/head-runs-later.json"
  head_runs "62 in_progress null push 2026-10-01T12:02:00Z"
  HEAD_BUSY_CALLS=2 barrier
  rm -f "$GH_DIR/head-runs-later.json" "$GH_DIR/head-runs.json" "$GH_DIR/on-head-later"
}
make_rebuild success v1.2.0-dev.1
out_b=$(b26 failure)
chk_has "B26 the fixture's dev holds no build past the promoted commit" "$(cat "$WORK/barrier.log")" \
  "lane .: dev holds no build past the promoted commit"
chk "B26 a head push run that fails after the cutoff gets a dev release, waited for" "$out_b|$(dispatched)|$(rebuilt)" "|0|1"
chk_has "B26 having waited for the push run" "$(cat "$WORK/barrier.log")" \
  "waiting for the push release run of dev's head $DEVH (1)"
chk_has "B26 and ranked dev again on the build it made" "$(cat "$WORK/barrier.log")" "lane .: dev already ranks above v1.1.0"
untag v1.2.0-dev.1
make_rebuild failure
out_b=$(b26 failure)
chk "B26 one whose dev release fails too holds the publish" "$out_b|$(dispatched)|$(rebuilt)" "EXIT=1|0|1"
chk_has "B26 naming that run" "$(cat "$WORK/barrier.log")" \
  "dev release run 51 of dev's head $DEVH concluded 'failure', so the stable publish stays held"
rm "$GH_DIR/on-rebuild"
out_b=$(b26 success)
chk "B26 a head push run that succeeds after the wait releases the hold" "$out_b|$(dispatched)|$(rebuilt)" "|0|0"
chk_has "B26 after waiting for it" "$(cat "$WORK/barrier.log")" "waiting for the push release run of dev's head $DEVH (1)"
cat >"$GH_DIR/on-head-later" <<SH
#!/usr/bin/env bash
git -C "$O" tag v1.1.0-dev.3 "$DEVH"
SH
chmod 755 "$GH_DIR/on-head-later"
make_hook success v1.2.0-dev.1
out_b=$(b26 success)
untag v1.1.0-dev.3
untag v1.2.0-dev.1
chk "B26 one whose build ranks below the version holds the publish behind a renumber" "$out_b|$(dispatched)|$(rebuilt)" "|1|0"
chk_has "B26 naming the rank" "$(cat "$WORK/barrier.log")" \
  "lane .: dev holds a build past the promoted commit numbered below v1.1.0"
rm -f "$GH_DIR/on-dispatch"
git -C "$O" tag v1.1.0-dev.2 "$D3"
unset POLLS
git -C "$O" update-ref refs/heads/dev "$D3"
# A dev push queued behind the renumber run cancels it, and its own build
# ranks dev above the version.
make_hook cancelled v1.2.0-dev.1
out_b=$(POLLS=9 barrier)
chk "B24 a renumber run cancelled by a newer dev run that ranks dev above releases the hold" "$out_b|$(dispatched)" "|1"
chk "B24 after waiting for every dev run" \
  "$(grep -c '^- waiting for every dev release run, as renumber run 99 was cancelled' "$WORK/barrier.log" || true)|$(cat "$GH_DIR/runs-calls")" "0|6"
git -C "$O" tag -d v1.2.0-dev.1 >/dev/null
git -C "$W" tag -d v1.2.0-dev.1 >/dev/null
make_hook cancelled ""
out_b=$(POLLS=9 barrier)
chk "B24 one that leaves dev below the version holds the publish" "$out_b|$(dispatched)" "EXIT=1|1"
chk_has "B24 naming the lane" "$(cat "$WORK/barrier.log")" "lane .: renumber run 99 left no dev build above v1.1.0"
rm -f "$GH_DIR/on-dispatch"
git -C "$O" tag v1.2.0-dev.1 "$D3"
polls=$(grep -o 'BARRIER_POLLS:-[0-9]*' "$RS" | sort -u | cut -d- -f2)
poll_s=$(grep -o 'POLL_SECONDS:-[0-9]*' "$RS" | sort -u | cut -d- -f2)
reserve=$(grep -o 'RENUMBER_POLLS:-[0-9]*' "$RS" | sort -u | cut -d- -f2)
deadline=$(grep -o 'BARRIER_SECONDS:-[0-9]*' "$RS" | sort -u | cut -d- -f2)
npm_scan=$(grep -o 'NPM_SCAN_SECONDS:-[0-9]*' "$ROOT/scripts/retry.sh" | sort -u | cut -d- -f2)
[ -n "$npm_scan" ] || fail "B15 retry.sh sets no NPM_SCAN_SECONDS default"
kill_after=$(grep -o 'timeout --kill-after=[0-9]* "$BARRIER_SECONDS"' "$RS" | sed 's/.*=\([0-9]*\) .*/\1/') \
  || fail "B15 the barrier does not run under its deadline"
chk "B15 the barrier's deadline, its kill grace and 5 min of setup fit its job timeout" \
  "$deadline|$kill_after|$(($(fact '."barrier-timeout"') * 60 >= deadline + kill_after + 300))" "11100|10|1"
chk "B15 and the deadline covers the read budget's sleeps and an npm wait on each side of the renumber" \
  "$polls|$poll_s|$npm_scan|$((deadline >= polls * poll_s + 2 * npm_scan))" "240|30|1200|1"
npm_fit=""
for t in $(fact '."npm-wait-timeouts"'); do npm_fit="${npm_fit}$((t * 60 >= npm_scan + 300))"; done
chk "B15 verify-publish, renumber-npm and repair each fit npm's scan bound and 5 min of setup" "$npm_fit" "111"
chk "B15 the renumber reserve outlasts the three chained renumber jobs' timeouts plus 5 min of queueing each" \
  "$reserve|$((reserve * poll_s >= $(fact '."renumber-timeout"') * 60 + 900))" "120|1"
chk "B15 and leaves the dev-run wait an hour of reads" "$(((polls - reserve) * poll_s >= 3600))" "1"
# A status read that never answers spends no read, so only the deadline ends it.
touch "$GH_DIR/hang-runs"
t0=$(date +%s)
out_b=$(BARRIER_SECONDS=2 barrier)
t1=$(date +%s)
rm "$GH_DIR/hang-runs"
chk "B18 a wedged status read holds the publish at the barrier's own deadline" "$out_b|$(((t1 - t0) < 30))" "EXIT=1|1"
chk_has "B18 with the barrier's reason" "$(cat "$WORK/barrier.log")" \
  "gave up waiting, because the barrier passed its 2 s deadline. The stable publish stays held."
chk "B18 and dispatches nothing" "$(dispatched)" "0"
# The deadline's exit status is the runner's timeout(1); name which one ran.
echo "info: B18 ran under $(timeout --version 2>&1 | head -1)"

# ── Renumber ─────────────────────────────────────────────────────────────────
git -C "$O" tag -d v1.2.0-dev.1 >/dev/null
rm -rf "$W"
git clone -q "$O" "$W"
git -C "$W" checkout -q --detach origin/dev
renumber() { # <repo type> <dev version> [channel]
  : >"$GH_LOG"
  : >"$DOCKER_LOG"
  (cd "$W" && CHANNEL="${3:-dev}" LANE_KEY=. DEV_VERSION="$2" REPO_TYPE="$1" IMAGE=o/app bash "$RS" renumber) \
    >"$WORK/renumber.log" 2>&1 || echo "EXIT=$?"
}
chk "U1 a missing dev build is refused, never built" "$(renumber docker v1.2.0-dev.1)" "EXIT=1"
chk_has "U1 and says so" "$(cat "$WORK/renumber.log")" "renumber re-tags an existing build but never builds one"
chk "U1 with no docker call and no tag" "$(wc -l <"$DOCKER_LOG")|$(grep -c 'git/refs' "$GH_LOG" || true)" "0|0"
DIGEST="sha256:$(printf 'b%.0s' $(seq 64))"
echo "$DIGEST" >"$CURL_DIR/manifest-sha-$D3"
chk "U2 an existing dev build is re-tagged" "$(renumber docker v1.2.0-dev.1)" ""
chk "U2 by digest under the new pre-release" "$(cat "$DOCKER_LOG")" \
  "buildx imagetools create --metadata-file $(sed -n 's/.*--metadata-file \([^ ]*\).*/\1/p' "$DOCKER_LOG") -t ghcr.io/o/app:v1.2.0-dev.1 ghcr.io/o/app@$DIGEST"
chk "U2 the git tag lands on the built commit" "$(grep -c "^api repos/o/app/git/refs -f ref=refs/tags/v1.2.0-dev.1 -f sha=$D3$" "$GH_LOG")" "1"
chk "U2 with its dev tag receipt" "$(grep -c "statuses/$D3 -f state=success -f context=release/tag/v1.2.0-dev.1 " "$GH_LOG")" "1"
# The git tag claims the version, so it precedes every write under it: an
# image re-tagged before a failed create would be a version no tag records.
touch "$GH_DIR/fail-ref"
out_u=$(renumber docker v1.2.0-dev.1)
rm "$GH_DIR/fail-ref"
chk "U43 a renumber whose tag create fails re-tags no image" "$out_u|$(wc -l <"$DOCKER_LOG")" "EXIT=1|0"
chk_has "U43 and says why" "$(cat "$WORK/renumber.log")" "tag v1.2.0-dev.1 is not at $D3, so the build is not renumbered"
touch "$GH_DIR/fail-post"
out_u=$(renumber docker v1.2.0-dev.1)
rm "$GH_DIR/fail-post"
# The receipt proves the re-tag, so it follows it, and a failed one leaves the
# claim in place for compute.sh to resume.
chk "U43 a renumber whose receipt fails re-tagged the build first and deletes no tag" \
  "$out_u|$(wc -l <"$DOCKER_LOG")|$(grep -c '^api -X DELETE ' "$GH_LOG" || true)" "EXIT=1|1|0"
chk "U43 the receipt is its last call" "$(tail -n1 "$GH_LOG")" \
  "api -X POST repos/o/app/statuses/$D3 -f state=success -f context=release/tag/v1.2.0-dev.1 -f description=created by the dev renumber run -f target_url=https://gh/o/app/actions/runs/7"
# A renumber that claimed its version and died before the re-tag is
# completed by the next renumber, whose computation resumes the version.
git -C "$W" tag v1.2.0-dev.1 "$D3"
echo "$D3" >"$GH_DIR/tag-v1.2.0-dev.1"
out_u=$(renumber docker v1.2.0-dev.1)
chk "U44 a rerun of a claimed renumber re-tags the build" "$out_u|$(sed 's/--metadata-file [^ ]* //' "$DOCKER_LOG")" \
  "|buildx imagetools create -t ghcr.io/o/app:v1.2.0-dev.1 ghcr.io/o/app@$DIGEST"
chk "U44 reusing the tag and recording its receipt" \
  "$(grep -c '^api repos/o/app/git/refs ' "$GH_LOG" || true)|$(grep -c "statuses/$D3 -f state=success -f context=release/tag/v1.2.0-dev.1 " "$GH_LOG")" "0|1"
git -C "$W" tag -d v1.2.0-dev.1 >/dev/null
rm "$GH_DIR/tag-v1.2.0-dev.1"
# A build whose only dev tag is the version is a dev release run's own claim:
# renumber would prove an image nobody signed, so it refuses.
U_HEAD=$(git -C "$W" rev-parse HEAD)
UC=$(git -C "$W" commit-tree "$U_HEAD^{tree}" -p "$U_HEAD" -m "fix: a claim whose run failed")
git -C "$W" checkout -q --detach "$UC"
git -C "$W" tag v1.3.0-dev.1 "$UC"
echo "$UC" >"$GH_DIR/tag-v1.3.0-dev.1"
echo "$DIGEST" >"$CURL_DIR/manifest-sha-$UC"
[ "$(git -C "$W" tag --points-at "$UC" | wc -l)" = 1 ] || fail "U47 needs a build carrying one dev tag"
out_u=$(renumber docker v1.3.0-dev.1)
chk "U47 a renumber of a dev release run's unproven claim refuses, re-tagging nothing and posting no receipt" \
  "$out_u|$(wc -l <"$DOCKER_LOG")|$(grep -c -E 'git/refs|/statuses/' "$GH_LOG" || true)" "EXIT=1|0|0"
chk_has "U47 naming the claim and the remedy" "$(cat "$WORK/renumber.log")" \
  "lane .: v1.3.0-dev.1 at $UC is a dev release run's unfinished claim, so it is not renumbered. Rerun all jobs of that run, then rerun this renumber."
git -C "$W" tag -d v1.3.0-dev.1 >/dev/null
rm "$GH_DIR/tag-v1.3.0-dev.1" "$CURL_DIR/manifest-sha-$UC"
git -C "$W" checkout -q --detach "$U_HEAD"
DOCKER_DIGEST="sha256:$(printf 'c%.0s' $(seq 64))"
DOCKER_DIGEST_U3=$DOCKER_DIGEST
export DOCKER_DIGEST
out_u=$(renumber docker v1.2.0-dev.1)
unset DOCKER_DIGEST
# The claim precedes the write, so the digest is read back after the tag,
# which names the build being renumbered and so holds the version for it.
chk "U3 a re-tag that changes the digest is refused, the version's tag staying on the build" \
  "$out_u|$(grep -c "^api repos/o/app/git/refs -f ref=refs/tags/v1.2.0-dev.1 -f sha=$D3$" "$GH_LOG")" "EXIT=1|1"
chk_has "U3 naming the changed digest" "$(cat "$WORK/renumber.log")" "re-tagging $DIGEST as o/app:v1.2.0-dev.1 changed the digest to $DOCKER_DIGEST_U3"
echo "$DIGEST" >"$CURL_DIR/manifest-v1.2.0-dev.1"
chk "U13 a version tag already serving the build is not written again" "$(renumber docker v1.2.0-dev.1)|$(wc -l <"$DOCKER_LOG")" "|0"
chk "U13 and the build is tagged" "$(grep -c "^api repos/o/app/git/refs -f ref=refs/tags/v1.2.0-dev.1 -f sha=$D3$" "$GH_LOG")" "1"
# A newer dev run pushed its image under the version, then died before its
# git tag: renumber still selects the tagged build, and must not move the tag.
D2=$(commit_in "$W" "fix: a dev fix published and never tagged" main.go=v2)
DIGEST2="sha256:$(printf 'd%.0s' $(seq 64))"
echo "$DIGEST2" >"$CURL_DIR/manifest-sha-$D2"
echo "$DIGEST2" >"$CURL_DIR/manifest-v1.2.0-dev.1"
: >"$WORK/out"
(cd "$W" && LANE_KEY=. GITHUB_OUTPUT="$WORK/out" bash "$RS" renumber-target) >/dev/null 2>&1 || fail "renumber-target failed"
chk "U14 renumber-target passes over the untagged build" "$(outkey commit)" "$D3"
out_u=$(renumber docker v1.2.0-dev.1)
chk "U14 a version tag serving a newer untagged build is refused" \
  "$out_u|$(wc -l <"$DOCKER_LOG")|$(grep -c 'git/refs' "$GH_LOG" || true)" "EXIT=1|0|0"
chk_has "U14 naming both builds" "$(cat "$WORK/renumber.log")" \
  "ghcr.io/o/app:v1.2.0-dev.1 already serves $DIGEST2, not the build at $D3 ($DIGEST)"
rm "$CURL_DIR/manifest-v1.2.0-dev.1"
echo 503 >"$CURL_DIR/status-v1.2.0-dev.1"
out_u=$(renumber docker v1.2.0-dev.1)
rm "$CURL_DIR/status-v1.2.0-dev.1"
chk "U15 a version tag GHCR cannot answer for is not written" \
  "$out_u|$(wc -l <"$DOCKER_LOG")|$(grep -c 'git/refs' "$GH_LOG" || true)" "EXIT=1|0|0"
chk_has "U15 and says so" "$(cat "$WORK/renumber.log")" "cannot tell whether ghcr.io/o/app:v1.2.0-dev.1 exists"
chk "U4 a go root tags the commit with no image" "$(renumber go v1.2.0-dev.1)|$(wc -l <"$DOCKER_LOG")" "|0"
chk "U4 and records the receipt" "$(grep -c 'context=release/tag/v1.2.0-dev.1 ' "$GH_LOG")" "1"
chk "U4 publishing nothing to npm" "$(grep -c '^npm ' "$GH_LOG" || true)" "0"
# Renumber legs create their tags in one repository at once, and GitHub can
# refuse one of two concurrent ref writes.
touch "$GH_DIR/refuse-ref-once"
chk "U29 a refused tag create is read again and retried" "$(renumber go v1.2.0-dev.1)|$(grep -c "^api repos/o/app/git/refs -f ref=refs/tags/v1.2.0-dev.1 -f sha=$D3$" "$GH_LOG")|$(grep -c '^api repos/o/app/git/ref/tags/v1.2.0-dev.1 ' "$GH_LOG")" "|2|2"
chk "U29 then records the receipt" "$(grep -c 'context=release/tag/v1.2.0-dev.1 ' "$GH_LOG")" "1"
chk_lacks "U29 and reuses no tag" "$(cat "$WORK/renumber.log")" "so it is reused"
echo "$D3" >"$GH_DIR/tag-v1.2.0-dev.1"
chk "U30 a tag a lost race left at the build is reused, not created again" \
  "$(renumber go v1.2.0-dev.1)|$(grep -c '^api repos/o/app/git/refs ' "$GH_LOG" || true)|$(grep -c 'context=release/tag/v1.2.0-dev.1 ' "$GH_LOG")" "|0|1"
chk_has "U30 saying so" "$(cat "$WORK/renumber.log")" "::notice::Tag v1.2.0-dev.1 already exists at $D3, so it is reused"
rm "$GH_DIR/tag-v1.2.0-dev.1"
chk "U5 a build already at or above the new version is left alone" "$(renumber docker v1.1.0-dev.3)|$(wc -l <"$GH_LOG")" "|0"
chk "U6 renumber outside dev is refused" "$(renumber docker v1.2.0-dev.1 stable)" "EXIT=1"
touch "$GH_DIR/fail-post"
chk "U7 a failed receipt deletes the tag the run created" "$(renumber go v1.2.0-dev.1)|$(grep -c '^api -X DELETE repos/o/app/git/refs/tags/v1.2.0-dev.1$' "$GH_LOG")" "EXIT=1|1"
rm "$GH_DIR/fail-post"

# A build that shipped runner images (images/<name>/Dockerfile) re-tags each
# image's build of the commit as <name>-<version>, beside the app image.
WR="$WORK/runner-clone"
rm -rf "$WR"
git clone -q "$O" "$WR"
git -C "$WR" checkout -q --detach origin/dev
RI=$(commit_in "$WR" "feat: runner images" "images/base/Dockerfile=FROM scratch" "images/build/Dockerfile=FROM scratch" images/notes.md=x)
git -C "$WR" tag v1.1.0-dev.9 "$RI"
RB="sha256:$(printf 'e%.0s' $(seq 64))" RD="sha256:$(printf 'f%.0s' $(seq 64))"
echo "$DIGEST" >"$CURL_DIR/manifest-sha-$RI"
echo "$RB" >"$CURL_DIR/runner-manifest-base-sha-$RI"
out_u=$(W=$WR renumber docker v1.2.0-dev.1)
chk "U36 a runner image with no build of the commit is refused before any write" \
  "$out_u|$(wc -l <"$DOCKER_LOG")|$(grep -c 'git/refs' "$GH_LOG" || true)" "EXIT=1|0|0"
chk_has "U36 naming it" "$(cat "$WORK/renumber.log")" \
  "ghcr.io/o/app-runner:build-sha-$RI does not exist, and renumber re-tags an existing build but never builds one"
echo "$RD" >"$CURL_DIR/runner-manifest-build-sha-$RI"
chk "U37 every runner image is re-tagged with the app image" "$(W=$WR renumber docker v1.2.0-dev.1)" ""
chk "U37 each by digest under <name>-<version>" "$(sed 's/--metadata-file [^ ]* //' "$DOCKER_LOG" | tr '\n' ';')" \
  "buildx imagetools create -t ghcr.io/o/app:v1.2.0-dev.1 ghcr.io/o/app@$DIGEST;buildx imagetools create -t ghcr.io/o/app-runner:base-v1.2.0-dev.1 ghcr.io/o/app-runner@$RB;buildx imagetools create -t ghcr.io/o/app-runner:build-v1.2.0-dev.1 ghcr.io/o/app-runner@$RD;"
chk "U37 then the git tag lands on the build" "$(grep -c "^api repos/o/app/git/refs -f ref=refs/tags/v1.2.0-dev.1 -f sha=$RI$" "$GH_LOG")" "1"
echo "$RB" >"$CURL_DIR/runner-manifest-base-v1.2.0-dev.1"
chk "U38 a runner version tag already serving the build is not written again" \
  "$(W=$WR renumber docker v1.2.0-dev.1)|$(grep -c 'app-runner:base-' "$DOCKER_LOG" || true)|$(grep -c 'app-runner:build-' "$DOCKER_LOG")" "|0|1"
echo "$RD" >"$CURL_DIR/runner-manifest-base-v1.2.0-dev.1"
out_u=$(W=$WR renumber docker v1.2.0-dev.1)
chk "U39 a runner version tag serving another build is refused before any write" \
  "$out_u|$(wc -l <"$DOCKER_LOG")|$(grep -c 'git/refs' "$GH_LOG" || true)" "EXIT=1|0|0"
chk_has "U39 naming both builds" "$(cat "$WORK/renumber.log")" \
  "ghcr.io/o/app-runner:base-v1.2.0-dev.1 already serves $RD, not the build at $RI ($RB)"
rm "$CURL_DIR/runner-manifest-base-v1.2.0-dev.1"
touch "$CURL_DIR/runner-private"
out_u=$(W=$WR renumber docker v1.2.0-dev.1)
rm "$CURL_DIR/runner-private"
chk "U40 a runner package GHCR will not read anonymously is refused before any write" \
  "$out_u|$(wc -l <"$DOCKER_LOG")|$(grep -c 'git/refs' "$GH_LOG" || true)" "EXIT=1|0|0"
chk_has "U40 with the owner's step" "$(cat "$WORK/renumber.log")" "its owner makes it public in the package settings"
echo 500 >"$CURL_DIR/status-build-sha-$RI"
rm "$CURL_DIR/runner-manifest-build-sha-$RI"
out_u=$(W=$WR renumber docker v1.2.0-dev.1)
chk "U41 a runner build GHCR answers HTTP 500 for is refused before any write" \
  "$out_u|$(wc -l <"$DOCKER_LOG")|$(grep -c 'git/refs' "$GH_LOG" || true)" "EXIT=1|0|0"
chk_has "U41 naming the status" "$(cat "$WORK/renumber.log")" \
  "cannot read ghcr.io/o/app-runner:build-sha-$RI, because its manifest endpoint answered HTTP 500, so v1.2.0-dev.1 is not tagged"
chk_lacks "U41 and not blaming a private package" "$(cat "$WORK/renumber.log")" "make it public"
rm "$CURL_DIR/status-build-sha-$RI"
echo "$RD" >"$CURL_DIR/runner-manifest-build-sha-$RI"
touch "$CURL_DIR/retried-503"
out_u=$(W=$WR renumber docker v1.2.0-dev.1)
rm "$CURL_DIR/retried-503"
chk "U42 reads that answered 503 and then 200 on their retry re-tag every image by its digest" \
  "$out_u|$(sed 's/--metadata-file [^ ]* //' "$DOCKER_LOG" | tr '\n' ';')" \
  "|buildx imagetools create -t ghcr.io/o/app:v1.2.0-dev.1 ghcr.io/o/app@$DIGEST;buildx imagetools create -t ghcr.io/o/app-runner:base-v1.2.0-dev.1 ghcr.io/o/app-runner@$RB;buildx imagetools create -t ghcr.io/o/app-runner:build-v1.2.0-dev.1 ghcr.io/o/app-runner@$RD;"
rm -f "$CURL_DIR/manifest-sha-$RI" "$CURL_DIR/runner-manifest-base-sha-$RI" "$CURL_DIR/runner-manifest-build-sha-$RI"

# The version and the tag name one commit: an older built fix below a newer
# unbuilt breaking commit is numbered and tagged at the build.
UF=$(commit_in "$W" "fix: a built dev fix" main.go=v3)
cp "$ROOT/configs/cliff-stable.toml" "$W/cliff.toml"
git -C "$W" tag v1.1.0-dev.3 "$UF"
# A v2 release needs the module path to say v2, so the breaking commit moves it: compute.sh
# refuses a major the declared path cannot carry.
UB=$(commit_in "$W" "feat!: an unbuilt break" main.go=v4 go.mod='module example.com/u/v2')
dev_compute() { # -> the dev version compute.sh selects at W's HEAD
  : >"$WORK/cout"
  (cd "$W" && CHANNEL=dev GO_LANES_JSON='["yamlenv"]' REPO_TYPE=go CLIFF_BIN="$CLIFF" \
    GITHUB_OUTPUT="$WORK/cout" bash "$COMPUTE") >/dev/null 2>&1 || fail "compute.sh failed in $W"
  sed -n 's/^dev_version=//p' "$WORK/cout"
}
chk "U8 at the unbuilt head the arithmetic reads the break" "$(dev_compute)" "v2.0.0-dev.1"
chk "U8 a version computed past the build is refused" "$(renumber go v2.0.0-dev.1)|$(grep -c 'git/refs' "$GH_LOG" || true)" "EXIT=1|0"
chk_has "U8 naming the build to check out" "$(cat "$WORK/renumber.log")" "the newest build is v1.1.0-dev.3 at $UF"
: >"$WORK/out"
(cd "$W" && LANE_KEY=. GITHUB_OUTPUT="$WORK/out" bash "$RS" renumber-target) >/dev/null 2>&1 || fail "renumber-target failed"
chk "U9 renumber-target checks the newest build out" "$(outkey commit)|$(git -C "$W" rev-parse HEAD)" "$UF|$UF"
chk "U9 where the arithmetic reads the build's own range" "$(dev_compute)" "v1.2.0-dev.1"
chk "U9 and that version is tagged on the build" "$(renumber go v1.2.0-dev.1)|$(grep -c "^api repos/o/app/git/refs -f ref=refs/tags/v1.2.0-dev.1 -f sha=$UF$" "$GH_LOG")" "|1"
printf '{"name":"@o/app"}\n' >"$W/package.json"
out_u=$(renumber ts v1.2.0-dev.2)
chk "U10 a TS root publishes the build to npm under the dev dist-tag" "$out_u|$(grep '^npm ' "$GH_LOG" | tr '\n' ';')" \
  "|npm pkg set version=1.2.0-dev.2;npm publish --access public --tag dev;"
pub=$(grep -n '^npm publish' "$GH_LOG" | cut -d: -f1)
tagged=$(grep -n "git/refs -f ref=refs/tags/v1.2.0-dev.2 -f sha=$UF$" "$GH_LOG" | cut -d: -f1)
chk "U10 having tagged the build first" "$([ -n "$pub" ] && [ -n "$tagged" ] && [ "$tagged" -lt "$pub" ] && echo before)" "before"
touch "$GH_DIR/fail-ref"
out_u=$(renumber ts v1.2.0-dev.4)
rm "$GH_DIR/fail-ref"
chk "U45 a TS renumber whose tag create fails publishes nothing to npm" "$out_u|$(grep -c '^npm p' "$GH_LOG" || true)" "EXIT=1|0"
touch "$NPM_DIR/silent"
out_u=$(renumber ts v1.2.0-dev.3)
rm "$NPM_DIR/silent"
# The claim came first, so the version stays the build's and a rerun resumes it (U44).
chk "U11 an npm version that does not read back fails the renumber after its claim" \
  "$out_u|$(grep -c "^api repos/o/app/git/refs -f ref=refs/tags/v1.2.0-dev.3 -f sha=$UF$" "$GH_LOG")" "EXIT=1|1"
chk_has "U11 and says so" "$(cat "$WORK/renumber.log")" "npm @o/app@1.2.0-dev.3 does not read back, so v1.2.0-dev.3 is not published"
chk_has "U11 after npm's 1200 s scan bound" "$(cat "$WORK/renumber.log")" \
  "npm @o/app@1.2.0-dev.3: absent after 24 attempt(s) and 1200s of waiting"
NPM_URL=https://registry.npmjs.org/@o/app
echo "$NPM_URL/1.2.0-dev.2 {\"version\":\"1.2.0-dev.2\",\"gitHead\":\"$UF\"}" >"$CURL_DIR/docs"
out_u=$(renumber ts v1.2.0-dev.2)
chk "U12 an npm version already published from the build is read back and tagged, not republished" \
  "$out_u|$(grep -c '^npm publish' "$GH_LOG" || true)|$(grep -c 'git/refs -f ref=refs/tags/v1.2.0-dev.2 ' "$GH_LOG")" "|0|1"
# The same partial publication on npm: the version belongs to the newer UB.
echo "$NPM_URL/1.2.0-dev.5 {\"version\":\"1.2.0-dev.5\",\"gitHead\":\"$UB\"}" >>"$CURL_DIR/docs"
out_u=$(renumber ts v1.2.0-dev.5)
chk "U16 an npm version published from a newer untagged build is refused" \
  "$out_u|$(grep -c '^npm p' "$GH_LOG" || true)|$(grep -c 'git/refs' "$GH_LOG" || true)" "EXIT=1|0|0"
chk_has "U16 naming both commits" "$(cat "$WORK/renumber.log")" \
  "npm @o/app@1.2.0-dev.5 is already published from '$UB', not $UF"
echo "$NPM_URL/1.2.0-dev.6 {\"version\":\"1.2.0-dev.6\"}" >>"$CURL_DIR/docs"
out_u=$(renumber ts v1.2.0-dev.6)
chk "U17 an npm version with no recorded commit is refused" \
  "$out_u|$(grep -c '^npm p' "$GH_LOG" || true)|$(grep -c 'git/refs' "$GH_LOG" || true)" "EXIT=1|0|0"
chk_has "U17 and says so" "$(cat "$WORK/renumber.log")" "is already published from 'an unrecorded commit'"
echo "$NPM_URL/1.2.0-dev.7" >"$CURL_DIR/down"
out_u=$(renumber ts v1.2.0-dev.7)
rm "$CURL_DIR/down" "$CURL_DIR/docs"
chk "U18 an npm registry that cannot answer publishes and tags nothing" \
  "$out_u|$(grep -c '^npm p' "$GH_LOG" || true)|$(grep -c 'git/refs' "$GH_LOG" || true)" "EXIT=1|0|0"
chk_has "U18 and says so" "$(cat "$WORK/renumber.log")" "npm cannot tell whether @o/app@1.2.0-dev.7 exists (HTTP 000)"
# The job that computes the version runs the cliff config and holds no OIDC,
# so a TS root's renumber there hands the version to renumber-npm.
handoff() { # <repo type> <dev version> -> the outputs, or EXIT=n
  : >"$GH_LOG"
  : >"$WORK/out"
  (cd "$W" && CHANNEL=dev LANE_KEY=. DEV_VERSION="$2" REPO_TYPE="$1" GITHUB_OUTPUT="$WORK/out" bash "$RS" renumber-handoff) \
    >"$WORK/renumber.log" 2>&1 || {
      echo "EXIT=$?"
      return 0
    }
  tr '\n' ' ' <"$WORK/out"
}
chk "U19 a TS root hands its renumber on, naming the build" "$(handoff ts v1.2.0-dev.8)" "version=v1.2.0-dev.8 commit=$UF "
chk "U19 publishing and tagging nothing itself" "$(wc -l <"$GH_LOG")" "0"
chk "U19 a build already ranking there hands nothing on" "$(handoff ts v1.1.0-dev.2)" ""
# compute.sh answers the build's own newest tag only for a claim never proven
# published, so a fresh renumber resumes that version when it is a renumber's
# own: the build also carries the lower number it lifts.
chk "U47 a version that is the build's only dev tag, a dev release run's claim, is not handed on" \
  "$(handoff ts v1.1.0-dev.3)" "EXIT=1"
git -C "$W" tag v1.0.99-dev.1 "$UF"
chk "U46 a version that is the build's own newest tag above a lower one is handed on, resuming its claim" \
  "$(handoff ts v1.1.0-dev.3)" "version=v1.1.0-dev.3 commit=$UF "
git -C "$W" tag -d v1.0.99-dev.1 >/dev/null
chk "U19 every lane hands its renumber on" "$(handoff go v1.2.0-dev.8)" "version=v1.2.0-dev.8 commit=$UF "
chk "U19 a stable version is refused" "$(handoff ts v1.2.0)" "EXIT=1"
# The tagging job reads what a job that ran the config wrote, as data.
hread() { # <json> -> the outputs, or EXIT=n
  : >"$WORK/out"
  printf '%s' "$1" >"$WORK/handoff.json"
  GITHUB_OUTPUT="$WORK/out" bash "$RS" handoff-read "$WORK/handoff.json" >/dev/null 2>&1 || {
    echo "EXIT=$?"
    return 0
  }
  tr '\n' ' ' <"$WORK/out"
}
chk "U22 a handoff names a version and its build" "$(hread "{\"version\":\"v1.2.0-dev.8\",\"commit\":\"$UF\"}")" \
  "version=v1.2.0-dev.8 commit=$UF "
chk "U22 an empty handoff is nothing to renumber" "$(hread '{"version":"","commit":""}')" "version= commit= "
chk "U22 a version smuggling an output line is refused" \
  "$(hread "$(jq -nc --arg c "$UF" '{version: "v1.2.0-dev.8\ncommit=0000000000000000000000000000000000000000", commit: $c}')")" "EXIT=1"
chk "U22 as are a short commit, a build with no version, and a missing key" \
  "$(hread '{"version":"v1.2.0-dev.8","commit":"abc"}') $(hread "{\"version\":\"\",\"commit\":\"$UF\"}") $(hread '{"version":"v1.2.0-dev.8"}')" \
  "EXIT=1 EXIT=1 EXIT=1"
RUNNER_TEMP="$WORK/rt"
mkdir -p "$RUNNER_TEMP"
: >"$WORK/out"
(cd "$W" && CI_TOOLS="$ROOT/scripts" LANE_KEY=yamlenv VERSION=yamlenv/v1.2.0-dev.1 COMMIT="$UF" GITHUB_OUTPUT="$WORK/out" \
  RUNNER_TEMP="$RUNNER_TEMP" bash "$WORK/renumber-write.sh") >/dev/null 2>&1 || fail "the renumber handoff step failed"
cp "$RUNNER_TEMP/handoff/handoff.json" "$WORK/written.json"
written_name=$(outkey artifact)
: >"$WORK/out"
(GITHUB_OUTPUT="$WORK/out" CI_TOOLS="$ROOT/scripts" RUNNER_TEMP="$RUNNER_TEMP" bash "$WORK/renumber-read.sh") >/dev/null 2>&1 \
  || fail "the renumber-tag read step failed"
chk "U22 what the renumber leg writes, its renumber-tag leg reads back" "$(tr '\n' ' ' <"$WORK/out")" \
  "version=yamlenv/v1.2.0-dev.1 commit=$UF "
name_of() { bash "$RS" handoff-name "$1" "$2"; }
chk "U22 under a name of its lane alone" "$written_name" "$(name_of renumber yamlenv)"
chk "U22 an artifact name, which takes no slash, even for a nested lane or its tag" \
  "$(name_of renumber tools/yamlenv | tr -cd '/' | wc -c)|$(name_of repair-notes tools/yamlenv/v1.0.0 | tr -cd '/' | wc -c)|$(name_of renumber tools/yamlenv | grep -c '^renumber-[0-9a-f]\{16\}$')" \
  "0|0|1"
chk "U22 which two lanes or tags never share" \
  "$([ "$(name_of renumber a-b)" != "$(name_of renumber a/b)" ] && [ "$(name_of repair-notes a-b/v1.0.0)" != "$(name_of repair-notes a/b-v1.0.0)" ] && [ "$(name_of renumber .)" != "$(name_of renumber yamlenv)" ] && echo distinct)" \
  "distinct"
rm -rf "$RUNNER_TEMP"
unset RUNNER_TEMP
step_out() { # <extracted step> <repo type> [env...] -> the outputs, or EXIT=n
  local body=$1 type=$2
  shift 2
  : >"$GH_LOG"
  : >"$WORK/out"
  (cd "$W" && env CI_TOOLS="$ROOT/scripts" CHANNEL=dev LANE_KEY=. DEV_VERSION=v1.2.0-dev.8 REPO_TYPE="$type" IMAGE=o/app \
    GITHUB_OUTPUT="$WORK/out" "$@" bash "$WORK/$body") >"$WORK/renumber.log" 2>&1 || echo "EXIT=$?"
  tr '\n' ' ' <"$WORK/out"
}
chk "U21 renumber-ts hands a TS root's version on and writes nothing" \
  "$(step_out renumber-ts-step.sh ts)|$(wc -l <"$GH_LOG")" "version=v1.2.0-dev.8 commit=$UF |0"
chk "U21 renumber-tag's legs tag the handed-on build" \
  "$(step_out renumber-step.sh go)|$(grep -c "git/refs -f ref=refs/tags/v1.2.0-dev.8 -f sha=$UF$" "$GH_LOG")" "|1"
chk "U21 renumber-npm publishes the handed-on version, then tags" \
  "$(step_out renumber-npm-step.sh ts)|$(grep '^npm p' "$GH_LOG" | tr '\n' ';')|$(grep -c "git/refs -f ref=refs/tags/v1.2.0-dev.8 -f sha=$UF$" "$GH_LOG")" \
  "|npm pkg set version=1.2.0-dev.8;npm publish --access public --tag dev;|1"
target() { # <expected commit> -> ok|refused
  : >"$WORK/out"
  (cd "$W" && LANE_KEY=. EXPECT_COMMIT="$1" GITHUB_OUTPUT="$WORK/out" bash "$RS" renumber-target) >"$WORK/renumber.log" 2>&1 \
    && echo ok || echo refused
}
chk "U20 renumber-npm refuses a build other than the one numbered" "$(target "$D3")|$(outkey commit)" "refused|"
chk_has "U20 naming both" "$(cat "$WORK/renumber.log")" "the newest build is now v1.1.0-dev.3 at $UF, not the $D3 this run numbered"
chk "U20 and selects the numbered one" "$(target "$UF")|$(outkey commit)" "ok|$UF"
chk "U25 a dev tag list git cannot read selects no build" "$(failing_tag_read 1 target "$UF")|$(outkey commit)" "refused|"
chk_has "U25 and names the lane" "$(cat "$WORK/renumber.log")" "cannot read lane .'s dev tags"
chk "U25 as does a history git cannot walk" \
  "$(failing_git 'rev-list --topo-order *' 1 target "$UF")|$(outkey commit)|$(git_calls)" "refused||1"
chk_has "U25 naming the lane" "$(cat "$WORK/renumber.log")" "cannot read lane .'s dev tags"
chk "U26 a dev tag list git cannot read hands on no build" "$(failing_tag_read 1 handoff ts v1.2.0-dev.8)" "EXIT=1"
chk_has "U26 and names the lane" "$(cat "$WORK/renumber.log")" "cannot read lane .'s dev tags"
chk "U26 nor does a history git cannot walk" \
  "$(failing_git 'rev-list --topo-order *' 1 handoff ts v1.2.0-dev.8)|$(git_calls)" "EXIT=1|1"
chk_has "U26 naming the lane" "$(cat "$WORK/renumber.log")" "cannot read lane .'s dev tags"
rm "$W/package.json"
git -C "$W" checkout -q --detach "$UB"

# ── A promotion's TS subpackages and the dev barrier ─────────────────────────
# A dev run tags its root build, then publishes a changed subpackage: a run
# that failed in between leaves a root tag with no subpackage behind it.
X="$WORK/hybrid-dev"
git init -q -b main "$X"
X0=$(commit_in "$X" "feat: initial" go.mod='module example.com/x' main.go=v1 web/mod.ts=v1 \
  web/jsr.json='{"name":"@o/web","version":"0.0.0"}' web/package.json='{"name":"@o/web","version":"0.0.0"}')
git -C "$X" tag v1.0.0 "$X0"
git -C "$X" checkout -q -b dev
XD=$(commit_in "$X" "fix: root only" main.go=v2)
XW1=$(commit_in "$X" "feat(web): add" web/mod.ts=v2)
git -C "$X" tag v1.1.0-dev.1 "$XW1"
xpromote() { # <T> -> R on X's main
  local r
  r=$(GIT_COMMITTER_DATE=2026-10-01T12:00:00Z git -C "$X" commit-tree "$1^{tree}" -p main -p "$1" -m "release: promote dev into main")
  git -C "$X" update-ref refs/heads/main "$r"
  echo "$r"
}
XR0=$(xpromote "$XD")
XR1=$(xpromote "$XW1")
XC="$WORK/hybrid-dev-clone"
git clone -q "$X" "$XC"
git -C "$XC" checkout -q --detach "$XR1"
xstate() { jq -nc --arg r "$1" '{".": {commit: $r, in_range: true, version: ""}}'; }
NPM_WEB=https://registry.npmjs.org/@o/web
xweb() { # [<version> <gitHead> ...] -> the packument npm serves for @o/web
  local v=() a
  while [ "$#" -gt 1 ]; do
    v+=("$(jq -nc --arg k "$1" --arg h "$2" '{($k): {gitHead: $h}}')")
    shift 2
  done
  a=$(printf '%s\n' "${v[@]}" | jq -sc 'add // {}')
  sed -i "\\|^${NPM_PKG:-$NPM_WEB} |d" "$CURL_DIR/docs" 2>/dev/null || true
  echo "${NPM_PKG:-$NPM_WEB} {\"versions\":$a}" >>"$CURL_DIR/docs"
}
xbarrier() { # <R> -> runs the barrier at XR1 in the clone; prints EXIT=n on failure
  : >"$GH_LOG"
  : >"$CURL_DIR/log"
  rm -f "$GH_DIR/runs-calls" "$GH_DIR/runs-queries"
  (cd "$XC" && STATE="$(xstate "$1")" ROOT_VERSION=v1.1.0 WORKFLOW=release.yaml REPO_TYPE=go BARRIER_POLLS=12 \
    RENUMBER_POLLS=4 bash "$RS" barrier) >"$WORK/barrier.log" 2>&1 || echo "EXIT=$?"
}
xhook() { # <conclusion> [<version> <gitHead> ...] -> the renumber dispatch, after which npm serves those @o/web versions
  local conclusion=$1
  shift
  cp "$CURL_DIR/docs" "$GH_DIR/docs-after"
  if [ "$#" -gt 0 ]; then
    cp "$CURL_DIR/docs" "$GH_DIR/docs-before"
    xweb "$@"
    cp "$CURL_DIR/docs" "$GH_DIR/docs-after"
    cp "$GH_DIR/docs-before" "$CURL_DIR/docs"
  fi
  cat >"$GH_DIR/on-dispatch" <<SH
#!/usr/bin/env bash
echo 99 >"$GH_DIR/dispatched-id"
echo '{"status":"completed","conclusion":"$conclusion"}' >"$GH_DIR/run-99.json"
cp "$GH_DIR/docs-after" "$CURL_DIR/docs"
SH
  chmod 755 "$GH_DIR/on-dispatch"
}
cp "$GH_DIR/runs-idle.json" "$GH_DIR/runs-idle.saved"
jq '.workflow_runs[].status = "completed"' "$GH_DIR/runs-idle.saved" >"$GH_DIR/runs-idle.json"
GH_BUSY_CALLS=0
xweb 1.0.0-dev.3 "$X0"
xhook success
out_b=$(xbarrier "$XR1")
chk "B20 a subpackage whose newest dev change has no dev build holds the publish behind a renumber" \
  "$out_b|$(dispatched)" "EXIT=1|1"
chk_has "B20 after waiting for every dev run, as its own run may still publish it" "$(cat "$WORK/barrier.log")" \
  "subpackage web: dev's change $XW1 has no dev build on npm"
chk "B20 every dev run was read, not only those before the cutoff" "$(cat "$GH_DIR/runs-calls")" "4"
chk_has "B20 and a renumber that publishes nothing keeps it held" "$(cat "$WORK/barrier.log")" \
  "subpackage web: renumber run 99 left dev's change $XW1 with no dev build on npm, so the stable publish stays held"
chk_has "B20 after npm's 1200 s scan bound" "$(cat "$WORK/barrier.log")" \
  "every subpackage's dev build on npm: absent after 24 attempt(s) and 1200s of waiting"
xweb 1.0.0-dev.3 "$X0"
xhook success 1.2.0-dev.1 "$XW1"
out_b=$(xbarrier "$XR1")
chk "B20 the renumber's dev build of the subpackage releases the hold" "$out_b|$(dispatched)" "|1"
rm -f "$GH_DIR/on-dispatch"
xweb 1.1.0-dev.1 "$XW1"
out_b=$(xbarrier "$XR1")
chk "B20 a subpackage dev build of T's own change holds nothing and waits for no later run" \
  "$out_b|$(dispatched)|$(cat "$GH_DIR/runs-calls")" "|0|2"
chk "B36 a subpackage manifest git cannot read on dev holds the publish, not read as absent" \
  "$(failing_git '* refs/remotes/origin/dev*web/package.json' 1 xbarrier "$XR1")|$(dispatched)|$(git_calls)" "EXIT=1|0|1"
chk_has "B36 and says so" "$(cat "$WORK/barrier.log")" "git cannot read web/package.json at refs/remotes/origin/dev"
chk "B36 as does a subpackage git cannot read in a promotion" \
  "$(failing_git '* *web/jsr.json' 1 xbarrier "$XR1")|$(dispatched)|$(git_calls)" "EXIT=1|0|1"
chk_has "B36 and says so" "$(cat "$WORK/barrier.log")" "git cannot read web/jsr.json at $XR0"
chk "B36 or the parent of its newest change" \
  "$(failing_git "rev-parse --verify --quiet ${XW1}^1*" 1 xbarrier "$XR1")|$(dispatched)|$(git_calls)" "EXIT=1|0|1"
chk_has "B36 and says so" "$(cat "$WORK/barrier.log")" "git cannot tell whether this checkout holds ${XW1}^1"
chk "B36 or the commit npm names for its dev build" \
  "$(failing_git "rev-parse --verify --quiet ${XW1}^{commit}" 1 xbarrier "$XR1")|$(dispatched)|$(git_calls)" "EXIT=1|0|1"
chk_has "B36 and says so" "$(cat "$WORK/barrier.log")" "git cannot tell whether this checkout holds $XW1"
# Ancestry reads 1 to 3: the change to npm's build, that build to dev, the change to T.
chk "B36 or that build's ancestry from the change" \
  "$(failing_git 'merge-base --is-ancestor *' 1 xbarrier "$XR1")|$(dispatched)|$(git_calls)" "EXIT=1|0|1"
chk_has "B36 and says git cannot tell" "$(cat "$WORK/barrier.log")" "git cannot tell whether $XW1 is an ancestor of $XW1"
chk "B36 or its ancestry on dev" \
  "$(failing_git 'merge-base --is-ancestor *' 2 xbarrier "$XR1")|$(dispatched)|$(git_calls)" "EXIT=1|0|2"
chk_has "B36 and says so" "$(cat "$WORK/barrier.log")" "git cannot tell whether $XW1 is an ancestor of refs/remotes/origin/dev"
chk "B36 or the change's ancestry to the promoted commit" \
  "$(failing_git 'merge-base --is-ancestor *' 3 xbarrier "$XR1")|$(dispatched)|$(git_calls)" "EXIT=1|0|3"
chk "B36 or a subpackage list jq cannot read for the newest change" \
  "$(failing_jq '*--arg ? web *' 4 xbarrier "$XR1")|$(dispatched)" "EXIT=1|0"
chk_has "B36 and says so" "$(cat "$WORK/barrier.log")" "cannot read subpackages_to_publish of ${XW1}^1..${XW1} '[\"web\"]' as a JSON array"
xweb 1.0.0-dev.9 0123456789abcdef0123456789abcdef01234567 1.1.0-dev.1 "$XW1"
out_b=$(xbarrier "$XR1")
chk "B36 a dev build npm records from a commit this checkout lacks is passed over" "$out_b|$(dispatched)" "|0"
echo "$NPM_WEB" >"$CURL_DIR/down"
out_b=$(xbarrier "$XR1")
rm "$CURL_DIR/down"
chk "B20 an npm registry that cannot answer holds the publish and dispatches nothing" "$out_b|$(dispatched)" "EXIT=1|0"
chk_has "B20 and says so" "$(cat "$WORK/barrier.log")" "subpackage web: cannot tell whether npm serves its newest dev build"
xweb 1.0.0-dev.3 "$X0"
chk "B32 a dev history git cannot walk for the subpackage's newest change holds the publish" \
  "$(failing_git 'rev-list --first-parent refs/remotes/origin/dev -- *' 1 xbarrier "$XR1")|$(dispatched)|$(git_calls)" "EXIT=1|0|1"
chk_has "B32 and says it cannot tell" "$(cat "$WORK/barrier.log")" "subpackage web: cannot tell whether npm serves its newest dev build"
chk "B32 as does a promotion whose subpackages git cannot list" \
  "$(failing_git 'ls-tree -d --name-only *' 1 xbarrier "$XR1")|$(dispatched)|$(git_calls)" "EXIT=1|0|1"
chk_has "B32 and says so" "$(cat "$WORK/barrier.log")" "cannot tell which subpackages $XR0 publishes"
xweb 1.1.0-dev.1 "$XW1"
out_b=$(xbarrier "$XR0")
chk "B20 a root-only promotion reads no subpackage registry" "$(grep -c "^$NPM_WEB" "$CURL_DIR/log" || true)" "0"
# A TS root and its subpackage through both npm waits of one hold, on a fake
# clock: a `sleep` that adds to $CLOCK/now, then serves each "<at> <url>" line
# of $CLOCK/serve-at whose time has come. Neither npm serves anything before the
# renumber; after it the root's dev build is served 600 s on, the subpackage's never.
Y="$WORK/two-epoch" YC="$WORK/two-epoch-clone" CLOCK="$WORK/clock"
cp -a "$X" "$Y"
git -C "$Y" checkout -q dev
YT=$(commit_in "$Y" "fix: root past the promotion" main.go=v9)
git -C "$Y" tag v1.2.0-dev.1 "$YT"
echo '[{"context":"release/tag/v1.2.0-dev.1","state":"success"}]' >"$GH_DIR/statuses-$YT.json"
git clone -q "$Y" "$YC"
git -C "$YC" checkout -q --detach "$XR1"
printf '{"name":"@o/x"}\n' >"$YC/package.json"
mkdir -p "$CLOCK/bin"
echo 0 >"$CLOCK/now"
: >"$CLOCK/serve-at"
cat >"$CLOCK/bin/sleep" <<'SH'
#!/usr/bin/env bash
now=$(($(cat "$CLOCK/now") + $1))
echo "$now" >"$CLOCK/now"
[ "$now" -le 20000 ] || { echo "fake sleep: past 20000 s, so a bound is gone" >&2; exit 1; }
while read -r at url; do
  [ "$now" -lt "$at" ] || echo "$url" >>"$CURL_DIR/ok"
done <"$CLOCK/serve-at"
SH
cat >"$GH_DIR/on-dispatch" <<SH
#!/usr/bin/env bash
echo 99 >"$GH_DIR/dispatched-id"
echo '{"status":"completed","conclusion":"success"}' >"$GH_DIR/run-99.json"
echo "\$((\$(cat "$CLOCK/now") + 600)) https://registry.npmjs.org/@o/x/1.2.0-dev.1" >"$CLOCK/serve-at"
SH
chmod 755 "$CLOCK/bin/sleep" "$GH_DIR/on-dispatch"
xweb 1.0.0-dev.3 "$X0"
: >"$GH_LOG"
rm -f "$GH_DIR/runs-calls" "$GH_DIR/runs-queries"
out_b=$( (cd "$YC" && env -u READBACK_SLEEP -u POLL_SECONDS PATH="$CLOCK/bin:$PATH" CLOCK="$CLOCK" STATE="$(xstate "$XR1")" \
  ROOT_VERSION=v1.1.0 WORKFLOW=release.yaml REPO_TYPE=ts bash "$RS" barrier) >"$WORK/barrier.log" 2>&1 || echo "EXIT=$?")
rm -f "$GH_DIR/on-dispatch"
chk "B37 a TS root and its subpackage that npm does not serve hold the publish through one renumber" \
  "$out_b|$(dispatched)" "EXIT=1|1"
chk "B37 the wait before the renumber gets npm's whole bound" \
  "$(grep -c '^- npm @o/x@1.2.0-dev.1: absent after 24 attempt(s) and 1200s of waiting$' "$WORK/barrier.log")" "1"
chk "B37 the wait after it starts a bound of its own, serving the root on its 14th try, 615 s on" \
  "$(sed -n '/^dispatched the renumber run 99$/,/^- lane \.: dev now ranks above v1\.1\.0$/p' "$WORK/barrier.log" \
    | grep -c '^- npm @o/x@1.2.0-dev.1: not served yet')|$(grep -c '^- lane \.: dev now ranks above v1\.1\.0$' "$WORK/barrier.log")" "13|1"
chk_has "B37 which the subpackage's wait shares" "$(cat "$WORK/barrier.log")" \
  "every subpackage's dev build on npm: absent after 14 attempt(s) and 585s of waiting"
deadline=$(sed -n 's/^BARRIER_SECONDS=\${BARRIER_SECONDS:-\([0-9]*\)}$/\1/p' "$RS")
[ -n "$deadline" ] || fail "B37 release-state.sh sets no BARRIER_SECONDS default"
chk "B37 and the whole hold, its reads' sleeps included, stays inside the barrier's deadline" \
  "$(($(cat "$CLOCK/now") >= 2400 && $(cat "$CLOCK/now") <= deadline))" "1"
# Past T, dev's subpackage must rank above the version, as a root build must.
git -C "$X" checkout -q dev
XW2=$(commit_in "$X" "fix(web): later" web/mod.ts=v3)
git -C "$X" tag v1.1.0-dev.2 "$XW2"
git -C "$X" tag v1.2.0-dev.1 "$XW2"
git -C "$X" checkout -q main
xweb 1.1.0-dev.1 "$XW1"
xhook success
out_b=$(xbarrier "$XR1")
chk "B21 a dev build of an older change does not cover the newer change past T" "$out_b|$(dispatched)" "EXIT=1|1"
chk_has "B21 naming the newer change" "$(cat "$WORK/barrier.log")" "subpackage web: dev's change $XW2 has no dev build on npm"
xweb 1.1.0-dev.2 "$XW2"
xhook success
out_b=$(xbarrier "$XR1")
chk "B21 a subpackage build past T below the version holds the publish behind a renumber, the root already above before and after the dev-run wait" \
  "$out_b|$(dispatched)|$(grep -c 'lane .: dev already ranks above v1.1.0' "$WORK/barrier.log")" "EXIT=1|1|2"
chk_has "B21 and names the rank" "$(cat "$WORK/barrier.log")" \
  "subpackage web: renumber run 99 left dev's change $XW2 with no dev build on npm above the version"
xweb 1.1.0-dev.2 "$XW2"
xhook success 1.2.0-dev.1 "$XW2"
out_b=$(xbarrier "$XR1")
chk "B21 the renumbered subpackage above the version releases the hold" "$out_b|$(dispatched)" "|1"
# Two promotions past the root's stable tag, the first's run failed: R1
# changed only web, R2 only the root, and dev's root already ranks above.
Y="$WORK/hybrid-two"
git init -q -b main "$Y"
Y0=$(commit_in "$Y" "feat: initial" go.mod='module example.com/y' main.go=v1 web/mod.ts=v1 \
  web/jsr.json='{"name":"@o/web","version":"0.0.0"}' web/package.json='{"name":"@o/web","version":"0.0.0"}')
git -C "$Y" tag v1.0.0 "$Y0"
git -C "$Y" checkout -q -b dev
YW=$(commit_in "$Y" "feat(web): add" web/mod.ts=v2)
YD=$(commit_in "$Y" "fix: root only" main.go=v2)
git -C "$Y" tag v1.2.0-dev.1 "$YD"
YR1=$(GIT_COMMITTER_DATE=2026-10-01T12:00:00Z git -C "$Y" commit-tree "$YW^{tree}" -p main -p "$YW" -m "release: promote dev into main")
YR2=$(GIT_COMMITTER_DATE=2026-10-01T12:00:00Z git -C "$Y" commit-tree "$YD^{tree}" -p "$YR1" -p "$YD" -m "release: promote dev into main")
git -C "$Y" update-ref refs/heads/main "$YR2"
YC="$WORK/hybrid-two-clone"
git clone -q "$Y" "$YC"
git -C "$YC" checkout -q --detach "$YR2"
ybarrier() { # -> runs the barrier at YR2 with the root's stable tag at Y0; prints EXIT=n on failure
  : >"$GH_LOG"
  : >"$CURL_DIR/log"
  rm -f "$GH_DIR/runs-calls" "$GH_DIR/runs-queries"
  (cd "$YC" && STATE="$(jq -nc --arg r "$YR2" --arg h "$Y0" '{".": {commit: $r, h_commit: $h, in_range: true, version: ""}}')" \
    ROOT_VERSION=v1.1.0 WORKFLOW=release.yaml REPO_TYPE=go BARRIER_POLLS=12 RENUMBER_POLLS=4 bash "$RS" barrier) >"$WORK/barrier.log" 2>&1 \
    || echo "EXIT=$?"
}
chk "B25 the fixture's newest promotion changes the root alone" \
  "$(git -C "$Y" diff --name-only "$YR2^1" "$YR2")|$(git -C "$Y" diff --name-only "$YR1^1" "$YR1")" "main.go|web/mod.ts"
xweb
xhook success
out_b=$(ybarrier)
chk "B25 an earlier promotion's subpackage with no dev build holds the publish behind a renumber" "$out_b|$(dispatched)" "EXIT=1|1"
chk_has "B25 naming that subpackage's change" "$(cat "$WORK/barrier.log")" \
  "subpackage web: renumber run 99 left dev's change $YW with no dev build on npm, so the stable publish stays held"
chk "B25 having read its registry" "$([ "$(grep -c "^$NPM_WEB" "$CURL_DIR/log" || true)" -gt 0 ] && echo read || echo unread)" "read"
rm -f "$GH_DIR/on-dispatch"
xweb 1.1.0-dev.1 "$YW"
out_b=$(ybarrier)
chk "B25 its dev build releases the hold with no renumber" "$out_b|$(dispatched)" "|0"
rm -f "$GH_DIR/on-dispatch"
# A root-less repo whose lane alpha has a TS half: the half publishes after
# the lane's tag, so the barrier holds for it as for a root subpackage.
LB="$WORK/lane-barrier"
git init -q -b main "$LB"
LB0=$(commit_in "$LB" "feat: initial" go.work='go 1.26' alpha/go.mod='module example.com/l/alpha' alpha/a.go=v1 \
  alpha/web/go.mod='module web-ignore' alpha/web/mod.ts=v1 alpha/web/jsr.json='{"name":"@o/alpha","version":"0.0.0"}' \
  alpha/web/package.json='{"name":"@o/alpha","version":"0.0.0"}')
git -C "$LB" tag alpha/v1.0.0 "$LB0"
git -C "$LB" checkout -q -b dev
LBG=$(commit_in "$LB" "fix(alpha): go only" alpha/a.go=v2)
LBW=$(commit_in "$LB" "feat(alpha): web" alpha/web/mod.ts=v2)
git -C "$LB" tag alpha/v1.1.0-dev.1 "$LBW"
git -C "$LB" checkout -q main
LBR0=$(GIT_COMMITTER_DATE=2026-10-01T12:00:00Z git -C "$LB" commit-tree "$LBG^{tree}" -p main -p "$LBG" -m "release: promote dev into main")
LBR1=$(GIT_COMMITTER_DATE=2026-10-01T12:00:00Z git -C "$LB" commit-tree "$LBW^{tree}" -p "$LBR0" -p "$LBW" -m "release: promote dev into main")
git -C "$LB" update-ref refs/heads/main "$LBR1"
LBC="$WORK/lane-barrier-clone"
git clone -q "$LB" "$LBC"
git -C "$LBC" checkout -q --detach "$LBR1"
NPM_ALPHA=https://registry.npmjs.org/@o/alpha
lbarrier() { # <R> [verdicts dir] -> runs the barrier for lane alpha's promotion R, by default with alpha resolving at the checkout; prints EXIT=n on failure, its outputs in WORK/out
  local verdicts=${2:-}
  [ -n "$verdicts" ] || verdicts=$(lverdicts "$WORK/lbv-resolves" "$(git -C "$LBC" rev-parse HEAD)" false)
  : >"$GH_LOG"
  : >"$CURL_DIR/log"
  : >"$WORK/out"
  rm -f "$GH_DIR/runs-calls" "$GH_DIR/runs-queries"
  (cd "$LBC" && STATE="$(jq -nc --arg r "$1" --arg h "$LB0" '{alpha: {commit: $r, h_commit: $h, in_range: true, version: "alpha/v1.1.0"}}')" \
    ROOT_VERSION="" WORKFLOW=release.yaml REPO_TYPE=none BARRIER_POLLS=12 RENUMBER_POLLS=4 VERDICTS="$verdicts" GITHUB_OUTPUT="$WORK/out" \
    bash "$RS" barrier) >"$WORK/barrier.log" 2>&1 || echo "EXIT=$?"
}
lverdicts() { # <dir> <commit> <held> [code] -> a verdicts folder as download-artifact leaves it, alpha's verdict in its own artifact folder
  mkdir -p "$1/$(bash "$RS" handoff-name held alpha)"
  jq -n --arg c "$2" --argjson h "$3" --arg code "${4:-}" '{lane: "alpha", commit: $c, held: $h, code: $code}' \
    >"$1/$(bash "$RS" handoff-name held alpha)/held.json"
  echo "$1"
}
lrun_held() { # <run> <held> [code] -> run <run> handed on alpha's verdict, artifact 501
  jq -n --arg n "$(bash "$RS" handoff-name held alpha)" '{artifacts: [{id: 500, name: $n, expired: true}, {id: 501, name: $n, expired: false}]}' \
    >"$GH_DIR/artifacts-$1.json"
  python3 -c 'import json, sys, zipfile
z = zipfile.ZipFile(sys.argv[1], "w")
z.writestr("held.json", json.dumps({"lane": "alpha", "commit": "0" * 40, "held": sys.argv[2] == "true", "code": sys.argv[3]}))
z.close()' "$GH_DIR/artifact-501.zip" "$2" "${3:-}"
}
NPM_PKG=$NPM_ALPHA xweb
NPM_PKG=$NPM_ALPHA xhook success
out_b=$(lbarrier "$LBR1")
chk "B38 a lane's half whose newest dev change has no dev build holds the publish behind a renumber" "$out_b|$(dispatched)" "EXIT=1|1"
chk_has "B38 naming the half and its change" "$(cat "$WORK/barrier.log")" \
  "subpackage alpha/web: renumber run 99 left dev's change $LBW with no dev build on npm, so the stable publish stays held"
chk "B40 a lane held back at the stable commit plans nothing, so its half's missing dev build holds no sibling" \
  "$(lbarrier "$LBR1" "$(lverdicts "$WORK/lbv-held" "$LBR1" true resolve.code-mismatch)")|$(dispatched)|$(grep -c "^$NPM_ALPHA" "$CURL_DIR/log" || true)|$(outkey held)" \
  "|0|0|"
chk_has "B40 saying so" "$(cat "$WORK/barrier.log")" \
  "::notice::lane alpha: held back at this commit [resolve.code-mismatch], so the barrier waits for nothing of it"
chk "B40 a verdict that it resolves there, or one of another commit, is held for as before" \
  "$(lbarrier "$LBR1" "$(lverdicts "$WORK/lbv-free" "$LBR1" false)")|$(dispatched)|$(lbarrier "$LBR1" "$(lverdicts "$WORK/lbv-old" "$LBW" true resolve.code-mismatch)")|$(dispatched)" \
  "EXIT=1|1|EXIT=1|1"
mkdir -p "$WORK/lbv-none"
chk "B40 a lane whose resolve leg left no verdict plans nothing either, and is no hold" \
  "$(lbarrier "$LBR1" "$WORK/lbv-none")|$(dispatched)|$(grep -c "^$NPM_ALPHA" "$CURL_DIR/log" || true)|$(outkey held)" \
  "|0|0|"
chk_has "B40 saying it has none" "$(cat "$WORK/barrier.log")" \
  "::notice::lane alpha: no resolve verdict, so it is neither tagged nor published and the barrier waits for nothing of it"
mkdir -p "$WORK/lbv-bad/x"
echo '{"lane":"alpha"}' >"$WORK/lbv-bad/x/held.json"
chk "B40 a verdict that is no verdict holds the publish, read before any wait" \
  "$(lbarrier "$LBR1" "$WORK/lbv-bad")|$(grep -c 'actions/' "$GH_LOG" || true)" "EXIT=1|0"
lrun_held 99 true resolve.version-missing
chk "B41 a lane the renumber run held back at its build is held back here too, and the barrier passes" \
  "$(lbarrier "$LBR1")|$(dispatched)|$(outkey held)" '|1|{"alpha":"resolve.version-missing"}'
chk_has "B41 saying why" "$(cat "$WORK/barrier.log")" \
  "::warning::[resolve.version-missing] lane alpha: held back, because dev run 99 held its build back, so no dev build of it ranks above this run's version."
chk "B41 reading the live artifact of that run" \
  "$(grep -c "^api repos/o/app/actions/runs/99/artifacts?name=$(bash "$RS" handoff-name held alpha) --jq " "$GH_LOG")|$(grep -c '^api repos/o/app/actions/artifacts/501/zip$' "$GH_LOG")" "1|1"
lrun_held 99 false
chk "B41 one it did not hold back is held for as before" "$(lbarrier "$LBR1")|$(dispatched)|$(outkey held)" "EXIT=1|1|"
: >"$GH_DIR/fail-artifacts"
chk "B41 and one whose verdict GitHub cannot tell holds the publish" "$(lbarrier "$LBR1")|$(dispatched)" "EXIT=1|1"
chk_has "B41 saying so" "$(cat "$WORK/barrier.log")" "lane alpha: cannot read run 99's resolve verdict for it, so the stable publish stays held"
rm -f "$GH_DIR/fail-artifacts" "$GH_DIR/artifacts-99.json" "$GH_DIR/artifact-501.zip"
NPM_PKG=$NPM_ALPHA xweb
NPM_PKG=$NPM_ALPHA xhook success 1.1.0-dev.1 "$LBW"
out_b=$(lbarrier "$LBR1")
chk "B38 the renumber's dev build of the half releases the hold" "$out_b|$(dispatched)" "|1"
rm -f "$GH_DIR/on-dispatch"
NPM_PKG=$NPM_ALPHA xweb 1.1.0-dev.1 "$LBW"
out_b=$(lbarrier "$LBR1")
chk "B38 a dev build of the half's change holds nothing" "$out_b|$(dispatched)" "|0"
NPM_PKG=$NPM_ALPHA xweb
out_b=$(lbarrier "$LBR0")
chk "B38 a lane promotion that left the half alone holds only for the lane, reading no npm" \
  "$(grep -c "^$NPM_ALPHA" "$CURL_DIR/log" || true)|$(grep -c 'alpha/web' "$WORK/barrier.log" || true)|$(grep -q 'lane alpha: dev holds a build past the promoted commit' "$WORK/barrier.log" && echo held)" \
  "0|0|held"
chk "B38 a promotion whose half git cannot read holds the publish, not read as absent" \
  "$(failing_git '* *alpha/web/jsr.json' 1 lbarrier "$LBR1")|$(dispatched)|$(git_calls)" "EXIT=1|0|1"
chk_has "B38 and says so" "$(cat "$WORK/barrier.log")" "git cannot read alpha/web/jsr.json at $LBR1"
rm -f "$GH_DIR/on-dispatch"
mv "$GH_DIR/runs-idle.saved" "$GH_DIR/runs-idle.json"
# The renumber run publishes a lane's half from the lane's renumbered build.
git -C "$LB" tag alpha/v1.2.0-dev.1 "$LBW"
git -C "$LBC" fetch -q --tags origin '+refs/heads/dev:refs/remotes/origin/dev'
lsub() { # <checkout> -> the outputs of renumber-subpackages for lane alpha, or EXIT=n
  : >"$WORK/out"
  (cd "$LBC" && git checkout -q --detach "$1" && CHANNEL=dev LANE_KEY=alpha REPO_TYPE=none \
    STATE="$(jq -nc --arg r "$LBR1" '{alpha: {commit: $r, version: "alpha/v1.1.0"}}')" \
    GITHUB_OUTPUT="$WORK/out" bash "$RS" renumber-subpackages) >"$WORK/lsub.log" 2>&1 || {
      echo "EXIT=$?"
      return 0
    }
  tr '\n' ' ' <"$WORK/out"
}
NPM_PKG=$NPM_ALPHA xweb
chk "U31 a lane's half with no dev build is published from the lane's build under its newest dev tag" \
  "$(lsub "$LBW")" 'version=alpha/v1.2.0-dev.1 dirs=["alpha/web"] '
NPM_PKG=$NPM_ALPHA xweb 1.2.0-dev.1 "$LBW"
chk "U31 one npm serves from that change is left alone" "$(lsub "$LBW")" 'version=alpha/v1.2.0-dev.1 dirs=[] '
chk "U31 a checkout that is not the lane's newest dev build is refused" "$(lsub "$LBG")" "EXIT=1"
chk_has "U31 naming the lane" "$(cat "$WORK/lsub.log")" "HEAD is not lane alpha's newest dev build"
chk "U31 a half git cannot read at the build publishes nothing" \
  "$(failing_git '* HEAD -- alpha/web/jsr.json' 1 lsub "$LBW")|$(git_calls)" "EXIT=1|1"
mkdir -p "$WORK/lbcurl"
: >"$WORK/lbcurl/ok"
: >"$SP_LOG"
git -C "$LBC" checkout -q --detach "$LBW"
(cd "$LBC" && env -u JSR_VERSION PATH="$BIN2:$PATH" CURL_DIR="$WORK/lbcurl" CI_TOOLS="$ROOT/scripts" VERSION=alpha/v1.2.0-dev.1 \
  CHANNEL=dev DIRS='["alpha/web"]' bash "$WORK/rh-publish.sh") >"$WORK/rhpub.log" 2>&1 || echo "EXIT=$?" >>"$SP_LOG"
chk "U31 the publish step puts the half on npm's dev dist-tag from the lane's build, at the lane's dev version" \
  "$(grep -E '^(npm publish|published|npx|EXIT)' "$SP_LOG" | tr '\n' ';')|$(cat "$SP_LOG.version" 2>/dev/null)" \
  "npm publish --access public --tag dev @web;published v2;|1.2.0-dev.1"
# A lane's version must be free on its half's npm package before the lane's tag.
FOREIGN=0123456789abcdef0123456789abcdef01234567
git -C "$LBC" checkout -q --detach "$LBW"
hfree() { # <tag> [commit] [lane] -> ok, or EXIT=n
  : >"$CURL_DIR/log"
  (cd "$LBC" && bash "$RS" half-free "${3:-alpha}" "$1" "${2:-$LBW}") >"$WORK/hfree.log" 2>&1 && echo ok || echo "EXIT=$?"
}
npm_reads() { grep -c "^$NPM_ALPHA\$" "$CURL_DIR/log" || true; }
sed -i "\\|^$NPM_ALPHA |d" "$CURL_DIR/docs"
chk "G1 a package npm has never served leaves every version free" "$(hfree alpha/v1.0.0-dev.1)|$(npm_reads)" "ok|1"
NPM_PKG=$NPM_ALPHA xweb 1.0.0 "$FOREIGN" 1.2.1 "" 1.3.0-dev.4 "$FOREIGN"
chk "G2 a lane version at or below the package's history from before the move is refused" \
  "$(hfree alpha/v1.0.0-dev.1)|$(hfree alpha/v1.3.0)" "EXIT=1|EXIT=1"
chk_has "G2 naming the seed that clears it" "$(cat "$WORK/hfree.log")" \
  "npm holds @o/alpha@1.3.0 from outside this repository, so alpha/v1.3.0 would not rank above it. Before the lane's first stable tag, commit alpha/.first-version holding v1.3.1 or higher."
chk "G2 one above it is free" "$(hfree alpha/v1.5.0-dev.1)|$(hfree alpha/v1.5.0)" "ok|ok"
NPM_PKG=$NPM_ALPHA xweb 1.0.0 "$FOREIGN" 1.6.0-dev.1 "$LBG"
chk "G3 the lane's own builds above its version do not block it" "$(hfree alpha/v1.5.0)" "ok"
NPM_PKG=$NPM_ALPHA xweb 1.5.0-dev.1 "$LBW"
chk "G4 the version npm already serves from this commit is free, for a rerun" "$(hfree alpha/v1.5.0-dev.1)" "ok"
NPM_PKG=$NPM_ALPHA xweb 1.5.0-dev.1 "$LBG"
chk "G4 the version npm serves from another commit is refused" "$(hfree alpha/v1.5.0-dev.1)" "EXIT=1"
chk_has "G4 naming both commits" "$(cat "$WORK/hfree.log")" "npm already serves @o/alpha@1.5.0-dev.1 from '$LBG', not $LBW"
echo "$NPM_ALPHA" >"$CURL_DIR/down"
chk "G5 npm that cannot answer is refused, not read as free" "$(hfree alpha/v1.5.0)" "EXIT=1"
chk_has "G5 and says so" "$(cat "$WORK/hfree.log")" "npm cannot tell which versions of @o/alpha exist (HTTP 000)"
rm "$CURL_DIR/down"
NPM_PKG=$NPM_ALPHA xweb 1.0.0 "$FOREIGN"
chk "G6 a lane with no half reads no npm" "$(hfree beta/v1.0.0 "$LBW" beta)|$(npm_reads)" "ok|0"
git -C "$LB" checkout -q dev
LBP=$(commit_in "$LB" "chore(alpha): private half" alpha/web/package.json='{"name":"@o/alpha","version":"0.0.0","private":true}')
git -C "$LB" checkout -q main
git -C "$LBC" fetch -q origin '+refs/heads/dev:refs/remotes/origin/dev'
chk "G6 nor does a private half, which npm never receives" "$(hfree alpha/v1.0.0 "$LBP")|$(npm_reads)" "ok|0"
chk "G6 a guard missing its commit is refused" \
  "$( (cd "$LBC" && bash "$RS" half-free alpha alpha/v1.0.0) >/dev/null 2>&1 && echo ok || echo refused)" "refused"
NPM_PKG=$NPM_ALPHA xweb 1.3.0 "$FOREIGN"
lrenumber() { # -> renumbers lane alpha's build at LBW as alpha/v1.3.0-dev.1; prints EXIT=n on failure
  : >"$GH_LOG"
  (cd "$LBC" && git checkout -q --detach "$LBW" && CHANNEL=dev LANE_KEY=alpha DEV_VERSION=alpha/v1.3.0-dev.1 REPO_TYPE=none \
    bash "$RS" renumber) >"$WORK/lrenumber.log" 2>&1 || echo "EXIT=$?"
}
chk "G7 a lane renumber to a version its half cannot take is refused before any tag" \
  "$(lrenumber)|$(grep -c 'git/refs' "$GH_LOG" || true)" "EXIT=1|0"
sed -i "\\|^$NPM_ALPHA |d" "$CURL_DIR/docs"
chk "G7 and tags the build once it is free" \
  "$(lrenumber)|$(grep -c "^api repos/o/app/git/refs -f ref=refs/tags/alpha/v1.3.0-dev.1 -f sha=$LBW\$" "$GH_LOG")" "|1"
NPM_PKG=$NPM_ALPHA xweb 1.0.0 "$FOREIGN"
gn_free() { # <version> -> the extracted go-nested guard step at LBW, ok or EXIT=n
  (cd "$LBC" && git checkout -q --detach "$LBW" && CI_TOOLS="$ROOT/scripts" DIR=alpha VERSION="$1" GITHUB_SHA="$LBW" \
    bash "$WORK/gn-free.sh") >"$WORK/gnfree.log" 2>&1 && echo ok || echo "EXIT=$?"
}
chk "G8 go-nested checks the lane's version against its half's npm package" "$(gn_free alpha/v1.0.0)|$(gn_free alpha/v1.1.0)" "EXIT=1|ok"
chk "G8 after the lane's version is selected and before its tag, holding no token" \
  "$(fact '."gn-steps" | (index("Select lane version") < index("Check the half'"'"'s npm versions")) and (index("Check the half'"'"'s npm versions") < index("Tag + GitHub Release (lane)"))')|$(fact '."gn-free-if"')|$(fact '."gn-free-env" | has("GH_TOKEN")')" \
  "true|\${{ steps.lane.outputs.release == 'true' && steps.verdict.outputs.held == 'false' }}|false"
git -C "$LB" tag alpha/v1.3.0-dev.2 "$LBP"
git -C "$LBC" fetch -q --tags origin '+refs/heads/dev:refs/remotes/origin/dev'
NPM_PKG=$NPM_ALPHA xweb
: >"$CURL_DIR/log"
chk "K4 a private half npm never receives is never owed a dev build, so renumber publishes none" \
  "$(lsub "$LBP")|$(npm_reads)" 'version=alpha/v1.3.0-dev.2 dirs=[] |0'
out_b=$(lbarrier "$LBR1")
chk "K4 and the barrier holds nothing for it" "$out_b|$(npm_reads)" "|0"
sed -i "\\|^$NPM_ALPHA |d" "$CURL_DIR/docs"
# The renumber run publishes the subpackages the barrier would hold, from the
# root's renumbered build.
git -C "$XC" fetch -q --tags origin '+refs/heads/dev:refs/remotes/origin/dev'
rsub() { # <checkout> -> the outputs, or EXIT=n
  : >"$WORK/out"
  (cd "$XC" && git checkout -q --detach "$1" && CHANNEL=dev REPO_TYPE=go STATE="$(jq -nc --arg r "$XR1" '{".": {commit: $r, version: "v1.1.0"}}')" \
    GITHUB_OUTPUT="$WORK/out" bash "$RS" renumber-subpackages) >"$WORK/rsub.log" 2>&1 || {
      echo "EXIT=$?"
      return 0
    }
  tr '\n' ' ' <"$WORK/out"
}
xweb 1.1.0-dev.2 "$XW2"
chk "U23 a subpackage below the pending version is published from the build under its newest dev tag" \
  "$(rsub "$XW2")" 'version=v1.2.0-dev.1 dirs=["web"] '
# Ancestry reads 1 to 3 are the subpackage's state, 4 the change's to the build.
chk "U28 a change whose ancestry to the build git cannot tell publishes nothing, not read as newer" \
  "$(failing_git 'merge-base --is-ancestor *' 4 rsub "$XW2")|$(git_calls)" "EXIT=1|4"
chk_has "U28 and says git cannot tell" "$(cat "$WORK/rsub.log")" "git cannot tell whether $XW2 is an ancestor of HEAD"
xweb 1.1.0-dev.2 "$XW2" 1.2.0-dev.1 "$XW2"
chk "U23 one already above it is left alone" "$(rsub "$XW2")" 'version=v1.2.0-dev.1 dirs=[] '
xweb
chk "U23 as is a missing one, published from the build carrying its change" "$(rsub "$XW2")" 'version=v1.2.0-dev.1 dirs=["web"] '
chk "U27 a dev tag list git cannot read publishes no subpackage" "$(failing_tag_read 1 rsub "$XW2")" "EXIT=1"
chk_has "U27 and names the lane" "$(cat "$WORK/rsub.log")" "cannot read lane .'s dev tags"
chk "U27 nor does a build whose subpackages git cannot list" \
  "$(failing_git 'ls-tree -d --name-only *' 1 rsub "$XW2")|$(git_calls)" "EXIT=1|1"
chk_has "U27 and says so" "$(cat "$WORK/rsub.log")" "cannot list the subpackages of the build v1.2.0-dev.1"
chk "U27 nor a dev history git cannot walk for the subpackage's newest change" \
  "$(failing_git 'rev-list --first-parent refs/remotes/origin/dev -- *' 1 rsub "$XW2")|$(git_calls)" "EXIT=1|1"
chk_has "U27 and says so" "$(cat "$WORK/rsub.log")" "subpackage web: cannot tell whether npm serves its newest dev build"
chk "U23 a checkout that is not a dev build is refused" "$(rsub "$XD")" "EXIT=1"
git -C "$X" checkout -q dev
XW3=$(commit_in "$X" "feat(web): newest, unbuilt" web/mod.ts=v4)
git -C "$X" checkout -q main
git -C "$XC" fetch -q --tags origin '+refs/heads/dev:refs/remotes/origin/dev'
chk "U23 a change newer than the build is left to its own dev run" "$(rsub "$XW2")" 'version=v1.2.0-dev.1 dirs=[] '
chk_has "U23 and says so" "$(cat "$WORK/rsub.log")" "subpackage web: dev's change $XW3 is newer than the build v1.2.0-dev.1"
git -C "$X" checkout -q dev
commit_in "$X" "test(web): cover the newest" web/mod.test.ts=t >/dev/null
commit_in "$X" "fix: root after" main.go=v3 >/dev/null
git -C "$X" checkout -q main
git -C "$XC" fetch -q --tags origin '+refs/heads/dev:refs/remotes/origin/dev'
rsub "$XW2" >/dev/null
chk_has "U23 a later test-only or root-only commit is not the subpackage's change" "$(cat "$WORK/rsub.log")" \
  "subpackage web: dev's change $XW3 is newer than the build"
XCURL="$WORK/xcurl"
mkdir -p "$XCURL"
: >"$XCURL/ok"
: >"$SP_LOG"
git -C "$XC" checkout -q --detach "$XW2"
(cd "$XC" && env -u JSR_VERSION PATH="$BIN2:$PATH" CURL_DIR="$XCURL" CI_TOOLS="$ROOT/scripts" VERSION=v1.2.0-dev.1 CHANNEL=dev \
  DIRS='["web"]' bash "$WORK/rsub-publish.sh") >"$WORK/rsubpub.log" 2>&1 || fail "the renumber subpackage publish failed: $(cat "$WORK/rsubpub.log")"
chk "U23 the publish step puts each subpackage on npm's dev dist-tag from the build, with no JSR pin" \
  "$(grep -E '^(npm publish|published|npx)' "$SP_LOG" | tr '\n' ';')|$(cat "$SP_LOG.version")" \
  "npm publish --access public --tag dev @web;published v3;|1.2.0-dev.1"
# A subpackage whose only change is the repository's first commit: its change
# is that root commit, diffed against the empty tree.
Z="$WORK/hybrid-root"
git init -q -b main "$Z"
Z0=$(commit_in "$Z" "feat: initial" go.mod='module example.com/z' main.go=v1 web/mod.ts=v1 \
  web/jsr.json='{"name":"@o/web","version":"0.0.0"}' web/package.json='{"name":"@o/web","version":"0.0.0"}')
git -C "$Z" tag v1.0.0 "$Z0"
git -C "$Z" checkout -q -b dev
ZD=$(commit_in "$Z" "fix: root only" main.go=v2)
git -C "$Z" tag v1.1.0-dev.1 "$ZD"
ZR=$(GIT_COMMITTER_DATE=2026-10-01T12:00:00Z git -C "$Z" commit-tree "$ZD^{tree}" -p main -p "$ZD" -m "release: promote dev into main")
git -C "$Z" update-ref refs/heads/main "$ZR"
ZC="$WORK/hybrid-root-clone"
git clone -q "$Z" "$ZC"
git -C "$ZC" fetch -q --tags origin '+refs/heads/dev:refs/remotes/origin/dev'
chk "U24 the fixture's subpackage changed in the root commit alone" \
  "$(git -C "$Z" rev-list --first-parent dev -- web | tr '\n' ' ')|$(git -C "$Z" rev-list --max-parents=0 dev)" "$Z0 |$Z0"
zsub() { # -> renumber-subpackages' outputs at ZD, or EXIT=n
  : >"$WORK/out"
  (cd "$ZC" && git checkout -q --detach "$ZD" && CHANNEL=dev REPO_TYPE=go STATE="$(jq -nc --arg r "$ZR" '{".": {commit: $r, version: "v1.1.0"}}')" \
    GITHUB_OUTPUT="$WORK/out" bash "$RS" renumber-subpackages) >"$WORK/zsub.log" 2>&1 || {
      echo "EXIT=$?"
      return 0
    }
  tr '\n' ' ' <"$WORK/out"
}
xweb
chk "U24 with no dev build on npm it is published from the root build" "$(zsub)" 'version=v1.1.0-dev.1 dirs=["web"] '
chk_has "U24 naming the root commit as its change" "$(cat "$WORK/zsub.log")" \
  "subpackage web: publishing the build v1.1.0-dev.1 for dev's change $Z0"
xweb 1.0.0-dev.1 "$Z0"
chk "U24 a dev build of that root commit leaves it alone" "$(zsub)" 'version=v1.1.0-dev.1 dirs=[] '
chk "U24 an empty tree git cannot name publishes nothing, not a root change read from nothing" \
  "$(failing_git 'hash-object -t tree /dev/null' 1 zsub)|$(git_calls)" "EXIT=1|1"
chk_has "U24 and says it cannot tell" "$(cat "$WORK/zsub.log")" "subpackage web: cannot tell whether npm serves its newest dev build"
chk_lacks "U24 having diffed no range from an empty start" "$(cat "$WORK/zsub.log")" "MODE=paths needs FROM"
rm -f "$CURL_DIR/docs"

# ── A claim never proven: one version per commit, no change dropped ────────
# A root image or TS package's tag claims its version before the run's first
# write; the proof follows its last: the release/tag receipt on dev, the
# Release on stable. A run that died between leaves the claim unproven.
P="$WORK/claims"
git init -q -b dev "$P"
cp "$ROOT/configs/cliff-stable.toml" "$P/cliff.toml"
git -C "$P" add cliff.toml
P0=$(commit_in "$P" "feat: initial" Dockerfile='FROM scratch')
git -C "$P" tag v1.0.0 "$P0"
P1=$(commit_in "$P" "fix: merge one" app.sh=1)
git -C "$P" tag v1.1.0-dev.1 "$P1"
echo '[{"context":"release/tag/v1.1.0-dev.1","state":"success"}]' >"$GH_DIR/statuses-$P1.json"
P2=$(commit_in "$P" "fix: merge two, whose run claimed its version and died" app.sh=2)
git -C "$P" tag v1.1.0-dev.2 "$P2"
P3=$(commit_in "$P" "chore: sync the shared workflows" .github/workflows/ci.yaml='name: ci')
claims_at() { # <repo> <commit> <channel> [repo type] -> the unproven list, or EXIT=n
  git -C "$1" checkout -q --detach "$2"
  : >"$WORK/out"
  : >"$GH_LOG"
  (cd "$1" && CHANNEL="$3" REPO_TYPE="${4:-docker}" GITHUB_OUTPUT="$WORK/out" bash "$RS" claims) >"$WORK/claims.log" 2>&1 || {
    echo "EXIT=$?"
    return 0
  }
  outkey unproven
}
compute_at() { # <repo> <commit> <channel> <unproven> -> "dev_version|base|anchor_sha", or EXIT=n
  git -C "$1" checkout -q --detach "$2"
  : >"$WORK/cout"
  (cd "$1" && CHANNEL="$3" GO_LANES_JSON='[]' REPO_TYPE=docker CLIFF_BIN="$CLIFF" UNPROVEN="$4" \
    GITHUB_OUTPUT="$WORK/cout" bash "$COMPUTE") >"$WORK/compute.log" 2>&1 || {
      echo "EXIT=$?"
      return 0
    }
  printf '%s|%s|%s' "$(sed -n 's/^dev_version=//p' "$WORK/cout")" "$(sed -n 's/^base=//p' "$WORK/cout")" \
    "$(sed -n 's/^anchor_sha=//p' "$WORK/cout")"
}
changed_over() { # <repo> <channel> <anchor> <head> -> path-significance's root_changed for the run at head
  : >"$WORK/out"
  (cd "$1" && BEFORE="$4^1" HEAD="$4" ANCHOR_SHA="$3" CHANNEL="$2" REPO_TYPE=docker SUBPACKAGES_JSON='[]' GO_LANES_JSON='[]' \
    GITHUB_OUTPUT="$WORK/out" GITHUB_STEP_SUMMARY=/dev/null bash "$ROOT/scripts/path-significance.sh") >/dev/null 2>&1 \
    || fail "path-significance failed in the claims fixture"
  outkey root_changed
}
chk "V1 a dev run reads the claims nearer HEAD than the newest proven dev tag" "$(claims_at "$P" "$P3" dev)" "v1.1.0-dev.2"
chk "V1 reading each tagged commit's statuses once, back to the proven one" \
  "$(grep -c '/statuses?per_page=100' "$GH_LOG")|$(grep -c "commits/$P1/statuses" "$GH_LOG")" "2|1"
echo '[{"context":"release/tag/v1.1.0-dev.2","state":"success"}]' >"$GH_DIR/statuses-$P2.json"
chk "V1 a claim with its receipt is proven" "$(claims_at "$P" "$P3" dev)|$(grep -c '/statuses?' "$GH_LOG")" "|1"
rm "$GH_DIR/statuses-$P2.json"
chk "V1 a Go root's tag is its own publication, so it reads nothing" "$(claims_at "$P" "$P3" dev go)|$(wc -l <"$GH_LOG")" "|0"
touch "$GH_DIR/fail-statuses"
chk "V1 statuses GitHub cannot read stop the run" "$(claims_at "$P" "$P3" dev)" "EXIT=1"
rm "$GH_DIR/fail-statuses"
chk_has "V1 and say so" "$(cat "$WORK/claims.log")" "so whether v1.1.0-dev.2 was published is not guessed"
# A fresh attempt at the claimed commit (all its jobs rerun): its version is the
# claim, measured from the last proven tag, so it publishes.
chk "V2 a run at the claimed commit publishes the claimed version" "$(compute_at "$P" "$P2" dev v1.1.0-dev.2)" \
  "v1.1.0-dev.2|v1.1.0|$P1"
chk "V2 over a range with the commit's shipped change" "$(changed_over "$P" dev "$P1" "$P2")" "true"
# The next commit numbers past the claim and ships the claimed commit's change.
chk "V3 a later commit never anchors at an unproven tag and numbers past it" "$(compute_at "$P" "$P3" dev v1.1.0-dev.2)" \
  "v1.1.0-dev.3|v1.1.0|$P1"
chk "V3 so a sync-only commit still ships the merge the claim left unpublished" "$(changed_over "$P" dev "$P1" "$P3")" "true"
chk "V3 which an anchor at the claim would have dropped" "$(changed_over "$P" dev "$P2" "$P3")" "false"
chk "V4 an unproven entry that is no root version tag is refused" "$(compute_at "$P" "$P3" dev yamlenv/v1.0.0)" "EXIT=1"
chk_has "V4 by name" "$(cat "$WORK/compute.log")" "unproven tag 'yamlenv/v1.0.0' is not a root version tag"
# Stable: the Release is the proof.
S="$WORK/claims-stable"
git init -q -b main "$S"
cp "$ROOT/configs/cliff-stable.toml" "$S/cliff.toml"
git -C "$S" add cliff.toml
S0=$(commit_in "$S" "feat: initial" Dockerfile='FROM scratch')
git -C "$S" tag v1.0.0 "$S0"
touch "$GH_DIR/release-v1.0.0"
S1=$(commit_in "$S" "fix: a stable fix whose run claimed v1.0.1 and died" app.sh=1)
git -C "$S" tag v1.0.1 "$S1"
chk "V5 a stable run reads its commit's tag and the highest as unproven with no Release" "$(claims_at "$S" "$S1" stable)" "v1.0.1"
touch "$GH_DIR/release-v1.0.1"
chk "V5 and a tag with its Release as proven" "$(claims_at "$S" "$S1" stable)" ""
rm "$GH_DIR/release-v1.0.1"
chk "V6 a stable run at the claimed commit publishes the claimed version" \
  "$(compute_at "$S" "$S1" stable v1.0.1 | cut -d'|' -f2,3)" "v1.0.1|$S0"
chk "V6 over a range with the commit's shipped change" "$(changed_over "$S" stable "$S0" "$S1")" "true"
receipts_at() { # <commit> <unproven> -> the repairs, or EXIT=n
  local state
  state=$(jq -nc --arg c "$S1" '{".": {h_tag: "v1.0.1", h_commit: $c, repair_kind_note: ""}}')
  git -C "$S" checkout -q --detach "$1"
  : >"$WORK/out"
  (cd "$S" && STATE="$state" REPO_TYPE=docker UNPROVEN="$2" GITHUB_OUTPUT="$WORK/out" bash "$RS" receipts) >"$WORK/receipts.log" 2>&1 || {
    echo "EXIT=$?"
    return 0
  }
  outkey repairs
}
chk "V7 the claimed commit's own run owes no repair: it publishes the version" "$(receipts_at "$S1" v1.0.1)" "[]"
chk_has "V7 saying so" "$(cat "$WORK/receipts.log")" "v1.0.1 is claimed here with no Release, so this run publishes it"
S2=$(commit_in "$S" "fix: a later main commit" app.sh=2)
chk "V8 a later stable run refuses an unproven tag elsewhere, which no repair can complete" "$(receipts_at "$S2" v1.0.1)" "EXIT=1"
chk_has "V8 naming the claimed commit and the rerun that publishes it" "$(cat "$WORK/receipts.log")" \
  "v1.0.1 is claimed at $S1 with no Release, so its release run did not finish publishing it, and no repair can. Re-run all jobs of the release run of $S1, which publishes v1.0.1, then rerun this run."
chk "V8 a proven tag elsewhere is repaired as before" "$(receipts_at "$S2" "" | jq -r '.[0].tag')" "v1.0.1"
claims_wiring() { # -> per root computation: job|claims before every cliff config step|claims holds the token|compute's unproven input
  python3 - "$RELEASE_YAML" <<'PY'
import sys, yaml
jobs = yaml.safe_load(open(sys.argv[1]))["jobs"]
out = []
for job, cliff in (("detect", "Compute version (cliff)"), ("renumber", "Compute lane version (cliff)"),
                   ("renumber-ts", "Compute version (cliff)")):
    steps = jobs[job]["steps"]
    names = [s.get("name") for s in steps]
    if "Read the version claims" not in names:
        out.append(f"{job}: no claims step")
        continue
    at = names.index("Read the version claims")
    config = [i for i, s in enumerate(steps) if "git-cliff" in str(s.get("uses", "")) + str(s.get("run", ""))]
    out.append("|".join([job, str(all(i > at for i in config)), str("GH_TOKEN" in steps[at].get("env", {})),
                         next(s for s in steps if s.get("name") == cliff)["with"].get("unproven", "")]))
receipts = next(s for s in jobs["detect"]["steps"] if s.get("name") == "Read release receipts")
out.append(receipts["env"].get("UNPROVEN", ""))
print(";".join(out))
PY
}
chk "V9 every root computation reads the claims first, before any step runs the cliff config, and the receipts read them too" \
  "$(claims_wiring)" \
  'detect|True|True|${{ steps.claims.outputs.unproven }};renumber|True|True|${{ steps.claims.outputs.unproven }};renumber-ts|True|True|${{ steps.claims.outputs.unproven }};${{ steps.claims.outputs.unproven }}'

# ── Wiring ───────────────────────────────────────────────────────────────────
chk "W1 pending promotions are read on every run" "$(fact '."if:Find pending promotions"')" ""
chk "W1 numbering runs only when something is pending" \
  "$(fact '."if:Install git-cliff for promotion numbering"')|$(fact '."if:Number pending promotions"')" \
  "\${{ steps.pending.outputs.any == 'true' }}|\${{ steps.pending.outputs.any == 'true' }}"
chk "W1 receipts are read on stable runs" "$(fact '."if:Read release receipts"')" "\${{ steps.channel.outputs.channel == 'stable' }}"
chk "W3 the compute action reads the root's pending range" "$(fact '."cliff-with"."pending-in-range"')" "\${{ steps.pending.outputs.root_in_range || 'false' }}"
chk "W3 and the root's pending version on dev" "$(fact '."cliff-with"."pending-version"')" \
  "\${{ steps.channel.outputs.channel == 'dev' && steps.number.outputs.root_version || '' }}"
chk "W3 pending promotions are numbered before the version" \
  "$(fact '.names | (index("Number pending promotions") < index("Compute version (cliff)"))')" "true"
chk "W4 the lane compute reads its pending range" "$(fact '."lanecliff-with"."pending-in-range"')" \
  "\${{ fromJSON(needs.detect.outputs.lane_state || '{}')[matrix.dir].in_range && 'true' || 'false' }}"
chk "W3 the root's pending commit on dev floors its change level" "$(fact '."cliff-with"."pending-commit"')" \
  "\${{ steps.channel.outputs.channel == 'dev' && steps.pending.outputs.root_commit || '' }}"
chk "W4 a lane's pending version and commit come from one lane_state row" \
  "$(fact '."lanecliff-with" | ."pending-version" + " " + ."pending-commit"')" \
  "\${{ needs.detect.outputs.channel == 'dev' && fromJSON(needs.detect.outputs.lane_state || '{}')[matrix.dir].version || '' }} \${{ needs.detect.outputs.channel == 'dev' && fromJSON(needs.detect.outputs.lane_state || '{}')[matrix.dir].commit || '' }}"
chk "W28 renumber's compute reads the lane's pending version and commit from one row" \
  "$(fact '."renumber-cliff-with" | ."pending-version" + " " + ."pending-commit"')" \
  "\${{ fromJSON(needs.detect.outputs.lane_state)[matrix.key].version }} \${{ fromJSON(needs.detect.outputs.lane_state)[matrix.key].commit }}"
chk "W28 and so does renumber-ts's" \
  "$(fact '."renumber-ts-cliff-with" | ."pending-version" + " " + ."pending-commit"')" \
  "\${{ fromJSON(needs.detect.outputs.lane_state)['.'].version }} \${{ fromJSON(needs.detect.outputs.lane_state)['.'].commit }}"
lane_select() { # <anchor> [base] [cliff's release] -> release|version|gh calls of a stable lane run
  : >"$WORK/out"
  : >"$GH_LOG"
  DIR=yamlenv CHANNEL=stable BASE="${2-yamlenv/v9.9.9}" DEV_VERSION=yamlenv/v9.9.9-dev.1 \
    LATEST=yamlenv/v9.9.8 ANCHOR_SHA="$1" CLIFF_RELEASE="${3:-true}" GITHUB_SHA=head GITHUB_OUTPUT="$WORK/out" \
    bash "$WORK/lane-select.sh" >/dev/null 2>&1 || echo "EXIT=$?"
  printf '%s|%s|%s' "$(outkey release)" "$(outkey version)" "$(wc -l <"$GH_LOG")"
}
chk "W4 a stable lane run past its tag releases the lane's base" "$(lane_select older)" "true|yamlenv/v9.9.9|0"
chk "W4 at a tagged HEAD it releases nothing and leaves the Release to the repair job" "$(lane_select head)" "false|yamlenv/v9.9.9|0"
chk "W4 a lane that releases no version yet releases nothing" "$(lane_select "" "" false)" "false||0"
chk "W4 an empty base of any other run is refused" "$(lane_select "" "")" "EXIT=1
||0"
chk "W4 and holds no token" "$(fact '."lane-select-env" | has("GH_TOKEN")')" "false"
chk_has "W5 the barrier runs on stable runs with a promotion in range" "$(fact '."jobif:barrier"')" \
  "needs.detect.outputs.channel == 'stable' && needs.detect.outputs.in_range_any == 'true'"
chk "W5 and may dispatch" "$(fact '."perms:barrier".actions')" "write"
chk_has "W6 renumber runs in renumber mode only" "$(fact '."jobif:renumber"')" "needs.detect.outputs.mode == 'renumber'"
chk_has "W6 repair runs only on repairs owed" "$(fact '."jobif:repair"')" "needs.detect.outputs.repairs != '[]'"
chk_has "W6 as does its notes job" "$(fact '."jobif:repair-notes"')" "needs.detect.outputs.repairs != '[]'"
GATE="!cancelled() && needs.detect.result == 'success' && (needs.repair.result == 'success' || needs.repair.result == 'skipped') && (needs.barrier.result == 'success' || needs.barrier.result == 'skipped')"
for job in docker go ts go-nested; do
  want="detect claim repair barrier"
  case "$job" in go) want="detect repair barrier" ;; go-nested) want="detect repair barrier resolve" ;; esac
  chk "W7 $job waits for the repair and the barrier, an image or TS root job for the claim too, go-nested for its lanes' verdicts" "$(fact ".\"needs:$job\" | join(\" \")")" "$want"
  chk_has "W7 $job runs when both were skipped" "$(fact ".\"jobif:$job\"")" "$GATE"
done
chk_has "W7 go-nested publishes nothing in renumber mode" "$(fact '."jobif:go-nested"')" "needs.detect.outputs.mode != 'renumber'"
chk "W8 receipts are recorded on stable runs only, once verify-publish succeeded and no job failed or was cancelled" "$(fact '."jobif:receipts"')" \
  "always() && needs.verify-publish.result == 'success' && needs.detect.outputs.channel == 'stable' && !contains(needs.*.result, 'failure') && !contains(needs.*.result, 'cancelled')"
chk "W8 in a job after the readback, its steps unconditional" \
  "$(fact '."needs:receipts" | join(" ")')|$(fact '."receipts-step-ifs" | join("")')" "detect docker go ts subpackage go-nested lane-halves verify-publish|"
chk "W8 that job alone holds the statuses scope" "$(fact '."perms:receipts" | tojson')" '{"contents":"read","statuses":"write"}'
chk "W8 verify-publish keeps a read-only token" "$(fact '."perms:verify-publish" | tojson')" '{"contents":"read"}'
chk "W8 and records no receipt itself" "$(fact '."vp-steps" | join(",")')" "Checkout,Check out the ci source,Setup Python,Verify published artifacts"
chk "W13 a TS root's renumber publishes in its own job, with OIDC, once a version is handed on" \
  "$(fact '."jobif:renumber-npm"')|$(fact '."needs:renumber-npm" | join(" ")')|$(fact '."perms:renumber-npm"."id-token"')" \
  "\${{ needs.renumber-ts.outputs.npm_version != '' }}|detect renumber-ts|write"
chk "W13 from the version and build renumber-ts handed on" \
  "$(fact '."renumber-outputs" | "\(.npm_version) \(.npm_commit)"')|$(fact '."renumber-npm-env".DEV_VERSION')|$(fact '."renumber-npm-target-env".EXPECT_COMMIT')" \
  "\${{ steps.handoff.outputs.version }} \${{ steps.handoff.outputs.commit }}|\${{ needs.renumber-ts.outputs.npm_version }}|\${{ needs.renumber-ts.outputs.npm_commit }}"
chk "W13 renumber-ts is one job for the TS root in renumber mode, computing then handing on" \
  "$(fact '."jobif:renumber-ts"')|$(fact '."renumber-ts-steps" | join(",")')" \
  "\${{ needs.detect.outputs.mode == 'renumber' && needs.detect.outputs.type == 'ts' }}|Checkout,Check out the ci source,Setup Python,Check out the newest build,Read the version claims,Compute version (cliff),Hand the version on"
chk "W13 and the renumber matrix skips the TS root and exports nothing" \
  "$(fact '."renumber-if"."Check out the newest build"')|$(fact '."renumber-matrix-outputs"')" \
  "\${{ matrix.key != '.' || needs.detect.outputs.type != 'ts' }}|false"
chk "W20 no job reads an output off a matrix job" "$(fact '."matrix-output-reads" | join(" ")')" ""
chk "W23 a renumber run publishes the subpackages after the root renumber, with OIDC and no other write scope" \
  "$(fact '."needs:renumber-subpackages" | join(" ")')|$(fact '."perms:renumber-subpackages" | tojson')" \
  'detect renumber-tag renumber-npm|{"contents":"read","id-token":"write"}'
chk "W23 once the root renumber succeeded or had nothing to do, in renumber mode, in a repo with subpackages" \
  "$(fact '."rsub-gate" | [.[]] | map(tostring) | join(" ")')" "true true false false false false"
chk "W23 checking the newest build out, selecting, then publishing through the shared script" \
  "$(fact '."rsub-steps" | join(",")')|$(grep -c 'publish-subpackage.sh' "$WORK/rsub-publish.sh")" \
  "Checkout,Check out the ci source,Setup Python,Check out the newest build,Select the subpackages,Setup Node.js,Publish the subpackages|1"
chk "W23 selecting only at a build, publishing only what was selected, on the dev channel" \
  "$(fact '."rsub-if"."Select the subpackages"')|$(fact '."rsub-if"."Publish the subpackages"')|$(fact '."rsub-env"."Publish the subpackages" | "\(.CHANNEL) \(.VERSION) \(.DIRS)"')" \
  "\${{ steps.target.outputs.commit != '' }}|\${{ steps.plan.outputs.dirs != '' && steps.plan.outputs.dirs != '[]' }}|dev \${{ steps.plan.outputs.version }} \${{ steps.plan.outputs.dirs }}"
chk "W30 a renumber run publishes each lane's half after the lane renumber, with OIDC and no other write scope" \
  "$(fact '."rh-needs" | join(" ")')|$(fact '."rh-perms" | tojson')|$(fact '."rh-strategy" | tojson')" \
  'detect renumber-tag|{"contents":"read","id-token":"write"}|{"fail-fast":false,"matrix":{"lane":"${{ fromJSON(needs.detect.outputs.go_halves) }}"}}'
chk "W30 once the lane renumber succeeded or had nothing to do, in renumber mode, in a repo with halves" \
  "$(fact '."rh-gate" | map(tostring) | join(" ")')" "true true false false false"
chk "W30 checking the lane's newest build out, selecting, then publishing through the shared script" \
  "$(fact '."rh-steps" | join(",")')|$(grep -c 'publish-subpackage.sh' "$WORK/rh-publish.sh")" \
  "Checkout,Check out the ci source,Setup Python,Check out the newest build,Name the lane's verdict,Fetch the lane's verdict,Read the lane's verdict,Select the half,Setup Node.js,Publish the half|1"
chk "W30 for the leg's lane, selecting only at a build and publishing only what was selected, on the dev channel" \
  "$(fact '."rh-env"."Check out the newest build".LANE_KEY')|$(fact '."rh-env"."Select the half".LANE_KEY')|$(fact '."rh-if"."Select the half"')|$(fact '."rh-if"."Publish the half"')|$(fact '."rh-env"."Publish the half" | "\(.CHANNEL) \(.VERSION) \(.DIRS)"')" \
  "\${{ matrix.lane }}|\${{ matrix.lane }}|\${{ steps.verdict.outputs.held == 'false' }}|\${{ steps.plan.outputs.dirs != '' && steps.plan.outputs.dirs != '[]' }}|dev \${{ steps.plan.outputs.version }} \${{ steps.plan.outputs.dirs }}"
chk "W13 checking that build out and installing before it tags" \
  "$(fact '."renumber-npm-steps" | join(",")')" "Checkout,Check out the ci source,Move the ci source out of the package,Setup Python,Check out the numbered build,Setup Node.js,Install dependencies,Renumber"
chk "W14 an image repair installs the pinned cosign" "$(fact '."repair-if"."Install Cosign"')|$(fact '."repair-cosign"' | grep -c 'install-tool.sh" "$RUNNER_TEMP/bin" cosign$')" \
  "\${{ matrix.site == 'docker' }}|1"
chk "W14 and reads back every registry the run wrote" "$(fact '."repair-env".REGISTRIES')" '${{ needs.detect.outputs.registries }}'
chk "W14 and asks about the ancestors whose image a tag re-tagged, as the digest walk judged them" \
  "$(fact '."repair-env".EXCLUDE_RE')|$(fact '."repair-env".SUBPACKAGES_JSON')" \
  '${{ needs.detect.outputs.exclude_re }}|${{ needs.detect.outputs.subpackages }}'
chk "W15 the barrier knows which registries a dev build writes" "$(fact '."barrier-env".REPO_TYPE')" '${{ needs.detect.outputs.type }}'
# The step itself, with release-state.sh stubbed: it logs the caller's workflow ref and
# dispatches that file by name, and refuses a ref naming another repository's workflow.
mkdir -p "$WORK/barrier-tools"
printf '%s\n' 'echo "barrier WORKFLOW=$WORKFLOW"' >"$WORK/barrier-tools/release-state.sh"
ln -s "$ROOT/scripts/gha-log.sh" "$WORK/barrier-tools/gha-log.sh"
hold() { (GITHUB_REPOSITORY=o/app GITHUB_WORKFLOW_REF="$1" CI_TOOLS="$WORK/barrier-tools" bash "$WORK/barrier-step.sh") 2>&1 || echo "EXIT=$?"; }
chk "W15 the barrier logs the caller's workflow ref and dispatches the caller's file" \
  "$(hold o/app/.github/workflows/release.yaml@refs/heads/main)" \
  "caller workflow: o/app/.github/workflows/release.yaml@refs/heads/main
barrier WORKFLOW=release.yaml"
chk "W15 and refuses a ref naming the called workflow's own repository" \
  "$(hold cplieger/ci/.github/workflows/release.yaml@refs/tags/v3)" \
  "caller workflow: cplieger/ci/.github/workflows/release.yaml@refs/tags/v3
::error::GITHUB_WORKFLOW_REF names cplieger/ci/.github/workflows/release.yaml@refs/tags/v3, no workflow of o/app, so the barrier has nothing to dispatch
EXIT=1"
chk "W16 a repair owing subpackages completes them in repair-publish, one leg per such repair" \
  "$(fact '."repair-publish-matrix"')|$(fact '."repair-publish-steps" | join(",")')" \
  "\${{ fromJSON(needs.detect.outputs.repair_publishes) }}|Checkout,Check out the ci source,Setup Node.js,Complete the subpackages"
chk_has "W16 which runs only when one is owed" "$(fact '."jobif:repair-publish"')" "needs.detect.outputs.repair_publishes != '[]'"
chk "W16 detect exports that list" "$(fact '.outputs.repair_publishes')" '${{ steps.receipts.outputs.repair_publishes }}'
chk "W16 after the Release and before the readback, which reads them too" \
  "$(fact '."needs:repair-publish" | join(" ")')|$(fact '."needs:repair" | join(" ")')|$(fact '."repair-env".SUBPACKAGES')" \
  "detect repair-release|detect repair-notes repair-release repair-publish|\${{ matrix.subpackages || '[]' }}"
chk "W16 with OIDC for npm and JSR" "$(fact '."perms:repair-publish" | tojson')" '{"contents":"read","id-token":"write"}'
chk "W16 the subpackage job publishes through the shared script" \
  "$(fact '."subpkg-steps" | join(",")')|$(grep -c 'publish-subpackage.sh' "$WORK/subpkg-new.sh")" \
  "Checkout,Setup Node.js,Check out the ci source,Setup Python,Hand off with the root tag,Publish subpackage to npm + JSR|1"
chk "W16 every jsr CLI pin, the publish-surface check's too, is one Renovate-tracked version" \
  "$(fact '."jsr-pins" | length')|$(fact '."surface-jsr-pins" == ."jsr-pins"')|$(fact '."jsr-pin-sites"')" "1|true|5"
chk "W17 docker-release leaves the receipt to release.yaml when subpackages share the version" \
  "$(fact '."docker-with"."defer-receipt"')|$(fact '."dr-defer".default')" "\${{ needs.detect.outputs.subpackages_to_publish != '[]' }}|false"
chk_has "W17 and its receipt job honours it" "$(fact '."dr-receipt-if"')" "&& !inputs.defer-receipt"
chk "W18 only the root ts and the image finalize jobs run the cliff config while holding OIDC" \
  "$(fact '."oidc-config" | join(" ")')" "docker-release.yaml:finalize release.yaml:ts"
chk "W18 the jobs that render, compute or read back hold no OIDC" \
  "$(fact '."perms:repair-notes" | tojson')|$(fact '."perms:repair" | tojson')|$(fact '."perms:renumber" | has("id-token")')|$(fact '."perms:renumber-ts" | tojson')" \
  '{"contents":"read"}|{"contents":"read","statuses":"write"}|false|{"contents":"read"}'
chk "W18 and only the publishing jobs hold a write scope a poisoned GITHUB_PATH could reach after the config" \
  "$(fact '."write-config" | join(" ")')" "docker-release.yaml:finalize release.yaml:go release.yaml:go-nested release.yaml:ts"
chk "W18 the repair renders to a file it hands on as an artifact of its own tag" \
  "$(fact '."repair-render-out"')|$(fact '."repair-upload".path')|$(fact '."repair-upload".name')|$(fact '."repair-fetch".name')" \
  'true|${{ runner.temp }}/notes/NOTES.md|${{ steps.release.outputs.artifact }}|${{ steps.release.outputs.artifact }}'
chk "W18 and the Release is written by a job that checks out and runs nothing of the repository" \
  "$(fact '."repair-release-steps" | join(",")')|$(fact '."perms:repair-release" | tojson')|$(fact '."needs:repair-release" | join(" ")')" \
  'Check out the ci source,Setup Python,Check the Release,Fetch the notes,Fetch the assets,Publish the missing Release|{"contents":"write"}|detect repair-notes repair-assets'
chk_has "W18 from that file" "$(fact '."repair-publish-run"')" '--notes-file "$RUNNER_TEMP/notes/NOTES.md"'
release_check() { # <job> -> its missing output for v9.9.9, or EXIT=n
  local rt
  rt=$(mktemp -d "$WORK/rt.XXXXXX")
  : >"$WORK/out"
  (RUNNER_TEMP="$rt" CI_TOOLS="$ROOT/scripts" TAG=v9.9.9 GITHUB_OUTPUT="$WORK/out" bash "$WORK/$1-check.sh") \
    >"$WORK/check.log" 2>&1 || echo "EXIT=$?"
  outkey missing
}
for job in repair-notes repair-release; do
  touch "$GH_DIR/release-v9.9.9"
  chk "W22 $job reads a present Release as present" "$(release_check "$job")" "false"
  rm "$GH_DIR/release-v9.9.9"
  chk "W22 $job reads only a 404 as missing" "$(release_check "$job")" "true"
  touch "$GH_DIR/fail-release"
  chk "W22 $job fails on any other read error" "$(release_check "$job")" "EXIT=1"
  chk_has "W22 naming the Release read" "$(cat "$WORK/check.log")" "could not determine whether Release v9.9.9 exists"
  rm "$GH_DIR/fail-release"
done
rex() { bash "$ROOT/scripts/release-exists.sh" v9.9.9 2>"$WORK/rex.err" || echo "EXIT=$?"; }
touch "$GH_DIR/release-v9.9.9"
chk "W22 release-exists.sh reads a published Release as present" "$(rex)" "present"
rm "$GH_DIR/release-v9.9.9"
chk "W22 and only a 404 as absent" "$(rex)" "absent"
touch "$GH_DIR/fail-release"
chk "W22 any other failure is no answer" "$(rex)" "EXIT=1"
chk_has "W22 said on stderr with the error" "$(cat "$WORK/rex.err")" \
  "::error::could not determine whether Release v9.9.9 exists:
ghrest.py: GET repos/o/app/releases/tags/v9.9.9: HTTP 502"
rm "$GH_DIR/fail-release"
chk "W21 every job that writes a registry, a tag or a Release on a stable run is simulated" \
  "$(fact '."stable-writers" | join(" ")')" "claim docker go ts subpackage unclaim go-nested lane-halves"
# An image or TS root's version is claimed right after detect, before either
# gate, so a push during the build cannot take it, and the unclaim job then
# runs whatever the gates did: it deletes a claim nothing was written under
# (test-docker-release.sh D-CL22, D-CL24). A Go root tags in its own job.
for t in docker go ts; do
  claim="claim " unclaim=" unclaim"
  [ "$t" != go ] || claim="" unclaim=""
  chk "W21 a $t repo publishes once both gates passed or were skipped" \
    "$(fact ".\"gate-sim\".\"$t repair=success barrier=success\"")|$(fact ".\"gate-sim\".\"$t repair=skipped barrier=skipped\"")" \
    "${claim}$t subpackage${unclaim} go-nested lane-halves|${claim}$t subpackage${unclaim} go-nested lane-halves"
  for g in "repair=failure barrier=skipped" "repair=skipped barrier=failure" "repair=cancelled barrier=skipped"; do
    chk "W21 a $t repo writes nothing but its root's claim and its check when $g" "$(fact ".\"gate-sim\".\"$t $g\"")" "${claim}${unclaim# }"
  done
done
for t in docker ts; do
  chk "W21 a $t root's claim job that failed after claiming publishes nothing, and its claim is checked" \
    "$(fact ".\"gate-sim\".\"$t claim=failure\"")" "unclaim"
done
chk "W21 a TS root's subpackage-only release publishes the subpackage with no root claim" \
  "$(fact '."gate-sim"."ts subpackage only"')" "subpackage"
chk "W21 a root-less repo releases only its lanes, whatever the root's release flag" \
  "$(fact '."gate-sim"."none release=true"')|$(fact '."gate-sim"."none release=false"')" "go-nested lane-halves|go-nested lane-halves"
chk "W21 a lane's TS half publishes only when detect names it, and never in a renumber run" \
  "$(fact '."gate-sim"."none no halves"')|$(fact '."gate-sim"."none renumber"')" "go-nested|"
chk "W21 the subpackage job reads the claim and both gates itself" "$(fact '."needs:subpackage" | join(" ")')" "detect claim repair barrier docker ts go"
gate() { # <repair-notes result> <repair-release result> <repair-publish result> -> ok|refused
  NOTES=$1 RELEASE=$2 PUBLISH=$3 bash "$WORK/repair-gate.sh" >/dev/null 2>&1 && echo ok || echo refused
}
chk "W19 the repair records a receipt only after the notes, the Release and any subpackages" \
  "$(gate success success success) $(gate success success skipped) $(gate failure success skipped) $(gate success failure skipped) $(gate success skipped skipped) $(gate success success failure) $(gate skipped skipped skipped) $(gate success success cancelled)" \
  "ok ok refused refused refused refused refused refused"
chk "W19 reading the three results" "$(fact '."repair-gate-env" | "\(.NOTES) \(.RELEASE) \(.PUBLISH)"')" \
  '${{ needs.repair-notes.result }} ${{ needs.repair-release.result }} ${{ needs.repair-publish.result }}'
chk_has "W19 and runs whenever repairs are owed, so a failure there fails it" "$(fact '."jobif:repair"')" \
  "!cancelled() && needs.detect.outputs.repairs != '' && needs.detect.outputs.repairs != '[]'"
# ── Two-branch: an image repair publishes its Release with its assets ───────
chk "W24 detect exports the image repairs" "$(fact '.outputs.repair_images')" '${{ steps.receipts.outputs.repair_images }}'
chk "W24 repair-assets runs once per image repair, after detect alone" \
  "$(fact '."jobif:repair-assets"')|$(fact '."needs:repair-assets"')|$(fact '."repair-assets-call".matrix.include')" \
  "\${{ needs.detect.outputs.repair_images != '' && needs.detect.outputs.repair_images != '[]' }}|detect|\${{ fromJSON(needs.detect.outputs.repair_images) }}"
chk "W24 by calling docker-release.yaml, whose identity signs release assets, in its repair mode" \
  "$(fact '."repair-assets-call" | "\(.uses) \(.channel) \(."repair-tag")"')" \
  './.github/workflows/docker-release.yaml stable ${{ matrix.tag }}'
chk "W24 with the window inputs the tag's signing commits are read from" \
  "$(fact '."repair-assets-call" | "\(."exclude-re") \(.subpackages)"')" \
  '${{ needs.detect.outputs.exclude_re }} ${{ needs.detect.outputs.subpackages }}'
chk "W24 granting what docker-release.yaml's jobs declare, as the docker job does" \
  "$(fact '."perms:repair-assets" | tojson')" "$(fact '."perms:docker" | tojson')"
chk "W24 repair-release waits for the notes and accepts no image assets only when none were owed" \
  "$(fact '."jobif:repair-release"')" \
  "!cancelled() && needs.repair-notes.result == 'success' && (needs.repair-assets.result == 'success' || needs.repair-assets.result == 'skipped') && needs.detect.outputs.repairs != '' && needs.detect.outputs.repairs != '[]'"
chk "W24 and fetches the image's assets by their own tag's name" \
  "$(fact '."repair-fetch-assets" | "\(.if)|\(.name)|\(.path)"')" \
  "\${{ steps.release.outputs.missing == 'true' && matrix.site == 'docker' }}|\${{ steps.release.outputs.assets }}|\${{ runner.temp }}/assets"
chk "W24 publishing only a missing Release, per site" \
  "$(fact '."repair-release-publish" | "\(.if)|\(.SITE)|\(.TAG)"')" \
  "\${{ steps.release.outputs.missing == 'true' }}|\${{ matrix.site }}|\${{ matrix.tag }}"
rm -f "$GH_DIR/release-v9.9.9" "$GH_DIR/fail-release"
: >"$WORK/out"
(RUNNER_TEMP="$WORK" CI_TOOLS="$ROOT/scripts" TAG=v9.9.9 GITHUB_OUTPUT="$WORK/out" bash "$WORK/repair-release-check.sh") >/dev/null 2>&1
chk "W24 the check names the assets artifact of the same tag repair-assets uploads" \
  "$(outkey assets)" "$(bash "$RS" handoff-name repair-assets v9.9.9)"
PBIN="$WORK/pbin" PUB_DIR="$WORK/pub"
mkdir -p "$PBIN"
cat >"$PBIN/gh" <<'SH'
#!/usr/bin/env bash
# Refuses everything but the calls the publish step makes; a create records
# its asset arguments, which the by-tag read serves back minus PUB_DROP.
printf '%s\n' "$*" >>"$PUB_DIR/log"
case "$*" in
  "api --paginate repos/o/app/releases")
    cat "$PUB_DIR/releases.json"
    if [ -f "$PUB_DIR/releases.json.p2" ]; then cat "$PUB_DIR/releases.json.p2"; fi
    exit 0 ;;
  "api -X DELETE repos/o/app/releases/"*) exit 0 ;;
  "api repos/o/app/releases/tags/v9.9.9 --jq .assets[].name")
    grep -vxF "${PUB_DROP:-}" "$PUB_DIR/served" || true
    exit 0 ;;
esac
if [ "$1 $2" = "release create" ]; then
  shift 3
  : >"$PUB_DIR/served"
  while [ "$#" -gt 0 ]; do
    case "$1" in
      -R | --title | --notes-file) shift 2 ;;
      --verify-tag) shift ;;
      *) printf '%s\n' "${1##*/}" >>"$PUB_DIR/served"; shift ;;
    esac
  done
  exit 0
fi
echo "stub: unexpected gh $*" >&2
exit 22
SH
chmod 755 "$PBIN/gh"
python3 "$ROOT/scripts/gh_stub.py" "$PBIN"
publish_release() { # <site> [asset file ...] -> rc|the gh calls, one per line joined by ';'
  local rt rc=0 f
  rm -rf "$PUB_DIR"
  rt="$PUB_DIR/rt"
  mkdir -p "$rt/notes" "$rt/assets"
  echo notes >"$rt/notes/NOTES.md"
  echo '[]' >"$PUB_DIR/releases.json"
  if [ -f "$WORK/releases.page1" ]; then cp "$WORK/releases.page1" "$PUB_DIR/releases.json"; fi
  if [ -f "$WORK/releases.page2" ]; then cp "$WORK/releases.page2" "$PUB_DIR/releases.json.p2"; fi
  [ "$1" != docker ] || [ -n "${PUB_NO_LIST:-}" ] || : >"$rt/assets/binary-assets.txt"
  for f in "${@:2}"; do
    case "$f" in
      empty:*) : >"$rt/assets/${f#empty:}" ;;
      *) echo "bytes of $f" >"$rt/assets/$f" ;;
    esac
  done
  (cd "$WORK" && PATH="$PBIN:$PATH" PUB_DIR="$PUB_DIR" RUNNER_TEMP="$rt" GITHUB_REPOSITORY=o/app GH_TOKEN=t TAG=v9.9.9 SITE="$1" \
    CI_TOOLS="$ROOT/scripts" bash "$WORK/repair-release-publish.sh") >"$WORK/publish.log" 2>&1 || rc=$?
  echo "$rc|$(sed "s#$rt#RT#g" "$PUB_DIR/log" 2>/dev/null | paste -sd ';' -)"
}
SBOM_PAIR="sbom.spdx.json sbom.spdx.json.sigstore.json"
DASH="grafana-dashboard.json grafana-dashboard.json.sha256 grafana-dashboard.json.sigstore.json"
OAPI="openapi.json openapi.json.sha256 openapi.json.sigstore.json"
in_rt() { # <asset name...> -> the create's asset arguments
  local f
  for f; do printf ' RT/assets/%s' "$f"; done
}
LIST="api --paginate repos/o/app/releases"
CREATE="release create v9.9.9 -R o/app --verify-tag --title v9.9.9 --notes-file RT/notes/NOTES.md"
READ="api repos/o/app/releases/tags/v9.9.9 --jq .assets[].name"
# shellcheck disable=SC2086 # the asset lists are word lists
{
  chk "W25 an image Release is created once, with its SBOM and the SBOM's signature, then read back" \
    "$(publish_release docker $SBOM_PAIR)" "0|$LIST;$CREATE$(in_rt $SBOM_PAIR);$READ"
  chk "W25 and the dashboard, its checksum and its signature when the tag ships one" \
    "$(publish_release docker $SBOM_PAIR $DASH)" "0|$LIST;$CREATE$(in_rt $SBOM_PAIR $DASH);$READ"
  chk "W25 and openapi.json, its checksum and its signature when the tag's tree holds docs/openapi.json" \
    "$(publish_release docker $SBOM_PAIR $DASH $OAPI)" "0|$LIST;$CREATE$(in_rt $SBOM_PAIR $DASH $OAPI);$READ"
  chk "W25 a Release that reads back without openapi.json fails closed" \
    "$(PUB_DROP=openapi.json publish_release docker $SBOM_PAIR $OAPI | cut -d'|' -f1)" "1"
  chk_has "W25 naming it" "$(cat "$WORK/publish.log")" "::error::Release v9.9.9 is missing asset openapi.json"
  chk "W25 a document handed on without its signature publishes nothing" \
    "$(publish_release docker $SBOM_PAIR openapi.json openapi.json.sha256)" "1|"
  chk_has "W25 naming the signature" "$(cat "$WORK/publish.log")" "::error::openapi.json.sigstore.json is missing. v9.9.9 is not published without it."
  chk "W25 a missing SBOM signature publishes nothing" "$(publish_release docker sbom.spdx.json)" "1|"
  chk_has "W25 naming it" "$(cat "$WORK/publish.log")" "::error::sbom.spdx.json.sigstore.json is missing. v9.9.9 is not published without it."
  chk "W25 nor does a missing SBOM" "$(publish_release docker sbom.spdx.json.sigstore.json)" "1|"
  chk_has "W25 naming it" "$(cat "$WORK/publish.log")" "::error::sbom.spdx.json is missing. v9.9.9 is not published without it."
  chk "W25 nor an empty one" "$(publish_release docker empty:sbom.spdx.json sbom.spdx.json.sigstore.json)" "1|"
  chk "W25 nor assets handed on without the binary list" "$(PUB_NO_LIST=1 publish_release docker $SBOM_PAIR)" "1|"
  chk_has "W25 naming the list" "$(cat "$WORK/publish.log")" \
    "::error::binary-assets.txt is missing, so the binaries v9.9.9 carries are unknown. v9.9.9 is not published without it."
  chk "W25 a dashboard handed on without its signature publishes nothing" \
    "$(publish_release docker $SBOM_PAIR grafana-dashboard.json grafana-dashboard.json.sha256)" "1|"
  chk_has "W25 naming the signature" "$(cat "$WORK/publish.log")" "::error::grafana-dashboard.json.sigstore.json is missing"
  chk "W25 nor one handed on as its checksum alone" "$(publish_release docker $SBOM_PAIR grafana-dashboard.json.sha256)" "1|"
  chk_has "W25 naming the dashboard" "$(cat "$WORK/publish.log")" "::error::grafana-dashboard.json is missing"
  jq -n '[{id: 1, draft: false, tag_name: "v9.9.9"}, {id: 2, draft: true, tag_name: "v9.9.8"}]' >"$WORK/releases.page1"
  jq -n '[{id: 77, draft: true, tag_name: "v9.9.9"}]' >"$WORK/releases.page2"
  chk "W25 an orphaned draft of the tag, even on a later page, is deleted before the create" \
    "$(publish_release docker $SBOM_PAIR)" "0|$LIST;api -X DELETE repos/o/app/releases/77;$CREATE$(in_rt $SBOM_PAIR);$READ"
  rm "$WORK/releases.page1" "$WORK/releases.page2"
  chk "W25 a Release that reads back without an asset fails" \
    "$(PUB_DROP=sbom.spdx.json.sigstore.json publish_release docker $SBOM_PAIR | cut -d'|' -f1)" "1"
  chk_has "W25 naming it" "$(cat "$WORK/publish.log")" "::error::Release v9.9.9 is missing asset sbom.spdx.json.sigstore.json"
  chk "W25 every other site keeps its notes-only create" "$(publish_release go)" "0|$CREATE"
  chk "W25 even with files beside it" "$(publish_release lane $SBOM_PAIR)" "0|$CREATE"
}
# ── Every run: a Release read that is not a 404 is no answer ────────────────
RBIN="$WORK/rbin"
mkdir -p "$RBIN"
cat >"$RBIN/gh" <<'SH'
#!/usr/bin/env bash
# The tag exists at this commit; the by-tag Release read answers REL_READ.
printf '%s\n' "$*" >>"$REL_LOG"
case "$*" in
  "api repos/o/app/git/ref/tags/$VERSION --jq .object.sha") echo "$GITHUB_SHA"; exit 0 ;;
  "api repos/o/app/releases/tags/$VERSION")
    case "$REL_READ" in
      200) echo '{}'; exit 0 ;;
      404) echo '{"message":"Not Found"}'; echo 'gh: Not Found (HTTP 404)' >&2 ;;
      403) echo 'gh: API rate limit exceeded for user ID 1. (HTTP 403)' >&2 ;;
      *) echo "gh: HTTP $REL_READ" >&2 ;;
    esac
    exit 1 ;;
  "release create $VERSION --title $VERSION --notes-file NOTES.md") exit 0 ;;
esac
echo "stub: unexpected gh $*" >&2
exit 22
SH
chmod 755 "$RBIN/gh"
python3 "$ROOT/scripts/gh_stub.py" "$RBIN"
publish_site() { # <site> <read status> -> rc|the gh calls joined by ';'
  local d rc=0 rtag=v9.9.9 body="$WORK/publish-$1.sh"
  if [ "$1" = lane ]; then rtag=yamlenv/v9.9.9; fi
  d=$(mktemp -d "$WORK/ps.XXXXXX")
  echo notes >"$d/NOTES.md"
  : >"$d/log"
  # The tag step reaches tag-ref.sh's dev-line gate, which refuses a checkout it cannot read the
  # lane's dev tags from, as every real job's fetch-depth 0 checkout is.
  git -C "$d" init -q
  (cd "$d" && PATH="$RBIN:$PATH" REL_LOG="$d/log" REL_READ="$2" READBACK_SLEEP=0 GH_TOKEN=t GITHUB_REPOSITORY=o/app GITHUB_OUTPUT="$d/out" \
    GITHUB_REF_NAME=main GITHUB_SHA=c0ffee VERSION="$rtag" CHANNEL=stable CI_TOOLS="$ROOT/scripts" bash -e "$body") >"$WORK/ps.log" 2>&1 || rc=$?
  echo "$rc|$(paste -sd ';' "$d/log")"
}
chk "W26 no workflow reads a Release through gh release view, which bills GraphQL" "$(fact '."release-view-sites"')" "0 0"
for s in go ts lane; do
  rtag=v9.9.9
  if [ "$s" = lane ]; then rtag=yamlenv/v9.9.9; fi
  REF_S="api repos/o/app/git/ref/tags/$rtag --jq .object.sha" READ_S="api repos/o/app/releases/tags/$rtag"
  CREATE_S="release create $rtag --title $rtag --notes-file NOTES.md"
  # The tag step sources retry.sh and tag-ref.sh on every channel, so the checkout runs on every channel.
  # The go job moves the checkout out of the module before gorelease, so its tag step reads the moved copy.
  tools='${{ github.workspace }}/.cplieger-ci/scripts' move=none moved="leaves that source where it checked it out"
  # The ts job claims its tag in an earlier step, so its Release step reads no tag.
  pre="$REF_S;"
  if [ "$s" = go ]; then
    tools='${{ runner.temp }}/cplieger-ci/scripts' move='True||True'
    moved="moves that source to the runner temp dir before gorelease and the tag step, on every channel"
  elif [ "$s" = ts ]; then
    tools='${{ runner.temp }}/cplieger-ci/scripts' move='True||True' pre=""
    moved="moves that source out of the package before the claim and npm's publish, on every channel"
  fi
  chk "W26 the $s site runs the helper from the ci source it checked out first, on every channel" \
    "$(fact ".\"publish-tools:$s\"")" "$tools|.cplieger-ci|True|"
  chk "W26 the $s site $moved" "$(fact ".\"publish-move:$s\"")" "$move"
  chk "W26 the $s site leaves a present Release alone" "$(publish_site "$s" 200)" "0|$pre$READ_S"
  chk "W26 the $s site creates the Release on a 404, reading no draft listing" "$(publish_site "$s" 404)" \
    "0|$pre$READ_S;$CREATE_S"
  # ghrest.py's policy: a rate limit and an outage are each read four times, then fail.
  chk "W26 the $s site fails on a rate limit and creates nothing" "$(publish_site "$s" 403)" \
    "1|$pre$READ_S;$READ_S;$READ_S;$READ_S"
  chk_has "W26 naming the read and the limit" "$(cat "$WORK/ps.log")" \
    "::error::could not determine whether Release $rtag exists:
ghrest.py: GET repos/o/app/releases/tags/$rtag: HTTP 403 rate limited until"
  chk "W26 and on an outage" "$(publish_site "$s" 502)" "1|$pre$READ_S;$READ_S;$READ_S;$READ_S"
done
REL_LOG="$WORK/rex.log" REL_READ=403 READBACK_SLEEP=0 VERSION=v9.9.9 GITHUB_SHA=c0ffee PATH="$RBIN:$PATH" \
  bash "$ROOT/scripts/release-exists.sh" v9.9.9 >"$WORK/rex.out" 2>"$WORK/rex.err" || echo "EXIT=$?" >>"$WORK/rex.out"
chk "W26 release-exists.sh reads a rate limit as no answer, on stdout nothing a caller could read as absent" \
  "$(cat "$WORK/rex.out")" "EXIT=1"
chk "W27 only repair-assets passes repair-tag, which docker-release.yaml's repair-assets job alone reads" \
  "$(fact '."repair-tag-callers" | join(" ")')|$(fact '."dr-repair-assets-if"')" "repair-assets|\${{ inputs.repair-tag != '' }}"
chk_has "W27 and the docker receipt job runs on stable alone" "$(fact '."dr-receipt-if"')" "&& inputs.channel == 'stable' &&"
chk "W9 every git-cliff step is token-free" "$(fact '."token-free" | [.[] | length] | add')" "0"
chk "W9 every notes site renders through render-notes.sh" "$(fact '.renders | [.[]] | all')" "true"
chk "W9 and hands it detect's lane list, which decides whose break the notes carry" \
  "$(fact '."notes-lanes" | [.[]] | all')" "true"
chk "W10 the root kind line replaces the promotion note, read from pending" "$(fact '.outputs | has("promotion_note")')|$(fact '.outputs.release_kind_note')" \
  'false|${{ steps.pending.outputs.root_kind_note }}'
chk "W11 pending promotions join the publication on stable runs with one in range" "$(fact '."if:publish"')" \
  "steps.channel.outputs.channel == 'stable' && steps.pending.outputs.in_range_any == 'true'"
chk "W11 between the path diff and the release decision" "$(fact '."publish-after"')" "true"
for key in root_changed subpackages_to_publish; do
  chk "W11 detect publishes the joined $key" "$(fact ".outputs.$key")" \
    "\${{ steps.publish.outputs.$key || steps.ahead.outputs.$key || steps.changes.outputs.$key }}"
done
# go_modules_to_release also passes the stable run's hold (HB1).
chk "W11 Select version decides on the joined sets" \
  "$(fact '."select-env".ROOT_CHANGED')|$(fact '."select-env".SUBPACKAGES_TO_PUBLISH')" \
  '${{ steps.publish.outputs.root_changed || steps.ahead.outputs.root_changed || steps.changes.outputs.root_changed }}|${{ steps.publish.outputs.subpackages_to_publish || steps.ahead.outputs.subpackages_to_publish || steps.changes.outputs.subpackages_to_publish }}'
chk "A10 dev runs narrow the sets after the path diff, before the release decision" \
  "$(fact '."if:ahead"')|$(fact '."ahead-order"')" "\${{ steps.channel.outputs.channel == 'dev' }}|true"
chk "A10 from the path diff's own sets" \
  "$(fact '."ahead-env".ROOT_CHANGED')|$(fact '."ahead-env".SUBPACKAGES_TO_PUBLISH')|$(fact '."ahead-env".GO_MODULES_TO_RELEASE')" \
  '${{ steps.changes.outputs.root_changed }}|${{ steps.changes.outputs.subpackages_to_publish }}|${{ steps.changes.outputs.go_modules_to_release }}'
chk "W12 renumber checks the build out before computing its version" \
  "$(fact '."renumber-steps" | (index("Check out the newest build") < index("Compute lane version (cliff)"))')" "true"
chk "W12 and computes and hands on only when there is a build, of a nested lane only on its verdict that it resolves" \
  "$(fact '."renumber-if"."Compute lane version (cliff)"')|$(fact '."renumber-if"."Hand the version on"')" \
  "\${{ steps.target.outputs.commit != '' && (matrix.key == '.' || steps.resolve.outputs.held == 'false') }}|\${{ steps.target.outputs.commit != '' && (matrix.key == '.' || steps.resolve.outputs.held == 'false') }}"
chk "W12 a nested lane's build is checked, at the commit renumber-target checked out, before its version" \
  "$(fact '."renumber-steps" | [index("Check out the newest build"), index("Setup Go"), index("Check the lane resolves"), index("Record the verdict"), index("Hand the verdict on"), index("Compute lane version (cliff)"), index("Hand the version on")] | . == sort and all(. != null)')|$(fact '."rn-resolve"."Check the lane resolves" | "\(.id)|\(.if)|\(.DIR)|\(.REPO)"')|$(fact '."rn-resolve"."Setup Go".if')" \
  "true|resolve|\${{ steps.target.outputs.commit != '' && matrix.key != '.' }}|\${{ matrix.lane }}|\${{ github.repository }}|\${{ steps.target.outputs.commit != '' && matrix.key != '.' }}"
chk "W12 and its verdict handed on as a release run's is, for the barrier and renumber-halves" \
  "$(fact '."rn-resolve"."Hand the verdict on" | "\(.if)|\(.name)|\(.path)|\(.overwrite)"')|$(fact '."rn-resolve"."Record the verdict" | "\(.if)|\(.HELD)|\(.CODE)"')|$(cmp -s "$WORK/rn-held.sh" "$WORK/gn-held.sh" && echo same)|$(cmp -s "$WORK/rn-resolve.sh" "$WORK/gn-resolve.sh" && echo same)" \
  "\${{ steps.resolve.outcome == 'success' }}|\${{ steps.held.outputs.artifact }}|\${{ runner.temp }}/held/held.json|true|\${{ steps.resolve.outcome == 'success' }}|\${{ steps.resolve.outputs.held }}|\${{ steps.resolve.outputs.code }}|same|same"
chk "W30 renumber-halves reads that verdict for the build it checked out" \
  "$(fact '."rh-verdict" | "\(.if)|\(."fetch-if")|\(."name-if")|\(.LANE)|\(.COMMIT)"')|$(grep -c '"$COMMIT"' "$WORK/rh-verdict.sh")" \
  "\${{ steps.target.outputs.commit != '' }}|\${{ steps.target.outputs.commit != '' }}|\${{ steps.target.outputs.commit != '' }}|\${{ matrix.lane }}|\${{ steps.target.outputs.commit }}|1"
chk "W12 renumber-tag re-selects, then tags, only the build handed on" \
  "$(fact '."renumber-tag-if"."Check out the numbered build"')|$(fact '."renumber-tag-if".Renumber')|$(fact '."renumber-tag-env"."Check out the numbered build".EXPECT_COMMIT')|$(fact '."renumber-tag-env".Renumber.DEV_VERSION')" \
  "\${{ steps.handoff.outputs.commit != '' }}|\${{ steps.handoff.outputs.commit != '' }}|\${{ steps.handoff.outputs.commit }}|\${{ steps.handoff.outputs.version }}"
chk "W12 reading the artifact its own leg of renumber wrote" \
  "$(fact '."renumber-upload".name')|$(fact '."renumber-fetch".name')|$(grep -c 'handoff-name renumber "$LANE_KEY"' "$WORK/renumber-write.sh")" \
  "\${{ steps.write.outputs.artifact }}|\${{ steps.name.outputs.artifact }}|1"
chk "W12 and running no cliff config" "$(fact '."renumber-tag-steps" | join(",")')" \
  "Checkout,Check out the ci source,Setup Python,Name the handoff,Fetch the handoff,Read the handoff,Check out the numbered build,Log in to GHCR,Renumber"
chk "W12 after every leg of renumber, whose write scopes it alone holds" \
  "$(fact '."needs:renumber-tag" | join(" ")')|$(fact '."perms:renumber" | tojson')|$(fact '."perms:renumber-tag" | tojson')" \
  'detect renumber|{"contents":"read"}|{"contents":"write","statuses":"write","packages":"write"}'
chk "T1 the caller pins the v3 pipeline by full commit" "$(fact '."tmpl-uses"')" "true"
chk "T1 with no with: key" "$(fact '."tmpl-with"')" "false"
chk "T1 and triggers on main and dev" "$(fact '."tmpl-push" | join(" ")')" "main dev"
chk "T2 the dispatch carries only the mode" "$(fact '."tmpl-inputs" | join(" ")')" "mode"
chk "T2 defaulting to normal" "$(fact '."tmpl-mode" | "\(.type) \(.default) \(.options | join(","))"')" "choice normal normal,renumber"
chk "T3 the caller grants the barrier's dispatch" "$(fact '."tmpl-perms".actions')" "write"

echo "PASS: release detect state machine ($PASS checks)"
