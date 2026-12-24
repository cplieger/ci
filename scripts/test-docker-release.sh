#!/usr/bin/env bash
# Probe of the release-path shell in docker-release.yaml (tag derivation, the
# promoted-digest step and promote-digest.sh, build args, the rebuild gate, the
# notes and previous-SBOM steps, the dev tag, the stable Release, the receipt) and
# release.yaml (changed paths, version selection, the kind line, the tag steps).
# Bodies are EXTRACTED at runtime and run in fixture repositories against stub
# curl, gh and cosign, so the test cannot drift from what ships. Expected
# values quoting workflow expressions are literal.
# shellcheck disable=SC2016
set -euo pipefail

export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null
export GIT_AUTHOR_NAME=probe GIT_AUTHOR_EMAIL=probe@example.invalid
export GIT_COMMITTER_NAME=probe GIT_COMMITTER_EMAIL=probe@example.invalid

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

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORKFLOW="$ROOT/.github/workflows/docker-release.yaml"
WORK="$(mktemp -d /tmp/docker-release-probe.XXXXXX)"
trap 'rm -rf "$WORK"' EXIT

# A copy of the scripts whose DEV_ONLY_REPOS is the stand-in devonly-app.
DEVONLY_TOOLS="$WORK/devonly-tools"
cp -a "$ROOT/scripts" "$DEVONLY_TOOLS"
python3 - "$DEVONLY_TOOLS/release_channels.py" <<'PY'
import re, sys
p = sys.argv[1]
text, n = re.subn(r"^DEV_ONLY_REPOS = frozenset\(\{[^}]*\}\)$", "DEV_ONLY_REPOS = frozenset({'devonly-app'})",
                  open(p).read(), flags=re.M)
assert n == 1, f"{p}: {n} DEV_ONLY_REPOS lines rewritten"
open(p, "w").write(text)
PY

# ── Extract the subjects ─────────────────────────────────────────────────────
RELEASE_YAML="$ROOT/.github/workflows/release.yaml"
python3 - "$WORKFLOW" "$RELEASE_YAML" "$WORK" <<'PY'
import sys, yaml

wf, release, out = sys.argv[1], sys.argv[2], sys.argv[3]
jobs = yaml.safe_load(open(wf))["jobs"]
rjobs = yaml.safe_load(open(release))["jobs"]
wanted = {
    "caller": {"Refuse a caller outside the two-branch model": "caller.sh"},
    "prepare": {
        "Derive version tags": "derive.sh",
        "Verify root module path": "modpath.sh",
        "Resolve promoted digest": "promote.sh",
        "Resolve build args": "buildargs.sh",
        "Compute build matrix": "matrix.sh",
        "Scope a rebuild-only release": "scope.sh",
    },
    "rebuild-gate": {
        "Verify the compared release's attestation": "gateprev.sh",
        "Compare the package sets": "gatecompare.sh",
    },
    "finalize": {
        "Verify the promoted build's signature and SBOM": "provenance.sh",
        "Read the promoted build's SBOM": "promotedsbom.sh",
        "Publish channel tags on GHCR": "manifest.sh",
        "Fetch the previous release's SBOM": "prevsbom.sh",
        "Generate release notes": "notes.sh",
        "Verify the claim": "verify.sh",
        "Stage and sign the release assets": "stagesign.sh",
        "Create release": "createrel.sh",
        "Verify the release assets": "verifyassets.sh",
        "Publish dashboard OCI artifact": "dashpub.sh",
    },
    "receipt": {"Record the completion receipt": "receipt.sh"},
    "dev-receipt": {"Record the dev receipt": "dr-receipt.sh"},
    "repair-assets": {"Check the Release": "rassets-check.sh", "Sign the release assets": "rassets.sh"},
}
for job, steps in wanted.items():
    for step in jobs.get(job, {}).get("steps", []):
        name = step.get("name")
        if name in steps:
            open(f"{out}/{steps[name]}", "w").write(step["run"])
            env = step.get("env", {})
            open(f"{out}/{steps[name]}.env", "w").write("\n".join(sorted(env)) + "\n")
            open(f"{out}/{steps[name]}.envmap", "w").write("".join(f"{k}={v}\n" for k, v in sorted(env.items())))
            open(f"{out}/{steps[name]}.if", "w").write(str(step.get("if", "")))
# Gates and order the extracted bodies cannot show.
def names(job):
    return [s.get("name") for s in jobs[job]["steps"]]
def step_if(job, name):
    return " ".join(str(next(s for s in jobs[job]["steps"] if s.get("name") == name).get("if", "")).split())
fin = names("finalize")
prep = names("prepare")
wf_text = open(wf).read()
wf_inputs = yaml.safe_load(wf_text)[True]["workflow_call"]["inputs"]
gates = {
    "meta-if": step_if("prepare", "Extract metadata"),
    "prepare-cosign-if": step_if("prepare", "Install Cosign"),
    "promote-if": step_if("prepare", "Resolve promoted digest"),
    "prepare-cosign-order": prep.index("Install Cosign") < prep.index("Resolve promoted digest"),
    "prepare-cosign-run": next(s for s in jobs["prepare"]["steps"] if s.get("name") == "Install Cosign")["run"],
    "build-if": " ".join(str(jobs["build"]["if"]).split()),
    "prevsbom-if": step_if("finalize", "Fetch the previous release's SBOM"),
    "prevsbom-order": max(i for i, n in enumerate(fin) if n.startswith("Generate SBOM") or n == "Read the promoted build's SBOM")
    < fin.index("Fetch the previous release's SBOM") < fin.index("Generate release notes"),
    "sbom-readers-after": all(
        fin.index(w) < fin.index(r)
        for w in [n for n in fin if n.startswith("Generate SBOM")] + ["Read the promoted build's SBOM"]
        for r in ("Shipped package versions summary", "Stage and sign the release assets", "Attest SBOM to GHCR")
    ),
    "provenance-if": step_if("finalize", "Verify the promoted build's signature and SBOM"),
    "before-provenance": fin[: fin.index("Verify the promoted build's signature and SBOM")],
    "after-provenance": fin[fin.index("Verify the promoted build's signature and SBOM") + 1],
    "claim": fin[fin.index("Verify the promoted build's signature and SBOM") + 2],
    "first-write": fin[fin.index("Verify the promoted build's signature and SBOM") + 3],
    "promotedsbom-if": step_if("finalize", "Read the promoted build's SBOM"),
    "scan-ifs": sorted({
        " ".join(str(s.get("if", "")).split()) for s in jobs["finalize"]["steps"]
        if str(s.get("uses", "")).startswith("anchore/sbom-action@")
    }),
    "receipt-if": " ".join(str(jobs["receipt"]["if"]).split()),
    "receipt-needs": jobs["receipt"]["needs"],
    "receipt-perms": jobs["receipt"].get("permissions"),
    "receipt-step-ifs": [s.get("if", "") for s in jobs["receipt"]["steps"]],
    "vp-perms": jobs["verify-publish"].get("permissions"),
    "dev-receipt": {k: jobs.get("dev-receipt", {}).get(k) for k in ("needs", "permissions")}
    | {"if": " ".join(str(jobs.get("dev-receipt", {}).get("if", "")).split())},
    "prepare-if": str(jobs["prepare"].get("if", "")),
    "prepare-needs": jobs["prepare"].get("needs"),
    "caller-if": str(jobs["caller"].get("if", "")),
    "caller-needs": jobs["caller"].get("needs"),
    "caller-perms": jobs["caller"].get("permissions"),
    "caller-steps": names("caller"),
    "ra-if": str(jobs["repair-assets"].get("if", "")),
    "ra-needs": jobs["repair-assets"].get("needs"),
    "ra-perms": jobs["repair-assets"].get("permissions"),
    "ra-steps": names("repair-assets"),
    "ra-step-ifs": [
        str(s.get("if", ""))
        for s in jobs["repair-assets"]["steps"][[s.get("name") for s in jobs["repair-assets"]["steps"]].index("Check the Release") + 1:]
    ],
    "binaries-go-if": step_if("finalize", "Set up Go for the release binaries"),
    "binaries-go-order": fin.index("Set up Go for the release binaries") + 1 == fin.index("Stage and sign the release assets"),
    "binaries-go-with": next(s for s in jobs["finalize"]["steps"] if s.get("name") == "Set up Go for the release binaries")["with"],
    "ra-go-with": next(s for s in jobs["repair-assets"]["steps"] if s.get("name") == "Set up Go for the release binaries")["with"],
    "ra-upload": next(s for s in jobs["repair-assets"]["steps"] if s.get("name") == "Hand the assets on")["with"],
    "ra-cosign": next(s for s in jobs["repair-assets"]["steps"] if s.get("name") == "Install Cosign"),
    "repair-tag-default": wf_inputs["repair-tag"]["default"],
    "released": jobs["finalize"]["outputs"].get("released"),
    "inputs": sorted(wf_inputs),
    "jobs": sorted(jobs),
    "soak": wf_text.lower().count("soak"),
    "token-env": sorted(
        k for s in jobs["finalize"]["steps"]
        if s.get("name") in ("Fetch the previous release's SBOM", "Generate release notes")
        for k in s.get("env", {}) if k in ("GH_TOKEN", "GITHUB_TOKEN")
    ),
}
import json
# Which jobs a call starts, in either mode and with the given jobs failing: a
# job runs only if its condition survives the jobs that did not succeed, read
# as the runner would for the shapes used here (jobs are listed after their needs).
def call_runs(repair, failed=()):
    other_mode = "${{ inputs.repair-tag == '' }}" if repair else "${{ inputs.repair-tag != '' }}"
    down, ran = set(), []
    for name, job in jobs.items():
        cond = " ".join(str(job.get("if", "")).split())
        needs = job.get("needs") or []
        needs = [needs] if isinstance(needs, str) else needs
        if "always()" not in cond and "cancelled()" not in cond:
            hit = any(n in down for n in needs)
        else:
            hit = any(f"needs.{n}.result == 'success'" in cond for n in down)
        if hit or cond == other_mode:
            down.add(name)
            continue
        ran.append(name)
        if name in failed:
            down.add(name)
    return ran
gates["repair-call-runs"] = call_runs(True)
gates["repair-call-runs-refused"] = call_runs(True, {"caller"})
gates["release-call-runs-refused"] = call_runs(False, {"caller"})
gates["sarif-if"] = step_if("finalize", "Upload Trivy SARIF")
gates["build-steps"] = names("build")
it = jobs["image-test"]
it_step = {s.get("name"): s for s in it["steps"]}
gates["image-test"] = {
    "needs": it["needs"],
    "if": " ".join(str(it["if"]).split()),
    "permissions": it["permissions"],
    "steps": names("image-test"),
    "download": it_step["Download the amd64 digest"]["with"],
    "upload-name": next(s for s in jobs["build"]["steps"] if s.get("name") == "Upload digest")["with"]["name"],
    **{n: {"if": str(it_step[n].get("if", "")), "ref": it_step[n]["env"]["IMAGE_REF"], "run": it_step[n]["run"]}
       for n in ("Image smoke test", "Image test suite")},
}
open(f"{out}/image-ref.sh", "w").write(it_step["Resolve the image reference"]["run"])
# Every registry login on the release path, both workflows.
logins = []
for wname, wjobs in (("docker-release", jobs), ("release", rjobs)):
    for jname, job in wjobs.items():
        for step in job.get("steps") or []:
            if str(step.get("name", "")).startswith("Log in to"):
                tag = f"{wname}-{jname}-{step['name'].split()[-1].lower()}"
                logins.append(tag)
                open(f"{out}/login-{tag}.sh", "w").write(step.get("run", ""))
                open(f"{out}/login-{tag}.env", "w").write("".join(f"{k}={v}\n" for k, v in sorted((step.get("env") or {}).items())))
                open(f"{out}/login-{tag}.uses", "w").write(step.get("uses", ""))
gates["logins"] = logins
vp = next(s for s in jobs["verify-publish"]["steps"] if s.get("name") == "Verify published image")
open(f"{out}/vpimage.sh", "w").write(vp["run"])
open(f"{out}/vpimage.sh.envmap", "w").write("".join(f"{k}={v}\n" for k, v in sorted(jobs["verify-publish"]["env"].items())))
# The rebuild gate and the jobs it holds back.
gj = jobs["rebuild-gate"]
gates["gate"] = {
    "if": str(gj.get("if", "")),
    "needs": gj.get("needs"),
    "permissions": gj.get("permissions"),
    "outputs": gj.get("outputs"),
    "steps": [{k: s.get(k) for k in ("name", "uses", "with", "env", "run", "if", "continue-on-error")} for s in gj["steps"]],
}
gates["build-needs"] = jobs["build"]["needs"]
gates["finalize-needs"] = jobs["finalize"]["needs"]
gates["vp-needs"] = jobs["verify-publish"]["needs"]
gates["vp-if"] = " ".join(str(jobs["verify-publish"]["if"]).split())
gates["prepare-outputs"] = jobs["prepare"]["outputs"]
gates["prepare-src-if"] = step_if("prepare", "Check out the ci source")
gates["scope-if"] = step_if("prepare", "Scope a rebuild-only release")
gates["scope-after"] = [n for n in ("Check out the ci source", "Resolve promoted digest", "Resolve build args")
                        if prep.index(n) < prep.index("Scope a rebuild-only release")]
gates["scope-before-meta"] = prep.index("Scope a rebuild-only release") < prep.index("Extract metadata")
gates["build-push-args"] = next(s for s in jobs["build"]["steps"] if s.get("name") == "Build and push by digest")["with"]["build-args"]
def needs_of(name):
    n = jobs[name].get("needs") or []
    return [n] if isinstance(n, str) else n
def reaches(name, target, seen=()):
    return any(n == target or (n not in seen and reaches(n, target, seen + (n,))) for n in needs_of(name))
gates["write-reach"] = {
    name: reaches(name, "rebuild-gate")
    for name, job in jobs.items()
    if name != "repair-assets" and "write" in (job.get("permissions") or {}).values()
}
# The publish expressions, evaluated: prepare's and the gate's outputs
# substituted, every needed job successful.
import re


def dgx(expr, o):
    e = " ".join(str(expr).split())
    e = e[3:-2] if e.startswith("${{") else e
    e = re.sub(r"needs\.(prepare|rebuild-gate|finalize)\.outputs\.(\w+)", lambda m: repr(o[m.group(1)][m.group(2)]), e)
    e = re.sub(r"needs\.[\w-]+\.result", "'success'", e)
    e = e.replace("!cancelled()", "True").replace("always()", "True")
    return eval(e.replace("&&", " and ").replace("||", " or "), {}, {})
publish_cases = {}
for publish, skip in (("true", "true"), ("true", ""), ("true", "false"), ("false", "")):
    o = {"prepare": {"publish": publish, "promote_digest": ""}, "rebuild-gate": {"skip": skip}, "finalize": {"claimed": "true"}}
    publish_cases[f"{publish}/{skip}"] = "|".join(
        str(dgx(x, o)).lower() for x in (jobs["finalize"]["env"]["PUBLISH"], jobs["build"]["if"], jobs["verify-publish"]["if"])
    )
gates["publish-cases"] = publish_cases
gates["sbom-sources"] = sorted(
    "image" if (s.get("with") or {}).get("image") else f"{s.get('name')}: not an image"
    for s in jobs["finalize"]["steps"] if str(s.get("uses", "")).startswith("anchore/sbom-action@")
)
gates["sbom-knobs"] = sorted(
    [f"docker-release input {i}" for i in wf_inputs if "sbom" in i]
    + [f"release.yaml detect output {k}" for k in rjobs["detect"]["outputs"] if "sbom" in k]
    + [f"release.yaml docker with {k}" for k in rjobs["docker"]["with"] if "sbom" in k]
)
policy = next(s for s in rjobs["detect"]["steps"] if s.get("id") == "policy")
open(f"{out}/policy.sh", "w").write(policy["run"])
# finalize's condition per job outcome, and whether the run was cancelled, in
# a repository with no runner images (scripts/test_runner_release_steps.py has
# the runner images' cases).
def runs_when(expr, results, cancelled):
    e = " ".join(str(expr).split())
    e = e[3:-2] if e.startswith("${{") else e
    e = re.sub(r"needs\.prepare\.outputs\.runner-images", "''", e)
    e = re.sub(r"needs\.([\w-]+)\.result", lambda m: repr(results.get(m.group(1), "success")), e)
    e = e.replace("!cancelled()", repr(not cancelled)).replace("always()", "True")
    return eval(e.replace("&&", " and ").replace("||", " or "), {}, {})
gates["finalize-runs"] = {
    label: runs_when(jobs["finalize"]["if"], results, cancelled)
    for label, results, cancelled in (
        ("cancel-in-gate", {"rebuild-gate": "cancelled", "build": "skipped"}, True),
        ("gate-timeout", {"rebuild-gate": "cancelled", "build": "success"}, False),
        ("gate-failure", {"rebuild-gate": "failure", "build": "success"}, False),
        ("skip", {"build": "skipped", "image-test": "skipped"}, False),
        ("no-gate", {"rebuild-gate": "skipped", "build": "skipped", "image-test": "skipped"}, False),
        ("cancel-in-build", {"build": "cancelled", "image-test": "skipped"}, True),
        ("cancel-after-build", {"image-test": "skipped"}, True),
        ("cancel-in-tests", {"image-test": "cancelled"}, True),
        ("cancel-after-tests", {}, True),
        ("red-tests", {"image-test": "failure"}, False),
        ("no-amd64-leg", {"image-test": "skipped"}, False),
    )
}
# Every step that writes or reads Docker Hub or writes an image tag, with the
# gate that keeps it off the dev channel: an unclassified one reads UNGATED.
HUB_VERIFY = '"$CHANNEL" == stable && "$REGISTRIES" == *dockerhub*'
def tag_gate(job_name, job, step):
    cond = " ".join(str(step.get("if", "")).split())
    if "inputs.channel == 'stable'" in cond:
        return "stable-if"
    if job_name == "verify-publish" and HUB_VERIFY in (step.get("run") or ""):
        return "stable-shell"
    if (job_name == "finalize" and (step.get("env") or {}).get("TAGS") == "${{ needs.prepare.outputs.tags }}"
            and job.get("env", {}).get("PROMOTE_DIGEST") == "${{ needs.prepare.outputs.promote_digest }}"):
        return "prepare-tags-or-promoted"
    return "UNGATED"
gates["hub-and-tag-steps"] = [
    f"{jn}|{s.get('name')}|{tag_gate(jn, j, s)}"
    for jn, j in jobs.items()
    for s in j.get("steps") or []
    if re.search(r"docker\.io|DOCKERHUB|dockerhub", json.dumps({k: s.get(k) for k in ("run", "uses", "with", "env")}))
    or re.search(r"oras tag|imagetools create", s.get("run") or "")
]
gates["prepare-tags-output"] = jobs["prepare"]["outputs"]["tags"]
json.dump(gates, open(f"{out}/gates.json", "w"))
# The release-kind line: detect hands the root lane's sentence to every
# stable notes step, docker-release included.
open(f"{out}/detect-steps.txt", "w").write("".join(f"{s.get('name')}\n" for s in rjobs["detect"]["steps"]))
open(f"{out}/kind-output.txt", "w").write(str(rjobs["barrier"]["outputs"].get("kind_note", "")))
barrier_steps = [s.get("name") for s in rjobs["barrier"]["steps"]]
open(f"{out}/kind-last.txt", "w").write(str(barrier_steps[-1] == "Write the release's kind line"))
for job, name, file in (("claim", "Claim the version", "claim.sh"), ("barrier", "Write the release's kind line", "kind.sh")):
    step = next(s for s in rjobs[job]["steps"] if s.get("name") == name)
    open(f"{out}/{file}", "w").write(step["run"])
    open(f"{out}/{file}.envmap", "w").write("".join(f"{k}={v}\n" for k, v in sorted(step.get("env", {}).items())))
    open(f"{out}/{file}.if", "w").write(" ".join(str(step.get("if", "")).split()))
open(f"{out}/claim-job.json", "w").write(json.dumps({
    "needs": rjobs["claim"]["needs"], "permissions": rjobs["claim"]["permissions"],
    "if": " ".join(str(rjobs["claim"]["if"]).split()), "outputs": rjobs["claim"]["outputs"],
    "steps": [s.get("name") for s in rjobs["claim"]["steps"]],
}))
open(f"{out}/unclaim-job.json", "w").write(json.dumps({
    "needs": rjobs["unclaim"]["needs"], "permissions": rjobs["unclaim"]["permissions"],
    "if": " ".join(str(rjobs["unclaim"]["if"]).split()),
}))
ts_verify = next(s for s in rjobs["ts"]["steps"] if s.get("name") == "Verify the claim")
open(f"{out}/ts-verify.sh", "w").write(ts_verify["run"])
open(f"{out}/docker-with.json", "w").write(json.dumps({k: str(v) for k, v in rjobs["docker"]["with"].items()}))
for job in ("go", "ts"):
    notes = next(s for s in rjobs[job]["steps"] if s.get("name") == "Generate release notes")
    open(f"{out}/{job}-notes.env", "w").write(str(notes.get("env", {}).get("KIND_NOTE", "")))
    open(f"{out}/{job}-notes.sh", "w").write(notes["run"])
# The dev tag receipt: every dev tag path posts it, and every job that does
# holds the statuses scope, the caller template included.
for job, name in (("go", "Tag + GitHub Release"), ("go-nested", "Tag + GitHub Release (lane)")):
    step = next(s for s in rjobs[job]["steps"] if s.get("name") == name)
    open(f"{out}/{job}-tag.sh", "w").write(step["run"])
ts_names = [s.get("name") for s in rjobs["ts"]["steps"]]
ts_receipt = next((s for s in rjobs["ts"]["steps"] if s.get("name") == "Record the dev receipt"), {"run": "exit 99"})
open(f"{out}/ts-receipt.sh", "w").write(ts_receipt["run"])
open(f"{out}/ts-receipt.json", "w").write(json.dumps({
    "if": ts_receipt.get("if", ""),
    "after": ts_names[ts_names.index("Record the dev receipt") - 1] if "Record the dev receipt" in ts_names else "",
}))
# The handoff steps a superseded run takes before it publishes.
for job, name, file in (
    ("subpackage", "Hand off with the root tag", "sub-handoff.sh"),
    ("lane-halves", "Find the lane's tag", "lanetag.sh"),
):
    step = next(s for s in rjobs[job]["steps"] if s.get("name") == name)
    open(f"{out}/{file}", "w").write(step["run"])
handoff_ifs = {
    job: [s.get("name") for s in rjobs[job]["steps"] if "handoff" in str(s.get("if", "")) or "lanetag" in str(s.get("if", ""))]
    for job in ("ts", "subpackage", "lane-halves")
}
open(f"{out}/handoff-ifs.json", "w").write(json.dumps(handoff_ifs, sort_keys=True))
publish = next(s for s in rjobs["repair-release"]["steps"] if s.get("name") == "Publish the missing Release")
open(f"{out}/repair-publish.sh", "w").write(publish["run"])
perms = {job: sorted(rjobs[job].get("permissions") or {}) for job in ("go", "ts", "go-nested", "docker")}
perms["docker-release/finalize"] = sorted(jobs["finalize"].get("permissions") or {})
template = yaml.safe_load(open(release.replace("workflows/release.yaml", "workflow-templates/release.yml")))
perms["template/release"] = sorted(template["jobs"]["release"].get("permissions") or {})
open(f"{out}/statuses-scope.txt", "w").write("".join(f"{job}={'statuses' in p}\n" for job, p in sorted(perms.items())))
# The release decision: a subpackage-only change releases on both channels
# through the root tag job and builds the image for it (D-R10).
for name, fname in (("Detect changed paths", "changes.sh"), ("Select version", "select.sh")):
    step = next(s for s in rjobs["detect"]["steps"] if s.get("name") == name)
    open(f"{out}/{fname}", "w").write(step["run"])
    open(f"{out}/{fname}.env", "w").write("\n".join(sorted(step.get("env", {}))) + "\n")
for job in ("docker", "go", "ts", "subpackage"):
    open(f"{out}/{job}.if", "w").write(" ".join(str(rjobs[job].get("if", "")).split()))
open(f"{out}/subpackage.needs", "w").write(" ".join(rjobs["subpackage"]["needs"]))
# The docker job's gate and publish input, evaluated per detect outcome: the
# expression grammar used there is &&, ||, ==, != over outputs and results.
import re


def ghx(expr, o, claim=None):
    e = " ".join(str(expr).split())
    e = e[3:-2] if e.startswith("${{") else e
    e = re.sub(r"needs\.detect\.outputs\.(\w+)", lambda m: repr(o[m.group(1)]), e)
    e = re.sub(r"needs\.claim\.outputs\.(\w+)", lambda m: repr((claim or {}).get(m.group(1), "")), e)
    e = re.sub(r"needs\.\w+\.result", "'success'", e).replace("!cancelled()", "True")
    return eval(e.replace("&&", " and ").replace("||", " or "), {}, {})


cases = {}
for channel in ("dev", "stable"):
    for name, release, root, subs in (
        ("sub", "true", "false", '["web"]'),
        ("root", "true", "true", "[]"),
        ("none", "false", "false", "[]"),
    ):
        o = {"type": "docker", "channel": channel, "release": release, "root_changed": root,
             "subpackages_to_publish": subs}
        d = rjobs["docker"]
        # The claim job runs on its own condition and claims (a refused claim
        # is the D-CL cases'); a skipped job's outputs are empty.
        claim = {"claimed": "true"} if ghx(rjobs["claim"]["if"], o) else {}
        cases[f"{channel}/{name}"] = f"{bool(ghx(d['if'], o, claim))}|{ghx(d['with']['release-needed'], o, claim)}"
json.dump(cases, open(f"{out}/docker-gate.json", "w"))
claims = {}
for kind in ("docker", "ts", "go"):
    for name, release, root, subs in (
        ("root", "true", "true", "[]"),
        ("sub", "true", "false", '["web"]'),
        ("none", "false", "true", "[]"),
    ):
        o = {"type": kind, "release": release, "root_changed": root, "subpackages_to_publish": subs}
        claims[f"{kind}/{name}"] = bool(ghx(rjobs["claim"]["if"], o))
json.dump(claims, open(f"{out}/claim-gate.json", "w"))
PY

for f in derive modpath promote buildargs; do
  chk "D-P1 $f extracted" "$([ -s "$WORK/$f.sh" ] && echo yes || echo no)" "yes"
  chk "D-P2 $f is strict-mode" "$(head -1 "$WORK/$f.sh")" "set -euo pipefail"
  chk "D-P3 $f parses under bash" "$(bash -n "$WORK/$f.sh" 2>/dev/null && echo ok || echo bad)" "ok"
done
chk "D-P4 derive reads the four inputs" "$(tr '\n' ' ' <"$WORK/derive.sh.env")" \
  "CHANNEL CI_TOOLS DEV_VERSION RELEASE_NEEDED VERSION_INPUT "
chk "D-P4 the caller check reads the event's repository alone" "$(cat "$WORK/caller.sh.envmap" | tr '\n' ' ')" \
  'CI_TOOLS=${{ github.workspace }}/.cplieger-ci/scripts DEFAULT_BRANCH=${{ github.event.repository.default_branch }} REPO_FORK=${{ github.event.repository.fork }} REPO_NAME=${{ github.event.repository.name }} REPO_PRIVATE=${{ github.event.repository.private }} '
chk "D-P5 promote reads the exclusion list and the subpackages" "$(tr '\n' ' ' <"$WORK/promote.sh.env")" "CI_TOOLS EXCLUDE_RE SUBPACKAGES_JSON "
chk "D-P5 the subpackages are the caller's declared list" "$(sed -n 's/^SUBPACKAGES_JSON=//p' "$WORK/promote.sh.envmap")" '${{ inputs.subpackages }}'
chk_has "D-P5 promote runs the shared digest resolver" "$(cat "$WORK/promote.sh")" 'bash "$CI_TOOLS/promote-digest.sh" "$GITHUB_SHA"'
chk "D-P6 build args read the channel tag, in prepare" "$(tr '\n' ' ' <"$WORK/buildargs.sh.env")" "CI_TOOLS DOCKERFILE TAG "
# The extracted body sees only the TAG variable; what feeds it is an
# expression the shell cannot evaluate, so it is pinned by text: the channel
# tag prepare derived, never the stable base a dev build has not earned.
chk "D-P7 BUILD_VERSION is fed from the channel tag" \
  "$(sed -n 's/^TAG=//p' "$WORK/buildargs.sh.envmap")" '${{ steps.tags.outputs.tag }}'
# One evaluation feeds both builds, so the gate compares the image build would push.
chk "D-P7 prepare hands its build args on" "$(jq -r '."prepare-outputs"."build-args"' "$WORK/gates.json")" \
  '${{ steps.buildargs.outputs.build-args }}'
chk "D-P7 build and the rebuild gate both pass them" \
  "$(jq -r '."build-push-args"' "$WORK/gates.json")|$(jq -r '.gate.steps[] | select(.name == "Build the candidate image") | .with."build-args"' "$WORK/gates.json")" \
  '${{ needs.prepare.outputs.build-args }}|${{ needs.prepare.outputs.build-args }}'
# A re-tagged digest keeps the dev build's own version label and BUILD_VERSION
# because nothing builds or relabels it: both steps that would are skipped.
gate() { jq -r "$1" "$WORK/gates.json"; }
chk_has "D-P8 no metadata for a promoted digest" "$(gate '."meta-if"')" "steps.promote.outputs.promote_digest == ''"
chk_has "D-P8 no build for a promoted digest" "$(gate '."build-if"')" "needs.prepare.outputs.promote_digest == ''"
chk "D-P8 cosign reaches the digest walk on stable publishes only, before it runs" \
  "$(gate '."prepare-cosign-if"')|$(gate '."prepare-cosign-order"')" \
  "\${{ inputs.channel == 'stable' && steps.tags.outputs.publish == 'true' }}|true"
chk "D-P8 a stable run that publishes nothing re-tags no promoted digest" "$(gate '."promote-if"')" \
  "\${{ inputs.channel == 'stable' && steps.tags.outputs.publish == 'true' }}"
chk "D-P9 the inputs carry the kind line and the security merges, no promotion note" \
  "$(gate '.inputs | map(select(test("note|security"))) | join(" ")')" "release-kind-note security-shas"
chk "D-P10 the workflow says nothing of a soak" "$(gate '.soak')" "0"
policy_keys() { # <repo name> <spdx id> -> the policy step's output keys
  : >"$WORK/policy-out"
  (cd "$WORK" && CI_TOOLS="$ROOT/scripts" REPO_NAME="$1" REPO_SPDX_ID="$2" GITHUB_OUTPUT="$WORK/policy-out" bash "$WORK/policy.sh") >/dev/null
  sed 's/=.*//' "$WORK/policy-out" | tr '\n' ' '
}
chk "D-P11 every release SBOM scan reads the published image" "$(gate '."sbom-sources" | join(",")')" "image"
chk "D-P11 and runs only on a build, so a promotion scans nothing" "$(gate '."scan-ifs" | join(",")')" \
  "\${{ steps.claim.outputs.claimed == 'true' && steps.manifest.outputs.built == 'true' }}"
chk "D-P11 and no input, output or policy chooses another source" "$(gate '."sbom-knobs" | join(",")')" ""
chk "D-P11 the policy hands every image repository the same keys" \
  "$(policy_keys marotte AGPL-3.0)/$(policy_keys web-terminal-kiro MPL-2.0)/$(policy_keys docker-age Apache-2.0)" \
  "registries platforms syft_config image_licenses runner_image_licenses binaries /registries platforms syft_config image_licenses runner_image_licenses binaries /registries platforms syft_config image_licenses runner_image_licenses binaries "
policy_value() { # <repo name> <key> -> that key's value from the policy step
  : >"$WORK/policy-out"
  (cd "$WORK" && CI_TOOLS="$ROOT/scripts" REPO_NAME="$1" REPO_SPDX_ID=Apache-2.0 GITHUB_OUTPUT="$WORK/policy-out" bash "$WORK/policy.sh") >/dev/null
  sed -n "s/^$2=//p" "$WORK/policy-out"
}
chk "D-P12 grelot's Release carries its client as binaries, and no other repository's does" \
  "$(policy_value grelot binaries)|$(policy_value marotte binaries)|$(policy_value knell binaries)" "grelot=./cmd/grelot||"
chk "D-P13 manade's four runner images carry GitHub's runner and Docker's binaries, and no other repository names one" \
  "$(policy_value manade runner_image_licenses)|$(policy_value marotte runner_image_licenses)" \
  '{"base":"GPL-3.0-or-later AND MIT AND Apache-2.0","build":"GPL-3.0-or-later AND MIT AND Apache-2.0","browser":"GPL-3.0-or-later AND MIT AND Apache-2.0","docker":"GPL-3.0-or-later AND MIT AND Apache-2.0"}|{}'

# ── Stub curl: the anonymous GHCR token and manifest HEADs ───────────────────
# BUILT lists the commits that have a `sha-<commit>` tag on the registry;
# PKGS lists "<image> <digest>" and TAGS "<image>:<tag> <digest>" lines that
# exist. CURL_DOWN makes every registry read fail as a network error, and
# TOKEN_STATUS=403 is GHCR's answer for a package that does not exist yet.
BIN="$WORK/bin"
mkdir -p "$BIN"
export BUILT="$WORK/built" PKGS="$WORK/pkgs" TAGS="$WORK/tags" CURL_DOWN="" TOKEN_STATUS=200
export NPM_LOG="$WORK/npm.log" NPM_DIST_DEV="" NPM_DOWN=""
: >"$PKGS"
: >"$TAGS"
cat >"$BIN/curl" <<'SH'
#!/bin/sh
OUT=
URL=
FAIL=0
CODE=0
take_out=0
take_w=0
for a in "$@"; do
  if [ "$take_out" = 1 ]; then
    OUT=$a
    take_out=0
    continue
  fi
  if [ "$take_w" = 1 ]; then
    [ "$a" = '%{http_code}' ] || { printf 'stub: unexpected -w %s\n' "$a" >&2 && exit 22; }
    CODE=1
    take_w=0
    continue
  fi
  case $a in
    -o) take_out=1 ;;
    -w) take_w=1 ;;
    --*) ;;
    -*f*) FAIL=1 ;;
    http*) URL=$a ;;
  esac
done
# RETRIED_503 prints the 503 a retried read answered first, as curl --retry does.
answer() { # <status> [digest]
  [ -z "${RETRIED_503:-}" ] || [ "$FAIL" = 1 ] || printf 'HTTP/2 503\r\nDocker-Content-Digest: sha256:stale\r\n\r\n'
  if [ "$1" != 200 ]; then
    [ "$FAIL" = 1 ] && exit 22
    printf 'HTTP/2 %s\r\n\r\n' "$1"
    exit 0
  fi
  printf 'HTTP/2 200\r\nDocker-Content-Digest: %s\r\n\r\n' "$2"
  exit 0
}
case "$URL" in
  https://registry.npmjs.org/*)
    # npm's abbreviated packument: NPM_DIST_DEV is its dev dist-tag, absent
    # a 404; NPM_DOWN answers nothing. NPM_LOG records each read.
    printf '%s\n' "$URL" >>"$NPM_LOG"
    [ -z "${NPM_DOWN:-}" ] || exit 7
    status=404 body='{"error":"Not found"}'
    [ -z "${NPM_DIST_DEV:-}" ] || status=200 body="{\"dist-tags\":{\"dev\":\"${NPM_DIST_DEV}\"}}"
    if [ -n "$OUT" ]; then printf '%s\n' "$body" >"$OUT"; else printf '%s\n' "$body"; fi
    [ "$CODE" = 0 ] || printf '%s' "$status"
    exit 0
    ;;
  https://github.com/orhun/*)
    : >"$OUT"
    exit 0
    ;;
  */token?*)
    body='{"token":"stub"}'
    [ "$TOKEN_STATUS" = 200 ] || body='{"errors":[{"code":"DENIED","message":"requested access to the resource is denied"}]}'
    [ "$TOKEN_STATUS" = 200 ] || [ "$FAIL" = 0 ] || exit 22
    if [ -n "$OUT" ]; then printf '%s\n' "$body" >"$OUT"; else printf '%s\n' "$body"; fi
    [ "$CODE" = 0 ] || printf '%s' "$TOKEN_STATUS"
    exit 0
    ;;
esac
case "$URL" in
  https://ghcr.io/v2/*/manifests/*) ;;
  *)
    printf 'stub: unexpected url %s\n' "$URL" >&2
    exit 22
    ;;
esac
[ -z "$CURL_DOWN" ] || exit 7
image=${URL#*/v2/}
image=${image%%/manifests/*}
ref=${URL##*/manifests/}
case "$ref" in
  sha-*)
    sha=${ref#sha-}
    if grep -qx "$sha" "$BUILT"; then
      answer 200 "sha256:$(printf '%s' "$sha" | cut -c1-12)0000"
    fi
    answer 404
    ;;
  sha256:*)
    if grep -qx "$image $ref" "$PKGS"; then answer 200 "$ref"; fi
    answer 404
    ;;
  *)
    d=$(awk -v k="$image:$ref" '$1 == k { print $2 }' "$TAGS")
    [ -n "$d" ] && answer 200 "$d"
    answer 404
    ;;
esac
SH
chmod 755 "$BIN/curl"

# ── Stub cosign: which build signed and attested an image ────────────────────
# A run pushes sha-<commit> before it signs and attests, so a run that died in
# between left a digest GHCR serves and nothing vouches for. The stub answers
# "<verify|verify-attestation> <digest> <commit>" lines of PROV_OK, for this
# workflow's identity in owner/app only; PROV_DOWN answers no verdict at all.
PBIN="$WORK/pbin"
mkdir -p "$PBIN"
export PROV_OK="$WORK/prov-ok" PROV_LOG="$WORK/prov.log"
cat >"$PBIN/cosign" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >>"$PROV_LOG"
id='--certificate-oidc-issuer https://token.actions.githubusercontent.com --certificate-identity-regexp ^https://github\.com/cplieger/ci/\.github/workflows/docker-release\.yaml@ --certificate-github-workflow-repository owner/app --certificate-github-workflow-sha'
case "$*" in
  "verify $id "*) verb=verify ;;
  "verify-attestation --type spdxjson $id "*) verb=verify-attestation ;;
  *) echo "stub: unexpected cosign $*" >&2; exit 22 ;;
esac
[ -z "${PROV_DOWN:-}" ] || {
  echo "Error: Get https://rekor.sigstore.dev: read: connection reset by peer" >&2
  exit 1
}
sha=${*: -2:1} ref=${*: -1}
grep -qxF "$verb ${ref##*@} $sha" "$PROV_OK" 2>/dev/null && exit 0
echo "Error: no matching signatures: expected GitHub Workflow SHA not found in certificate" >&2
exit 1
SH
chmod 755 "$PBIN/cosign"

run_step() { # <script> -> runs it with GITHUB_OUTPUT/STEP_SUMMARY captured; prints stdout+stderr
  : >"$WORK/out"
  : >"$WORK/summary"
  PATH="$PBIN:$BIN:$PATH" GITHUB_OUTPUT="$WORK/out" GITHUB_STEP_SUMMARY="$WORK/summary" CI_TOOLS="${CI_TOOLS:-$ROOT/scripts}" \
    RUNNER_TEMP="$WORK" REGISTRY=ghcr.io IMAGE_NAME=owner/app GITHUB_REPOSITORY=owner/app REPO_NAME="${REPO_NAME-app}" READBACK_SLEEP=0 \
    SUBPACKAGES_JSON="${SUBPACKAGES_JSON-[]}" bash "$WORK/$1" 2>&1 || echo "EXIT=$?"
}
out() { # <key> -> value from GITHUB_OUTPUT
  sed -n "s/^$1=//p" "$WORK/out" | head -1
}

# ── Derive version tags ──────────────────────────────────────────────────────
export CHANNEL=dev VERSION_INPUT=v1.3.0 DEV_VERSION=v1.3.0-dev.4 RELEASE_NEEDED=true
run_step derive.sh >/dev/null
chk "D-V1 dev tag is the dev version" "$(out tag)" "v1.3.0-dev.4"
chk "D-V2 dev publishes when a version is due" "$(out publish)" "true"
chk "D-V3 dev keeps the stable base for vX.Y" "$(out minor)" "v1.3"
RELEASE_NEEDED=false
run_step derive.sh >/dev/null
chk "D-V4 dev rerun at a tagged commit publishes nothing" "$(out publish)" "false"
DEV_VERSION=""
RELEASE_NEEDED=true
chk_has "D-V5 dev without dev-version refuses" "$(run_step derive.sh)" "EXIT=1"
export CHANNEL=stable DEV_VERSION="" RELEASE_NEEDED=false
run_step derive.sh >/dev/null
chk "D-V6 stable tag is the stable version" "$(out tag)" "v1.3.0"
chk "D-V7 stable publishes nothing without a release" "$(out publish)" "false"
RELEASE_NEEDED=true
run_step derive.sh >/dev/null
chk "D-V9 stable release publishes" "$(out publish)" "true"
chk_has "D-V9 stable meta tags carry latest" "$(sed -n '/^meta_tags<<EOF$/,/^EOF$/p' "$WORK/out")" "type=raw,value=latest"
export CHANNEL=nightly
chk_has "D-V10 an unknown channel refuses" "$(run_step derive.sh)" "EXIT=1"
# The highest-priority rule is what metadata-action writes into
# org.opencontainers.image.version, so a build from source is labelled with
# its version on either channel, never with `sha-<commit>`.
top_rule() { sed -n '/^meta_tags<<EOF$/,/^EOF$/p' "$WORK/out" | grep -o 'type=[^,]*,[^,]*,priority=[0-9]*' | awk -F',priority=' '$2 + 0 > max { max = $2 + 0; rule = $1 } END { print rule }'; }
export CHANNEL=stable DEV_VERSION="" RELEASE_NEEDED=true
run_step derive.sh >/dev/null
chk "D-V11 the stable version tag has the highest priority" "$(top_rule)" "type=raw,value=v1.3.0"
export CHANNEL=dev DEV_VERSION=v1.3.0-dev.4
run_step derive.sh >/dev/null
chk "D-V11 the dev version tag has the highest priority" "$(top_rule)" "type=raw,value=v1.3.0-dev.4"
dev_rules=$(sed -n '/^meta_tags<<EOF$/,/^EOF$/p' "$WORK/out" | sed '1d;$d')
chk "D-V1b a dev build is tagged its dev version, dev and sha-<commit> only" "$(tr '\n' ' ' <<<"$dev_rules")" \
  "type=raw,value=v1.3.0-dev.4,priority=500 type=raw,value=dev,priority=400 type=sha,format=long,priority=100 "
chk "D-V1b never latest, vX or vX.Y" "$(grep -cE 'value=(latest|v1|v1\.3),' <<<"$dev_rules" || true)" "0"
unset CHANNEL VERSION_INPUT DEV_VERSION RELEASE_NEEDED

# ── The caller check, ahead of both modes ────────────────────────────────────
caller_refused() { # <default branch> <private> <fork>
  local said
  said=$(DEFAULT_BRANCH=$1 REPO_PRIVATE=$2 REPO_FORK=$3 run_step caller.sh)
  chk_has "D-V12 a caller with default branch '$1', private $2, fork $3 is refused" "$said" \
    "::error::docker-release.yaml publishes only from a public, non-fork repository whose default branch is dev (this one: default branch ${1:-<unknown>}, private $2, fork $3)"
  chk "D-V12 failing the step, having written no output" "$(tail -n1 <<<"$said")|$(wc -c <"$WORK/out" | tr -d ' ')" "EXIT=1|0"
}
caller_refused main false false
caller_refused master false false
caller_refused dev true false
caller_refused dev false true
caller_refused "" false false
for ref in refs/heads/dev refs/heads/main; do
  chk "D-V12 a public, non-fork caller whose default branch is dev passes on $ref" \
    "$(GITHUB_REF=$ref DEFAULT_BRANCH=dev REPO_PRIVATE=false REPO_FORK=false run_step caller.sh)" ""
done
for ref in refs/heads/feature/probe refs/tags/v1.2.3 refs/pull/7/merge ""; do
  said=$(GITHUB_REF=$ref DEFAULT_BRANCH=dev REPO_PRIVATE=false REPO_FORK=false run_step caller.sh)
  chk_has "D-V12 a run on '${ref:-<unset>}' is refused" "$said" \
    "::error::docker-release.yaml publishes only from refs/heads/dev or refs/heads/main, not ${ref:-<unknown>}."
  chk "D-V12 failing the step on '${ref:-<unset>}', having written no output" \
    "$(tail -n1 <<<"$said")|$(wc -c <"$WORK/out" | tr -d ' ')" "EXIT=1|0"
done
DEVONLY_MAIN="::error::docker-release.yaml publishes nothing from refs/heads/main of devonly-app, a dev-only repository (DEV_ONLY_REPOS in scripts/release_channels.py of the ci repository)."
said=$(REPO_NAME=devonly-app CI_TOOLS="$DEVONLY_TOOLS" GITHUB_REF=refs/heads/main DEFAULT_BRANCH=dev REPO_PRIVATE=false REPO_FORK=false run_step caller.sh)
chk_has "D-V12 a dev-only repository's main is refused" "$said" "$DEVONLY_MAIN"
chk "D-V12 failing the step on a dev-only main, having written no output" \
  "$(tail -n1 <<<"$said")|$(wc -c <"$WORK/out" | tr -d ' ')" "EXIT=1|0"
chk "D-V12 a dev-only repository passes on dev" \
  "$(REPO_NAME=devonly-app CI_TOOLS="$DEVONLY_TOOLS" GITHUB_REF=refs/heads/dev DEFAULT_BRANCH=dev REPO_PRIVATE=false REPO_FORK=false run_step caller.sh)" ""
chk "D-V12 a repository outside the set passes on main" \
  "$(CI_TOOLS="$DEVONLY_TOOLS" GITHUB_REF=refs/heads/main DEFAULT_BRANCH=dev REPO_PRIVATE=false REPO_FORK=false run_step caller.sh)" ""
said=$(REPO_NAME='' GITHUB_REF=refs/heads/dev DEFAULT_BRANCH=dev REPO_PRIVATE=false REPO_FORK=false run_step caller.sh)
chk_has "D-V12 an empty repository name is refused by the dev-only verb's usage line" "$said" "release_channels.py dev-only <repository name>"
chk "D-V12 failing the step on an empty name" "$(tail -n1 <<<"$said")" "EXIT=1"
chk "D-V12 the refusal reads the repository name off the event" "$(sed -n 's/^REPO_NAME=//p' "$WORK/caller.sh.envmap")" \
  '${{ github.event.repository.name }}'
chk "D-V12 the check runs in both modes, first, holding only the checkout's read" \
  "$(gate '."caller-if"')|$(gate '."caller-needs"')|$(gate '."caller-perms" | tojson')|$(gate '."caller-steps" | join(",")')" \
  '|null|{"contents":"read"}|Check out the ci source,Setup Python,Refuse a caller outside the two-branch model'

# ── Docker Hub and tag writes stay off the dev channel ───────────────────────
chk "D-V13 every Docker Hub or tag step, by its stable gate" "$(gate '."hub-and-tag-steps" | join("\n")')" \
  "finalize|Publish channel tags on GHCR|prepare-tags-or-promoted
finalize|Log in to Docker Hub|stable-if
finalize|Ensure Docker Hub repository exists|stable-if
finalize|Copy image to Docker Hub|stable-if
finalize|Render Docker Hub overview|stable-if
finalize|Push README to Docker Hub|stable-if
verify-publish|Verify published image|stable-shell"
chk "D-V13 the GHCR tags are prepare's channel rules (D-V1b), or a promoted digest on stable only" \
  "$(gate '."prepare-tags-output"')|$(gate '."promote-if"')" \
  "\${{ steps.meta.outputs.tags }}|\${{ inputs.channel == 'stable' && steps.tags.outputs.publish == 'true' }}"
chk "D-V12 and both modes need it" "$(gate '."prepare-needs"')|$(gate '."ra-needs"')" "caller|caller"
chk "D-V12 so a refused release call starts nothing after it" "$(gate '."release-call-runs-refused" | join(" ")')" "caller"
chk "D-V12 nor does a refused repair call" "$(gate '."repair-call-runs-refused" | join(" ")')" "caller"

# ── Verify root module path ──────────────────────────────────────────────────
# An image app keeps the plain repository path at every major.
chk "D-M1 the module path check runs only when something publishes" \
  "$(cat "$WORK/modpath.sh.if")" "\${{ steps.tags.outputs.publish == 'true' }}"
APP="$WORK/modapp"
mkdir -p "$APP"
modpath_in() { # <go.mod body or ''> -> step output; no argument removes go.mod
  rm -f "$APP/go.mod"
  [ "$#" -eq 0 ] || printf '%s\n' "$1" >"$APP/go.mod"
  (cd "$APP" && GITHUB_REPOSITORY=owner/app run_step modpath.sh)
}
out_mod=$(modpath_in 'module github.com/owner/app')
chk "D-M2 the plain repository path passes" "$(printf '%s' "$out_mod" | grep -c '^EXIT=' || true)" "0"
out_mod=$(modpath_in 'module github.com/owner/app/v4')
chk "D-M3 a /vN suffix fails" "$(printf '%s' "$out_mod" | sed -n 's/^EXIT=//p')" "1"
chk_has "D-M3 the /vN error names the fix" "$out_mod" "drop the /vN suffix from go.mod and rewrite internal imports. Apps use the plain module path"
out_mod=$(modpath_in 'module github.com/owner/other')
chk "D-M4 another repository's path fails" "$(printf '%s' "$out_mod" | sed -n 's/^EXIT=//p')" "1"
chk_has "D-M4 the error names the expected path" "$out_mod" "must be 'github.com/owner/app'"
out_mod=$(modpath_in 'go 1.27')
chk "D-M5 a go.mod with no module directive fails" "$(printf '%s' "$out_mod" | sed -n 's/^EXIT=//p')" "1"
out_mod=$(modpath_in)
chk "D-M6 a repo with no root go.mod passes" "$(printf '%s' "$out_mod" | grep -c '^EXIT=' || true)" "0"

# ── Fixture repository for the digest walk ───────────────────────────────────
# A stand-in for path-significance.sh's exclude_re output, joined the same way.
EXCLUDE_RE_FULL='(^|/)[^/]*\.md$|^\.github/|^docs/|(^|/)[^/]*_test\.go$|^tests/'
REPO="$WORK/repo"
git init -q -b main "$REPO"
commit_in() { # <repo> <message> [file=content ...]; no file makes an empty commit
  local repo="$1" msg="$2"
  shift 2
  for kv in "$@"; do
    mkdir -p "$(dirname "$repo/${kv%%=*}")"
    printf '%s\n' "${kv#*=}" >"$repo/${kv%%=*}"
    git -C "$repo" add "${kv%%=*}"
  done
  git -C "$repo" commit -q --allow-empty -m "$msg"
  git -C "$repo" rev-parse HEAD
}
commit() { commit_in "$REPO" "$@"; }
C_BUILT=$(commit "feat: first" main.go=v1 README.md=a)
C_DOCS=$(commit "docs: readme" README.md=b)
C_SHIP=$(commit "fix: main" main.go=v2)
C_REVERT=$(commit "revert: main" main.go=v1)
C_DOCS2=$(commit "docs: more" docs/x.md=x)
C_EMPTY=$(commit "fix(deps): rebuild against refreshed base packages")
C_DOCS3=$(commit "docs: after empty" README.md=c)
# A fixture commit that failed to land makes every walk case vacuous.
chk "D-F1 the fixture holds seven distinct commits" \
  "$(printf '%s\n' "$C_BUILT" "$C_DOCS" "$C_SHIP" "$C_REVERT" "$C_DOCS2" "$C_EMPTY" "$C_DOCS3" | grep -c '^[0-9a-f]\{40\}$')" "7"
chk "D-F2 the empty commit changes no file" "$(git -C "$REPO" diff --name-only "${C_EMPTY}^" "$C_EMPTY")" ""
chk "D-F3 the revert restores the built tree" "$(git -C "$REPO" diff --name-only "$C_BUILT" "$C_REVERT")" "README.md"

PROMOTE_REPO="$REPO"
promote_at() { # <head commit> <exclude re> [built commits...] -> runs the walk; prints digest|source
  local head="$1" re="$2" c
  shift 2
  : >"$BUILT"
  : >"$PROV_OK"
  : >"$PROV_LOG"
  for c in "$@"; do
    echo "$c" >>"$BUILT"
    # Each build signed and attested itself, unless WALK_UNSIGNED or
    # WALK_UNATTESTED names it.
    case " ${WALK_UNSIGNED:-} " in *" $c "*) continue ;; esac
    echo "verify sha256:${c:0:12}0000 $c" >>"$PROV_OK"
    case " ${WALK_UNATTESTED:-} " in *" $c "*) continue ;; esac
    echo "verify-attestation sha256:${c:0:12}0000 $c" >>"$PROV_OK"
  done
  (cd "$PROMOTE_REPO" && GITHUB_SHA="$head" EXCLUDE_RE="$re" SUBPACKAGES_JSON="${WALK_SUBS-[]}" run_step promote.sh) >"$WORK/promote.log"
  printf '%s|%s' "$(out promote_digest)" "$(out promote_source)"
}

# A git whose call FAIL_GIT_N among those whose argv matches the glob FAIL_GIT
# alone fails; git_calls is how many matched.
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
git_calls() { cat "$GIT_FAIL/n" 2>/dev/null || echo 0; }
failing_promote() { # <argv glob> <N> <head commit> <exclude re> [built commits...] -> EXIT=n|matching git calls, or digest|source|via
  local r
  rm -f "$GIT_FAIL/n"
  r=$(FAIL_GIT="$1" FAIL_GIT_N="$2" PATH="$GIT_FAIL:$PATH" promote_at "${@:3}")
  if grep -q '^EXIT=' "$WORK/promote.log"; then
    echo "$(grep '^EXIT=' "$WORK/promote.log" | tail -1)|$(git_calls)"
  else
    echo "$r|$(out promote_via)"
  fi
}
failing_sources() { # <argv glob> <N> <commit> -> --sources' exit status|its commits|matching git calls, in PROMOTE_REPO
  local rc=0 got
  rm -f "$GIT_FAIL/n"
  got=$(cd "$PROMOTE_REPO" && FAIL_GIT="$1" FAIL_GIT_N="$2" PATH="$GIT_FAIL:$PATH" EXCLUDE_RE="$EXCLUDE_RE_FULL" \
    SUBPACKAGES_JSON="${WALK_SUBS-[]}" bash "$ROOT/scripts/promote-digest.sh" --sources "$3" 2>"$WORK/sources.log") || rc=$?
  echo "$rc|$(tr '\n' ' ' <<<"$got")|$(git_calls)"
}

r=$(promote_at "$C_DOCS" "$EXCLUDE_RE_FULL" "$C_BUILT" "$C_DOCS")
chk "D-W1 an exact sha- hit promotes this commit's own digest" "${r#*|}|$(out promote_via)" "$C_DOCS|exact"
r=$(promote_at "$C_DOCS" "$EXCLUDE_RE_FULL" "$C_BUILT")
chk "D-W2 a docs-only target inherits the ancestor's digest" "${r#*|}|$(out promote_via)" "$C_BUILT|ancestor"
chk_has "D-W2 summary names the promoted build" "$(cat "$WORK/summary")" "built for \`${C_BUILT}\`"
chk "D-W2 and asks whether the reused image was signed and attested" \
  "$(cut -d' ' -f1 "$PROV_LOG" | tr '\n' ' ')" "verify verify-attestation "
chk "D-W14 a first-parent chain git cannot walk for an ancestor's image fails the step" \
  "$(failing_promote 'rev-list --first-parent --skip=1 *' 1 "$C_DOCS" "$EXCLUDE_RE_FULL" "$C_BUILT")" "EXIT=1|1"
chk_has "D-W14 and says so" "$(cat "$WORK/promote.log")" "cannot walk the first-parent chain of $C_DOCS"
chk "D-W14 as does an ancestor whose parents git cannot read" \
  "$(failing_promote "rev-parse --verify --quiet ${C_BUILT}^2" 1 "$C_DOCS" "$EXCLUDE_RE_FULL" "$C_BUILT")" "EXIT=1|1"
chk_has "D-W14 and names it" "$(cat "$WORK/promote.log")" "cannot read the parents of $C_BUILT"
chk "D-W14 or a walk from it git cannot list" \
  "$(failing_promote "rev-list --first-parent ${C_BUILT}..${C_DOCS}" 1 "$C_DOCS" "$EXCLUDE_RE_FULL" "$C_BUILT")" "EXIT=1|1"
chk_has "D-W14 and says so" "$(cat "$WORK/promote.log")" "cannot walk the first-parent chain ${C_BUILT}..${C_DOCS}"
chk "D-W14 or a walked commit whose parents git cannot read" \
  "$(failing_promote "rev-parse --verify --quiet ${C_DOCS}^2" 1 "$C_DOCS" "$EXCLUDE_RE_FULL" "$C_BUILT")" "EXIT=1|1"
chk_has "D-W14 and names it" "$(cat "$WORK/promote.log")" "cannot read the parents of $C_DOCS"
chk "D-W14 or whose diff git cannot read" \
  "$(failing_promote "diff --name-only ${C_DOCS}^ ${C_DOCS}" 1 "$C_DOCS" "$EXCLUDE_RE_FULL" "$C_BUILT")" "EXIT=1|1"
chk_has "D-W14 and names it" "$(cat "$WORK/promote.log")" "cannot diff $C_DOCS against its parent"
r=$(promote_at "$C_SHIP" "$EXCLUDE_RE_FULL" "$C_BUILT")
chk "D-W3 a shipped change since builds from source" "${r%|*}" ""
chk_has "D-W3 the log names the shipped path" "$(cat "$WORK/promote.log")" "changes a shipped path"
r=$(promote_at "$C_REVERT" "$EXCLUDE_RE_FULL" "$C_BUILT")
chk "D-W4 a shipped change later reverted still builds from source" "${r%|*}" ""
chk "D-W4 the endpoint trees are equal, so only a per-commit walk can refuse" \
  "$(git -C "$REPO" diff --name-only "$C_BUILT" "$C_REVERT" | grep -Ev "$EXCLUDE_RE_FULL" || true)" ""
r=$(promote_at "$C_DOCS2" "$EXCLUDE_RE_FULL" "$C_BUILT" "$C_REVERT")
chk "D-W5 docs on top of a rebuilt revert inherit the revert's digest" "${r#*|}" "$C_REVERT"
r=$(promote_at "$C_DOCS3" "$EXCLUDE_RE_FULL" "$C_REVERT")
chk "D-W6 an empty commit since (a forced rebuild) builds from source" "${r%|*}" ""
chk_has "D-W6 the log names the empty commit" "$(cat "$WORK/promote.log")" "changes no file"
C_SYNC=$(commit "chore(sync): synced file(s) with cplieger/ci (#9)")
r=$(promote_at "$C_SYNC" "$EXCLUDE_RE_FULL" "$C_DOCS3")
chk "D-W6 an empty machine commit inherits its parent's digest" "${r#*|}|$(out promote_via)" "$C_DOCS3|ancestor"
chk "D-W14 an empty commit whose subject git cannot read fails the step" \
  "$(failing_promote "log -1 --format=%s $C_SYNC" 1 "$C_SYNC" "$EXCLUDE_RE_FULL" "$C_DOCS3")" "EXIT=1|1"
chk_has "D-W14 and names it" "$(cat "$WORK/promote.log")" "cannot read the subject of $C_SYNC"
r=$(promote_at "$C_DOCS" "$EXCLUDE_RE_FULL")
chk "D-W7 no dev build anywhere builds from source" "${r%|*}|$(out promote_via)" "|none"
chk_has "D-W7 summary says so" "$(cat "$WORK/summary")" "No dev build could be reused"
r=$(TOKEN_STATUS=403 promote_at "$C_DOCS" "$EXCLUDE_RE_FULL" "$C_BUILT")
chk "D-W17 a package that does not exist yet builds from source" \
  "$r|$(out promote_via)|$(grep -c '^EXIT=' "$WORK/promote.log" || true)" "|$C_DOCS|none|0"
chk_has "D-W17 and says why" "$(cat "$WORK/promote.log")" "ghcr.io/owner/app does not exist yet"
r=$(TOKEN_STATUS=500 promote_at "$C_DOCS" "$EXCLUDE_RE_FULL" "$C_BUILT")
chk "D-W17 any other refused token fails the step, neither reusing nor building" \
  "$r|$(sed -n 's/^EXIT=//p' "$WORK/promote.log")" "||1"
chk_has "D-W17 naming the status" "$(cat "$WORK/promote.log")" "answered HTTP 500"
r=$(promote_at "$C_DOCS" "" "$C_BUILT")
chk "D-W8 an empty exclusion list accepts only an exact hit" "${r%|*}" ""
r=$(promote_at "$C_DOCS3" "$EXCLUDE_RE_FULL" "$C_BUILT" "$C_REVERT" "$C_DOCS3")
chk "D-W9 the exact hit wins over any ancestor" "${r#*|}" "$C_DOCS3"
# A reused image must be complete, or the provenance gate before the first
# write would refuse it with nothing to fall back on.
WALK_UNSIGNED="$C_BUILT"
r=$(promote_at "$C_DOCS" "$EXCLUDE_RE_FULL" "$C_BUILT")
chk "D-W11 a pure commit over an image its run never signed builds from source" "$r|$(out promote_via)" "|$C_DOCS|none"
chk_has "D-W11 naming the missing signature" "$(cat "$WORK/promote.log")" \
  "ghcr.io/owner/app@sha256:${C_BUILT:0:12}0000 carries no signature"
chk_has "D-W11 and the commit it builds instead" "$(cat "$WORK/promote.log")" "building ${C_DOCS} from source"
chk_has "D-W11 summary says so" "$(cat "$WORK/summary")" "No dev build could be reused"
WALK_UNSIGNED="$C_DOCS"
r=$(promote_at "$C_DOCS" "$EXCLUDE_RE_FULL" "$C_BUILT" "$C_DOCS")
chk "D-W11 an unsigned exact hit builds from source, even with a complete image below it" "$r|$(out promote_via)" "|$C_DOCS|none"
WALK_UNSIGNED="" WALK_UNATTESTED="$C_BUILT"
r=$(promote_at "$C_DOCS" "$EXCLUDE_RE_FULL" "$C_BUILT")
chk "D-W12 one signed but never attested builds from source" "$r|$(out promote_via)" "|$C_DOCS|none"
chk_has "D-W12 naming the missing attestation" "$(cat "$WORK/promote.log")" "carries no SPDX SBOM attestation"
WALK_UNATTESTED=""
r=$(PROV_DOWN=1 promote_at "$C_DOCS" "$EXCLUDE_RE_FULL" "$C_BUILT")
chk "D-W13 a cosign that cannot answer fails the step, neither reusing nor building" \
  "$r|$(sed -n 's/^EXIT=//p' "$WORK/promote.log")" "||1"
chk "D-W13 after retrying" "$(grep -c '^verify ' "$PROV_LOG")" "5"
# A promotion check carries the parent's image across a rebuild request, whose
# tree is its parent's: a rebuild that published nothing has no image of its own.
printf '%s\n' "$C_BUILT" "$C_REVERT" >"$BUILT"
for c in "$C_BUILT" "$C_REVERT"; do
  printf '%s\n' "verify sha256:${c:0:12}0000 $c" "verify-attestation sha256:${c:0:12}0000 $c"
done >"$PROV_OK"
carry() { # [--carry-rebuilds] -> promote-digest.sh at C_DOCS3, stdout in carry.out, stderr in carry.log
  : >"$PROV_LOG"
  (cd "$REPO" && PATH="$PBIN:$BIN:$PATH" REGISTRY=ghcr.io IMAGE_NAME=owner/app GITHUB_REPOSITORY=owner/app READBACK_SLEEP=0 \
    EXCLUDE_RE="$EXCLUDE_RE_FULL" SUBPACKAGES_JSON='[]' bash "$ROOT/scripts/promote-digest.sh" "$@" "$C_DOCS3") \
    >"$WORK/carry.out" 2>"$WORK/carry.log" || echo "EXIT=$?" >>"$WORK/carry.log"
}
carry_out() { sed -n "s/^$1=//p" "$WORK/carry.out"; }
carry --carry-rebuilds
chk "D-W15 --carry-rebuilds crosses a rebuild request to the image below it" \
  "$(carry_out promote_source)|$(carry_out promote_via)|$(carry_out promote_digest)" "$C_REVERT|ancestor|sha256:${C_REVERT:0:12}0000"
chk_has "D-W15 and says so" "$(cat "$WORK/carry.log")" "commit ${C_EMPTY} is a rebuild request, which changes no file, so it carries its parent's image"
chk "D-W15 having asked for that image's signature and SBOM at its own commit" \
  "$(cut -d' ' -f1 "$PROV_LOG" | tr '\n' ' ')|$(grep -c -- "-sha ${C_REVERT} ghcr.io/owner/app@sha256:${C_REVERT:0:12}0000\$" "$PROV_LOG")" \
  "verify verify-attestation |2"
carry
chk "D-W15 the stable resolve, without it, still builds a rebuild request from source" \
  "$(carry_out promote_digest)|$(carry_out promote_via)|$(grep -c '^EXIT=' "$WORK/carry.log" || true)" "|none|0"
chk "D-W16 a signing window carries across a rebuild request too" \
  "$(cd "$REPO" && EXCLUDE_RE="$EXCLUDE_RE_FULL" SUBPACKAGES_JSON='[]' bash "$ROOT/scripts/promote-digest.sh" --sources "$C_DOCS3" 2>"$WORK/sources.log" | tr '\n' ' ')" \
  "$C_DOCS3 $C_EMPTY $C_DOCS2 $C_REVERT "
chk "D-W16 and notes no carry, deciding no build" "$(grep -c '::notice::' "$WORK/sources.log" || true)" "0"

# ── Two-branch: promotion commits on main ────────────────────────────────────
# M0 built on main; dev's T1 changes main.go and T_D only docs; M1 is a main
# docs commit. R promotes T1 over M1 with T1's digest as its trailer; R_D
# promotes the docs-only T_D over M0; S and S_D are docs commits after each.
REC="$WORK/rec"
git init -q -b main "$REC"
M0=$(commit_in "$REC" "feat: first" main.go=v1 README.md=a)
git -C "$REC" checkout -q -b dev
T1=$(commit_in "$REC" "fix: dev change" main.go=v2)
git -C "$REC" checkout -q main
M1=$(commit_in "$REC" "docs: main docs" README.md=b)
dig() { printf 'sha256:%064d' "$1"; }
D_T=$(dig 1) D_OTHER=$(dig 2) D_GONE=$(dig 3)
promotion() { # <main parent> <dev parent> [trailer...] -> the reconciliation commit
  local m=$1 t=$2 msg='release: promote dev into main'
  shift 2
  if [ "$#" -gt 0 ]; then
    msg="${msg}

$(printf 'Promoted-Digest: %s\n' "$@")"
  fi
  git -C "$REC" commit-tree "${t}^{tree}" -p "$m" -p "$t" -m "$msg"
}
R=$(promotion "$M1" "$T1" "$D_T")
R_OTHER=$(promotion "$M1" "$T1" "$D_OTHER")
R_GONE=$(promotion "$M1" "$T1" "$D_GONE")
R_BARE=$(promotion "$M1" "$T1")
git -C "$REC" update-ref refs/heads/main "$R"
git -C "$REC" checkout -q -f main
S=$(commit_in "$REC" "docs: after the promotion" README.md=c)
git -C "$REC" checkout -q -b docs-promo "$M0"
T_D=$(commit_in "$REC" "docs: dev docs" README.md=d)
R_D=$(promotion "$M0" "$T_D")
git -C "$REC" update-ref refs/heads/docs-promo "$R_D"
git -C "$REC" checkout -q -f docs-promo
S_D=$(commit_in "$REC" "docs: after the docs promotion" docs/y.md=y)
printf '%s\n' "owner/app $D_T" "owner/other $D_OTHER" >"$PKGS"
# shellcheck source=SCRIPTDIR/reconciliation.sh
chk "D-M0 the fixture's promotions have the reconciliation shape" \
  "$(cd "$REC" && . "$ROOT/scripts/reconciliation.sh" && for c in "$R" "$R_D" "$S"; do is_reconciliation "$c" && echo y || echo n; done | tr -d '\n')" "yyn"
PROMOTE_REPO="$REC"
r=$(promote_at "$R" "$EXCLUDE_RE_FULL" "$M0" "$T1")
chk "D-M1 a promotion commit re-tags its Promoted-Digest" "$r|$(out promote_via)" "$D_T|$T1|trailer"
chk "D-M1 leaving its signature to the gate that refuses rather than builds (D-G)" "$(wc -l <"$PROV_LOG" | tr -d ' ')" "0"
chk_has "D-M1 summary names the trailer" "$(cat "$WORK/summary")" "this promotion commit records (digest \`${D_T}\`, promoted commit \`${T1}\`)"
r=$(RETRIED_503=1 promote_at "$R" "$EXCLUDE_RE_FULL" "$M0" "$T1")
chk "D-M16 a trailer digest read that answered 503 and then 200 on its retry re-tags the digest" \
  "$r|$(out promote_via)" "$D_T|$T1|trailer"
chk "D-M14 a commit git cannot tell is a promotion fails the step, neither re-tagging nor building" \
  "$(failing_promote "rev-list --parents -n1 ${R}^{commit} --" 1 "$R" "$EXCLUDE_RE_FULL" "$M0" "$T1")" "EXIT=1|1"
chk_has "D-M14 and names it" "$(cat "$WORK/promote.log")" "cannot tell whether $R is a promotion commit"
chk "D-M14 as does a promotion whose trailers git cannot read" \
  "$(failing_promote 'interpret-trailers --parse' 1 "$R" "$EXCLUDE_RE_FULL" "$M0" "$T1")" "EXIT=1|1"
chk_has "D-M14 and says so, not that the trailer is missing" "$(cat "$WORK/promote.log")" \
  "cannot read the Promoted-Digest trailers of the promotion commit $R"
out_m=$(cd "$REC" && GITHUB_SHA="$R_OTHER" EXCLUDE_RE="$EXCLUDE_RE_FULL" run_step promote.sh)
chk_has "D-M2 a digest of another image's package is refused" "$out_m" "is not in ghcr.io/owner/app"
chk "D-M2 and fails the step with no digest" "$(printf '%s' "$out_m" | sed -n 's/^EXIT=//p')|$(out promote_digest)" "1|"
out_m=$(cd "$REC" && GITHUB_SHA="$R_GONE" EXCLUDE_RE="$EXCLUDE_RE_FULL" run_step promote.sh)
chk_has "D-M3 a digest retention deleted is refused, never built" "$out_m" "A promotion never builds from source"
chk "D-M3 and fails the step" "$(printf '%s' "$out_m" | sed -n 's/^EXIT=//p')" "1"
out_m=$(cd "$REC" && GITHUB_SHA="$R_BARE" EXCLUDE_RE="$EXCLUDE_RE_FULL" run_step promote.sh)
chk_has "D-M3 a promotion without its trailer is refused" "$out_m" "no single well-formed Promoted-Digest trailer"
out_m=$(cd "$REC" && TOKEN_STATUS=403 GITHUB_SHA="$R" EXCLUDE_RE="$EXCLUDE_RE_FULL" run_step promote.sh)
chk_has "D-M3 a promotion into a package that does not exist is refused, never built" "$out_m" \
  "promotes a digest of ghcr.io/owner/app, which does not exist"
chk "D-M3 and fails the step with no digest" "$(printf '%s' "$out_m" | sed -n 's/^EXIT=//p')|$(out promote_digest)" "1|"
out_m=$(cd "$REC" && CURL_DOWN=1 GITHUB_SHA="$R" EXCLUDE_RE="$EXCLUDE_RE_FULL" run_step promote.sh)
chk_has "D-M3 an unreadable registry is refused, never built" "$out_m" "could not read ghcr.io/owner/app@${D_T}"
r=$(promote_at "$S" "$EXCLUDE_RE_FULL" "$M0" "$M1" "$T1")
chk "D-M4 a later main commit over the untagged promotion builds from source" "${r%|*}|$(out promote_via)" "|none"
chk_has "D-M4 the log names the promotion as the merge crossed" "$(cat "$WORK/promote.log")" "commit ${R} is a merge"
# R's own run pushes :sha-R (its stable tag set) before it tags, so a run that
# died after publishing leaves R untagged with an image no main commit signed.
r=$(promote_at "$S" "$EXCLUDE_RE_FULL" "$M0" "$M1" "$T1" "$R")
chk "D-M4 nor does it take the image R's interrupted run pushed as :sha-R" "${r%|*}|$(out promote_via)" "|none"
chk_has "D-M4 naming the merge whose image it refused" "$(cat "$WORK/promote.log")" "the nearest image is the merge ${R}'s"
sources_rec() { (cd "$REC" && EXCLUDE_RE="$EXCLUDE_RE_FULL" SUBPACKAGES_JSON='[]' \
  bash "$ROOT/scripts/promote-digest.sh" --sources "$1" 2>/dev/null | tr '\n' ' '); }
chk "D-M4 and its signing window holds S alone, the commit that builds it" "$(sources_rec "$S")" "$S "
r=$(promote_at "$S_D" "$EXCLUDE_RE_FULL" "$M0")
chk "D-M5 a merge crossing stays impure even when every path it changed is excluded" "${r%|*}" ""
EMPTY_ON_MAIN=$(git -C "$REC" commit-tree "${S_D}^{tree}" -p "$S_D" -m "fix(deps): rebuild against refreshed base packages")
r=$(promote_at "$EMPTY_ON_MAIN" "$EXCLUDE_RE_FULL" "$S_D")
chk "D-M7 an empty fix(deps) commit stays a forced rebuild" "${r%|*}" ""
# A promotion of a subpackage-only dev commit, R's already tagged: detect's
# publish step owes the subpackage alone, the docker job still publishes
# (D-R10), and the image is the trailer's dev digest, re-tagged with no build.
git -C "$REC" checkout -q dev
T_W=$(commit_in "$REC" "feat(web): api" web/jsr.json='{"name":"@o/web"}' web/src/index.ts=v1)
R_W=$(promotion "$S" "$T_W" "$D_T")
: >"$WORK/out"
(cd "$REC" && CHANNEL=stable STATE="{\".\":{\"in_range\":true,\"commit\":\"$R_W\",\"h_commit\":\"$R\"}}" ROOT_CHANGED=false \
  SUBPACKAGES_TO_PUBLISH='[]' GO_MODULES_TO_RELEASE='[]' REPO_TYPE=docker SUBPACKAGES_JSON='["web"]' \
  GO_LANES_JSON='[]' GITHUB_OUTPUT="$WORK/out" bash "$ROOT/scripts/release-state.sh" publish) >/dev/null 2>&1
chk "D-M8 a subpackage-only promotion owes the subpackage, not a root change" \
  "$(out root_changed)|$(out subpackages_to_publish)" 'false|["web"]'
r=$(promote_at "$R_W" "$EXCLUDE_RE_FULL" "$M0" "$T1")
chk "D-M8 and its image re-tags the promoted dev digest" "$r|$(out promote_via)" "$D_T|$T_W|trailer"
# A declared subpackage's shipped manifest owes a release (path-significance.sh),
# so that commit's image is built from it, never inherited;
# a devDependencies-only change and a docker repo's root package.json are not.
SPK="$WORK/subpkg"
git init -q -b main "$SPK"
web_pj() { printf '{"name":"@o/web","dependencies":{"a":"%s"},"devDependencies":{"t":"%s"}}' "$1" "$2"; }
P0=$(commit_in "$SPK" "feat: first" main.go=v1 package.json='{"devDependencies":{"x":"1"}}' \
  web/jsr.json='{"name":"@o/web"}' web/package.json="$(web_pj 1.0.0 1)")
P_DEV=$(commit_in "$SPK" "chore(devdeps): update dependency t to v2" web/package.json="$(web_pj 1.0.0 2)" web/package-lock.json=l1)
P_ROOT=$(commit_in "$SPK" "chore(devdeps): update dependency x to v2" package.json='{"devDependencies":{"x":"2"}}')
P_DEP=$(commit_in "$SPK" "fix(deps): update dependency a to v1.0.1" web/package.json="$(web_pj 1.0.1 2)" web/package-lock.json=l2)
changed_of() { git -C "$SPK" diff --name-only "$1^" "$1" | tr '\n' ,; }
chk "D-M9 the fixture's commits each change what they claim" \
  "$(changed_of "$P_DEV") $(changed_of "$P_ROOT") $(changed_of "$P_DEP")" \
  "web/package-lock.json,web/package.json, package.json, web/package-lock.json,web/package.json,"
PROMOTE_REPO="$SPK" WALK_SUBS='["web"]'
r=$(promote_at "$P_DEP" "$EXCLUDE_RE_FULL" "$P0")
chk "D-M9 a release owed only to a subpackage's runtime dependency builds its image" "$r|$(out promote_via)" "|$P_DEP|none"
chk_has "D-M9 naming the shipped change" "$(cat "$WORK/promote.log")" "commit ${P_DEP} changes a shipped path"
r=$(promote_at "$P_ROOT" "$EXCLUDE_RE_FULL" "$P0")
chk "D-M9 a subpackage devDependencies change and a root package.json carry the image" "${r#*|}|$(out promote_via)" "$P0|ancestor"
r=$(promote_at "$P_DEP" "$EXCLUDE_RE_FULL" "$P0" "$P_DEP")
chk "D-M10 a promoted dev commit that changed a shipped subpackage manifest re-tags its own build" "${r#*|}|$(out promote_via)" "$P_DEP|exact"
r=$(promote_at "$P_DEP" "$EXCLUDE_RE_FULL" "$P0" "$P_ROOT")
chk "D-M10 and with that build gone, never its parent's image" "$r|$(out promote_via)" "|$P_DEP|none"
WALK_SUBS='[]'
r=$(promote_at "$P_DEP" "$EXCLUDE_RE_FULL" "$P0")
chk "D-M11 an undeclared package.json ships nothing, so the image carries over" "${r#*|}|$(out promote_via)" "$P0|ancestor"
WALK_SUBS=''
r=$(promote_at "$P_DEP" "$EXCLUDE_RE_FULL" "$P0")
chk_has "D-M11 a walk without the subpackage list is refused" "$(cat "$WORK/promote.log")" "SUBPACKAGES_JSON must be the JSON array"
WALK_SUBS='["web"]'
sources() { (cd "$SPK" && EXCLUDE_RE="$EXCLUDE_RE_FULL" SUBPACKAGES_JSON='["web"]' \
  bash "$ROOT/scripts/promote-digest.sh" --sources "$1" 2>/dev/null | tr '\n' ' '); }
chk "D-M13 --sources stops at a shipped subpackage manifest" "$(sources "$P_DEP")" "$P_DEP "
chk "D-M13 and walks the commits that carried the image" "$(sources "$P_ROOT")" "$P_ROOT $P_DEV $P0 "
chk "D-M15 --sources fails on a parent git cannot read, not cutting the window short" \
  "$(failing_sources "rev-parse --verify --quiet ${P_ROOT}^1" 1 "$P_ROOT")" "1|$P_ROOT |1"
chk_has "D-M15 and names it" "$(cat "$WORK/sources.log")" "cannot read the parents of $P_ROOT"
chk "D-M15 as on a parent whose own parents git cannot read" \
  "$(failing_sources "rev-parse --verify --quiet ${P_DEV}^2" 1 "$P_ROOT")" "1|$P_ROOT |1"
chk_has "D-M15 and names it" "$(cat "$WORK/sources.log")" "cannot read the parents of $P_DEV"
chk "D-M15 as on a commit git cannot diff" \
  "$(failing_sources "diff --name-only ${P_ROOT}^ $P_ROOT" 1 "$P_ROOT")" "1|$P_ROOT |1"
chk_has "D-M15 and names it" "$(cat "$WORK/sources.log")" "cannot diff $P_ROOT against its parent"
chk "D-M13 a walk cut short by a shipped change" "$(failing_sources 'no such call' 1 "$P_DEP")" "0|$P_DEP |0"
chk "D-M13 prints no build notice" "$(grep -c '::notice::' "$WORK/sources.log" || true)" "0"
WALK_SUBS='[]'
PROMOTE_REPO="$REPO"

# ── Release decision on a subpackage-only change ─────────────────────────────
# A Go root with a TS subpackage under web/: a change under web/ alone owes a
# release on both channels, through the root tag the go job creates, and is
# no root change.
SUB="$WORK/subrepo"
git init -q -b main "$SUB"
S_BASE=$(commit_in "$SUB" "feat: initial" go.mod='module example.com/app' main.go=v1 \
  web/jsr.json='{"name":"@o/web","version":"1.2.0"}' web/package.json='{"name":"@o/web","version":"1.2.0"}' web/src/index.ts=v1)
git -C "$SUB" tag v1.2.0 "$S_BASE"
S_WEB=$(commit_in "$SUB" "feat(web): api" web/src/index.ts=v2)
S_ROOT=$(commit_in "$SUB" "fix: main" main.go=v2)
chk "D-R1 changes reads the subpackage list" "$(tr '\n' ' ' <"$WORK/changes.sh.env")" \
  "ANCHOR_SHA BEFORE CHANNEL CI_TOOLS GO_LANES_JSON HEAD REPO_TYPE SUBPACKAGES_JSON "
chk "D-R1 select reads the subpackage list" "$(grep -c '^SUBPACKAGES_TO_PUBLISH$' "$WORK/select.sh.env")" "1"
changes_at() { # <anchor> <head> -> root_changed|subpackages_to_publish
  (cd "$SUB" && CI_TOOLS="$ROOT/scripts" CHANNEL=stable BEFORE="$1" HEAD="$2" ANCHOR_SHA="$1" SUBPACKAGES_JSON='["web"]' GO_LANES_JSON='[]' REPO_TYPE=go \
    run_step changes.sh) >"$WORK/changes.log"
  printf '%s|%s' "$(out root_changed)" "$(out subpackages_to_publish)"
}
select_at() { # <channel> <root_changed> <subpackages_to_publish> <anchor> <head> -> release|version
  CHANNEL="$1" MODE=normal ROOT_CHANGED="$2" SUBPACKAGES_TO_PUBLISH="$3" ANCHOR_SHA="$4" GITHUB_SHA="$5" \
    BASE=v1.3.0 DEV_VERSION=v1.3.0-dev.1 LATEST=v1.2.0 REPO_TYPE=go \
    run_step select.sh >/dev/null
  printf '%s|%s' "$(out release)" "$(out version)"
}
r=$(changes_at "$S_BASE" "$S_WEB")
chk "D-R2 a web/ change is the subpackage's, not the root's" "$r" 'false|["web"]'
chk "D-R3 the subpackage-only change releases on dev at the dev version" \
  "$(select_at dev "${r%|*}" "${r#*|}" "$S_BASE" "$S_WEB")" "true|v1.3.0-dev.1"
chk "D-R3 and on stable at the stable base" \
  "$(select_at stable "${r%|*}" "${r#*|}" "$S_BASE" "$S_WEB")" "true|v1.3.0"
chk "D-R4 a commit already tagged on this channel releases nothing" \
  "$(select_at dev "${r%|*}" "${r#*|}" "$S_WEB" "$S_WEB")" "false|v1.3.0-dev.1"
chk "D-R5 no root change and no subpackage change releases nothing" \
  "$(select_at dev false '[]' "$S_BASE" "$S_WEB")" "false|v1.3.0-dev.1"
r=$(changes_at "$S_WEB" "$S_ROOT")
chk "D-R6 a root change is the root's alone" "$r" 'true|[]'
chk "D-R6 and releases" "$(select_at dev true '[]' "$S_WEB" "$S_ROOT")" "true|v1.3.0-dev.1"
# The job gates: the root tag job and the subpackage job fire on `release`
# without a channel condition, needs-ordered tag before publish.
chk "D-R7 the go job fires on a subpackage change, needing no claim job" \
  "$(grep -c "needs.detect.outputs.subpackages_to_publish != '\[\]'" "$WORK/go.if")|$(grep -c "needs.claim" "$WORK/go.if" || true)" "1|0"
chk_has "D-R7 the subpackage job fires on release" "$(cat "$WORK/subpackage.if")" "needs.detect.outputs.release == 'true'"
chk "D-R7 the subpackage job has no channel condition" "$(grep -c 'channel' "$WORK/subpackage.if" || true)" "0"
chk_has "D-R7 the subpackage job runs after the root tag job" "$(cat "$WORK/subpackage.needs")" "go"
# The image job, evaluated: <docker job runs>|<release-needed> per
# channel/outcome.
dgate() { jq -r --arg k "$1" '.[$k]' "$WORK/docker-gate.json"; }
chk "D-R9 a root change publishes on both channels" "$(dgate dev/root) $(dgate stable/root)" "True|true True|true"
chk "D-R10 a subpackage-only release builds the image on dev" "$(dgate dev/sub)" "True|true"
chk "D-R10 and publishes it on stable" "$(dgate stable/sub)" "True|true"
chk "D-R10 nothing owed publishes nothing" "$(dgate dev/none) $(dgate stable/none)" "False|false True|false"
chk_has "D-R10 the subpackage publishes after the image's tag and Release" "$(cat "$WORK/subpackage.needs")" "docker"

# ── Resolve build args ───────────────────────────────────────────────────────
printf 'FROM scratch\nARG BUILD_VERSION=dev\nARG PKG_REFRESH\nRUN echo "$BUILD_VERSION" "$PKG_REFRESH"\n' >"$WORK/Dockerfile"
export DOCKERFILE="$WORK/Dockerfile"
TAG=v1.3.0-dev.4 run_step buildargs.sh >/dev/null
chk "D-B1 a dev build is stamped with its dev tag" \
  "$(sed -n '/^build-args<<EOF$/,/^EOF$/p' "$WORK/out" | grep '^BUILD_VERSION=')" "BUILD_VERSION=v1.3.0-dev.4"
TAG=v1.3.0 run_step buildargs.sh >/dev/null
chk "D-B2 a stable build is stamped with its stable tag" \
  "$(sed -n '/^build-args<<EOF$/,/^EOF$/p' "$WORK/out" | grep '^BUILD_VERSION=')" "BUILD_VERSION=v1.3.0"
chk_has "D-B3 PKG_REFRESH is today's date" "$(cat "$WORK/out")" "PKG_REFRESH=$(date -u +%Y-%m-%d)"
printf 'FROM scratch\n' >"$WORK/Dockerfile"
TAG=v1.3.0 run_step buildargs.sh >/dev/null
chk "D-B4 a Dockerfile declaring neither gets no build arg" \
  "$(sed -n '/^build-args<<EOF$/,/^EOF$/p' "$WORK/out" | grep -c '=' || true)" "0"
unset DOCKERFILE

# ── Rebuild gate: which range is rebuild-only, and what the gate decides ────
REBUILD='fix(deps): rebuild against refreshed base packages'
scope_at() { # <repo> -> status|rebuild_only|compare_tag; env CHANNEL VERSION PLATFORMS EVENT SCOPE_TOOLS SCOPE_PATH
  local rc=0
  (cd "$1" && PATH="${SCOPE_PATH:-}$PATH" CI_TOOLS="${SCOPE_TOOLS:-$ROOT/scripts}" CHANNEL="$CHANNEL" \
    VERSION="${VERSION:-v1.3.0}" PLATFORMS="${PLATFORMS-linux/amd64,linux/arm64}" SUBPACKAGES_JSON='[]' GO_LANES_JSON='[]' \
    GITHUB_EVENT_NAME="${EVENT:-push}" bash "$ROOT/scripts/rebuild-gate.sh" scope) \
    >"$WORK/scope.out" 2>"$WORK/scope.err" || rc=$?
  [ "$(grep -c '^rebuild_only=' "$WORK/scope.out")|$(grep -c '^compare_tag=' "$WORK/scope.out")" = "1|1" ] \
    || [ "$rc" -ne 0 ] || fail "scope printed no single rebuild_only and compare_tag pair: $(cat "$WORK/scope.out")"
  printf '%s|%s|%s' "$rc" "$(sed -n 's/^rebuild_only=//p' "$WORK/scope.out")" "$(sed -n 's/^compare_tag=//p' "$WORK/scope.out")"
}
said() { grep -E '^::(notice|warning|error)::' "$WORK/scope.err" | tr '\n' '~' || true; }
gate_repo() { # <dir> <branch> -> a repo whose first commit ships a Dockerfile and main.go
  git init -q -b "$2" "$1"
  commit_in "$1" "feat: first" Dockerfile='FROM scratch' main.go=v1
}
G_DEV="$WORK/gate-dev"
G_B=$(gate_repo "$G_DEV" dev)
git -C "$G_DEV" tag v1.3.0-dev.2 "$G_B"
commit_in "$G_DEV" "$REBUILD (#40)" >/dev/null
chk "D-RG1 a dev range that only asks for a rebuild is compared with the newest dev build" \
  "$(CHANNEL=dev scope_at "$G_DEV")" "0|true|v1.3.0-dev.2"
chk "D-RG1 and says so" "$(said)" \
  "::notice::This range only asks for a rebuild against refreshed base packages, so its image is compared with v1.3.0-dev.2 before anything is published.~"
G_VO="$WORK/gate-order"
G_VO0=$(gate_repo "$G_VO" dev)
git -C "$G_VO" tag v1.3.0-dev.10 "$G_VO0"
commit_in "$G_VO" "docs: notes" README.md=x >/dev/null
git -C "$G_VO" tag v1.3.0-dev.9
commit_in "$G_VO" "$REBUILD" >/dev/null
chk "D-RG1 the newest dev build is chosen by version, not by name" "$(CHANNEL=dev scope_at "$G_VO")" "0|true|v1.3.0-dev.10"

G_SHIP="$WORK/gate-ship"
G_S0=$(gate_repo "$G_SHIP" dev)
git -C "$G_SHIP" tag v1.3.0-dev.2 "$G_S0"
commit_in "$G_SHIP" "fix: main" main.go=v2 >/dev/null
chk "D-RG2 a feature release with no rebuild request publishes as usual" "$(CHANNEL=dev scope_at "$G_SHIP")|$(said)" "0|false||"
commit_in "$G_SHIP" "$REBUILD" >/dev/null
chk "D-RG2 a shipped change beside a rebuild request publishes as usual" "$(CHANNEL=dev scope_at "$G_SHIP")|$(said)" \
  "0|false||::notice::This range ships changes beside its rebuild request, so it publishes as usual.~"

G_STB="$WORK/gate-stable"
G_M0=$(gate_repo "$G_STB" main)
git -C "$G_STB" tag v1.2.0 "$G_M0"
commit_in "$G_STB" "$REBUILD" >/dev/null
chk "D-RG3 a stable range that only asks for a rebuild is compared with the previous stable release" \
  "$(CHANNEL=stable VERSION=v1.2.1 scope_at "$G_STB")" "0|true|v1.2.0"
chk "D-RG5 a dispatch publishes as usual, quietly" "$(EVENT=workflow_dispatch CHANNEL=stable VERSION=v1.2.1 scope_at "$G_STB")|$(said)" "0|false||"

gate_promotion() { # <repo> <main parent> <dev parent> -> a reconciliation commit
  git -C "$1" commit-tree "${3}^{tree}" -p "$2" -p "$3" -m "release: promote dev into main"
}
G_RA="$WORK/gate-rec-a"
G_RA0=$(gate_repo "$G_RA" main)
git -C "$G_RA" tag v1.2.0 "$G_RA0"
git -C "$G_RA" checkout -q -b dev
G_RAD=$(commit_in "$G_RA" "docs: dev docs" README.md=d)
git -C "$G_RA" update-ref refs/heads/main "$(gate_promotion "$G_RA" "$G_RA0" "$G_RAD")"
git -C "$G_RA" checkout -q -f main
commit_in "$G_RA" "$REBUILD" >/dev/null
G_RB="$WORK/gate-rec-b"
G_RB0=$(gate_repo "$G_RB" main)
git -C "$G_RB" tag v1.2.0 "$G_RB0"
G_RBQ=$(commit_in "$G_RB" "$REBUILD")
git -C "$G_RB" checkout -q -b dev "$G_RB0"
G_RBD=$(commit_in "$G_RB" "docs: dev docs" README.md=d)
git -C "$G_RB" update-ref refs/heads/main "$(gate_promotion "$G_RB" "$G_RBQ" "$G_RBD")"
git -C "$G_RB" checkout -q -f main
for g in "$G_RA" "$G_RB"; do
  chk "D-RG4 the promotion ($(basename "$g")) ships no path the image counts" \
    "$(cd "$g" && MODE=paths FROM=v1.2.0 TO=HEAD bash "$ROOT/scripts/path-significance.sh" 2>/dev/null | sed -n 's/^significant=//p')" "[]"
  chk "D-RG4 a promotion beside a rebuild request ($(basename "$g")) publishes as usual" \
    "$(CHANNEL=stable VERSION=v1.2.1 scope_at "$g")|$(said)" \
    "0|false||::notice::A promotion is in this range beside its rebuild request, so it publishes as usual.~"
done
G_RC="$WORK/gate-rec-c"
G_RC0=$(gate_repo "$G_RC" main)
git -C "$G_RC" tag v1.2.0 "$G_RC0"
git -C "$G_RC" checkout -q -b dev
G_RCD=$(commit_in "$G_RC" "$REBUILD")
git -C "$G_RC" update-ref refs/heads/main "$(gate_promotion "$G_RC" "$G_RC0" "$G_RCD")"
git -C "$G_RC" checkout -q -f main
chk "D-RG30 a stable range whose only rebuild request is dev's, behind a promotion, publishes as usual, quietly" \
  "$(CHANNEL=stable VERSION=v1.2.1 scope_at "$G_RC")|$(said)" "0|false||"
G_DM="$WORK/gate-dev-merge"
G_DM0=$(gate_repo "$G_DM" dev)
git -C "$G_DM" tag v1.3.0-dev.2 "$G_DM0"
G_DMS=$(git -C "$G_DM" commit-tree "${G_DM0}^{tree}" -p "$G_DM0" -m "$REBUILD")
git -C "$G_DM" update-ref refs/heads/dev "$(git -C "$G_DM" commit-tree "${G_DM0}^{tree}" -p "$G_DM0" -p "$G_DMS" -m "Merge a rebuild")"
git -C "$G_DM" checkout -q -f dev
chk "D-RG30 on dev a rebuild request behind a merge's second parent is still compared" \
  "$(CHANNEL=dev scope_at "$G_DM")" "0|true|v1.3.0-dev.2"

G_NT="$WORK/gate-notag"
gate_repo "$G_NT" dev >/dev/null
commit_in "$G_NT" "$REBUILD" >/dev/null
chk "D-RG6 a first dev build publishes as usual, quietly" "$(CHANNEL=dev scope_at "$G_NT")|$(said)" "0|false||"
G_SD="$WORK/gate-side"
G_SD0=$(gate_repo "$G_SD" dev)
git -C "$G_SD" tag v1.3.0-dev.1 "$(git -C "$G_SD" commit-tree "${G_SD0}^{tree}" -p "$G_SD0" -m "fix: off dev's history")"
commit_in "$G_SD" "$REBUILD" >/dev/null
chk "D-RG6 a compared tag off this history publishes as usual, quietly" "$(CHANNEL=dev scope_at "$G_SD")|$(said)" "0|false||"
git -C "$G_SD" tag v1.3.0-dev.2
chk "D-RG6 so does a compared tag at this commit" "$(CHANNEL=dev scope_at "$G_SD")|$(said)" "0|false||"

G_SY="$WORK/gate-sync"
G_SY0=$(gate_repo "$G_SY" dev)
git -C "$G_SY" tag v1.3.0-dev.2 "$G_SY0"
commit_in "$G_SY" "docs: readme" README.md=r >/dev/null
commit_in "$G_SY" "chore(sync): synced file(s) with cplieger/ci (#40)" >/dev/null
chk "D-RG7 a docs change and an empty sync commit hold no rebuild request, and say nothing of it" \
  "$(CHANNEL=dev scope_at "$G_SY")|$(said)" "0|false||"
G_PJ="$WORK/gate-pj"
gate_repo "$G_PJ" dev >/dev/null
commit_in "$G_PJ" "feat: client" static-src/package.json='{"devDependencies":{"a":"1"}}' >/dev/null
git -C "$G_PJ" tag v1.3.0-dev.2
commit_in "$G_PJ" "chore(devdeps): bump a" static-src/package.json='{"devDependencies":{"a":"2"}}' >/dev/null
commit_in "$G_PJ" "$REBUILD" >/dev/null
chk "D-RG7 a dropped package.json beside a rebuild request is compared, keeping paths mode's notes out of the log" \
  "$(CHANNEL=dev scope_at "$G_PJ")|$(said)" \
  "0|true|v1.3.0-dev.2|::notice::This range only asks for a rebuild against refreshed base packages, so its image is compared with v1.3.0-dev.2 before anything is published.~"

chk "D-RG8 an image not built for amd64 publishes its rebuild as usual" "$(PLATFORMS=linux/arm64 CHANNEL=dev scope_at "$G_DEV")|$(said)" \
  "0|false||::notice::This image is not built for linux/amd64, so its rebuild publishes as usual.~"
chk "D-RG8 platform entries are trimmed" "$(PLATFORMS=' linux/arm64 , linux/amd64' CHANNEL=dev scope_at "$G_DEV")" "0|true|v1.3.0-dev.2"
chk "D-RG8 and matched exactly" "$(PLATFORMS=linux/amd64x CHANNEL=dev scope_at "$G_DEV")" "0|false|"
chk "D-RG8 an arm64 image's release with no rebuild request says nothing of it" \
  "$(PLATFORMS=linux/arm64 CHANNEL=dev scope_at "$G_SY")|$(said)" "0|false||"

G_TOOLS="$WORK/scope-tools"
fresh_tools() {
  rm -rf "$G_TOOLS"
  mkdir -p "$G_TOOLS"
  cp -R "$ROOT/scripts/." "$G_TOOLS/"
}
fresh_tools
printf 'echo "::error::path-significance: boom" >&2\nexit 2\n' >"$G_TOOLS/path-significance.sh"
chk "D-RG9 paths that cannot be classified publish as usual, naming why" \
  "$(SCOPE_TOOLS="$G_TOOLS" CHANNEL=dev scope_at "$G_DEV")|$(said)|$(grep -cx -- '- path-significance: boom' "$WORK/scope.err")" \
  "0|false||::warning::The paths changed since v1.3.0-dev.2 could not be classified, so this release publishes as usual.~|1"
fresh_tools
printf 'exit 1\n' >"$G_TOOLS/render-notes.sh"
chk "D-RG26 an unresolvable previous release publishes as usual" "$(SCOPE_TOOLS="$G_TOOLS" CHANNEL=stable VERSION=v1.2.1 scope_at "$G_STB")|$(said)" \
  "0|false||::warning::The release before v1.2.1 could not be resolved, so this release publishes as usual.~"
fresh_tools
printf 'reconciliations_in() { return 2; }\n' >>"$G_TOOLS/reconciliation.sh"
chk "D-RG26 so do promotions that cannot be listed" "$(SCOPE_TOOLS="$G_TOOLS" CHANNEL=stable VERSION=v1.2.1 scope_at "$G_STB")|$(said)" \
  "0|false||::warning::The promotions since v1.2.0 could not be listed, so this release publishes as usual.~"
G_GIT="$WORK/scope-git"
mkdir -p "$G_GIT"
for verb in merge-base tag; do
  printf '#!/usr/bin/env bash\n[ "$1" = %s ] && exit 128\nexec %q "$@"\n' "$verb" "$(command -v git)" >"$G_GIT/git"
  chmod 755 "$G_GIT/git"
  o=$(SCOPE_PATH="$G_GIT:" CHANNEL=dev scope_at "$G_DEV")
  case "$verb" in
    merge-base) want="::warning::Whether v1.3.0-dev.2 is an ancestor of this commit could not be read, so this release publishes as usual.~" ;;
    tag) want="::warning::The dev tags could not be listed, so this release publishes as usual.~" ;;
  esac
  chk "D-RG26 a failed git ${verb} publishes as usual" "$o|$(said)" "0|false||$want"
done
rm -rf "$G_TOOLS" "$G_GIT"

usage_rc() { # <CI_TOOLS, empty for unset> <subcommand args...> -> status|stdout bytes|GITHUB_OUTPUT bytes|the error line
  local tools=$1 rc=0
  shift
  : >"$WORK/gate-out"
  (
    cd "$G_DEV" || exit 1
    if [ -n "$tools" ]; then export CI_TOOLS="$tools"; else unset CI_TOOLS; fi
    GITHUB_OUTPUT="$WORK/gate-out" GITHUB_STEP_SUMMARY="$WORK/gate-summary" bash "$ROOT/scripts/rebuild-gate.sh" "$@"
  ) >"$WORK/usage.out" 2>"$WORK/usage.err" || rc=$?
  printf '%s|%s|%s|%s' "$rc" "$(wc -c <"$WORK/usage.out" | tr -d ' ')" "$(wc -c <"$WORK/gate-out" | tr -d ' ')" \
    "$(grep '^::error::' "$WORK/usage.err" || true)"
}
chk "D-RG27 scope without CI_TOOLS is a usage error" "$(CHANNEL=dev usage_rc "" scope)" "2|0|0|::error::rebuild-gate: CI_TOOLS is required"
chk "D-RG27 and compare" "$(usage_rc "" compare a b)" "2|0|0|::error::rebuild-gate: CI_TOOLS is required"
chk "D-RG27 scope refuses a channel that is neither dev nor stable" "$(CHANNEL=beta usage_rc "$ROOT/scripts" scope | cut -d'|' -f1-3)" "2|0|0"
chk "D-RG27 compare refuses one argument or three, deciding nothing" \
  "$(usage_rc "$ROOT/scripts" compare a | cut -d'|' -f1-3)/$(usage_rc "$ROOT/scripts" compare a b c | cut -d'|' -f1-3)" "2|0|0/2|0|0"

# The extracted scope step, end to end.
(cd "$G_DEV" && CHANNEL=dev VERSION=v1.3.0 PLATFORMS=linux/amd64,linux/arm64 GO_LANES_JSON='[]' GITHUB_EVENT_NAME=push \
  run_step scope.sh) >"$WORK/scope-step.log"
chk "D-RG19 the scope step writes its decision to the step outputs" "$(out rebuild_only)|$(out compare_tag)" "true|v1.3.0-dev.2"
chk "D-RG17 the scope step runs on a publish that builds" "$(gate '."scope-if"')" \
  "\${{ steps.tags.outputs.publish == 'true' && steps.promote.outputs.promote_digest == '' }}"
chk "D-RG17 with the caller's inputs and the ci source" "$(tr '\n' ' ' <"$WORK/scope.sh.envmap")" \
  'CHANNEL=${{ inputs.channel }} CI_TOOLS=${{ github.workspace }}/.cplieger-ci/scripts GO_LANES_JSON=${{ inputs.go-modules }} PLATFORMS=${{ inputs.platforms }} SUBPACKAGES_JSON=${{ inputs.subpackages }} VERSION=${{ inputs.version }} '
chk "D-RG17 after that source, the digest walk and the build args, before the metadata" \
  "$(gate '."scope-after" | join(",")')|$(gate '."scope-before-meta"')" "Check out the ci source,Resolve promoted digest,Resolve build args|true"
chk "D-RG17 the ci source is checked out on both channels, whatever the run publishes" "$(gate '."prepare-src-if"')" ""
chk "D-RG17 prepare hands the decision on" "$(gate '."prepare-outputs" | "\(.rebuild_only)|\(.compare_tag)"')" \
  '${{ steps.rebuild.outputs.rebuild_only }}|${{ steps.rebuild.outputs.compare_tag }}'
gstep() { jq -c --arg n "$1" ".gate.steps[] | select(.name == \$n) | $2" "$WORK/gates.json"; }
chk "D-RG18 the gate runs for a rebuild-only range with no runner images, after prepare, and hands on its compare step's skip" \
  "$(gate '.gate | "\(.if)|\(.needs)|\(.outputs.skip)"')" \
  "\${{ needs.prepare.outputs.rebuild_only == 'true' && needs.prepare.outputs.runner-images == '' }}|prepare|\${{ steps.compare.outputs.skip }}"
chk "D-RG18 the compare step reads the attestation step's answer and fails the gate on a usage error" \
  "$(gstep "Compare the package sets" '[.env, ."continue-on-error"]')" \
  '[{"CI_TOOLS":"${{ runner.temp }}/cplieger-ci/scripts","PREV_REF":"${{ steps.prev.outputs.ref }}","UNREADABLE":"${{ steps.prev.outputs.unreadable }}","COMPARE_TAG":"${{ needs.prepare.outputs.compare_tag }}"},null]'
chk "D-RG18 the attestation step gets the compared tag and the signing window's inputs" "$(tr '\n' ' ' <"$WORK/gateprev.sh.envmap")" \
  'CI_TOOLS=${{ runner.temp }}/cplieger-ci/scripts COMPARE_TAG=${{ needs.prepare.outputs.compare_tag }} EXCLUDE_RE=${{ inputs.exclude-re }} SUBPACKAGES_JSON=${{ inputs.subpackages }} '
chk "D-RG18 the compared image is scanned by the digest its attestation verified, and a failed scan is the compare step's to judge" \
  "$(gstep "Scan the compared release's image" '[.if, ."continue-on-error", .with.image, .with."output-file"]')" \
  "[\"\${{ steps.prev.outputs.ref != '' }}\",true,\"registry:\${{ steps.prev.outputs.ref }}\",\"\${{ runner.temp }}/sbom-scanned.spdx.json\"]"
chk "D-RG18 the candidate is scanned from the daemon under the name it was built at" \
  "$(gstep "Generate the candidate's SBOM" '.with.image')|$(gstep "Build the candidate image" '.with.tags')" \
  '"docker:rebuild-gate.invalid/candidate:latest"|"rebuild-gate.invalid/candidate:latest"'
chk "D-RG18 every scan uses the caller's syft config" \
  "$(jq -r '[.gate.steps[] | select((.uses // "") | startswith("anchore/sbom-action@")) | .with.config] | unique | join(" ")' "$WORK/gates.json")" \
  '${{ inputs.syft-config }}'
chk "D-RG20 build waits for the gate and skips on its skip, building when the gate was skipped" \
  "$(gate '."build-needs" | join(",")')|$(gate '."build-if"' | grep -o "!cancelled()\|needs.prepare.result == 'success'\|needs.rebuild-gate.outputs.skip != 'true'" | tr '\n' ',')" \
  "prepare,rebuild-gate|!cancelled(),needs.prepare.result == 'success',needs.rebuild-gate.outputs.skip != 'true',"
pcase() { jq -r --arg k "$1" '."publish-cases"[$k]' "$WORK/gates.json"; }
chk "D-RG21 an unchanged package set publishes nothing: finalize, build and verify-publish all hold" "$(pcase true/true)" "false|false|false"
chk "D-RG21 a gate that did not run, or found a change, publishes" "$(pcase true/)/$(pcase true/false)" "true|true|true/true|true|true"
chk "D-RG21 nothing due publishes nothing" "$(pcase false/)" "false|false|false"
chk "D-RG22 verify-publish waits for the gate and skips on its skip" \
  "$(gate '."vp-needs" | join(",")')|$(gate '."vp-if"' | grep -c "needs.rebuild-gate.outputs.skip != 'true'")" "prepare,rebuild-gate,finalize|1"
chk "D-RG22 finalize waits for it too, for the image tests and for every signed runner image" "$(gate '."finalize-needs" | join(",")')" "prepare,rebuild-gate,build,image-test,runner-publish"
chk "D-RG29 a run cancelled while the gate builds, or before its image tests pass, starts no finalize; a timed-out or failed gate still publishes" \
  "$(gate '."finalize-runs" | to_entries | map("\(.key)=\(.value)") | join(" ")')" \
  "cancel-in-gate=false gate-timeout=true gate-failure=true skip=true no-gate=true cancel-in-build=false cancel-after-build=false cancel-in-tests=false cancel-after-tests=true red-tests=false no-amd64-leg=true"
chk "D-RG23 the gate holds read access alone and logs in nowhere" \
  "$(gate '.gate.permissions | tojson')|$(gate '[.gate.steps[] | select(.name | startswith("Log in to"))] | length')" '{"contents":"read"}|0'
chk "D-RG23 its build loads the image into the runner and pushes nothing" \
  "$(gstep "Build the candidate image" '[.with.push, .with.load, .with.provenance, .with.sbom]')|$(gate '[.gate.steps[] | select(.with.push == true)] | length')" \
  "[false,true,false,false]|0"
chk "D-RG23 it signs and attests nothing and holds no token" \
  "$(gate '[.gate.steps[] | (.run // "") | select(test("cosign (sign|attest)"))] | length')|$(gate '[.gate.steps[] | (.env // {}) | keys[] | select(. == "GH_TOKEN" or . == "GITHUB_TOKEN")] | length')" "0|0"
chk "D-RG23 its scans upload nothing" \
  "$(gate '[.gate.steps[] | select((.uses // "") | startswith("anchore/sbom-action@")) | "\(.with."upload-artifact")/\(.with."upload-release-assets")"] | unique | join(" ")')" \
  "false/false"
chk "D-RG24 every job that can write waits for the gate" "$(gate '."write-reach" | tojson')" '{"build":true,"runner-build":true,"runner-publish":true,"finalize":true,"dev-receipt":true,"receipt":true}'
PLATFORMS=linux/amd64,linux/arm64 run_step matrix.sh >/dev/null
G_NAME=$(out matrix | jq -r '.[] | select(.platform == "linux/amd64") | .name')
chk "D-RG25 the gate fills the cache build's amd64 leg reads" \
  "$(gstep "Build the candidate image" '.with."cache-from"')|$(gstep "Build the candidate image" '.with."cache-to"')" \
  "\"type=gha,scope=${G_NAME}\"|\"type=gha,mode=max,scope=${G_NAME},ignore-error=true\""

# compare: the package sets, read as the notes' System packages block reads them.
gate_sbom() { # <file> <image digest> <name@version...>
  local f=$1 digest=$2
  shift 2
  jq -n --arg d "$digest" --args '{
    spdxVersion: "SPDX-2.3",
    documentDescribes: ["SPDXRef-DocumentRoot-Image"],
    packages: ([{SPDXID: "SPDXRef-DocumentRoot-Image", name: "ghcr.io/owner/app", versionInfo: $d}]
      + [$ARGS.positional | to_entries[] | (.value | split("@")) as [$n, $v]
         | {SPDXID: "SPDXRef-Package-\(.key)", name: $n, versionInfo: $v,
            externalRefs: [{referenceType: "purl", referenceLocator: "pkg:apk/alpine/\($n)@\($v)?arch=x86_64"}]}])
  }' "$@" >"$f"
}
G_REF="ghcr.io/owner/app@$(dig 7)"
gate_sbom "$WORK/g-new.json" sha256:new busybox@1.37.0-r30 musl@1.2.5-r10
gate_sbom "$WORK/g-same.json" sha256:old busybox@1.37.0-r30 musl@1.2.5-r10
gate_sbom "$WORK/g-one.json" sha256:old busybox@1.37.0-r29 musl@1.2.5-r10
gate_sbom "$WORK/g-two.json" sha256:old busybox@1.37.0-r29 musl@1.2.5-r9
compare_with() { # <new> <compared> -> the skip lines written; env PREV_REF UNREADABLE
  : >"$WORK/gate-out"
  : >"$WORK/gate-summary"
  (CI_TOOLS="$ROOT/scripts" GITHUB_OUTPUT="$WORK/gate-out" GITHUB_STEP_SUMMARY="$WORK/gate-summary" COMPARE_TAG=v1.2.0 \
    PREV_REF="${PREV_REF-$G_REF}" UNREADABLE="${UNREADABLE:-}" \
    bash "$ROOT/scripts/rebuild-gate.sh" compare "$1" "$2") >"$WORK/gate.log" 2>&1 || echo "EXIT=$?" >>"$WORK/gate.log"
  sed -n 's/^skip=//p' "$WORK/gate-out" | tr '\n' ' '
}
g_said() { grep -E '^(::(notice|warning|error)::|EXIT=)' "$WORK/gate.log" | tr '\n' '~' || true; }
g_summary() { wc -c <"$WORK/gate-summary" | tr -d ' '; }
chk "D-RG10 an unchanged package set skips the publish" "$(compare_with "$WORK/g-new.json" "$WORK/g-same.json")|$(g_said)" \
  "true |::notice::No package changed since v1.2.0, so this rebuild publishes nothing.~"
chk_has "D-RG10 and the summary names the compared release" "$(cat "$WORK/gate-summary")" \
  "Rebuild skipped: no package changed since \`v1.2.0\` (\`${G_REF}\`), so the image built from source for the comparison is discarded and nothing is published."
chk "D-RG11 one changed package publishes" "$(compare_with "$WORK/g-new.json" "$WORK/g-one.json")|$(g_said)|$(g_summary)" \
  "false |::notice::1 package changed since v1.2.0, so this rebuild is published.~|0"
chk "D-RG11 two say so in the plural" "$(compare_with "$WORK/g-new.json" "$WORK/g-two.json")|$(g_said)" \
  "false |::notice::2 packages changed since v1.2.0, so this rebuild is published.~"
chk "D-RG12 an unreadable compared SBOM publishes, naming why" \
  "$(PREV_REF='' UNREADABLE='ghcr.io/owner/app:v1.2.0 is not readable' compare_with "$WORK/g-new.json" "$WORK/g-same.json")|$(g_said)|$(g_summary)" \
  "false |::warning::Publishing this rebuild, because ghcr.io/owner/app:v1.2.0 is not readable.~|0"
chk "D-RG12 with a reason even when none was handed on" "$(PREV_REF='' compare_with "$WORK/g-new.json" "$WORK/g-same.json")|$(g_said)" \
  "false |::warning::Publishing this rebuild, because the SBOM of v1.2.0 could not be read.~"
chk "D-RG14 no candidate SBOM publishes" "$(compare_with "$WORK/none" "$WORK/g-same.json")|$(g_said)|$(g_summary)" \
  "false |::warning::Publishing this rebuild, because the rebuilt image's SBOM could not be generated.~|0"
chk "D-RG14 nor does a compared image that could not be scanned" "$(compare_with "$WORK/g-new.json" "$WORK/none")|$(g_said)|$(g_summary)" \
  "false |::warning::Publishing this rebuild, because the image of v1.2.0 could not be scanned.~|0"
echo '{}' >"$WORK/g-bad.json"
chk "D-RG14 nor two SBOMs that cannot be compared" "$(compare_with "$WORK/g-new.json" "$WORK/g-bad.json")|$(g_said)|$(g_summary)" \
  "false |::warning::Publishing this rebuild, because its SBOM and that of v1.2.0 could not be compared.~|0"
# The extracted compare step, beside an attested SBOM that inventories less than
# a scan of the same image does (a binary-only one).
gate_sbom "$WORK/g-binary.json" sha256:old app-module@v1.0.0
gate_step() { # <scan of the compared image, or none> -> the skip lines written; the attestation is g-binary.json
  rm -f "$WORK"/sbom-*.spdx.json
  cp "$WORK/g-new.json" "$WORK/sbom-new.spdx.json"
  cp "$WORK/g-binary.json" "$WORK/sbom-attested.spdx.json"
  [ "$1" = none ] || cp "$1" "$WORK/sbom-scanned.spdx.json"
  (PREV_REF=$G_REF UNREADABLE='' COMPARE_TAG=v1.2.0 run_step gatecompare.sh) >"$WORK/gate.log"
  rm -f "$WORK"/sbom-*.spdx.json
  sed -n 's/^skip=//p' "$WORK/out" | tr '\n' ' '
}
chk "D-RG13 an unchanged image skips however its attested SBOM was made" "$(gate_step "$WORK/g-same.json")|$(g_said)" \
  "true |::notice::No package changed since v1.2.0, so this rebuild publishes nothing.~"
chk "D-RG13 one changed package in the compared image's scan publishes" "$(gate_step "$WORK/g-one.json")|$(g_said)" \
  "false |::notice::1 package changed since v1.2.0, so this rebuild is published.~"
chk "D-RG13 a compared image that could not be pulled publishes" "$(gate_step none)|$(g_said)" \
  "false |::warning::Publishing this rebuild, because the image of v1.2.0 could not be scanned.~"
rm -f "$WORK"/g-*.json

# ── Release-kind line ────────────────────────────────────────────────────────
chk "D-S1 detect reads no soak record" "$(grep -c 'Read promotion record' "$WORK/detect-steps.txt" || true)" "0"
chk "D-S1 release.yaml reads no soak-override status" "$(grep -c 'soak-override' "$RELEASE_YAML" || true)" "0"
chk "D-S1 an image or TS root's kind line is the barrier's last step, after its wait, from pending's state" \
  "$(cat "$WORK/kind-output.txt")|$(cat "$WORK/kind-last.txt")|$(cat "$WORK/kind.sh.if")|$(sed -n 's/^STATE=//p' "$WORK/kind.sh.envmap")" \
  "\${{ steps.kind.outputs.kind_note }}|True|\${{ needs.detect.outputs.type == 'docker' || needs.detect.outputs.type == 'ts' }}|\${{ needs.detect.outputs.lane_state }}"
chk_has "D-S1 by release-state.sh, which reads the dev receipts" "$(cat "$WORK/kind.sh")|$(sed -n 's/^GH_TOKEN=//p' "$WORK/kind.sh.envmap")" \
  'release-state.sh" kind-note|${{ github.token }}'
chk "D-S2 the docker job forwards the barrier's kind line, else detect's" "$(jq -r '."release-kind-note"' "$WORK/docker-with.json")" \
  '${{ needs.barrier.outputs.kind_note || needs.detect.outputs.release_kind_note }}'
chk "D-S2 and the security merges, and no promotion note" \
  "$(jq -r '[."security-shas", (has("promotion-note") | tostring)] | join(" ")' "$WORK/docker-with.json")" \
  '${{ needs.detect.outputs.security_shas }} false'
chk "D-S3 docker notes read the kind-line input" "$(sed -n 's/^KIND_NOTE=//p' "$WORK/notes.sh.envmap")" \
  '${{ inputs.release-kind-note }}'
chk "D-S5 go notes read detect's kind line, which needs no proof" "$(cat "$WORK/go-notes.env")" '${{ needs.detect.outputs.release_kind_note }}'
chk "D-S5 ts notes read the barrier's, else detect's" "$(cat "$WORK/ts-notes.env")" \
  '${{ needs.barrier.outputs.kind_note || needs.detect.outputs.release_kind_note }}'
for job in go ts; do
  chk_has "D-S6 $job notes hand it to the renderer" "$(cat "$WORK/$job-notes.sh")" '--kind-note "$KIND_NOTE"'
done

# ── Docker release notes: what the step hands render-notes.sh ────────────────
# CI_TOOLS holds an install-tool.sh that prints where git-cliff would land and a
# render-notes.sh that records its argv one argument per line.
NBIN="$WORK/nbin" RN_TOOLS="$WORK/rn-tools"
mkdir -p "$NBIN" "$RN_TOOLS"
cat >"$RN_TOOLS/install-tool.sh" <<'SH'
printf '%s/%s\n' "$1" "$2"
SH
cat >"$RN_TOOLS/render-notes.sh" <<'SH'
printf '%s\n' "$@" >"$RUNNER_TEMP/rn-argv"
SH
notes_argv() { # env-prefixed: runs the notes step; prints its render-notes argv on one line
  rm -f "$WORK/rn-argv"
  PATH="$BIN:$PATH" CI_TOOLS="$RN_TOOLS" RUNNER_TEMP="$WORK" GITHUB_REPOSITORY=owner/app \
    GITHUB_SHA=abc123 VERSION=v1.3.0 GO_LANES_JSON='["yamlenv"]' \
    bash "$WORK/notes.sh" >"$WORK/notes.log" 2>&1 || echo "EXIT=$?"
  [ -f "$WORK/rn-argv" ] && tr '\n' ' ' <"$WORK/rn-argv"
}
rm -f "$WORK/sbom-prev.spdx.json"
TWO_HEAD="--site docker --version v1.3.0 --go-lanes [\"yamlenv\"] --kind-note Promoted from \`v1.3.0-dev.2\` --repo owner/app --release-commit abc123 --security-shas $WORK/security-shas --out RELEASE_NOTES.md"
chk "D-N4 the notes render the explicit range, with no SBOM pair without a previous one" \
  "$(KIND_NOTE='Promoted from `v1.3.0-dev.2`' SECURITY_SHAS="aaa bbb" notes_argv)" "$TWO_HEAD "
chk "D-N4 the security merges are one per line" "$(tr '\n' ' ' <"$WORK/security-shas")" "aaa bbb "
printf '{}\n' >"$WORK/sbom-prev.spdx.json"
chk "D-N5 a verified previous SBOM joins the new one" \
  "$(KIND_NOTE='Promoted from `v1.3.0-dev.2`' SECURITY_SHAS="" notes_argv)" \
  "$TWO_HEAD --sbom-prev $WORK/sbom-prev.spdx.json --sbom-new sbom.spdx.json "
rm -f "$WORK/sbom-prev.spdx.json"
chk "D-N6 the notes and previous-SBOM steps hold no token" "$(gate '."token-env" | length')" "0"

# ── The previous release's SBOM, verified before it is read ─────────────────
# Stub cosign: verify-attestation exits COSIGN_VERIFY_RC (a transport error)
# and otherwise prints COSIGN_VERIFIED (the attestations it verified) only for
# a certificate "<repository> <commit>" line in COSIGN_SIGNED its flags
# match, answering a mismatch as cosign does; download prints COSIGN_ATT, every attestation
# attached, signed or not. A stub sleep keeps the retry backoff instant.
printf '#!/bin/sh\nexit 0\n' >"$NBIN/sleep"
export COSIGN_LOG="$WORK/cosign.log" COSIGN_VERIFY_RC=0 COSIGN_ATT="$WORK/att.jsonl" COSIGN_VERIFIED="$WORK/verified.jsonl" \
  COSIGN_SIGNED="$WORK/cosign-signed"
cat >"$NBIN/cosign" <<'SH'
#!/bin/sh
printf '%s\n' "$*" >>"$COSIGN_LOG"
case "$1 $2" in
  "verify-attestation --type")
    [ "$COSIGN_VERIFY_RC" = 0 ] || exit "$COSIGN_VERIFY_RC"
    repo="" sha=""
    while [ "$#" -gt 0 ]; do
      case "$1" in
        --certificate-github-workflow-repository) repo=$2 ;;
        --certificate-github-workflow-sha) sha=$2 ;;
      esac
      shift
    done
    # An absent flag constrains nothing, as in cosign.
    if awk -v r="$repo" -v s="$sha" '(r == "" || $1 == r) && (s == "" || $2 == s) { f = 1 } END { exit !f }' "$COSIGN_SIGNED" 2>/dev/null; then
      cat "$COSIGN_VERIFIED"
      exit 0
    fi
    echo "Error: no matching attestations: none of the expected identities matched what was in the certificate" >&2
    exit 1
    ;;
  "download attestation") cat "$COSIGN_ATT"; exit 0 ;;
  "sign-blob --yes")
    if [ "${COSIGN_SIGN_RC:-0}" != 0 ]; then
      case "$3" in ${COSIGN_SIGN_FAIL:-*}) exit "$COSIGN_SIGN_RC" ;; esac
    fi
    printf 'bundle over %s\n' "$(sha256sum <"$3" | cut -d' ' -f1)" >"$5"
    exit 0
    ;;
esac
echo "stub: unexpected cosign $*" >&2
exit 22
SH
chmod 755 "$NBIN/sleep" "$NBIN/cosign"
NOTESREPO="$WORK/notesrepo"
git init -q -b main "$NOTESREPO"
commit_in "$NOTESREPO" "feat: first" main.go=v1 go.mod="module example.com/app" .go-os=darwin,windows LICENSE=app-license >/dev/null
prev_sbom() { # env-prefixed: runs the step in NOTESREPO; prints EXIT=n on failure
  : >"$COSIGN_LOG"
  rm -f "$WORK/sbom-prev.spdx.json"
  (cd "$NOTESREPO" && PATH="$NBIN:$BIN:$PATH" CI_TOOLS="$ROOT/scripts" RUNNER_TEMP="$WORK" REGISTRY=ghcr.io GITHUB_REPOSITORY=owner/app \
    IMAGE_NAME=owner/app VERSION=v1.3.0 EXCLUDE_RE="$EXCLUDE_RE_FULL" SUBPACKAGES_JSON="${PREV_SUBS:-[]}" bash "$WORK/prevsbom.sh" 2>&1) || echo "EXIT=$?"
}
SPDX='{"spdxVersion":"SPDX-2.3","packages":[{"SPDXID":"SPDXRef-a","name":"busybox","versionInfo":"1.37.0-r29"}]}'
EVIL='{"spdxVersion":"SPDX-2.3","packages":[{"SPDXID":"SPDXRef-a","name":"busybox","versionInfo":"0.0.0-forged"}]}'
envelope() { # <shape> <subject digest> [predicate] -> one attestation line
  local payload
  payload=$(jq -cn --argjson p "${3:-$SPDX}" --arg d "${2#sha256:}" \
    '{_type: "https://in-toto.io/Statement/v1", subject: [{name: "ghcr.io/owner/app", digest: {sha256: $d}}], predicateType: "https://spdx.dev/Document", predicate: $p}' \
    | base64 | tr -d '\n')
  case "$1" in
    bundle) jq -cn --arg p "$payload" '{dsseEnvelope: {payload: $p, payloadType: "application/vnd.in-toto+json"}}' ;;
    dsse) jq -cn --arg p "$payload" '{payload: $p, payloadType: "application/vnd.in-toto+json"}' ;;
  esac
}
o=$(prev_sbom)
chk_has "D-Q1 a first release has no previous SBOM" "$o" "No earlier stable release exists, so the notes carry no system-package diff."
chk "D-Q1 and asks cosign nothing" "$(wc -l <"$COSIGN_LOG" | tr -d ' ')|$([ -f "$WORK/sbom-prev.spdx.json" ] && echo file || echo none)" "0|none"
git -C "$NOTESREPO" tag v1.2.0
git -C "$NOTESREPO" tag v1.10.0
git -C "$NOTESREPO" tag v1.2.0-dev.1
o=$(prev_sbom)
chk_has "D-Q2 a previous tag missing from the registry is skipped" "$o" "The notes carry no system-package diff, because ghcr.io/owner/app:v1.2.0 is not readable."
chk "D-Q2 by version, not by name, and with no cosign call" "$(wc -l <"$COSIGN_LOG" | tr -d ' ')" "0"
PREV_DIGEST=$(dig 7)
printf '%s\n' "owner/app:v1.2.0 $PREV_DIGEST" >"$TAGS"
C1=$(git -C "$NOTESREPO" rev-parse v1.2.0)
echo "owner/app $C1" >"$COSIGN_SIGNED"
envelope bundle "$PREV_DIGEST" >"$COSIGN_VERIFIED"
# Every attestation attached: an unsigned forgery first, then the signed one.
{
  envelope bundle "$PREV_DIGEST" "$EVIL"
  envelope bundle "$PREV_DIGEST"
} >"$COSIGN_ATT"
o=$(prev_sbom)
chk "D-Q3 a verified bundle attestation yields the previous SPDX document" "$(jq -c . "$WORK/sbom-prev.spdx.json" 2>/dev/null)" "$(jq -c . <<<"$SPDX")"
chk_has "D-Q3 verified against this workflow's identity, by digest" "$(head -n1 "$COSIGN_LOG")" \
  "verify-attestation --type spdxjson --certificate-oidc-issuer https://token.actions.githubusercontent.com --certificate-identity-regexp ^https://github\.com/cplieger/ci/\.github/workflows/docker-release\.yaml@ --certificate-github-workflow-repository owner/app --certificate-github-workflow-sha $C1 ghcr.io/owner/app@${PREV_DIGEST}"
chk "D-Q3 read from what verification printed, with no separate download" "$(cut -d' ' -f1 "$COSIGN_LOG" | tr '\n' ' ')" "verify-attestation "
# The rebuild gate verifies the compared release's attestation through the
# same owner, and never fails on it: an unverifiable one publishes the rebuild.
gate_prev() { # env-prefixed COMPARE_TAG: runs the gate's step in NOTESREPO; prints its GITHUB_OUTPUT, or EXIT=n
  : >"$WORK/gate-out"
  rm -f "$WORK/sbom-attested.spdx.json"
  (cd "$NOTESREPO" && PATH="$NBIN:$BIN:$PATH" CI_TOOLS="$ROOT/scripts" RUNNER_TEMP="$WORK" REGISTRY=ghcr.io \
    GITHUB_REPOSITORY=owner/app IMAGE_NAME=owner/app EXCLUDE_RE="$EXCLUDE_RE_FULL" SUBPACKAGES_JSON='[]' \
    GITHUB_OUTPUT="$WORK/gate-out" bash "$WORK/gateprev.sh") >"$WORK/gateprev.log" 2>&1 || echo "EXIT=$?"
  cat "$WORK/gate-out"
}
gate_file() { [ -f "$WORK/sbom-attested.spdx.json" ] && jq -c . "$WORK/sbom-attested.spdx.json" || echo none; }
chk "D-RG15 the gate reads a verified compared SBOM and names its digest" \
  "$(COMPARE_TAG=v1.2.0 gate_prev)|$(gate_file)" "ref=ghcr.io/owner/app@${PREV_DIGEST}|$(jq -c . <<<"$SPDX")"
chk "D-RG15 an unreadable tag is a reason, never a failure" \
  "$(COMPARE_TAG=v1.10.0 gate_prev)|$(gate_file)" "unreadable=ghcr.io/owner/app:v1.10.0 is not readable|none"
o=$(COSIGN_VERIFY_RC=1 COMPARE_TAG=v1.2.0 gate_prev)
chk "D-RG15 so is an attestation cosign cannot vouch for" "${o%%=*}=|$(gate_file)|$(grep -c '^EXIT=' <<<"$o" || true)" "unreadable=|none|0"
rsbom() { # <args...> -> rc|stdout of release-sbom.sh in NOTESREPO
  local rc=0 o
  o=$(cd "$NOTESREPO" && PATH="$NBIN:$BIN:$PATH" REGISTRY=ghcr.io IMAGE_NAME=owner/app GITHUB_REPOSITORY=owner/app \
    EXCLUDE_RE="$EXCLUDE_RE_FULL" SUBPACKAGES_JSON='[]' bash "$ROOT/scripts/release-sbom.sh" "$@" 2>/dev/null) || rc=$?
  echo "$rc|$o"
}
chk "D-RG16 release-sbom.sh refuses one argument" "$(rsbom v1.2.0)" "2|"
chk "D-RG16 and three" "$(rsbom v1.2.0 "$WORK/x.json" extra)" "2|"
chk "D-RG16 and prints the ref it read" "$(rsbom v1.2.0 "$WORK/x.json")" "0|ghcr.io/owner/app@${PREV_DIGEST}"
rm -f "$WORK/x.json"
envelope dsse "$PREV_DIGEST" >"$COSIGN_VERIFIED"
prev_sbom >/dev/null
chk "D-Q4 the DSSE envelope shape decodes too" "$(jq -c . "$WORK/sbom-prev.spdx.json" 2>/dev/null)" "$(jq -c . <<<"$SPDX")"
{
  envelope bundle "$(dig 8)" "$EVIL"
  envelope bundle "$PREV_DIGEST"
} >"$COSIGN_VERIFIED"
prev_sbom >/dev/null
chk "D-Q8 a verified statement about another image is skipped for the one about this digest" \
  "$(jq -c . "$WORK/sbom-prev.spdx.json" 2>/dev/null)" "$(jq -c . <<<"$SPDX")"
envelope bundle "$(dig 8)" >"$COSIGN_VERIFIED"
o=$(prev_sbom)
chk_has "D-Q8 and with only such a statement nothing is read" "$o" "carries no SPDX document for ${PREV_DIGEST}"
chk "D-Q8 leaving no file" "$([ -f "$WORK/sbom-prev.spdx.json" ] && echo file || echo none)" "none"
o=$(COSIGN_VERIFY_RC=1 prev_sbom)
chk_has "D-Q5 an attestation that does not verify is not read" "$o" "does not verify"
chk "D-Q5 nothing downloaded, no file, the step still passes" \
  "$(grep -c '^download' "$COSIGN_LOG" || true)|$([ -f "$WORK/sbom-prev.spdx.json" ] && echo file || echo none)|$(printf '%s' "$o" | grep -c '^EXIT=' || true)" "0|none|0"
printf '{"payload":"%s"}\n' "$(printf '{"predicate":"not a document"}' | base64 | tr -d '\n')" >"$COSIGN_VERIFIED"
o=$(prev_sbom)
chk_has "D-Q6 an attestation without an SPDX document is dropped" "$o" "carries no SPDX document"
chk "D-Q6 and leaves no file" "$([ -f "$WORK/sbom-prev.spdx.json" ] && echo file || echo none)" "none"
# Every consumer signs as this workflow, so the repository and a commit that
# could have published the tag are what bind the attestation to it.
prev_file() { [ -f "$WORK/sbom-prev.spdx.json" ] && echo file || echo none; }
asked() { sed -n 's/.*--certificate-github-workflow-sha \([0-9a-f]*\) .*/\1/p' "$COSIGN_LOG" | tr '\n' ' '; }
envelope bundle "$PREV_DIGEST" >"$COSIGN_VERIFIED"
echo "other/app $C1" >"$COSIGN_SIGNED"
o=$(prev_sbom)
chk "D-Q9 a byte-valid attestation another repository's run signed is not read" "$(prev_file)" "none"
chk_has "D-Q9 and says why" "$o" "The notes carry no system-package diff, because the SBOM attestation of v1.2.0 on ghcr.io/owner/app@${PREV_DIGEST} does not verify as this repository's."
M2=$(commit_in "$NOTESREPO" "fix: a later main commit" main.go=v2)
SIDE=$(git -C "$NOTESREPO" commit-tree -p "$C1" -m "fix: off main's history" "$C1^{tree}")
echo "owner/app $SIDE" >"$COSIGN_SIGNED"
o=$(prev_sbom)
chk "D-Q9 one this repository signed at a commit outside the publishing window is not read" \
  "$(prev_file)|$(asked)" "none|$C1 $M2 "
echo "owner/app $M2" >"$COSIGN_SIGNED"
prev_sbom >/dev/null
chk "D-Q9 one a later main commit in the window signed (it re-pushed the tag) is read" "$(prev_file)|$(asked)" "file|$C1 $M2 "
# A promotion's image was signed by the dev run that built it: the promoted
# commit's, or an ancestor's it carries unchanged, main's commits included.
git -C "$NOTESREPO" checkout -q -b dev
TA=$(commit_in "$NOTESREPO" "feat: dev work" main.go=v3)
TT=$(commit_in "$NOTESREPO" "docs: dev notes" README.md=dev)
REC=$(git -C "$NOTESREPO" commit-tree -p "$M2" -p "$TT" -m "release: promote dev into main" "$TT^{tree}")
git -C "$NOTESREPO" checkout -q -B main "$REC"
git -C "$NOTESREPO" tag v1.2.5
printf '%s\n' "owner/app:v1.2.5 $PREV_DIGEST" >"$TAGS"
echo "owner/app $TA" >"$COSIGN_SIGNED"
prev_sbom >/dev/null
chk "D-Q10 a promotion's attestation signed by its dev build's run is read, the promoted commit asked first" \
  "$(prev_file)|$(asked)" "file|$TT $TA "
echo "owner/app $M2" >"$COSIGN_SIGNED"
o=$(prev_sbom)
chk "D-Q10 one signed at a main commit the promotion did not bring is not" "$(prev_file)|$(asked)" "none|$TT $TA "
MM=$(commit_in "$NOTESREPO" "fix(deps): update module example.org/x" go.sum=b)
git -C "$NOTESREPO" checkout -q dev
TD=$(commit_in "$NOTESREPO" "docs: more dev notes" README.md=dev2)
REC2=$(git -C "$NOTESREPO" commit-tree -p "$MM" -p "$TD" -m "release: promote dev into main" "$TD^{tree}")
git -C "$NOTESREPO" checkout -q -B main "$REC2"
git -C "$NOTESREPO" tag v1.2.6
printf '%s\n' "owner/app:v1.2.6 $PREV_DIGEST" >"$TAGS"
echo "owner/app $TT" >"$COSIGN_SIGNED"
prev_sbom >/dev/null
chk "D-Q10 one signed at the merge base the promoted commit carries unchanged is read" "$(prev_file)|$(asked)" "file|$TD $TT "
echo "owner/app $MM" >"$COSIGN_SIGNED"
prev_sbom >/dev/null
chk "D-Q10 one signed at main's own commit is not, the walk stopping at the shipped change" \
  "$(prev_file)|$(asked)" "none|$TD $TT $TA "
git -C "$NOTESREPO" checkout -q dev
TX=$(commit_in "$NOTESREPO" "fix: dev fix" main.go=v5)
REC3=$(git -C "$NOTESREPO" commit-tree -p "$REC2" -p "$TX" -m "release: promote dev into main" "$TX^{tree}")
git -C "$NOTESREPO" checkout -q -B main "$REC3"
git -C "$NOTESREPO" tag v1.2.7
printf '%s\n' "owner/app:v1.2.7 $PREV_DIGEST" >"$TAGS"
echo "owner/app $TD" >"$COSIGN_SIGNED"
prev_sbom >/dev/null
chk "D-Q10 a promoted commit that changes a shipped path is asked alone" "$(prev_file)|$(asked)" "none|$TX "
chk "D-Q10 the step reads the exclusion list the promotion's digest walk used" \
  "$(sed -n 's/^EXCLUDE_RE=//p' "$WORK/prevsbom.sh.envmap")" '${{ inputs.exclude-re }}'
chk "D-Q10 and the subpackage list it used" "$(sed -n 's/^SUBPACKAGES_JSON=//p' "$WORK/prevsbom.sh.envmap")" '${{ inputs.subpackages }}'
chk "D-Q10 which release.yaml hands the image job" "$(jq -r '.subpackages' "$WORK/docker-with.json")" '${{ needs.detect.outputs.subpackages }}'
# Any other tag's image is signed at its commit or at a first-parent ancestor
# whose image it re-tagged, which promote-digest.sh decides the same way: never
# a merge's, so a main release right after a promotion was built at its commit.
TN=$(commit_in "$NOTESREPO" "docs: main notes" README.md=main)
git -C "$NOTESREPO" tag v1.2.8
printf '%s\n' "owner/app:v1.2.8 $PREV_DIGEST" >"$TAGS"
echo "owner/app $TN" >"$COSIGN_SIGNED"
prev_sbom >/dev/null
chk "D-Q11 a main release over a promotion reads the attestation its own build made" "$(prev_file)|$(asked)" "file|$TN "
echo "owner/app $REC3" >"$COSIGN_SIGNED"
prev_sbom >/dev/null
chk "D-Q11 never the promotion's, whose image it does not carry" "$(prev_file)|$(asked)" "none|$TN "
echo "owner/app $TX" >"$COSIGN_SIGNED"
prev_sbom >/dev/null
chk "D-Q11 nor past the merge it would have had to cross" "$(prev_file)|$(asked)" "none|$TN "
TP1=$(commit_in "$NOTESREPO" "feat(web): add the web package" web/package.json='{"name":"@o/web","dependencies":{"a":"1.0.0"}}')
TP2=$(commit_in "$NOTESREPO" "fix(deps): update dependency a to v1.0.1" web/package.json='{"name":"@o/web","dependencies":{"a":"1.0.1"}}')
git -C "$NOTESREPO" tag v1.2.9
printf '%s\n' "owner/app:v1.2.9 $PREV_DIGEST" >"$TAGS"
echo "owner/app $TP1" >"$COSIGN_SIGNED"
PREV_SUBS='["web"]' prev_sbom >/dev/null
chk "D-Q11 a release owed to a subpackage's manifest was built at its own commit" "$(prev_file)|$(asked)" "none|$TP2 "
prev_sbom >/dev/null
chk "D-Q11 where an undeclared package.json carried the earlier image" "$(prev_file)|$(asked)" "file|$TP2 $TP1 "
: >"$TAGS"
chk_has "D-Q7 runs on stable publishes only" "$(gate '."prevsbom-if"')" \
  "steps.claim.outputs.claimed == 'true' && inputs.channel == 'stable'"
chk "D-Q7 after the new SBOM and before the notes" "$(gate '."prevsbom-order"')" "true"

# ── Repair: the signed assets of a missing image Release ─────────────────────
attested() { # <tag> -> the script's exit status|its stdout, with the document in $WORK/att.out
  local rc=0 o
  rm -f "$WORK/att.out"
  o=$(cd "$NOTESREPO" && PATH="$NBIN:$BIN:$PATH" GITHUB_REPOSITORY=owner/app EXCLUDE_RE="$EXCLUDE_RE_FULL" SUBPACKAGES_JSON='[]' \
    READBACK_SLEEP=0 bash "$ROOT/scripts/attested-sbom.sh" "ghcr.io/owner/app@${PREV_DIGEST}" v1.2.0 "$WORK/att.out" 2>/dev/null) || rc=$?
  echo "$rc|$o"
}
echo "owner/app $C1" >"$COSIGN_SIGNED"
envelope bundle "$PREV_DIGEST" >"$COSIGN_VERIFIED"
chk "D-A1 attested-sbom.sh writes the verified document and says nothing" "$(attested v1.2.0)|$(jq -c . "$WORK/att.out")" "0||$(jq -c . <<<"$SPDX")"
echo "other/app $C1" >"$COSIGN_SIGNED"
chk "D-A1 exits 3 when nothing verifies as this repository's, writing nothing" "$(attested v1.2.0)|$([ -e "$WORK/att.out" ] && echo file || echo none)" \
  "3|the SBOM attestation of v1.2.0 on ghcr.io/owner/app@${PREV_DIGEST} does not verify as this repository's|none"
chk "D-A1 and 1 when cosign cannot tell" "$(COSIGN_VERIFY_RC=1 attested v1.2.0 | cut -d'|' -f1)" "1"
echo "owner/app $C1" >"$COSIGN_SIGNED"
envelope bundle "$(dig 8)" >"$COSIGN_VERIFIED"
chk "D-A1 and 3 when the verified statements name another digest" "$(attested v1.2.0)" \
  "3|the verified SBOM attestation of v1.2.0 carries no SPDX document for ${PREV_DIGEST}"
ASSETS_RT="$WORK/rt-assets" ASSETS_DIR="$WORK/rt-assets/assets" ABIN="$WORK/abin"
mkdir -p "$ABIN"
ln -s "$NBIN/cosign" "$NBIN/sleep" "$ABIN/"
# The go stub writes each output with what built it: the target, cgo, the
# ldflags, the package and the first line of main.go in its working directory,
# and logs the call; GO_FAIL_TARGET fails one target's build. It refuses a build
# without -trimpath, -buildmode=exe or GOWORK=off, or of anything but one
# existing directory named once. For collect-licenses.sh it reports a module
# that links the standard library and, on Windows alone, a second module.
export GO_LOG="$WORK/go.log" GO_ROOT="$WORK/goroot" GO_WINMOD="$WORK/winmod"
mkdir -p "$GO_ROOT" "$GO_WINMOD"
echo go-license >"$GO_ROOT/LICENSE"
echo winmod-license >"$GO_WINMOD/LICENSE"
cat >"$ABIN/go" <<'SH'
#!/bin/sh
case "$*" in
  'env GOROOT') echo "$GO_ROOT" && exit ;;
  'list -m -f {{.Path}}') echo example.com/app && exit ;;
  'list -m -f {{.Dir}}') pwd && exit ;;
  'list -f '*) echo example.com/app && exit ;;
  'list -deps -f '*)
    printf 'd\texample.com/app\t%s\t%s\n' "$PWD" "$PWD"
    [ "$GOOS" != windows ] || printf 'd\texample.com/winmod\t%s\t%s\n' "$GO_WINMOD" "$GO_WINMOD"
    exit
    ;;
esac
[ "$1" = build ] || { echo "stub: unexpected go $*" >&2 && exit 22; }
shift
out="" ldflags="" pkg="" trim="" exe=""
while [ $# -gt 0 ]; do
  case "$1" in
    -trimpath) trim=1 ;;
    -buildmode=exe) exe=1 ;;
    -ldflags) ldflags=$2 && shift ;;
    -o) out=$2 && shift ;;
    -*) echo "stub: unexpected go build flag $1" >&2 && exit 22 ;;
    *)
      [ -z "$pkg" ] && [ -n "$1" ] || { echo "stub: go build of an empty or a second package" >&2 && exit 22; }
      pkg=$1
      ;;
  esac
  shift
done
[ -n "$out" ] && [ -d "$pkg" ] && [ -n "$trim" ] && [ -n "$exe" ] && [ "${GOWORK:-}" = off ] \
  || { echo "stub: go build needs -trimpath, -buildmode=exe, GOWORK=off, -o and a package" >&2 && exit 22; }
printf '%s/%s\n' "$GOOS" "$GOARCH" >>"$GO_LOG"
if [ "${GO_FAIL_TARGET:-}" = "$GOOS/$GOARCH" ]; then echo "stub: build failed" >&2 && exit 1; fi
printf '%s/%s cgo=%s ldflags=%s pkg=%s main=%s\n' "$GOOS" "$GOARCH" "$CGO_ENABLED" "$ldflags" "$pkg" "$(head -1 main.go)" >"$out"
SH
chmod 755 "$ABIN/go"
sorted_words() { tr ' ' '\n' <<<"$*" | sed '/^$/d' | sort | tr '\n' ' '; }
BIN_NAMES=""
for t in app-linux-amd64 app-linux-arm64 app-darwin-amd64 app-darwin-arm64 app-windows-amd64.exe app-windows-arm64.exe LICENSES.txt; do
  BIN_NAMES="$BIN_NAMES $t $t.sha256 $t.sigstore.json"
done
assets() { # <tag> -> rc|the files handed on, in ASSETS_DIR, with a log in $WORK/assets.log
  local rc=0
  rm -rf "$ASSETS_RT"
  mkdir -p "$ASSETS_RT"
  : >"$COSIGN_LOG"
  (cd "$NOTESREPO" && PATH="$ABIN:$BIN:$PATH" CI_TOOLS="$ROOT/scripts" RUNNER_TEMP="$ASSETS_RT" GITHUB_WORKSPACE="$NOTESREPO" REGISTRY=ghcr.io \
    IMAGE_NAME=owner/app GITHUB_REPOSITORY=owner/app TAG="$1" EXCLUDE_RE="$EXCLUDE_RE_FULL" SUBPACKAGES_JSON='[]' READBACK_SLEEP=0 \
    bash "$WORK/rassets.sh") >"$WORK/assets.log" 2>&1 || rc=$?
  echo "$rc|$(find "$ASSETS_DIR" -mindepth 1 -printf '%f\n' 2>/dev/null | sort | tr '\n' ' ')"
}
signed() { grep -c '^sign-blob --yes' "$COSIGN_LOG" || true; }
printf '%s\n' "owner/app:v1.2.0 $PREV_DIGEST" >"$TAGS"
envelope bundle "$PREV_DIGEST" >"$COSIGN_VERIFIED"
chk "D-A2 a tag without a dashboard hands on its attested SBOM and the SBOM's signature" \
  "$(assets v1.2.0)|$(jq -c . "$ASSETS_DIR/sbom.spdx.json")" "0|binary-assets.txt sbom.spdx.json sbom.spdx.json.sigstore.json |$(jq -c . <<<"$SPDX")"
chk "D-A2 with an empty binary list, as no client is built" "$(wc -c <"$ASSETS_DIR/binary-assets.txt" | tr -d ' ')" "0"
chk "D-A2 signed with the release's own bundle name" "$(grep '^sign-blob' "$COSIGN_LOG")|$(cat "$ASSETS_DIR/sbom.spdx.json.sigstore.json")" \
  "sign-blob --yes sbom.spdx.json --bundle sbom.spdx.json.sigstore.json|bundle over $(sha256sum <"$ASSETS_DIR/sbom.spdx.json" | cut -d' ' -f1)"
: >"$GO_LOG"
r=$(BINARIES='app=.' assets v1.2.0)
chk "D-A2 with BINARIES the repair builds the tag's binaries beside its SBOM" "$r|$(signed)" \
  "0|$(sorted_words "$BIN_NAMES binary-assets.txt sbom.spdx.json sbom.spdx.json.sigstore.json")|8"
chk "D-A2 from the tag's own tree, with the tag in -ldflags" "$(cat "$ASSETS_DIR/app-linux-amd64")" \
  "linux/amd64 cgo=0 ldflags=-s -w -X main.version=v1.2.0 pkg=. main=$(git -C "$NOTESREPO" show v1.2.0:main.go)"
DSH=$(commit_in "$NOTESREPO" "feat: ship a dashboard" grafana-dashboard.json='{"uid":"app"}')
git -C "$NOTESREPO" tag v2.0.0
printf '{"uid":"edited after the tag"}' >"$NOTESREPO/grafana-dashboard.json"
printf '%s\n' "owner/app:v2.0.0 $PREV_DIGEST" >"$TAGS"
echo "owner/app $DSH" >"$COSIGN_SIGNED"
chk "D-A3 a tag shipping a dashboard hands on the dashboard, its checksum and its signature too" "$(assets v2.0.0)|$(signed)" \
  "0|binary-assets.txt grafana-dashboard.json grafana-dashboard.json.sha256 grafana-dashboard.json.sigstore.json sbom.spdx.json sbom.spdx.json.sigstore.json |2"
chk "D-A3 the dashboard is the tag commit's, checked as the release names it" \
  "$(cat "$ASSETS_DIR/grafana-dashboard.json")|$(cd "$ASSETS_DIR" && sha256sum -c grafana-dashboard.json.sha256)" '{"uid":"app"}|grafana-dashboard.json: OK'
chk "D-A4 a failed SBOM signature hands nothing on" "$(COSIGN_SIGN_RC=1 assets v2.0.0 | cut -d'|' -f1)" "1"
chk_has "D-A4 naming the missing bundle" "$(cat "$WORK/assets.log")" \
  "::error::sbom.spdx.json.sigstore.json is missing, because cosign could not sign sbom.spdx.json. v2.0.0 is not published without it."
chk "D-A4 a failed dashboard signature hands nothing on either" \
  "$(COSIGN_SIGN_RC=1 COSIGN_SIGN_FAIL=grafana-dashboard.json assets v2.0.0 | cut -d'|' -f1)|$(grep -c '^sign-blob --yes sbom.spdx.json ' "$COSIGN_LOG")" "1|1"
chk_has "D-A4 naming that bundle" "$(cat "$WORK/assets.log")" \
  "::error::grafana-dashboard.json.sigstore.json is missing, because cosign could not sign grafana-dashboard.json. v2.0.0 is not published without it."
echo "owner/app $C1" >"$COSIGN_SIGNED"
chk "D-A5 an SBOM attestation that does not verify fails before any signature" "$(assets v2.0.0)|$(signed)" "1||0"
chk_has "D-A5 naming the missing asset and why" "$(cat "$WORK/assets.log")" \
  "::error::sbom.spdx.json is missing, because the SBOM attestation of v2.0.0 on ghcr.io/owner/app@${PREV_DIGEST} does not verify as this repository's. v2.0.0 is not published without it."
: >"$TAGS"
echo "owner/app $DSH" >"$COSIGN_SIGNED"
chk "D-A6 an image the registry does not serve at the tag fails before cosign" "$(assets v2.0.0)|$(wc -l <"$COSIGN_LOG" | tr -d ' ')" "1||0"
chk_has "D-A6 naming the missing asset" "$(cat "$WORK/assets.log")" \
  "::error::sbom.spdx.json is missing, because the image digest that v2.0.0 published is unknown. v2.0.0 is not published without it."
# The tree's API document, on a side branch whose tags are deleted after, so
# no later case sees them in a signing window.
git -C "$NOTESREPO" checkout -q -b api-document "$DSH"
OAPI=$(commit_in "$NOTESREPO" "feat: publish the API document" docs/openapi.json='{"openapi":"3.1.0"}')
git -C "$NOTESREPO" tag v2.0.1
printf '{"openapi":"edited after the tag"}' >"$NOTESREPO/docs/openapi.json"
printf '%s\n' "owner/app:v2.0.1 $PREV_DIGEST" >"$TAGS"
echo "owner/app $OAPI" >"$COSIGN_SIGNED"
OAPI_ASSETS="openapi.json openapi.json.sha256 openapi.json.sigstore.json"
DASH_NAMES="grafana-dashboard.json grafana-dashboard.json.sha256 grafana-dashboard.json.sigstore.json"
chk "D-A9 a tag whose tree holds docs/openapi.json hands it on as openapi.json, with its checksum and signature" \
  "$(assets v2.0.1)|$(signed)" "0|binary-assets.txt $DASH_NAMES $OAPI_ASSETS sbom.spdx.json sbom.spdx.json.sigstore.json |3"
chk "D-A9 the document is the tag commit's, checked as the release names it" \
  "$(cat "$ASSETS_DIR/openapi.json")|$(cd "$ASSETS_DIR" && sha256sum -c openapi.json.sha256)" '{"openapi":"3.1.0"}|openapi.json: OK'
chk "D-A9 and signed under its asset name" "$(grep -c '^sign-blob --yes openapi.json --bundle openapi.json.sigstore.json$' "$COSIGN_LOG")" "1"
chk "D-A10 a failed signature of it hands nothing on" \
  "$(COSIGN_SIGN_RC=1 COSIGN_SIGN_FAIL=openapi.json assets v2.0.1 | cut -d'|' -f1)" "1"
chk_has "D-A10 naming that bundle" "$(cat "$WORK/assets.log")" \
  "::error::openapi.json.sigstore.json is missing, because cosign could not sign openapi.json. v2.0.1 is not published without it."
git -C "$NOTESREPO" checkout -q docs/openapi.json
git -C "$NOTESREPO" rm -q docs/openapi.json
mkdir -p "$NOTESREPO/docs"
ln -s ../main.go "$NOTESREPO/docs/openapi.json"
git -C "$NOTESREPO" add docs/openapi.json
git -C "$NOTESREPO" commit -q -m "chore: link the API document"
git -C "$NOTESREPO" tag v2.0.2
printf '%s\n' "owner/app:v2.0.2 $PREV_DIGEST" >"$TAGS"
echo "owner/app $(git -C "$NOTESREPO" rev-parse HEAD)" >"$COSIGN_SIGNED"
chk "D-A11 a docs/openapi.json that is not a regular file hands nothing on" "$(assets v2.0.2 | cut -d'|' -f1)" "1"
chk_has "D-A11 naming it" "$(cat "$WORK/assets.log")" \
  "::error::docs/openapi.json at v2.0.2 is not a regular file, so openapi.json cannot be published from it."
SSRT="$WORK/ss-rt"
stage_signed() { # <commit> -> rc|the files the finalize step staged, with a log in $WORK/ss.log
  local rc=0
  rm -rf "$SSRT"
  mkdir -p "$SSRT"
  : >"$COSIGN_LOG"
  printf '%s\n' "$SPDX" >"$NOTESREPO/sbom.spdx.json"
  (cd "$NOTESREPO" && PATH="$ABIN:$BIN:$PATH" CI_TOOLS="$ROOT/scripts" RUNNER_TEMP="$SSRT" GITHUB_SHA="$1" VERSION=v2.0.1 \
    READBACK_SLEEP=0 bash "$WORK/stagesign.sh") >"$WORK/ss.log" 2>&1 || rc=$?
  rm -f "$NOTESREPO/sbom.spdx.json"
  echo "$rc|$(find "$SSRT/release-assets" -mindepth 1 -printf '%f\n' 2>/dev/null | sort | tr '\n' ' ')"
}
[ -s "$WORK/stagesign.sh" ] || fail "D-S0 the finalize step staging the release assets was not extracted"
chk "D-S0 it runs on stable publishes only" "$(cat "$WORK/stagesign.sh.if")" "\${{ steps.claim.outputs.claimed == 'true' && inputs.channel == 'stable' }}"
chk "D-S1 a release commit holding docs/openapi.json stages and signs it beside the SBOM and the dashboard" \
  "$(stage_signed "$OAPI")|$(signed)" "0|binary-assets.txt $DASH_NAMES $OAPI_ASSETS sbom.spdx.json sbom.spdx.json.sigstore.json |3"
chk "D-S1 the release commit's document, not the working tree's" \
  "$(cat "$SSRT/release-assets/openapi.json")|$(cd "$SSRT/release-assets" && sha256sum -c openapi.json.sha256)" '{"openapi":"3.1.0"}|openapi.json: OK'
chk "D-S1 and the SBOM this run generated" "$(cat "$SSRT/release-assets/sbom.spdx.json")" "$SPDX"
chk "D-S2 a release commit without it stages what it staged before" \
  "$(stage_signed "$DSH")|$(signed)" "0|binary-assets.txt $DASH_NAMES sbom.spdx.json sbom.spdx.json.sigstore.json |2"
chk "D-S3 a failed signature fails the step" "$(COSIGN_SIGN_RC=1 COSIGN_SIGN_FAIL=openapi.json stage_signed "$OAPI" | cut -d'|' -f1)" "1"
chk_has "D-S3 naming the bundle" "$(cat "$WORK/ss.log")" \
  "::error::openapi.json.sigstore.json is missing, because cosign could not sign openapi.json. v2.0.1 is not published without it."

# ── Two dashboards ─────────────────────────────────────────────────────────
# Each file is listed for the repo job's check, pushed as its own package
# and attached to the Release.
TWO_FIXTURE="$ROOT/scripts/testdata/dashboards/two-dashboards"
python3 - "$ROOT/.github/workflows/ci.yaml" "$WORK/cilist.sh" <<'PY2'
import sys, yaml
steps = yaml.safe_load(open(sys.argv[1]))["jobs"]["repo"]["steps"]
step = next(s for s in steps if s.get("name") == "List the dashboards")
open(sys.argv[2], "w").write(step["run"])
check = next(s for s in steps if s.get("name") == "Dashboard check")
open(sys.argv[2] + ".with", "w").write(check["with"]["path"])
PY2
[ -s "$WORK/cilist.sh" ] && [ -s "$WORK/dashpub.sh" ] || fail "D-DB0 the dashboard listing or publish step was not extracted"
chk "D-DB0 the repo job checks exactly what it listed" "$(cat "$WORK/cilist.sh.with")" '${{ steps.dashboards.outputs.files }}'
git -C "$NOTESREPO" checkout -q -b two-dashboards "$DSH"
cp "$TWO_FIXTURE/grafana-dashboard.json" "$TWO_FIXTURE/grafana-dashboard-messages.json" "$NOTESREPO/"
git -C "$NOTESREPO" add grafana-dashboard.json grafana-dashboard-messages.json
git -C "$NOTESREPO" commit -q -m "feat: a messages dashboard"
TWO=$(git -C "$NOTESREPO" rev-parse HEAD)
git -C "$NOTESREPO" tag v2.0.3
MSG_NAMES="grafana-dashboard-messages.json grafana-dashboard-messages.json.sha256 grafana-dashboard-messages.json.sigstore.json"
listed() { # <commit> -> rc|the files output the repo job's listing step writes for the commit's tree|its failure marker
  local rc=0
  rm -rf "$WORK/cilist" && mkdir -p "$WORK/cilist"
  git -C "$NOTESREPO" archive "$1" | tar -x -C "$WORK/cilist"
  sed "s#/tmp/_ci_failures#$WORK/cilist.marker#" "$WORK/cilist.sh" >"$WORK/cilist-run.sh"
  rm -f "$WORK/cilist.marker" "$WORK/cilist.out"
  (cd "$WORK/cilist" && CI_TOOLS="$ROOT/scripts" GITHUB_OUTPUT="$WORK/cilist.out" bash -e "$WORK/cilist-run.sh") >"$WORK/cilist.log" 2>&1 || rc=$?
  echo "$rc|$(cat "$WORK/cilist.out" 2>/dev/null)|$(cat "$WORK/cilist.marker" 2>/dev/null)"
}
chk "D-DB1 one dashboard is listed alone for the check" "$(listed "$DSH")" "0|files=grafana-dashboard.json|"
chk "D-DB1 a second dashboard is listed beside it" "$(listed "$TWO")" "0|files=grafana-dashboard.json grafana-dashboard-messages.json|"
DBIN="$WORK/dbin"
mkdir -p "$DBIN"
export DASH_LOG="$WORK/dash.log"
cat >"$DBIN/oras" <<'SH'
#!/usr/bin/env bash
[ "$1" = push ] || { echo "stub: unexpected oras $*" >&2 && exit 22; }
all="$*" out=""
while [ "$#" -gt 0 ]; do
  case "$1" in --export-manifest) out=$2 && shift ;; esac
  shift
done
[ -n "$out" ] || { echo "stub: oras push without --export-manifest" >&2 && exit 22; }
printf '%s' "$all" >"$out"
printf 'push %s\n' "$(awk '{ print $(NF-1), $NF }' <<<"$all")" >>"$DASH_LOG"
SH
cat >"$DBIN/cosign" <<'SH'
#!/usr/bin/env bash
[ "$1 $2" = "sign --yes" ] || { echo "stub: unexpected cosign $*" >&2 && exit 22; }
printf 'sign %s\n' "$3" >>"$DASH_LOG"
SH
chmod 755 "$DBIN/oras" "$DBIN/cosign"
dash_published() { # <commit> -> rc|the published output; the pushes and signatures in $DASH_LOG
  local rc=0
  : >"$DASH_LOG"
  git -C "$NOTESREPO" checkout -q "$1" -- .
  : >"$WORK/out"
  (cd "$NOTESREPO" && PATH="$DBIN:$PATH" CI_TOOLS="$ROOT/scripts" RUNNER_TEMP="$WORK" GITHUB_OUTPUT="$WORK/out" \
    GITHUB_STEP_SUMMARY="$WORK/summary" GITHUB_SHA="$1" GITHUB_REPOSITORY=owner/app REGISTRY=ghcr.io IMAGE_NAME=owner/app \
    CHANNEL=stable TAG=v2.0.3 VERSION=v2.0.3 MAJOR=v2 bash "$WORK/dashpub.sh") >"$WORK/dashpub.log" 2>&1 || rc=$?
  echo "$rc|$(out published)"
}
mdigest() { echo "sha256:$(sha256sum "$WORK/$1-manifest.json" | cut -d' ' -f1)"; }
git -C "$NOTESREPO" checkout -q "$DSH"
r=$(dash_published "$DSH")
chk "D-DB2 one dashboard is pushed and signed as the dashboard package alone" "$r|$(tr '\n' ';' <"$DASH_LOG")" \
  "0|[{\"package\":\"dashboard\",\"digest\":\"$(mdigest dashboard)\"}]|push ghcr.io/owner/app/dashboard:v2.0.3,v2 grafana-dashboard.json:application/json;sign ghcr.io/owner/app/dashboard@$(mdigest dashboard);"
git -C "$NOTESREPO" checkout -q two-dashboards
r=$(dash_published "$TWO")
D_MAIN=$(mdigest dashboard) D_MSG=$(mdigest dashboard-messages)
chk "D-DB2 a second dashboard is pushed and signed as its own package" "$r|$(tr '\n' ';' <"$DASH_LOG")" \
  "0|[{\"package\":\"dashboard\",\"digest\":\"$D_MAIN\"},{\"package\":\"dashboard-messages\",\"digest\":\"$D_MSG\"}]|push ghcr.io/owner/app/dashboard:v2.0.3,v2 grafana-dashboard.json:application/json;sign ghcr.io/owner/app/dashboard@$D_MAIN;push ghcr.io/owner/app/dashboard-messages:v2.0.3,v2 grafana-dashboard-messages.json:application/json;sign ghcr.io/owner/app/dashboard-messages@$D_MSG;"
chk "D-DB2 each from its own file" "$(grep -c 'grafana-dashboard-messages.json:application/json' "$WORK/dashboard-messages-manifest.json")|$(grep -c 'grafana-dashboard-messages' "$WORK/dashboard-manifest.json" || true)" "1|0"
printf '%s\n' "owner/app:v2.0.3 $PREV_DIGEST" >"$TAGS"
echo "owner/app $TWO" >"$COSIGN_SIGNED"
chk "D-DB3 a tag shipping two dashboards hands on both, each with its checksum and signature" "$(assets v2.0.3)|$(signed)" \
  "0|$(sorted_words "binary-assets.txt $DASH_NAMES $MSG_NAMES sbom.spdx.json sbom.spdx.json.sigstore.json")|3"
chk "D-DB3 signed in the Release's order, the second dashboard from the tag's tree" \
  "$(grep '^sign-blob' "$COSIGN_LOG" | cut -d' ' -f3 | tr '\n' ' ')|$(cmp -s "$ASSETS_DIR/grafana-dashboard-messages.json" "$TWO_FIXTURE/grafana-dashboard-messages.json" && echo same)|$(cd "$ASSETS_DIR" && sha256sum -c grafana-dashboard-messages.json.sha256)" \
  "sbom.spdx.json grafana-dashboard.json grafana-dashboard-messages.json |same|grafana-dashboard-messages.json: OK"
chk "D-DB3 a failed signature of the second dashboard hands nothing on" \
  "$(COSIGN_SIGN_RC=1 COSIGN_SIGN_FAIL=grafana-dashboard-messages.json assets v2.0.3 | cut -d'|' -f1)" "1"
chk_has "D-DB3 naming that bundle" "$(cat "$WORK/assets.log")" \
  "::error::grafana-dashboard-messages.json.sigstore.json is missing, because cosign could not sign grafana-dashboard-messages.json. v2.0.3 is not published without it."
chk "D-DB4 a release commit holding two dashboards stages and signs both" \
  "$(stage_signed "$TWO")|$(signed)" "0|$(sorted_words "binary-assets.txt $DASH_NAMES $MSG_NAMES sbom.spdx.json sbom.spdx.json.sigstore.json")|3"
chk "D-DB4 and the Release names both, the main dashboard first" \
  "$(bash "$ROOT/scripts/release-assets.sh" names v2.0.1 "$SSRT/release-assets" | tr '\n' ' ')" \
  "sbom.spdx.json sbom.spdx.json.sigstore.json $DASH_NAMES $MSG_NAMES "
rm "$SSRT/release-assets/grafana-dashboard-messages.json.sigstore.json"
chk "D-DB4 a second dashboard staged without its signature names it" \
  "$(bash "$ROOT/scripts/release-assets.sh" names v2.0.1 "$SSRT/release-assets" 2>&1 >/dev/null || echo "EXIT=$?")" \
  "::error::grafana-dashboard-messages.json.sigstore.json is missing. v2.0.1 is not published without it.
EXIT=1"
printf '{}\n' >"$NOTESREPO/grafana-dashboard-Logs.json"
git -C "$NOTESREPO" add grafana-dashboard-Logs.json
git -C "$NOTESREPO" commit -q -m "feat: a badly named dashboard"
BADDASH=$(git -C "$NOTESREPO" rev-parse HEAD)
git -C "$NOTESREPO" tag v2.0.4
printf '%s\n' "owner/app:v2.0.4 $PREV_DIGEST" >"$TAGS"
echo "owner/app $BADDASH" >"$COSIGN_SIGNED"
chk "D-DB5 a refused dashboard name fails the check's listing" "$(listed "$BADDASH")" "1||List the dashboards"
chk_has "D-DB5 naming the file" "$(cat "$WORK/cilist.log")" "::error::grafana-dashboard-Logs.json cannot be published"
chk "D-DB5 and the publish, before any push" "$(dash_published "$BADDASH" | cut -d'|' -f1)|$(wc -l <"$DASH_LOG" | tr -d ' ')" "1|0"
chk "D-DB5 and the Release's assets, before any signature" "$(assets v2.0.4 | cut -d'|' -f1)|$(signed)" "1|0"
chk_has "D-DB5 naming the file there too" "$(cat "$WORK/assets.log")" "::error::grafana-dashboard-Logs.json cannot be published"
git -C "$NOTESREPO" checkout -q -f api-document
git -C "$NOTESREPO" tag -d v2.0.3 v2.0.4 >/dev/null

# ── The client binaries an opted-in repository's Release carries ────────────
chk "D-B1 the step hands the caller's binaries input to the build" \
  "$(sed -n 's/^BINARIES=//p;s/^GOTOOLCHAIN=//p' "$WORK/stagesign.sh.envmap" | tr '\n' ' ')" '${{ inputs.binaries }} auto '
chk "D-B1 Go is set up only for an opted-in stable publish, before the step" \
  "$(gate '."binaries-go-if"')|$(gate '."binaries-go-order"')|$(gate '."binaries-go-with" | tojson')" \
  "\${{ steps.claim.outputs.claimed == 'true' && inputs.channel == 'stable' && inputs.binaries != '' }}|true|{\"go-version\":\"stable\",\"cache\":false}"
: >"$GO_LOG"
chk "D-B2 without BINARIES nothing is built, and the list is written empty" \
  "$(stage_signed "$DSH" | cut -d'|' -f1)|$(wc -l <"$GO_LOG" | tr -d ' ')|$(wc -c <"$SSRT/release-assets/binary-assets.txt" | tr -d ' ')" "0|0|0"
rm "$SSRT/release-assets/binary-assets.txt"
: >"$COSIGN_LOG"
chk "D-B2 a directory without the list signs nothing" \
  "$(PATH="$ABIN:$BIN:$PATH" bash "$ROOT/scripts/release-assets.sh" sign v2.0.1 "$SSRT/release-assets" 2>&1 >/dev/null || echo "EXIT=$?")|$(signed)" \
  "::error::binary-assets.txt is missing, so the binaries v2.0.1 carries are unknown. v2.0.1 is not published without it.
EXIT=1|0"
chk "D-B2 and names no asset" \
  "$(bash "$ROOT/scripts/release-assets.sh" names v2.0.1 "$SSRT/release-assets" 2>/dev/null || echo "EXIT=$?")" "EXIT=1"
printf 'v9-working-tree\n' >"$NOTESREPO/main.go"
r=$(BINARIES='app=.' stage_signed "$DSH")
git -C "$NOTESREPO" checkout -q -- main.go
chk "D-B3 BINARIES builds Linux and each .go-os system on both arches, each with its checksum and signature, beside the other assets" \
  "$r|$(signed)" "0|$(sorted_words "$BIN_NAMES binary-assets.txt $DASH_NAMES sbom.spdx.json sbom.spdx.json.sigstore.json")|9"
chk "D-B3 each from the release commit's tree, without cgo, with the tag in -ldflags" \
  "$(head -c 200 "$SSRT/release-assets/app-windows-arm64.exe")" \
  "windows/arm64 cgo=0 ldflags=-s -w -X main.version=v2.0.1 pkg=. main=$(git -C "$NOTESREPO" show "$DSH:main.go")"
DSH_MAIN=$(git -C "$NOTESREPO" show "$DSH:main.go")
each_binary() { # -> each listed binary's target when its stub output and its checksum record are its own, else "bad <file>"
  local f t
  while IFS= read -r f; do
    t=${f#app-} t=${t%.exe} t=${t/-//}
    if [ "$(head -1 "$f")" = "$t cgo=0 ldflags=-s -w -X main.version=v2.0.1 pkg=. main=$DSH_MAIN" ] \
      && [ "$(cat "$f.sha256")" = "$(sha256sum "$f")" ]; then
      printf '%s ' "$t"
    else
      printf 'bad %s ' "$f"
    fi
  done < <(grep -v '^LICENSES' binary-assets.txt)
}
chk "D-B3 each binary is built for its own target from the commit, with its own checksum record" \
  "$(cd "$SSRT/release-assets" && each_binary)" "linux/amd64 linux/arm64 darwin/amd64 darwin/arm64 windows/amd64 windows/arm64 "
chk "D-B3 the list names the six binaries in target order, then their license texts" "$(tr '\n' ' ' <"$SSRT/release-assets/binary-assets.txt")" \
  "app-linux-amd64 app-linux-arm64 app-darwin-amd64 app-darwin-arm64 app-windows-amd64.exe app-windows-arm64.exe LICENSES.txt "
chk "D-B3 which hold the texts of all any binary links, one system's modules included, with their checksum" \
  "$(sed '/^$/d' "$SSRT/release-assets/LICENSES.txt" | tr '\n' ' ')|$(cd "$SSRT/release-assets" && sha256sum -c LICENSES.txt.sha256)" \
  "======== app/LICENSE ======== app-license ======== example.com/winmod/LICENSE ======== winmod-license ======== go/LICENSE ======== go-license |LICENSES.txt: OK"
chk "D-B3 and leaves no worktree behind" "$(git -C "$NOTESREPO" worktree list | wc -l | tr -d ' ')" "1"
for case in 'app|app' '=.|' 'App=.|App' '.app=.|.app' 'a/b=.|a/b' 'app=cmd/app|cmd/app' 'app=/abs|/abs' 'app=./|./' \
  'app=./cmd/app/|./cmd/app/' 'app=.//cmd/app|.//cmd/app' 'app=./../x|./../x' 'app=./.hidden|./.hidden' \
  'app=./cmd...|./cmd...' 'app=./cmd/a..b|./cmd/a..b'; do
  bad=${case%%|*}
  : >"$GO_LOG"
  r=$(BINARIES="$bad" stage_signed "$DSH" | cut -d'|' -f1)
  chk "D-B4 BINARIES '$bad' fails the step before any build, naming '${case#*|}'" \
    "$r|$(wc -l <"$GO_LOG" | tr -d ' ')|$(grep -cF "got '${case#*|}'" "$WORK/ss.log")" "1|0|1"
done
chk_has "D-B4 naming what it wants" "$(cat "$WORK/ss.log")" \
  "the package in BINARIES must be . or ./<dir>, each part of <dir> a plain name, got './cmd/a..b'"
: >"$GO_LOG"
r=$(GO_FAIL_TARGET=darwin/amd64 BINARIES='app=.' stage_signed "$DSH" | cut -d'|' -f1)
chk "D-B5 a failed build fails the step, signing nothing" "$r|$(signed)" "1|0"
chk "D-B5 and lists no binary" "$([ -e "$SSRT/release-assets/binary-assets.txt" ] && echo list || echo none)" "none"
chk_has "D-B5 naming the binary and the target" "$(cat "$WORK/ss.log")" \
  "::error::app-darwin-amd64 is missing, because go build of . for darwin/amd64 failed. v2.0.1 is not published without it."
r=$(GO_WINMOD="$WORK/no-license" BINARIES='app=.' stage_signed "$DSH" | cut -d'|' -f1)
chk "D-B5 a linked module without a license text fails the step, signing nothing" "$r|$(signed)" "1|0"
chk_has "D-B5 naming the file and the binary" "$(cat "$WORK/ss.log")" \
  "::error::LICENSES.txt is missing, because the license texts of app-windows-amd64.exe could not be collected. v2.0.1 is not published without it."
chk "D-B5 and leaves no worktree behind" "$(git -C "$NOTESREPO" worktree list | wc -l | tr -d ' ')" "1"
mkdir -p "$WORK/stale"
printf 'app-linux-amd64\n' >"$WORK/stale/binary-assets.txt"
r=0
(cd "$NOTESREPO" && PATH="$ABIN:$PATH" GO_FAIL_TARGET=linux/arm64 BINARIES=app=. \
  bash "$ROOT/scripts/release-assets.sh" build "$DSH" v2.0.1 "$WORK/stale") >"$WORK/stale.log" 2>&1 || r=$?
chk "D-B5 a failed build where an earlier one wrote a list leaves none" \
  "$r|$([ -e "$WORK/stale/binary-assets.txt" ] && echo list || echo none)" "1|none"
git -C "$NOTESREPO" checkout -q -b binaries "$DSH"
git -C "$NOTESREPO" rm -q .go-os
git -C "$NOTESREPO" commit -q -m "chore: Linux only"
B_LINUX=$(git -C "$NOTESREPO" rev-parse HEAD)
B_ROOTCMD=$(commit_in "$NOTESREPO" "feat: a client command" cmd/app/main.go=root-client)
B_DARWIN=$(commit_in "$NOTESREPO" "feat: a macOS client" .go-os=darwin)
B_NESTED=$(commit_in "$NOTESREPO" "feat: a client module" cmd/app/go.mod="module example.com/app/cmd/app" \
  cmd/app/.go-os=windows cmd/app/main.go=nested-client cmd/app/internal/x/x.go=x cmd/app/LICENSE=client-license)
ln -s "$WORK" "$NOTESREPO/cmd/out"
git -C "$NOTESREPO" add cmd/out
git -C "$NOTESREPO" commit -q -m "chore: a link out of the tree"
B_LINK=$(git -C "$NOTESREPO" rev-parse HEAD)
git -C "$NOTESREPO" rm -q go.mod .go-os
B_NOMOD=$(commit_in "$NOTESREPO" "chore: no root module" tools/gen/main.go=gen)
B_BADOS=$(commit_in "$NOTESREPO" "chore: a bad .go-os" cmd/app/.go-os=linux)
git -C "$NOTESREPO" rm -q cmd/app/go.mod cmd/app/.go-os
printf 'module example.com/out\n' >"$WORK/outside.mod"
ln -s "$WORK/outside.mod" "$NOTESREPO/cmd/app/go.mod"
ln -s app "$NOTESREPO/cmd/alias"
ln -s "$WORK/no-such.mod" "$NOTESREPO/tools/gen/go.mod"
mkdir -p "$NOTESREPO/tools/dir/go.mod"
printf 'dir\n' >"$NOTESREPO/tools/dir/main.go"
printf 'not a module\n' >"$NOTESREPO/tools/dir/go.mod/README"
git -C "$NOTESREPO" add cmd/app/go.mod cmd/alias tools/gen/go.mod tools/dir
git -C "$NOTESREPO" commit -q -m "chore: linked go.mod files and a linked package path"
B_MODLINK=$(git -C "$NOTESREPO" rev-parse HEAD)
git -C "$NOTESREPO" checkout -q api-document
built() { # <commit> <package> -> rc|the binary list|the targets go built, with a log in $WORK/ss.log
  local r list=$SSRT/release-assets/binary-assets.txt
  : >"$GO_LOG"
  r=$(BINARIES="app=$2" stage_signed "$1" | cut -d'|' -f1)
  echo "$r|$(if [ -e "$list" ]; then tr '\n' ' ' <"$list"; else echo "no list"; fi)|$(tr '\n' ' ' <"$GO_LOG")"
}
LINUX_BINS="app-linux-amd64 app-linux-arm64" TEXTS="LICENSES.txt" LINUX_GO="linux/amd64 linux/arm64"
WIN_BINS="$LINUX_BINS app-windows-amd64.exe app-windows-arm64.exe $TEXTS " WIN_GO="$LINUX_GO windows/amd64 windows/arm64 "
chk "D-B6 a module with no .go-os gets Linux binaries alone, whatever the checkout declares" "$(built "$B_LINUX" .)" \
  "0|$LINUX_BINS $TEXTS |$LINUX_GO "
chk "D-B6 a command below the root module is that module's" "$(built "$B_ROOTCMD" ./cmd/app)" "0|$LINUX_BINS $TEXTS |$LINUX_GO "
chk "D-B6 and go builds it by its path, from the root" "$(head -c 200 "$SSRT/release-assets/app-linux-arm64")" \
  "linux/arm64 cgo=0 ldflags=-s -w -X main.version=v2.0.1 pkg=./cmd/app main=$DSH_MAIN"
chk "D-B6 one declared system adds its two" "$(built "$B_DARWIN" .)" \
  "0|$LINUX_BINS app-darwin-amd64 app-darwin-arm64 $TEXTS |$LINUX_GO darwin/amd64 darwin/arm64 "
chk "D-B6 the package's own module decides, not the root's" "$(built "$B_NESTED" ./cmd/app)" "0|$WIN_BINS|$WIN_GO"
chk "D-B6 and go builds it inside that module" "$(head -c 200 "$SSRT/release-assets/app-windows-arm64.exe")" \
  "windows/arm64 cgo=0 ldflags=-s -w -X main.version=v2.0.1 pkg=. main=nested-client"
chk "D-B6 a directory below it takes the nearest module's" "$(built "$B_NESTED" ./cmd/app/internal/x)" "0|$WIN_BINS|$WIN_GO"
chk "D-B6 and is built as named, from that module" "$(head -c 200 "$SSRT/release-assets/app-windows-arm64.exe")" \
  "windows/arm64 cgo=0 ldflags=-s -w -X main.version=v2.0.1 pkg=./internal/x main=nested-client"
chk "D-B6 a nested module needs no root module" "$(built "$B_NOMOD" ./cmd/app)" "0|$WIN_BINS|$WIN_GO"
chk "D-B7 a package directory the tree lacks fails before any build" "$(built "$B_NESTED" ./cmd/none)" "1|no list|"
chk_has "D-B7 naming it" "$(cat "$WORK/ss.log")" \
  "::error::app cannot be built from ${B_NESTED}: ./cmd/none is no directory inside the tree. v2.0.1 is not published without it."
chk "D-B7 so does a link out of the tree" "$(built "$B_LINK" ./cmd/out)" "1|no list|"
chk_has "D-B7 naming it too" "$(cat "$WORK/ss.log")" "./cmd/out is no directory inside the tree"
chk "D-B7 a package in no module fails before any build" "$(built "$B_NOMOD" ./tools/gen)" "1|no list|"
chk_has "D-B7 naming the package" "$(cat "$WORK/ss.log")" \
  "::error::app cannot be built from ${B_NOMOD}: no go.mod is at or above ./tools/gen. v2.0.1 is not published without it."
chk "D-B7 a malformed .go-os fails before any build" "$(built "$B_BADOS" ./cmd/app)" "1|no list|"
chk_has "D-B7 naming the file by its repository path" "$(cat "$WORK/ss.log")" \
  "::error::app cannot be built from ${B_BADOS}: cmd/app/.go-os must hold one line of comma-separated GOOS names"
chk "D-B7 a go.mod that is a link fails before any build" "$(built "$B_MODLINK" ./cmd/app)" "1|no list|"
chk_has "D-B7 naming it" "$(cat "$WORK/ss.log")" \
  "::error::app cannot be built from ${B_MODLINK}: cmd/app/go.mod is a symlink. v2.0.1 is not published without it."
chk "D-B7 a dangling one too" "$(built "$B_MODLINK" ./tools/gen)" "1|no list|"
chk_has "D-B7 naming it, not a module above it" "$(cat "$WORK/ss.log")" "tools/gen/go.mod is a symlink"
chk "D-B7 a directory named go.mod is no module, as go reads it" "$(built "$B_MODLINK" ./tools/dir)" "1|no list|"
chk_has "D-B7 so the walk goes on past it" "$(cat "$WORK/ss.log")" "no go.mod is at or above ./tools/dir"
chk "D-B7 so does a package path through a link inside the tree" "$(built "$B_MODLINK" ./cmd/alias)" "1|no list|"
chk_has "D-B7 naming the path" "$(cat "$WORK/ss.log")" \
  "::error::app cannot be built from ${B_MODLINK}: ./cmd/alias is no directory inside the tree. v2.0.1 is not published without it."
chk "D-B7 and leaves no worktree behind" "$(git -C "$NOTESREPO" worktree list | wc -l | tr -d ' ')" "1"
mkdir -p "$WORK/bt-tmp" "$WORK/bt-out"
r=0
(cd "$NOTESREPO" && PATH="$ABIN:$PATH" TMPDIR="$WORK/bt-tmp" BINARIES=app=. \
  bash "$ROOT/scripts/release-assets.sh" build no-such-commit v2.0.1 "$WORK/bt-out") >"$WORK/bt.log" 2>&1 || r=$?
chk "D-B7 a tree git cannot check out fails, leaving no temporary directory" "$r|$(find "$WORK/bt-tmp" -mindepth 1 | wc -l | tr -d ' ')" "1|0"
chk_has "D-B7 naming the tree" "$(cat "$WORK/bt.log")" "::error::git cannot check out no-such-commit to build app"
git -C "$NOTESREPO" branch -q -D binaries
git -C "$NOTESREPO" checkout -q main
git -C "$NOTESREPO" tag -d v2.0.1 v2.0.2 >/dev/null
git -C "$NOTESREPO" branch -q -D api-document
: >"$TAGS"
echo "owner/app $DSH" >"$COSIGN_SIGNED"
rassets_check() { # -> the missing output, or EXIT=n
  : >"$WORK/ra.out"
  (PATH="$ABIN:$BIN:$PATH" CI_TOOLS="$ROOT/scripts" GITHUB_REPOSITORY=owner/app TAG=v2.0.0 GITHUB_OUTPUT="$WORK/ra.out" \
    bash "$WORK/rassets-check.sh") >/dev/null 2>&1 || echo "EXIT=$?"
  sed -n 's/^missing=//p' "$WORK/ra.out"
}
cat >"$ABIN/gh" <<'SH'
#!/bin/sh
case "$*" in
  "api repos/owner/app/releases/tags/v2.0.0")
    case "$RELEASE_STATE" in
      present) echo '{}' ;;
      absent) echo "gh: Not Found (HTTP 404)" >&2; exit 1 ;;
      *) echo "gh: Forbidden (HTTP 403)" >&2; exit 1 ;;
    esac ;;
  *) echo "stub: unexpected gh $*" >&2; exit 22 ;;
esac
SH
chmod 755 "$ABIN/gh"
python3 "$ROOT/scripts/gh_stub.py" "$ABIN"
chk "D-A7 the assets are made only for a Release that is missing" \
  "$(RELEASE_STATE=present rassets_check) $(RELEASE_STATE=absent rassets_check) $(RELEASE_STATE=down rassets_check | tr '\n' ' ')" "false true EXIT=1 "
RELEASE_STATE=absent rassets_check >/dev/null
chk "D-A7 and handed on under the name repair-release fetches" "$(sed -n 's/^artifact=//p' "$WORK/ra.out")" \
  "$(bash "$ROOT/scripts/release-state.sh" handoff-name repair-assets v2.0.0)"
chk "D-A8 a repair call builds nothing: prepare, which every other job needs, runs only without a repair tag" \
  "$(gate '."prepare-if"')|$(gate '."repair-tag-default"')" "\${{ inputs.repair-tag == '' }}|"
chk "D-A8 so a repair call runs the caller check and repair-assets alone" "$(gate '."repair-call-runs" | join(" ")')" "caller repair-assets"
chk "D-A8 and repair-assets only with one, reading and signing, in its own job" \
  "$(gate '."ra-if"')|$(gate '."ra-perms" | tojson')" "\${{ inputs.repair-tag != '' }}|{\"contents\":\"read\",\"id-token\":\"write\"}"
chk "D-A8 checking the Release before installing, signing and uploading" "$(gate '."ra-steps" | join(",")')|$(gate '."ra-step-ifs" | unique | join(" ")')" \
  "Checkout,Check out the ci source,Setup Python,Check the Release,Install Cosign,Set up Go for the release binaries,Sign the release assets,Hand the assets on|\${{ steps.release.outputs.missing == 'true' && inputs.binaries != '' }} \${{ steps.release.outputs.missing == 'true' }}"
chk "D-A8 Go set up as finalize sets it up" "$(gate '."ra-go-with" | tojson')" "$(gate '."binaries-go-with" | tojson')"
chk "D-A8 and the caller's binaries input reaches the signing step" \
  "$(sed -n 's/^BINARIES=//p;s/^GOTOOLCHAIN=//p' "$WORK/rassets.sh.envmap" | tr '\n' ' ')" '${{ inputs.binaries }} auto '
chk "D-A8 with the pinned cosign, as prepare installs it" "$(gate '."ra-cosign".run')" "$(gate '."prepare-cosign-run"')"
chk "D-A8 which is install-tool.sh's" "$(gate '."ra-cosign".run' | grep -c 'install-tool.sh" "$RUNNER_TEMP/bin" cosign$')" "1"
chk "D-A8 uploading every file the step wrote, failing on none" \
  "$(gate '."ra-upload" | "\(.name)|\(.path)|\(."if-no-files-found")"')" '${{ steps.release.outputs.artifact }}|${{ runner.temp }}/assets/|error'

# ── A promotion's release SBOM: the attestation its dev build made ───────────
[ -s "$WORK/promotedsbom.sh" ] || fail "D-PS0 the promoted-SBOM step was not extracted"
chk "D-PS0 the promoted-SBOM step is strict-mode" "$(head -1 "$WORK/promotedsbom.sh")" "set -euo pipefail"
PSBOM="$WORK/psbom/sbom.spdx.json"
promoted_sbom() { # <release commit> -> rc|stdout of the step run at it in NOTESREPO; the file it wrote moves to $PSBOM
  local rc=0 o
  rm -rf "$WORK/psbom" "$NOTESREPO/sbom.spdx.json"
  mkdir -p "$WORK/psbom"
  : >"$COSIGN_LOG"
  o=$(cd "$NOTESREPO" && PATH="$NBIN:$BIN:$PATH" CI_TOOLS="$ROOT/scripts" REGISTRY=ghcr.io IMAGE_NAME=owner/app \
    GITHUB_REPOSITORY=owner/app GITHUB_SHA="$1" PROMOTE_DIGEST="$D_P" EXCLUDE_RE="$EXCLUDE_RE_FULL" SUBPACKAGES_JSON='[]' \
    READBACK_SLEEP=0 bash "$WORK/promotedsbom.sh" 2>&1) || rc=$?
  [ ! -e "$NOTESREPO/sbom.spdx.json" ] || mv "$NOTESREPO/sbom.spdx.json" "$PSBOM"
  echo "$rc|$o"
}
psbom_file() { [ -e "$PSBOM" ] && echo file || echo none; }
# Keys out of jq -S order, so a re-sorted or re-indented file cannot match.
PRED='{"spdxVersion":"SPDX-2.3","name":"ghcr.io/owner/app","packages":[{"SPDXID":"SPDXRef-b","name":"zlib","versionInfo":"1.3.1-r2"},{"SPDXID":"SPDXRef-a","name":"busybox","versionInfo":"1.37.0-r29"}]}'
D_P=$(dig 9)
printf '%s\n' '{"uid":"app"}' >"$NOTESREPO/grafana-dashboard.json"
git -C "$NOTESREPO" checkout -q dev
TS=$(commit_in "$NOTESREPO" "feat: dev change" main.go=v9)
REC5=$(git -C "$NOTESREPO" commit-tree -p "$DSH" -p "$TS" -m "release: promote dev into main

Promoted-Digest: ${D_P}" "$TS^{tree}")
git -C "$NOTESREPO" checkout -q -B main "$REC5"
echo "owner/app $TS" >"$COSIGN_SIGNED"
envelope bundle "$D_P" "$PRED" >"$COSIGN_VERIFIED"
chk "D-PS1 an untagged promotion writes the document its dev build attested" "$(promoted_sbom "$REC5")|$(psbom_file)" "0||file"
chk "D-PS1 as the attested predicate, one jq -c line" "$(cmp -s "$PSBOM" <(printf '%s\n' "$PRED") && echo same || echo differs)" "same"
chk "D-PS1 verified against this workflow's identity and repository at the promoted commit, by the promoted digest" \
  "$(head -n1 "$COSIGN_LOG")" \
  "verify-attestation --type spdxjson --certificate-oidc-issuer https://token.actions.githubusercontent.com --certificate-identity-regexp ^https://github\.com/cplieger/ci/\.github/workflows/docker-release\.yaml@ --certificate-github-workflow-repository owner/app --certificate-github-workflow-sha $TS ghcr.io/owner/app@${D_P}"
chk "D-PS1 and read from what verification printed, with no separate download" "$(cut -d' ' -f1 "$COSIGN_LOG" | sort -u | tr '\n' ' ')" "verify-attestation "
cp "$PSBOM" "$WORK/psbom-promoted.json"
git -C "$NOTESREPO" tag v2.1.0
printf '%s\n' "owner/app:v2.1.0 $D_P" >"$TAGS"
chk "D-PS2 the repair of that Release, once tagged, hands on the same bytes" \
  "$(assets v2.1.0 | cut -d'|' -f1)|$(cmp -s "$ASSETS_DIR/sbom.spdx.json" "$WORK/psbom-promoted.json" && echo same || echo differs)" "0|same"
: >"$TAGS"
git -C "$NOTESREPO" tag -d v2.1.0 >/dev/null
echo "other/app $TS" >"$COSIGN_SIGNED"
o=$(promoted_sbom "$REC5")
chk "D-PS3 an attestation another repository's run signed fails the step, leaving no file" "${o%%|*}|$(psbom_file)" "1|none"
chk_has "D-PS3 naming the missing file and why" "$o" \
  "::error::sbom.spdx.json is missing, because the SBOM attestation of ${REC5} on ghcr.io/owner/app@${D_P} does not verify as this repository's. A promotion publishes the SBOM its build attested, so nothing is published without it."
echo "owner/app $DSH" >"$COSIGN_SIGNED"
o=$(promoted_sbom "$REC5")
chk "D-PS3 so does one signed at a main commit the promotion did not bring" "${o%%|*}|$(psbom_file)|$(asked)" "1|none|$TS "
echo "owner/app $TS" >"$COSIGN_SIGNED"
o=$(COSIGN_VERIFY_RC=1 promoted_sbom "$REC5")
chk "D-PS4 cosign unable to tell fails the step too" "${o%%|*}|$(psbom_file)" "1|none"
chk_has "D-PS4 saying the attestation does not verify" "$o" "::error::sbom.spdx.json is missing, because the SBOM attestation of ${REC5}"
envelope bundle "$(dig 8)" "$PRED" >"$COSIGN_VERIFIED"
o=$(promoted_sbom "$REC5")
chk "D-PS5 a verified statement about another digest fails it" "${o%%|*}|$(psbom_file)" "1|none"
chk_has "D-PS5 naming the digest it lacks" "$o" "carries no SPDX document for ${D_P}"
MB=$(commit_in "$NOTESREPO" "fix: a main change" main.go=v10)
MD=$(commit_in "$NOTESREPO" "docs: main notes" README.md=main2)
echo "owner/app $MB" >"$COSIGN_SIGNED"
envelope bundle "$D_P" "$PRED" >"$COSIGN_VERIFIED"
chk "D-PS8 a main release re-tagging its parent's build reads the attestation that build made" \
  "$(promoted_sbom "$MD" | cut -d'|' -f1)|$(psbom_file)|$(asked)" "0|file|$MD $MB "
chk "D-PS6 runs on publishes of a promoted digest only, the exact complement of the scan" \
  "$(gate '."promotedsbom-if"')" "\${{ env.PUBLISH == 'true' && env.PROMOTE_DIGEST != '' }}"
SBIN="$WORK/sbin"
mkdir -p "$SBIN"
cat >"$SBIN/docker" <<'SH'
#!/bin/sh
[ "$1 $2 $3 $4" = "buildx imagetools create --metadata-file" ] || { echo "stub: unexpected docker $*" >&2; exit 22; }
printf '{"containerimage.descriptor":{"digest":"%s"}}\n' "$PROMOTE_DIGEST" >"$5"
SH
chmod 755 "$SBIN/docker"
: >"$WORK/manifest-out"
# The step's metadata file is a fixed /tmp path; the probe keeps it in WORK.
sed "s|/tmp/manifest-meta.json|$WORK/manifest-meta.json|g" "$WORK/manifest.sh" >"$WORK/manifest-local.sh"
grep -q "$WORK/manifest-meta.json" "$WORK/manifest-local.sh" || fail "D-PS6 the channel-tag step no longer writes /tmp/manifest-meta.json"
(cd "$WORK" && PATH="$SBIN:$PATH" CI_TOOLS="$ROOT/scripts" REGISTRY=ghcr.io IMAGE_NAME=owner/app PROMOTE_DIGEST="$D_P" VERSION=2.1.0 MINOR=2.1 MAJOR=2 TAGS='' \
  GITHUB_OUTPUT="$WORK/manifest-out" bash "$WORK/manifest-local.sh") >/dev/null 2>&1 || fail "D-PS6 the channel-tag step failed on a promotion"
chk "D-PS6 a promotion's channel tags report built=false, so the scan, gated on built, is skipped" \
  "$(sed -n 's/^built=//p' "$WORK/manifest-out")|$(gate '."scan-ifs" | join(",")')" \
  "false|\${{ steps.claim.outputs.claimed == 'true' && steps.manifest.outputs.built == 'true' }}"
chk "D-PS6 with the exclusion list and subpackages the digest walk used" "$(tr '\n' ' ' <"$WORK/promotedsbom.sh.envmap")" \
  'CI_TOOLS=${{ github.workspace }}/.cplieger-ci/scripts EXCLUDE_RE=${{ inputs.exclude-re }} SUBPACKAGES_JSON=${{ inputs.subpackages }} '
chk "D-PS7 the summary, the signature and the attestation read the SBOM after either step writes it" "$(gate '."sbom-readers-after"')" "true"

# ── A promoted digest's signature and SBOM, before any write ─────────────────
provenance() { # <source commit> -> runs the extracted step in the promotion fixture at T1's trailer digest; ok or refused
  : >"$PROV_LOG"
  (cd "$WORK/rec" && PATH="$PBIN:$BIN:$PATH" CI_TOOLS="$ROOT/scripts" GITHUB_REPOSITORY=owner/app REGISTRY=ghcr.io IMAGE_NAME=owner/app \
    PROMOTE_DIGEST="$D_T" PROMOTE_SOURCE="$1" EXCLUDE_RE="$EXCLUDE_RE_FULL" SUBPACKAGES_JSON='[]' READBACK_SLEEP=0 \
    bash "$WORK/provenance.sh") >"$WORK/provenance.log" 2>&1 && echo ok || echo refused
}
: >"$PROV_OK"
chk "D-G1 a dev build that pushed its digest and died before signing is refused" "$(provenance "$T1")" "refused"
chk_has "D-G1 naming the missing signature" "$(cat "$WORK/provenance.log")" "ghcr.io/owner/app@${D_T} carries no signature"
echo "verify $D_T $T1" >"$PROV_OK"
chk "D-G2 one that signed and died before attesting its SBOM is refused" "$(provenance "$T1")" "refused"
chk_has "D-G2 naming the missing attestation" "$(cat "$WORK/provenance.log")" "carries no SPDX SBOM attestation"
printf '%s\n' "verify $D_T $M1" "verify-attestation $D_T $M1" >"$PROV_OK"
chk "D-G3 a signature and SBOM made at a commit the source does not carry are refused" "$(provenance "$T1")" "refused"
printf '%s\n' "verify $D_T $T1" "verify-attestation $D_T $T1" >"$PROV_OK"
chk "D-G4 a completed dev build is promoted, its tag or none" "$(provenance "$T1")" "ok"
chk "D-G4 asking for this repository's run at the source, signature then SBOM" "$(cut -d' ' -f1 "$PROV_LOG" | tr '\n' ' ')|$(grep -c -- "-sha $T1 ghcr.io/owner/app@$D_T\$" "$PROV_LOG")" "verify verify-attestation |2"
printf '%s\n' "verify $D_T $M0" "verify-attestation $D_T $M0" >"$PROV_OK"
chk "D-G5 a docs-only source carries the image its ancestor's run built" "$(provenance "$T_D")" "ok"
chk "D-G5 asking the source first, then that ancestor" "$(sed 's/.*-sha \([0-9a-f]*\) .*/\1/' "$PROV_LOG" | tr '\n' ' ')" "$T_D $M0 $T_D $M0 "
chk_has "D-G6 runs on publishes of a promoted digest only" "$(gate '."provenance-if"')" \
  "env.PUBLISH == 'true' && env.PROMOTE_DIGEST != ''"
chk "D-G6 after cosign and the tools are in place, before every registry write" "$(gate '."before-provenance" | join("|")')" \
  "Checkout|Check out the ci source|Download digests|Download the signed runner digests|Set up Docker Buildx|Log in to GHCR|Install Cosign|Setup Python"
chk "D-G6 the next step reads the promoted SBOM, then the claim is verified, then comes the first write" \
  "$(gate '."after-provenance"')|$(gate '.claim')|$(gate '."first-write"')" "Read the promoted build's SBOM|Verify the claim|Publish channel tags on GHCR"
chk "D-G6 the source is the one the digest walk named" "$(sed -n 's/^PROMOTE_SOURCE=//p' "$WORK/provenance.sh.envmap")" \
  '${{ needs.prepare.outputs.promote_source }}'
chk "D-G6 with the exclusion list and subpackages that walk used" \
  "$(sed -n 's/^EXCLUDE_RE=//p;s/^SUBPACKAGES_JSON=//p' "$WORK/provenance.sh.envmap" | tr '\n' ' ')" '${{ inputs.exclude-re }} ${{ inputs.subpackages }} '
T_RB=$(git -C "$WORK/rec" commit-tree "${T1}^{tree}" -p "$T1" -m "fix(deps): rebuild against refreshed base packages")
printf '%s\n' "verify $D_T $T1" "verify-attestation $D_T $T1" >"$PROV_OK"
chk "D-G7 a promoted rebuild request whose dev build published nothing carries its parent's signed image" \
  "$(provenance "$T_RB")|$(sed 's/.*-sha \([0-9a-f]*\) .*/\1/' "$PROV_LOG" | tr '\n' ' ')" "ok|$T_RB $T1 $T_RB $T1 "

# ── Dev tag receipt ──────────────────────────────────────────────────────────
# The stub gh records every call and answers the git-ref read as absent (404)
# unless GH_TAG_EXISTS names a commit; GH_REF_FAIL makes the ref create fail,
# a file at GH_REF_REFUSE_ONCE refuses the next ref create once, GH_HEAD is what
# the branch head then reads as, and GH_STATUS_FAIL makes the receipt POST fail.
export GH_LOG="$WORK/gh.log" GH_TAG_EXISTS="" GH_REF_FAIL="" GH_REF_REFUSE_ONCE="" GH_HEAD="" GH_STATUS_FAIL="" GH_RELEASE_MISSING=""
cat >"$BIN/gh" <<'SH'
#!/bin/sh
printf '%s\n' "$*" >>"$GH_LOG"
case "$*" in
  *"-X DELETE "*"git/refs/tags/"*) exit 0 ;;
  *"git/ref/tags/"*)
    if [ -n "$GH_TAG_EXISTS" ]; then printf '%s\n' "$GH_TAG_EXISTS"; exit 0; fi
    echo "gh: HTTP 404" >&2
    exit 1
    ;;
  *"git/refs "*"refs/tags/"*)
    if [ -n "$GH_REF_FAIL" ]; then echo "gh: HTTP 403" >&2; exit 1; fi
    if [ -n "$GH_REF_REFUSE_ONCE" ] && [ -e "$GH_REF_REFUSE_ONCE" ]; then
      rm -f "$GH_REF_REFUSE_ONCE"
      echo "gh: Reference update failed (HTTP 422)" >&2
      exit 1
    fi
    exit 0
    ;;
  *"git/ref/heads/"*) printf '%s\n' "$GH_HEAD"; exit 0 ;;
  *"/statuses/"*)
    if [ -n "$GH_STATUS_FAIL" ]; then echo "gh: HTTP 502" >&2; exit 1; fi
    exit 0
    ;;
  *"/releases/tags/"*)
    if [ -n "$GH_RELEASE_MISSING" ]; then echo "gh: Not Found (HTTP 404)" >&2; exit 1; fi
    printf '{}\n'
    exit 0
    ;;
esac
printf 'stub: unexpected gh %s\n' "$*" >&2
exit 22
SH
chmod 755 "$BIN/gh"
python3 "$ROOT/scripts/gh_stub.py" "$BIN"
# A dev claim reads the checkout's tags and origin/dev for a later dev tag
# (tag-ref.sh claim_version), so the tag steps run in the fixture repository.
git -C "$REPO" update-ref refs/remotes/origin/dev "$(git -C "$REPO" rev-parse HEAD)"
[ -z "$(git -C "$REPO" tag --list 'v*-dev.*' '*/v*-dev.*')" ] || fail "D-T1 needs a fixture with no dev tag yet"
run_tag() { (cd "$REPO" && run_step "$1"); }
: >"$GH_LOG"
out_tag=$(GITHUB_REPOSITORY=owner/app GITHUB_SHA="$C_BUILT" GITHUB_REF_NAME=dev GITHUB_SERVER_URL=https://gh GITHUB_RUN_ID=7 \
  CHANNEL=dev VERSION=v1.3.0-dev.4 run_tag claim.sh)
chk "D-T1 the dev tag is created at this commit" "$(grep -c "git/refs -f ref=refs/tags/v1.3.0-dev.4 -f sha=$C_BUILT" "$GH_LOG")" "1"
# The claim is the tag alone: the version's proof follows its writes.
chk "D-T2 the claim posts no status" "$(grep -c '/statuses/' "$GH_LOG" || true)" "0"
chk "D-T4 the step exits 0" "$(printf '%s' "$out_tag" | grep -c '^EXIT=' || true)" "0"
: >"$GH_LOG"
out_tag=$(GH_REF_FAIL=1 GH_HEAD="$C_DOCS" GITHUB_REPOSITORY=owner/app GITHUB_SHA="$C_BUILT" GITHUB_REF_NAME=dev \
  GITHUB_SERVER_URL=https://gh GITHUB_RUN_ID=7 CHANNEL=dev VERSION=v1.3.0-dev.4 run_tag claim.sh)
chk "D-T5 a superseded run hands off without a receipt, recording the handoff" \
  "$(grep -c 'context=release/tag/' "$GH_LOG" || true)|$(grep -c "statuses/$C_BUILT -f state=success -f context=release/handoff/v1.3.0-dev.4 -f description=the run on $C_DOCS " "$GH_LOG")" "0|1"
chk_has "D-T5 and warns" "$out_tag" "::warning::tag v1.3.0-dev.4 not created"
chk "D-T5 and exits 0" "$(printf '%s' "$out_tag" | grep -c '^EXIT=' || true)" "0"
: >"$GH_LOG"
out_tag=$(GH_TAG_EXISTS="$C_DOCS" GITHUB_REPOSITORY=owner/app GITHUB_SHA="$C_BUILT" GITHUB_REF_NAME=dev \
  GITHUB_SERVER_URL=https://gh GITHUB_RUN_ID=7 CHANNEL=dev VERSION=v1.3.0-dev.4 run_tag claim.sh)
chk "D-T6 a tag elsewhere refuses and leaves no receipt" "$(grep -c 'statuses/' "$GH_LOG")" "0"
chk "D-T6 and exits 1" "$(printf '%s' "$out_tag" | sed -n 's/^EXIT=//p')" "1"
export GITHUB_REPOSITORY=owner/app GITHUB_SHA="$C_BUILT" GITHUB_REF_NAME=dev GITHUB_SERVER_URL=https://gh GITHUB_RUN_ID=7
: >"$GH_LOG"
claim_in_repo() { VERSION="${VERSION:-$TAG}" CHANNEL="${CHANNEL:-dev}" run_tag claim.sh; }
out_tag=$(GH_TAG_EXISTS="$C_BUILT" TAG=v1.3.0-dev.4 CHANNEL=dev claim_in_repo)
chk "D-T11 a claim at the commit already tagged reuses the tag and writes nothing" \
  "$(grep -c -E 'git/refs -f|/statuses/|-X DELETE' "$GH_LOG" || true)|$(printf '%s' "$out_tag" | grep -c '^EXIT=' || true)|$(out claimed)" "0|0|true"
chk_has "D-T11 saying the tag at this commit is reused" "$out_tag" "::notice::Tag v1.3.0-dev.4 already exists at $C_BUILT, so it is reused"
# A later dev tag on the branch ships this commit's changes, so the reused
# claim publishes nothing and records the version that does.
git -C "$REPO" tag v1.3.0-dev.5 "$C_SHIP"
: >"$GH_LOG"
out_tag=$(GH_TAG_EXISTS="$C_BUILT" TAG=v1.3.0-dev.4 CHANNEL=dev claim_in_repo)
chk "D-T29 a reused dev claim under a later dev tag on the branch hands off green" \
  "$(out claimed)|$(printf '%s' "$out_tag" | grep -c '^EXIT=' || true)|$(grep -c -E 'git/refs -f|-X DELETE|context=release/tag/' "$GH_LOG" || true)" "false|0|0"
chk "D-T29 recording on its commit the later version and its commit" \
  "$(grep -c "statuses/$C_BUILT -f state=success -f context=release/handoff/v1.3.0-dev.4 -f description=v1.3.0-dev.5 at $C_SHIP releases this commit's changes " "$GH_LOG" || true)" "1"
: >"$GH_LOG"
out_tag=$(GH_TAG_EXISTS="$C_BUILT" TAG=v1.3.0-dev.4 CHANNEL=stable claim_in_repo)
chk "D-T29 a stable claim never hands off to a dev tag" "$(out claimed)|$(grep -c '/statuses/' "$GH_LOG" || true)" "true|0"
git -C "$REPO" tag -d v1.3.0-dev.5 >/dev/null
git -C "$REPO" update-ref -d refs/remotes/origin/dev
: >"$GH_LOG"
out_tag=$(GH_TAG_EXISTS="$C_BUILT" TAG=v1.3.0-dev.4 CHANNEL=dev claim_in_repo)
chk "D-T30 a reused dev claim whose branch git cannot walk is refused, writing nothing" \
  "$(printf '%s' "$out_tag" | sed -n 's/^EXIT=//p')|$(out claimed)|$(grep -c '/statuses/' "$GH_LOG" || true)" "1||0"
chk_has "D-T30 saying why" "$out_tag" "::error::git cannot tell whether a later dev tag on dev holds $C_BUILT"
git -C "$REPO" update-ref refs/remotes/origin/dev "$(git -C "$REPO" rev-parse HEAD)"
# With no tag yet for the version, a later dev tag of its lane on a descendant
# still ships this commit's changes, so each claim hands off before its create.
for step in claim.sh go-tag.sh go-nested-tag.sh; do
  v=v1.3.0-dev.4 later=v1.3.0-dev.5
  [ "$step" != go-nested-tag.sh ] || v=yamlenv/v1.3.0-dev.4 later=yamlenv/v1.3.0-dev.5
  git -C "$REPO" tag "$later" "$C_SHIP"
  : >"$GH_LOG"
  out_tag=$(VERSION="$v" TAG="$v" CHANNEL=dev run_tag "$step")
  chk "D-T32 $step with its version untagged under a later dev tag of its lane creates no tag and writes nothing" \
    "$(printf '%s' "$out_tag" | grep -c '^EXIT=' || true)|$(grep -c -E 'git/refs -f|-X DELETE|context=release/tag/|release create' "$GH_LOG" || true)|$(out claimed)" "0|0|false"
  chk "D-T32 $step recording on its commit the later version and its commit" \
    "$(grep -c "statuses/$C_BUILT -f state=success -f context=release/handoff/$v -f description=$later at $C_SHIP releases this commit's changes " "$GH_LOG" || true)" "1"
  git -C "$REPO" tag -d "$later" >/dev/null
done
# A claim reads its own lane's dev tags only: the root's, another lane's or a
# nested lane's later tag ships none of its module.
git -C "$REPO" tag v1.3.0-dev.5 "$C_SHIP"
git -C "$REPO" tag other/v1.3.0-dev.5 "$C_SHIP"
git -C "$REPO" tag yamlenv/sub/v1.3.0-dev.5 "$C_SHIP"
: >"$GH_LOG"
out_tag=$(VERSION=yamlenv/v1.3.0-dev.4 CHANNEL=dev run_tag go-nested-tag.sh)
chk "D-T33 a lane claim beside later dev tags of the root and other lanes tags its commit" \
  "$(printf '%s' "$out_tag" | grep -c '^EXIT=' || true)|$(grep -c "git/refs -f ref=refs/tags/yamlenv/v1.3.0-dev.4 -f sha=$C_BUILT" "$GH_LOG")|$(out claimed)" "0|1|true"
git -C "$REPO" tag -d v1.3.0-dev.5 other/v1.3.0-dev.5 >/dev/null
git -C "$REPO" tag yamlenv/v1.3.0-dev.5 "$C_SHIP"
: >"$GH_LOG"
out_tag=$(VERSION=v1.3.0-dev.4 CHANNEL=dev run_tag go-tag.sh)
chk "D-T33 a root claim beside a later lane dev tag tags its commit" \
  "$(printf '%s' "$out_tag" | grep -c '^EXIT=' || true)|$(grep -c "git/refs -f ref=refs/tags/v1.3.0-dev.4 -f sha=$C_BUILT" "$GH_LOG")|$(out claimed)" "0|1|true"
git -C "$REPO" tag -d yamlenv/v1.3.0-dev.5 yamlenv/sub/v1.3.0-dev.5 >/dev/null
# The receipt is the dev version's proof, so a failed one deletes no tag: the
# claim stays, and the commit's next attempt republishes it.
for f in dr-receipt.sh ts-receipt.sh; do
  : >"$GH_LOG"
  out_tag=$(VERSION=v1.3.0-dev.4 run_step "$f")
  chk "D-T3 $f records the receipt on this commit, linking the run" \
    "$(grep -cx "api -X POST repos/owner/app/statuses/$C_BUILT -f state=success -f context=release/tag/v1.3.0-dev.4 -f description=created by the dev release run -f target_url=https://gh/owner/app/actions/runs/7" "$GH_LOG")|$(printf '%s' "$out_tag" | grep -c '^EXIT=' || true)" "1|0"
  : >"$GH_LOG"
  out_tag=$(GH_STATUS_FAIL=1 VERSION=v1.3.0-dev.4 run_step "$f")
  chk "D-T10 $f fails on a failed POST and deletes no tag" \
    "$(printf '%s' "$out_tag" | sed -n 's/^EXIT=//p')|$(grep -c -- '-X DELETE' "$GH_LOG" || true)" "2|0"
done
chk "D-T12 the image's receipt is a job after the read back, on dev only, with the statuses scope alone" "$(gate '."dev-receipt" | tojson')" \
  '{"needs":["prepare","verify-publish"],"permissions":{"statuses":"write"},"if":"${{ always() && needs.verify-publish.result == '"'"'success'"'"' && inputs.channel == '"'"'dev'"'"' }}"}'
chk "D-T12 the TS receipt follows the publish, on a claimed dev run" "$(jq -c . "$WORK/ts-receipt.json")" \
  '{"if":"${{ steps.claim.outputs.claimed == '"'"'true'"'"' && needs.detect.outputs.channel == '"'"'dev'"'"' }}","after":"Publish to npm + JSR"}'
# The Go tag steps, whose tag is the publication, are executed the same way;
# their bodies read VERSION and CHANNEL and never reach `gh release` on dev.
for job in go go-nested; do
  : >"$GH_LOG"
  out_tag=$(GH_STATUS_FAIL=1 VERSION=v1.3.0-dev.4 CHANNEL=dev run_tag "$job-tag.sh")
  chk "D-T13 the $job step deletes the tag it created when the receipt POST fails" \
    "$(grep -c "api -X DELETE repos/owner/app/git/refs/tags/v1.3.0-dev.4" "$GH_LOG")" "1"
  chk "D-T13 the $job step exits 1" "$(printf '%s' "$out_tag" | sed -n 's/^EXIT=//p')" "1"
  : >"$GH_LOG"
  out_tag=$(GH_STATUS_FAIL=1 GH_TAG_EXISTS="$C_BUILT" VERSION=v1.3.0-dev.4 CHANNEL=dev run_tag "$job-tag.sh")
  chk "D-T14 the $job step keeps a pre-existing tag on a failed POST" "$(grep -c -- '-X DELETE' "$GH_LOG")" "0"
  chk_has "D-T14 the $job step says it reuses that tag" "$out_tag" "::notice::Tag v1.3.0-dev.4 already exists at $C_BUILT, so it is reused"
  : >"$GH_LOG"
  out_tag=$(VERSION=v1.3.0-dev.4 CHANNEL=dev run_tag "$job-tag.sh")
  chk "D-T15 the $job step tags and records the receipt on a clean run" \
    "$(grep -c -E "git/refs -f ref=refs/tags/v1.3.0-dev.4 -f sha=$C_BUILT|api -X POST repos/owner/app/statuses/$C_BUILT -f state=success -f context=release/tag/v1.3.0-dev.4 " "$GH_LOG")" "2"
  chk "D-T15 the $job step exits 0" "$(printf '%s' "$out_tag" | grep -c '^EXIT=' || true)" "0"
done
# A release run's lanes create their tags in one repository at once, and GitHub
# can refuse one of two concurrent ref writes: each tag step reads the tag again
# and retries, so one refusal still tags once and records the receipt.
for step in go-tag.sh go-nested-tag.sh claim.sh; do
  : >"$GH_LOG"
  touch "$WORK/refuse-once"
  out_tag=$(GH_REF_REFUSE_ONCE="$WORK/refuse-once" GH_HEAD="$C_BUILT" VERSION=v1.3.0-dev.4 CHANNEL=dev TAG=v1.3.0-dev.4 \
    run_tag "$step")
  chk "D-T16 $step retries a refused tag create" \
    "$(grep -c "git/refs -f ref=refs/tags/v1.3.0-dev.4 -f sha=$C_BUILT" "$GH_LOG")|$(grep -c "git/ref/tags/v1.3.0-dev.4" "$GH_LOG")" "2|2"
  receipts=1
  case "$step" in claim.sh) receipts=0 ;; esac
  chk "D-T16 $step then keeps the tag, recording a receipt only where the tag is the publication" \
    "$(grep -c "api -X POST repos/owner/app/statuses/$C_BUILT -f state=success -f context=release/tag/v1.3.0-dev.4 " "$GH_LOG" || true)|$(grep -c -- '-X DELETE' "$GH_LOG" || true)" "$receipts|0"
  chk "D-T16 $step exits 0" "$(printf '%s' "$out_tag" | grep -c '^EXIT=' || true)" "0"
done
# A push that edits workflow files and lands past the run's commit takes the
# integration token's ref-create (ui#42): every tag step hands off to the run
# on the new head, with no receipt, and fails only while still at the head.
for step in go-tag.sh go-nested-tag.sh claim.sh; do
  : >"$GH_LOG"
  out_tag=$(GH_REF_FAIL=1 GH_HEAD="$C_DOCS" VERSION=v1.3.0-dev.4 CHANNEL=dev TAG=v1.3.0-dev.4 run_tag "$step")
  chk "D-T17 $step hands off once the branch moved past it, with no receipt but the handoff record" \
    "$(printf '%s' "$out_tag" | grep -c '^EXIT=' || true)|$(grep -c 'context=release/tag/' "$GH_LOG" || true)|$(grep -c "statuses/$C_BUILT -f state=success -f context=release/handoff/v1.3.0-dev.4 " "$GH_LOG" || true)" "0|0|1"
  chk_has "D-T17 $step warns the handoff" "$out_tag" \
    "::warning::tag v1.3.0-dev.4 not created: dev advanced past $C_BUILT (now $C_DOCS)"
  : >"$GH_LOG"
  out_tag=$(GH_REF_FAIL=1 GH_HEAD="$C_BUILT" VERSION=v1.3.0-dev.4 CHANNEL=dev TAG=v1.3.0-dev.4 run_tag "$step")
  chk "D-T18 $step fails a refused create while still at the head" \
    "$(printf '%s' "$out_tag" | sed -n 's/^EXIT=//p')" "1"
  chk_has "D-T18 $step says it is not a superseded run" "$out_tag" \
    "::error::tag create for v1.3.0-dev.4 failed while this run is still dev's head"
done
# A superseded run stops before npm too: ts and subpackage publish ahead of a
# tag, and a lane's half needs the lane's tag.
cat >"$WORK/handoff-ifs.want" <<'JSON'
{"lane-halves": ["Publish the lane's TS half"], "subpackage": ["Publish subpackage to npm + JSR"], "ts": []}
JSON
chk "D-T19 the publishes and tags each handoff gates" "$(cat "$WORK/handoff-ifs.json")" "$(cat "$WORK/handoff-ifs.want")"
run_step_in() { # <script in cwd>: run_step's environment, in the current directory
  : >"$WORK/out"
  PATH="$PBIN:$BIN:$PATH" GITHUB_OUTPUT="$WORK/out" CI_TOOLS="$ROOT/scripts" GITHUB_REPOSITORY=owner/app READBACK_SLEEP=0 \
    bash "$1" 2>&1 || echo "EXIT=$?"
}
SUBREPO="$WORK/sub-handoff"
rm -rf "$SUBREPO"
git init -q -b dev "$SUBREPO"
mkdir -p "$SUBREPO/web"
printf 'module example.com/app\n' >"$SUBREPO/go.mod"
printf '{"name":"@cplieger/web","version":"0.0.0"}\n' >"$SUBREPO/web/package.json"
git -C "$SUBREPO" add go.mod web/package.json
git -C "$SUBREPO" -c user.email=p@ci.local -c user.name=p -c commit.gpgsign=false commit -q -m "feat(web): root"
SUB_SHA=$(git -C "$SUBREPO" rev-parse HEAD)
sub_handoff() { # <head> -> runs the subpackage handoff in SUBREPO at SUB_SHA
  (cd "$SUBREPO" && cp "$WORK/sub-handoff.sh" ./.h.sh && GH_HEAD="$1" GITHUB_SHA="$SUB_SHA" VERSION=v1.3.0-dev.4 CHANNEL=dev DIR=web run_step_in .h.sh)
}
out_h=$(sub_handoff "$C_DOCS")
chk "D-T22 a subpackage with no root tag here hands off once the branch moved" "$(out handoff)" "true"
chk_has "D-T22 and says the run on the new head releases it" "$out_h" "so the run on the new head releases it."
sub_handoff "$SUB_SHA" >/dev/null
chk "D-T23 a subpackage with no root tag and the branch still here publishes" "$(out handoff)" "false"
out_h=$(sub_handoff "")
chk "D-T28 a subpackage with no root tag whose branch head cannot be read fails, publishing nothing" \
  "$(printf '%s' "$out_h" | sed -n 's/^EXIT=//p')|$(out handoff)" "1|"
chk_has "D-T28 and says why" "$out_h" "cannot be told (dev's head, its tags or npm are unreadable), so web is not published"
git -C "$SUBREPO" tag v1.3.0-dev.4
git -C "$SUBREPO" update-ref refs/remotes/origin/dev "$SUB_SHA"
sub_handoff "$C_DOCS" >/dev/null
chk "D-T24 a subpackage whose root tag is here publishes though the branch moved" "$(out handoff)" "false"
# A Go root tagged here, then a later dev tag on a child that leaves web alone:
# the later run's range starts at this tag, so web publishes here, a rerun
# included, until npm's dev names a later build (tag-ref.sh package_handed_off).
git -C "$SUBREPO" -c user.email=p@ci.local -c user.name=p -c commit.gpgsign=false commit -q --allow-empty -m "fix: later"
git -C "$SUBREPO" tag v1.3.0-dev.5
git -C "$SUBREPO" update-ref refs/remotes/origin/dev HEAD
git -C "$SUBREPO" checkout -q --detach "$SUB_SHA"
: >"$NPM_LOG"
sub_handoff "$C_DOCS" >/dev/null
chk "D-T31 a subpackage tagged here under a later dev tag publishes while npm has no dev build" \
  "$(out handoff)|$(sed 's/?t=[0-9]\{1,\}$//' "$NPM_LOG")" "false|https://registry.npmjs.org/@cplieger/web"
chk "D-T31 and that read carries a query past npm's CDN cache" \
  "$(grep -c '^https://registry.npmjs.org/@cplieger/web?t=[0-9]\{1,\}$' "$NPM_LOG" || true)" "1"
for NPM_DIST_DEV in 1.3.0-dev.3 1.3.0-dev.4; do
  sub_handoff "$C_DOCS" >/dev/null
  chk "D-T31 and while npm's dev is $NPM_DIST_DEV, not above v1.3.0-dev.4" "$(out handoff)" "false"
done
NPM_DIST_DEV=1.3.0-dev.5
out_h=$(sub_handoff "$C_DOCS")
chk "D-T36 one npm's dev already names a later build of is not published here" "$(out handoff)" "true"
chk_has "D-T36 naming that build and the later tag" "$out_h" \
  "::warning::@cplieger/web is not published at v1.3.0-dev.4: npm's dev dist-tag already names 1.3.0-dev.5, and v1.3.0-dev.5 at $(git -C "$SUBREPO" rev-parse v1.3.0-dev.5) holds $SUB_SHA."
NPM_DIST_DEV="" NPM_DOWN=1
out_h=$(sub_handoff "$C_DOCS")
chk "D-T36 one whose npm cannot be read fails, publishing nothing" \
  "$(printf '%s' "$out_h" | sed -n 's/^EXIT=//p')|$(out handoff)" "1|"
NPM_DOWN=""
# A renumber tags a higher dev version on the same commit and publishes web
# under it: with no later commit tagged, that tag still supersedes this one.
git -C "$SUBREPO" update-ref refs/remotes/origin/dev "$SUB_SHA"
git -C "$SUBREPO" tag v1.4.0-dev.1 "$SUB_SHA"
NPM_DIST_DEV=1.4.0-dev.1
out_h=$(sub_handoff "$C_DOCS")
chk "D-T37 a subpackage whose commit a renumber tagged higher is not published at the lower version" "$(out handoff)" "true"
chk_has "D-T37 naming the renumbered build" "$out_h" \
  "::warning::@cplieger/web is not published at v1.3.0-dev.4: npm's dev dist-tag already names 1.4.0-dev.1, and v1.4.0-dev.1 at $SUB_SHA holds $SUB_SHA."
NPM_DIST_DEV=""
git -C "$SUBREPO" tag -d v1.4.0-dev.1 >/dev/null
git -C "$SUBREPO" update-ref refs/remotes/origin/dev "$(git -C "$SUBREPO" rev-parse v1.3.0-dev.5)"
LANEREPO="$WORK/lane-handoff"
rm -rf "$LANEREPO"
git init -q -b dev "$LANEREPO"
mkdir -p "$LANEREPO/yamlenv/web"
printf '{"name":"@cplieger/yamlenv-web","version":"0.0.0"}\n' >"$LANEREPO/yamlenv/web/package.json"
git -C "$LANEREPO" add yamlenv/web/package.json
git -C "$LANEREPO" -c user.email=p@ci.local -c user.name=p -c commit.gpgsign=false commit -q -m "feat(yamlenv): web half"
LANE_SHA=$(git -C "$LANEREPO" rev-parse HEAD)
lanetag() { # <head> -> runs the lane-tag lookup in LANEREPO
  (cd "$LANEREPO" && cp "$WORK/lanetag.sh" ./.l.sh && GH_HEAD="$1" GITHUB_SHA="$LANE_SHA" LANE=yamlenv CHANNEL=dev run_step_in .l.sh)
}
out_h=$(lanetag "$C_DOCS")
chk "D-T25 a lane with no tag hands its half off once the branch moved" "$(out tag)|$(printf '%s' "$out_h" | grep -c '^EXIT=' || true)" "|0"
out_h=$(lanetag "$LANE_SHA")
chk "D-T26 a lane with no tag and the branch still here fails" "$(printf '%s' "$out_h" | sed -n 's/^EXIT=//p')" "1"
git -C "$LANEREPO" tag yamlenv/v1.1.0-dev.2
out_h=$(lanetag "$C_DOCS")
chk "D-T35 a lane's tag here whose branch git cannot walk fails, publishing nothing" \
  "$(printf '%s' "$out_h" | sed -n 's/^EXIT=//p')|$(out tag)" "1|"
chk_has "D-T35 and says why" "$out_h" "::error::whether this run publishes lane yamlenv's TS half at yamlenv/v1.1.0-dev.2 cannot be told"
git -C "$LANEREPO" update-ref refs/remotes/origin/dev "$LANE_SHA"
lanetag "$C_DOCS" >/dev/null
chk "D-T27 a lane's tag here is its half's version" "$(out tag)" "yamlenv/v1.1.0-dev.2"
# A later dev tag of the lane on a child that leaves yamlenv/web alone: its
# range starts at this tag, so the half publishes here until npm's dev names a
# later build (tag-ref.sh package_handed_off).
LANE_LATER=$(git -C "$LANEREPO" commit-tree "${LANE_SHA}^{tree}" -p "$LANE_SHA" -m "fix: later")
git -C "$LANEREPO" update-ref refs/remotes/origin/dev "$LANE_LATER"
git -C "$LANEREPO" tag v1.1.0-dev.3 "$LANE_LATER"
lanetag "$C_DOCS" >/dev/null
chk "D-T34 a lane's tag here beside a later root dev tag is still its half's version" "$(out tag)" "yamlenv/v1.1.0-dev.2"
git -C "$LANEREPO" tag yamlenv/v1.1.0-dev.3 "$LANE_LATER"
: >"$NPM_LOG"
lanetag "$C_DOCS" >/dev/null
chk "D-T34 a lane tag here under a later lane dev tag still publishes its half while npm has no dev build" \
  "$(out tag)|$(sed 's/?t=[0-9]\{1,\}$//' "$NPM_LOG")" "yamlenv/v1.1.0-dev.2|https://registry.npmjs.org/@cplieger/yamlenv-web"
NPM_DIST_DEV=1.1.0-dev.1
lanetag "$C_DOCS" >/dev/null
chk "D-T34 and while npm's dev is below it" "$(out tag)" "yamlenv/v1.1.0-dev.2"
NPM_DIST_DEV=1.1.0-dev.3
out_h=$(lanetag "$C_DOCS")
chk "D-T34 one npm's dev already names a later build of skips its half green" \
  "$(out tag)|$(printf '%s' "$out_h" | grep -c '^EXIT=' || true)" "|0"
chk_has "D-T34 naming that build and the later tag" "$out_h" \
  "::warning::@cplieger/yamlenv-web is not published at yamlenv/v1.1.0-dev.2: npm's dev dist-tag already names 1.1.0-dev.3, and yamlenv/v1.1.0-dev.3 at $LANE_LATER holds $LANE_SHA."
NPM_DIST_DEV="" NPM_DOWN=1
out_h=$(lanetag "$C_DOCS")
chk "D-T34 one whose npm cannot be read fails, publishing nothing" \
  "$(printf '%s' "$out_h" | sed -n 's/^EXIT=//p')|$(out tag)" "1|"
NPM_DOWN=""

# ── The image lane's completion receipt ──────────────────────────────────────
: >"$GH_LOG"
out_c=$(VERSION=v1.3.0 run_step receipt.sh)
chk "D-C1 the receipt reads the Release, then posts on the release commit" \
  "$(sed 's/ -f description=.*//' "$GH_LOG" | tr '\n' ';')" \
  "api repos/owner/app/releases/tags/v1.3.0;api -X POST repos/owner/app/statuses/$C_BUILT -f state=success -f context=release/complete/v1.3.0;"
chk "D-C1 and exits 0" "$(printf '%s' "$out_c" | grep -c '^EXIT=' || true)" "0"
: >"$GH_LOG"
out_c=$(GH_RELEASE_MISSING=1 VERSION=v1.3.0 run_step receipt.sh)
chk "D-C2 no Release, no receipt" "$(grep -c '/statuses/' "$GH_LOG" || true)|$(printf '%s' "$out_c" | sed -n 's/^EXIT=//p')" "0|1"
RECEIPT_GATE="always() && needs.verify-publish.result == 'success' && !inputs.defer-receipt && inputs.channel == 'stable' && needs.finalize.outputs.released == 'true'"
chk "D-C3 the receipt is stable only, after a published Release, unless the caller defers it" "$(gate '."receipt-if"')" "$RECEIPT_GATE"
chk "D-C3 its steps carry no condition of their own" "$(gate '."receipt-step-ifs" | join("")')" ""
chk "D-C3 released is the Release step's published flag" "$(gate '.released')" '${{ steps.release.outputs.published }}'
chk "D-C4 after the readback, in a job of its own with the statuses scope" \
  "$(gate '."receipt-needs" | join(" ")')|$(gate '."receipt-perms" | to_entries | map("\(.key)=\(.value)") | join(" ")')" \
  "prepare finalize verify-publish|contents=read statuses=write"
chk "D-C5 verify-publish holds only the read scope every caller grants" "$(gate '."vp-perms" | tojson')" '{"contents":"read"}'
unset GITHUB_REPOSITORY GITHUB_SHA GITHUB_REF_NAME GITHUB_SERVER_URL GITHUB_RUN_ID
rm -f "$BIN/gh"
for job in go go-nested; do
  chk "D-T7 the $job tag step posts the receipt" \
    "$(grep -c 'context="release/tag/${VERSION}"' "$WORK/$job-tag.sh")" "1"
  chk_has "D-T8 the $job receipt sits in the dev arm" "$(sed -n '/CHANNEL" != "stable"/,/exit 0/p' "$WORK/$job-tag.sh")" 'release/tag/${VERSION}'
done
chk "D-T7 the claim job and the ts verify post no receipt" "$(cat "$WORK/claim.sh" "$WORK/ts-verify.sh" | grep -c 'release/tag/' || true)" "0"
chk "D-T9 every tagging job and the caller hold the statuses scope" "$(tr '\n' ' ' <"$WORK/statuses-scope.txt")" \
  "docker=True docker-release/finalize=True go=True go-nested=True template/release=True ts=True "

# ── Orphaned drafts: both Release creates clear them through one subcommand ──
# The stub gh serves CL_REPO's releases listing as two pages and refuses any
# other call; CL_FAIL=list or CL_FAIL=delete makes that call fail.
CBIN="$WORK/cbin" CL_DIR="$WORK/cl"
mkdir -p "$CBIN" "$CL_DIR"
cat >"$CBIN/gh" <<'SH'
#!/bin/sh
printf '%s\n' "$*" >>"$CL_DIR/log"
case "$*" in
  "api --paginate repos/$CL_REPO/releases")
    [ "${CL_FAIL:-}" != list ] || {
      echo "gh: Forbidden (HTTP 403)" >&2
      exit 1
    }
    cat "$CL_DIR/page1" "$CL_DIR/page2"
    exit 0
    ;;
  "api -X DELETE repos/$CL_REPO/releases/"*)
    [ "${CL_FAIL:-}" != delete ] || {
      echo "gh: Forbidden (HTTP 403)" >&2
      exit 1
    }
    exit 0
    ;;
esac
printf 'stub: unexpected gh %s\n' "$*" >&2
exit 22
SH
chmod 755 "$CBIN/gh"
python3 "$ROOT/scripts/gh_stub.py" "$CBIN"
cleanup_line() { # <step body> -> the step's cleanup-drafts call
  grep -E '^ *bash "\$CI_TOOLS/release-assets\.sh" cleanup-drafts "\$[A-Z_]+"$' "$WORK/$1" | sed 's/^ *//'
}
cleanup_at() { # <step body> <tag variable> <repo> <tag> -> rc|the gh calls joined by ';', output in $CL_DIR/out
  local line rc=0
  line=$(cleanup_line "$1")
  [ -n "$line" ] || fail "D-OD0 $1 does not call release-assets.sh cleanup-drafts"
  : >"$CL_DIR/log"
  (env PATH="$CBIN:$PATH" CI_TOOLS="$ROOT/scripts" GITHUB_REPOSITORY="$3" CL_DIR="$CL_DIR" CL_REPO="$3" CL_FAIL="${CL_FAIL:-}" "$2=$4" \
    bash -euo pipefail -c "$line") >"$CL_DIR/out" 2>&1 || rc=$?
  echo "$rc|$(paste -sd ';' "$CL_DIR/log")"
}
listing() { # <tag> -> page 1: the tag's published Release and a live draft of another tag; page 2: the tag's orphaned draft
  jq -n --arg t "$1" '[{id: 1, draft: false, tag_name: $t}, {id: 2, draft: true, tag_name: "v0.0.1"}]' >"$CL_DIR/page1"
  jq -n --arg t "$1" '[{id: 3, draft: true, tag_name: $t}]' >"$CL_DIR/page2"
}
chk "D-OD0 finalize's Create release step clears its version's drafts" "$(cleanup_line createrel.sh)" \
  'bash "$CI_TOOLS/release-assets.sh" cleanup-drafts "$VERSION"'
chk "D-OD0 the repair's Publish the missing Release step clears its tag's drafts" "$(cleanup_line repair-publish.sh)" \
  'bash "$CI_TOOLS/release-assets.sh" cleanup-drafts "$TAG"'
for site in "createrel.sh VERSION owner/app v2.0.0" "repair-publish.sh TAG o/app v9.9.9"; do
  read -r body var repo tag <<<"$site"
  listing "$tag"
  chk "D-OD1 $body: the tag's orphaned draft on a later page is deleted; its Release and another tag's live draft stay" \
    "$(cleanup_at "$body" "$var" "$repo" "$tag")" \
    "0|api --paginate repos/$repo/releases;api -X DELETE repos/$repo/releases/3"
  chk "D-OD1 $body: saying which" "$(cat "$CL_DIR/out")" "::notice::deleting orphaned draft release 3 for $tag"
done
listing v2.0.0
echo '[]' >"$CL_DIR/page2"
chk "D-OD2 with no orphaned draft nothing is deleted" "$(cleanup_at createrel.sh VERSION owner/app v2.0.0)" \
  "0|api --paginate repos/owner/app/releases"
listing v2.0.0
chk "D-OD3 an unreadable listing fails, deleting nothing" \
  "$(CL_FAIL=list cleanup_at createrel.sh VERSION owner/app v2.0.0)" "1|api --paginate repos/owner/app/releases"
chk "D-OD4 a failed delete fails" "$(CL_FAIL=delete cleanup_at createrel.sh VERSION owner/app v2.0.0 | cut -d'|' -f1)" "2"
chk_has "D-OD5 a call without a tag is a usage error" \
  "$(PATH="$CBIN:$PATH" bash "$ROOT/scripts/release-assets.sh" cleanup-drafts 2>&1 || echo "EXIT=$?")" \
  "usage: release-assets.sh cleanup-drafts TAG"

# ── Stable Release: draft-then-publish, and a rerun over an immutable Release ─
# The stub gh models one Release store for v2.0.0: REL_DIR/state is absent,
# mutable, immutable or down (a 502 on the by-tag read), assets its names, and
# listing.json (with listing.p2.json, when present) the releases listing pages.
# `gh release create` with assets drafts, uploads, then publishes (cli/cli
# v2.96.0 pkg/cmd/release/create/create.go), so every asset lands at once and
# the Release is immutable from then on when IMMUTABLE_ON is set; an upload to
# an immutable Release is refused as GitHub refuses it.
export REL_DIR="$WORK/rel" IMMUTABLE_ON=""
mkdir -p "$REL_DIR" "$WORK/relcwd"
cat >"$BIN/gh" <<'SH'
#!/bin/sh
printf '%s\n' "$*" >>"$GH_LOG"
st=$(cat "$REL_DIR/state")
# gh expands and stats every asset path before any request, so a missing one
# fails the call (cli/cli pkg/cmd/release/shared/upload.go AssetsFromArgs).
present() {
  for a in "$@"; do
    [ -f "$a" ] || {
      printf 'no matches found for `%s`\n' "$a" >&2
      return 1
    }
  done
}
case "$*" in
  "api repos/owner/app/git/ref/tags/v2.0.0 --jq .object.sha")
    printf '%s\n' "$GITHUB_SHA"
    exit 0
    ;;
  "api repos/owner/app/releases/tags/v2.0.0 --jq .immutable")
    case $st in
      absent) echo "gh: Not Found (HTTP 404)" >&2 && exit 1 ;;
      down) echo "gh: Server Error (HTTP 502)" >&2 && exit 1 ;;
      immutable) echo true ;;
      *) echo false ;;
    esac
    exit 0
    ;;
  "api repos/owner/app/releases/tags/v2.0.0 --jq .assets[].name")
    cat "$REL_DIR/assets"
    exit 0
    ;;
  "api --paginate repos/owner/app/releases")
    cat "$REL_DIR/listing.json"
    if [ -f "$REL_DIR/listing.p2.json" ]; then cat "$REL_DIR/listing.p2.json"; fi
    exit 0
    ;;
  "api -X DELETE repos/owner/app/releases/"*) exit 0 ;;
  "release create v2.0.0 --title v2.0.0 --notes-file RELEASE_NOTES.md "*)
    shift 7
    present "$@" || exit 1
    for a in "$@"; do printf '%s\n' "${a##*/}"; done >"$REL_DIR/assets"
    if [ -n "$IMMUTABLE_ON" ]; then echo immutable; else echo mutable; fi >"$REL_DIR/state"
    exit 0
    ;;
  "release upload --clobber v2.0.0 "*)
    shift 4
    present "$@" || exit 1
    if [ "$st" = immutable ]; then
      echo "HTTP 422: Cannot upload assets to an immutable release." >&2
      exit 1
    fi
    exit 0
    ;;
esac
printf 'stub: unexpected gh %s\n' "$*" >&2
exit 22
SH
chmod 755 "$BIN/gh"
python3 "$ROOT/scripts/gh_stub.py" "$BIN"
DASH_ASSETS=(grafana-dashboard.json grafana-dashboard.json.sha256 grafana-dashboard.json.sigstore.json)
OAPI_ASSET_LIST=(openapi.json openapi.json.sha256 openapi.json.sigstore.json)
ALL_ASSETS=(sbom.spdx.json sbom.spdx.json.sigstore.json "${DASH_ASSETS[@]}")
STAGED="$WORK/release-assets"
staged() { # <asset name...>: what the stage-and-sign step left for the create
  rm -rf "$STAGED"
  mkdir -p "$STAGED"
  for f; do echo "bytes of $f" >"$STAGED/$f"; done
  : >"$STAGED/binary-assets.txt"
}
release_store() { # <state> [asset names...]: the store as the run finds it
  echo "$1" >"$REL_DIR/state"
  shift
  if [ "$#" -gt 0 ]; then printf '%s\n' "$@" >"$REL_DIR/assets"; else : >"$REL_DIR/assets"; fi
  echo '[]' >"$REL_DIR/listing.json"
  rm -f "$REL_DIR/listing.p2.json"
  : >"$GH_LOG"
}
finalize_release() { # [IMMUTABLE env] -> runs Create release then, when it published, the verify step
  (
    cd "$WORK/relcwd" || exit 1
    export GITHUB_REPOSITORY=owner/app GITHUB_SHA="$C_BUILT" GITHUB_REF_NAME=main VERSION=v2.0.0
    run_step createrel.sh
    reused=$(out reused) immutable=$(out immutable)
    [ "$(out published)" = true ] || exit 0
    echo "outputs: reused=${reused} immutable=${immutable}"
    REUSED=$reused IMMUTABLE=$immutable run_step verifyassets.sh
  )
}
calls() { grep -cE "$1" "$GH_LOG" || true; }
releases() { grep '^release ' "$GH_LOG" | sed "s#$STAGED/##g" | tr '\n' ';'; }
(cd "$WORK/relcwd" && touch RELEASE_NOTES.md)
staged "${ALL_ASSETS[@]}"
chk "D-I0 the verify step reads whether the Release is immutable from the create step" \
  "$(sed -n 's/^IMMUTABLE=//p' "$WORK/verifyassets.sh.envmap")" '${{ steps.release.outputs.immutable }}'
chk "D-I0 and runs on every Release the create step published" \
  "$(cat "$WORK/verifyassets.sh.if")" "\${{ steps.claim.outputs.claimed == 'true' && steps.release.outputs.published == 'true' }}"

for on in "" 1; do
  release_store absent
  out_rel=$(IMMUTABLE_ON=$on finalize_release)
  chk "D-I1 a first publish (immutable setting '${on:-off}') is one create carrying every asset" \
    "$(releases)" "release create v2.0.0 --title v2.0.0 --notes-file RELEASE_NOTES.md ${ALL_ASSETS[*]};"
  chk "D-I1 and the published Release holds them all" "$(tr '\n' ' ' <"$REL_DIR/assets")" "${ALL_ASSETS[*]} "
  chk "D-I1 and nothing is uploaded after it" "$(calls '^release upload')" "0"
  chk "D-I1 and the verify step passes" "$(printf '%s' "$out_rel" | grep -c '^EXIT=' || true)" "0"
done
chk_has "D-I1 a first publish is no reuse" "$out_rel" "outputs: reused= immutable="

staged sbom.spdx.json sbom.spdx.json.sigstore.json
release_store absent
out_rel=$(finalize_release)
chk "D-I2 without a dashboard the create carries the SBOM pair alone" \
  "$(releases)" "release create v2.0.0 --title v2.0.0 --notes-file RELEASE_NOTES.md sbom.spdx.json sbom.spdx.json.sigstore.json;"
chk "D-I2 and the verify step reads that pair back, passing" \
  "$(calls 'releases/tags/v2.0.0 --jq .assets')|$(printf '%s' "$out_rel" | grep -c '^EXIT=' || true)" "1|0"

staged "${ALL_ASSETS[@]}" "${OAPI_ASSET_LIST[@]}"
release_store absent
out_rel=$(finalize_release)
chk "D-I8 a tree holding docs/openapi.json: the create carries openapi.json, its checksum and its signature" \
  "$(releases)" "release create v2.0.0 --title v2.0.0 --notes-file RELEASE_NOTES.md ${ALL_ASSETS[*]} ${OAPI_ASSET_LIST[*]};"
chk "D-I8 and the verify step passes" "$(printf '%s' "$out_rel" | grep -c '^EXIT=' || true)" "0"
release_store immutable "${ALL_ASSETS[@]}"
out_rel=$(finalize_release)
chk "D-I9 an immutable Release missing openapi.json fails the verify step" \
  "$(printf '%s' "$out_rel" | sed -n 's/^EXIT=//p')" "1"
chk_has "D-I9 naming the asset" "$out_rel" "::error::Release v2.0.0 is missing asset openapi.json"
staged "${ALL_ASSETS[@]}" openapi.json openapi.json.sha256
release_store absent
out_rel=$(finalize_release)
chk "D-I10 a document staged without its signature fails before any GitHub call" \
  "$(printf '%s' "$out_rel" | sed -n 's/^EXIT=//p')|$(wc -l <"$GH_LOG" | tr -d ' ')" "1|0"
chk_has "D-I10 naming the signature" "$out_rel" "::error::openapi.json.sigstore.json is missing. v2.0.0 is not published without it."
BIN_ASSET_LIST=()
for t in linux-amd64 linux-arm64 darwin-amd64 darwin-arm64 windows-amd64.exe windows-arm64.exe; do
  BIN_ASSET_LIST+=("app-$t" "app-$t.sha256" "app-$t.sigstore.json")
done
staged "${ALL_ASSETS[@]}" "${BIN_ASSET_LIST[@]}"
printf 'app-%s\n' linux-amd64 linux-arm64 darwin-amd64 darwin-arm64 windows-amd64.exe windows-arm64.exe >"$STAGED/binary-assets.txt"
release_store absent
out_rel=$(finalize_release)
chk "D-I11 the binaries the build listed ride the one create, each with its checksum and signature" \
  "$(releases)" "release create v2.0.0 --title v2.0.0 --notes-file RELEASE_NOTES.md ${ALL_ASSETS[*]} ${BIN_ASSET_LIST[*]};"
chk "D-I11 and the verify step passes" "$(printf '%s' "$out_rel" | grep -c '^EXIT=' || true)" "0"
rm "$STAGED/app-darwin-arm64.sigstore.json"
release_store absent
out_rel=$(finalize_release)
chk "D-I12 a listed binary staged without its signature fails before any GitHub call" \
  "$(printf '%s' "$out_rel" | sed -n 's/^EXIT=//p')|$(wc -l <"$GH_LOG" | tr -d ' ')" "1|0"
chk_has "D-I12 naming the signature" "$out_rel" "::error::app-darwin-arm64.sigstore.json is missing. v2.0.0 is not published without it."
staged "${ALL_ASSETS[@]}"
rm "$STAGED/binary-assets.txt"
release_store absent
out_rel=$(finalize_release)
chk "D-I13 a staged directory without the binary list fails before any GitHub call" \
  "$(printf '%s' "$out_rel" | sed -n 's/^EXIT=//p')|$(wc -l <"$GH_LOG" | tr -d ' ')" "1|0"
chk_has "D-I13 naming the list" "$out_rel" "::error::binary-assets.txt is missing, so the binaries v2.0.0 carries are unknown."
staged "${ALL_ASSETS[@]}"

release_store absent
printf '%s\n' '[{"id":11,"draft":true,"tag_name":"v2.0.0"},{"id":12,"draft":true,"tag_name":"v1.9.0"},{"id":13,"draft":false,"tag_name":"v2.0.0"}]' >"$REL_DIR/listing.json"
out_rel=$(finalize_release)
chk "D-I3 an orphaned draft of this version is deleted, and nothing else" \
  "$(grep -- '-X DELETE' "$GH_LOG" | tr '\n' ';')" "api -X DELETE repos/owner/app/releases/11;"
chk "D-I3 before the one create" \
  "$(grep -E -- '-X DELETE|^release create' "$GH_LOG" | cut -d' ' -f1-2 | tr '\n' ';')" "api -X;release create;"
release_store absent
printf '%s\n' '[{"id":21,"draft":false,"tag_name":"v1.9.0"}]' >"$REL_DIR/listing.json"
printf '%s\n' '[{"id":22,"draft":true,"tag_name":"v2.0.0"}]' >"$REL_DIR/listing.p2.json"
out_rel=$(finalize_release)
chk "D-I3 an orphaned draft of this version on a later page is deleted too, before the create" \
  "$(grep -E -- '-X DELETE|^release create' "$GH_LOG" | cut -d' ' -f1-5 | tr '\n' ';')" \
  "api -X DELETE repos/owner/app/releases/22;release create v2.0.0 --title v2.0.0;"

release_store immutable "${ALL_ASSETS[@]}"
out_rel=$(finalize_release)
chk_has "D-I4 a rerun over an immutable Release reuses it" "$out_rel" "outputs: reused=true immutable=true"
chk "D-I4 and uploads nothing" "$(calls '^release ')" "0"
chk_has "D-I4 and says why" "$out_rel" "::notice::Release v2.0.0 is immutable, so its assets stay as first published."
chk "D-I4 and still verifies the assets, passing" \
  "$(calls 'releases/tags/v2.0.0 --jq .assets')|$(printf '%s' "$out_rel" | grep -c '^EXIT=' || true)" "1|0"

release_store immutable sbom.spdx.json sbom.spdx.json.sigstore.json grafana-dashboard.json
out_rel=$(finalize_release)
chk "D-I5 an immutable Release missing a dashboard asset fails the verify step" \
  "$(printf '%s' "$out_rel" | sed -n 's/^EXIT=//p')" "1"
chk_has "D-I5 naming the asset" "$out_rel" "::error::Release v2.0.0 is missing asset grafana-dashboard.json.sha256"

release_store mutable "${ALL_ASSETS[@]}"
out_rel=$(finalize_release)
chk_has "D-I6 a rerun over a mutable Release reuses it" "$out_rel" "outputs: reused=true immutable=false"
chk "D-I6 and clobbers every asset with this build's" \
  "$(releases)" "release upload --clobber v2.0.0 ${ALL_ASSETS[*]};"
chk "D-I6 and passes" "$(printf '%s' "$out_rel" | grep -c '^EXIT=' || true)" "0"

release_store down
out_rel=$(finalize_release)
chk "D-I7 an unreadable Release fails the create step and writes nothing" \
  "$(printf '%s' "$out_rel" | sed -n 's/^EXIT=//p')|$(calls '^release |-X DELETE')" "1|0"
rm -f "$BIN/gh"

# ── Registry logins: one retried helper, the password on stdin ───────────────
# Stub docker: records argv and stdin per call; fails DOCKER_FAILS times with
# the connection reset auth.docker.io answered, then logs in.
LBIN="$WORK/lbin"
mkdir -p "$LBIN"
export DOCKER_LOG="$WORK/docker.log"
cat >"$LBIN/docker" <<'SH'
#!/bin/sh
n=$(($(wc -l <"$DOCKER_LOG") + 1))
printf '%s | stdin=%s\n' "$*" "$(cat)" >>"$DOCKER_LOG"
if [ "$n" -le "${DOCKER_FAILS:-0}" ]; then
  echo 'Error response from daemon: Get "https://registry-1.docker.io/v2/": read: connection reset by peer' >&2
  exit 1
fi
echo "Login Succeeded"
SH
printf '#!/bin/sh\nexit 0\n' >"$LBIN/sleep"
chmod 755 "$LBIN/docker" "$LBIN/sleep"
login() { # <tag> <registry env> -> runs the extracted login step; prints its output, EXIT=n on failure
  : >"$DOCKER_LOG"
  (PATH="$LBIN:$PATH" CI_TOOLS="$ROOT/scripts" REGISTRY="$2" REGISTRY_USERNAME=probe-user \
    REGISTRY_PASSWORD=probe-secret bash "$WORK/login-$1.sh" 2>&1) || echo "EXIT=$?"
}
chk "D-L1 the release path logs in at seven sites" "$(gate '.logins | join(" ")')" \
  "docker-release-build-ghcr docker-release-image-test-ghcr docker-release-runner-build-ghcr docker-release-runner-publish-ghcr docker-release-finalize-ghcr docker-release-finalize-hub release-renumber-tag-ghcr"
chk "D-L1 and no workflow uses a login action" \
  "$(grep -c 'docker/login-action' "$WORKFLOW" "$RELEASE_YAML" | awk -F: '{ s += $2 } END { print s }')" "0"
for tag in $(gate '.logins[]'); do
  chk "D-L2 $tag is a run step" "$(cat "$WORK/login-$tag.uses")" ""
  chk_has "D-L2 $tag logs in through the retried helper" "$(cat "$WORK/login-$tag.sh")" 'registry_login '
  chk "D-L2 $tag takes its password from the environment" \
    "$(grep -c '^REGISTRY_PASSWORD=\${{ \(github.token\|secrets.DOCKERHUB_TOKEN\) }}$' "$WORK/login-$tag.env")" "1"
done
out_l=$(DOCKER_FAILS=1 login docker-release-finalize-hub ghcr.io)
chk "D-L3 a login that hits one reset connection succeeds on its second attempt" \
  "$(wc -l <"$DOCKER_LOG" | tr -d ' ')|$(printf '%s' "$out_l" | grep -c '^EXIT=' || true)" "2|0"
chk_has "D-L3 and warns about the retry" "$out_l" "::warning::login_once attempt 1/5 failed, so it is retried in 5s"
chk "D-L3 Docker Hub is docker.io, the password on stdin and never in argv" "$(tail -1 "$DOCKER_LOG")" \
  "login --username probe-user --password-stdin docker.io | stdin=probe-secret"
out_l=$(DOCKER_FAILS=1 login docker-release-build-ghcr ghcr.io)
chk "D-L3 GHCR logs in to the job's registry" "$(tail -1 "$DOCKER_LOG")" \
  "login --username probe-user --password-stdin ghcr.io | stdin=probe-secret"
out_l=$(DOCKER_FAILS=9 login docker-release-finalize-ghcr ghcr.io)
chk "D-L4 a login that never succeeds stops after five attempts and fails the step" \
  "$(wc -l <"$DOCKER_LOG" | tr -d ' ')|$(printf '%s' "$out_l" | sed -n 's/^EXIT=//p')" "5|1"
chk_has "D-L4 naming the failure" "$out_l" "::error::login_once failed after 5 attempts"
chk "D-L5 the build job moves the ci source out of the build context before building" \
  "$(gate '."build-steps" | (index("Move the ci source out of the build context") < index("Build and push by digest")) and (index("Check out the ci source") < index("Log in to GHCR"))')" "true"
chk "D-L6 the SARIF upload runs only when the scan finished" "$(gate '."sarif-if"')" \
  "\${{ always() && steps.claim.outputs.claimed == 'true' && steps.trivy.outcome == 'success' }}"
# ── image-test: the consumer's image tests, on the pushed amd64 digest ───────
chk "D-IT1 image-test follows a successful build that has an amd64 leg" \
  "$(gate '."image-test".needs | join(",")')|$(gate '."image-test".if')" \
  "prepare,build|\${{ !cancelled() && needs.build.result == 'success' && contains(needs.prepare.outputs.matrix, '\"linux/amd64\"') }}"
chk "D-IT2 it holds read access alone, so the tests never run beside a write token or OIDC" \
  "$(gate '."image-test".permissions | tojson')" '{"contents":"read","packages":"read"}'
chk "D-IT3 it checks out, moves the ci source out, then logs in before resolving and testing" \
  "$(gate '."image-test".steps | join("|")')" \
  "Checkout|Check out the ci source|Move the ci source out of the workspace|Download the amd64 digest|Log in to GHCR|Resolve the image reference|Image smoke test|Image test suite"
chk "D-IT4 it reads the digest artifact the amd64 build leg uploads" \
  "$(gate '."image-test".download.name')|$(gate '."image-test"."upload-name"')|$(printf 'linux/amd64' | sed 's|/|-|g')" \
  "digests-linux-amd64|digests-\${{ matrix.name }}|linux-amd64"
mkdir -p "$WORK/it/digests"
printf 'sha256:%064d\n' 7 >"$WORK/it/digests/linux-amd64"
: >"$WORK/it/out"
(CI_TOOLS="$ROOT/scripts" RUNNER_TEMP="$WORK/it" GITHUB_OUTPUT="$WORK/it/out" REGISTRY=ghcr.io IMAGE_NAME=probe/app bash "$WORK/image-ref.sh")
chk "D-IT5 the reference names the registry, the image and the pushed digest" "$(cat "$WORK/it/out")" \
  "ref=ghcr.io/probe/app@sha256:$(printf '%064d' 7)"
printf 'not-a-digest\n' >"$WORK/it/digests/linux-amd64"
out_it=$( (CI_TOOLS="$ROOT/scripts" RUNNER_TEMP="$WORK/it" GITHUB_OUTPUT="$WORK/it/out2" REGISTRY=ghcr.io IMAGE_NAME=probe/app bash "$WORK/image-ref.sh" 2>&1) || echo "EXIT=$?")
chk_has "D-IT5 an artifact that holds no digest fails the job" "$out_it" "EXIT=1"
chk "D-IT6 both tests take that reference" \
  "$(gate '."image-test"."Image smoke test".ref')|$(gate '."image-test"."Image test suite".ref')" \
  "\${{ steps.image.outputs.ref }}|\${{ steps.image.outputs.ref }}"
chk "D-IT6 the harness runs when the repository has it; the suite also after a red harness" \
  "$(gate '."image-test"."Image smoke test".if')|$(gate '."image-test"."Image test suite".if')" \
  "\${{ hashFiles('tests/image-smoke.sh') != '' }}|\${{ !cancelled() && steps.image.outcome == 'success' && hashFiles('tests/image-test.sh') != '' }}"
chk_has "D-IT6 the harness is run through sh" "$(gate '."image-test"."Image smoke test".run')" 'sh tests/image-smoke.sh "$IMAGE_REF"'
chk_has "D-IT6 the suite is executed directly" "$(gate '."image-test"."Image test suite".run')" './tests/image-test.sh "$IMAGE_REF"'

# ── verify-publish: every registry written serves this run's digest ──────────
# Stub curl: a token request (-o) gets a token, unless its URL matches
# DENY_TOKEN, which fails as GHCR's 403 does; a manifest HEAD (-I) answers
# SERVE_<site> as its digest once the site has been asked SERVE_<site>_FROM
# times (default 1), else fails as a 404 does. Sites: ghcr, hub, dash, dashm.
VBIN="$WORK/vbin"
mkdir -p "$VBIN"
export VCURL_LOG="$WORK/vcurl.log"
cat >"$VBIN/curl" <<'SH'
#!/bin/sh
out="" url=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    -o) out=$2; shift ;;
    http*) url=$1 ;;
  esac
  shift
done
if [ -n "$out" ]; then
  case "$url" in ${DENY_TOKEN:-}) exit 22 ;; esac
  printf '{"token":"t"}\n' >"$out"
  exit 0
fi
case "$url" in
  */dashboard/manifests/*) site=dash ;;
  */dashboard-messages/manifests/*) site=dashm ;;
  https://registry-1.docker.io/*) site=hub ;;
  *) site=ghcr ;;
esac
printf '%s\n' "$site" >>"$VCURL_LOG"
eval "want=\${SERVE_$site:-} from=\${SERVE_${site}_FROM:-1}"
if [ -n "$want" ] && [ "$(grep -cx "$site" "$VCURL_LOG")" -ge "$from" ]; then
  printf 'HTTP/2 200\r\ndocker-content-digest: %s\r\n\r\n' "$want"
  exit 0
fi
exit 22
SH
printf '#!/bin/sh\nexit 0\n' >"$VBIN/sleep"
chmod 755 "$VBIN/curl" "$VBIN/sleep"
D_IDX="sha256:$(printf '1%.0s' $(seq 64))" D_DASH="sha256:$(printf '2%.0s' $(seq 64))"
vp_image() { # env-prefixed: runs the step; prints its output, EXIT=n on failure
  : >"$VCURL_LOG"
  (PATH="$VBIN:$PATH" CI_TOOLS="$ROOT/scripts" RUNNER_TEMP="$WORK" REGISTRY=ghcr.io IMAGE_NAME=owner/app \
    VERSION=v1.3.0 DIGEST="$D_IDX" bash "$WORK/vpimage.sh" 2>&1) || echo "EXIT=$?"
}
ONE_DASH="[{\"package\":\"dashboard\",\"digest\":\"$D_DASH\"}]"
chk "D-X0 the step reads the dashboards finalize published" \
  "$(sed -n 's/^DASHBOARDS=//p' "$WORK/vpimage.sh.envmap")" '${{ needs.finalize.outputs.dashboards }}'
out_v=$(CHANNEL=stable REGISTRIES=ghcr,dockerhub DASHBOARDS="$ONE_DASH" SERVE_ghcr="$D_IDX" \
  SERVE_hub="$D_IDX" SERVE_hub_FROM=7 SERVE_dash="$D_DASH" vp_image)
chk "D-X1 a Docker Hub tag served on the seventh read passes" "$(printf '%s' "$out_v" | grep -c '^EXIT=' || true)" "0"
chk_has "D-X1 reported as a late answer" "$out_v" \
  "::notice::docker.io/owner/app:v1.3.0 was served on attempt 7, after 195s of waiting"
chk_has "D-X1 the dashboard at its own digest" "$out_v" "ok: ghcr.io/owner/app/dashboard:v1.3.0 -> $D_DASH"
out_v=$(CHANNEL=stable REGISTRIES=ghcr,dockerhub DASHBOARDS="" SERVE_ghcr="$D_DASH" SERVE_hub="$D_IDX" vp_image)
chk "D-X2 a tag at another digest fails" "$(printf '%s' "$out_v" | sed -n 's/^EXIT=//p')" "1"
chk_has "D-X2 naming what the registry served" "$out_v" \
  "::error::ghcr.io/owner/app:v1.3.0: expected $D_IDX, registry answered '$D_DASH'"
chk "D-X2 after the whole wait, and Docker Hub still read once" \
  "$(grep -cx ghcr "$VCURL_LOG")|$(grep -cx hub "$VCURL_LOG")" "14|1"
out_v=$(CHANNEL=dev REGISTRIES=ghcr,dockerhub DASHBOARDS="$ONE_DASH" SERVE_ghcr="$D_IDX" vp_image)
chk_has "D-X3 a dashboard never served fails as nothing" "$out_v" \
  "::error::ghcr.io/owner/app/dashboard:v1.3.0: expected $D_DASH, registry answered 'nothing'"
chk "D-X3 and a dev run never reads Docker Hub" "$(grep -cx hub "$VCURL_LOG" || true)" "0"
D_DASHM="sha256:$(printf '3%.0s' $(seq 64))"
TWO_DASH="[{\"package\":\"dashboard\",\"digest\":\"$D_DASH\"},{\"package\":\"dashboard-messages\",\"digest\":\"$D_DASHM\"}]"
out_v=$(CHANNEL=dev REGISTRIES=ghcr DASHBOARDS="$TWO_DASH" SERVE_ghcr="$D_IDX" SERVE_dash="$D_DASH" SERVE_dashm="$D_DASHM" vp_image)
chk "D-X4 two dashboards each read back at their own digest pass" "$(printf '%s' "$out_v" | grep -c '^EXIT=' || true)" "0"
chk_has "D-X4 the second as its own package" "$out_v" "ok: ghcr.io/owner/app/dashboard-messages:v1.3.0 -> $D_DASHM"
out_v=$(CHANNEL=dev REGISTRIES=ghcr DASHBOARDS="$TWO_DASH" SERVE_ghcr="$D_IDX" SERVE_dash="$D_DASH" SERVE_dashm="$D_DASH" vp_image)
chk "D-X5 a second dashboard at the first's digest fails" "$(printf '%s' "$out_v" | sed -n 's/^EXIT=//p')" "1"
chk_has "D-X5 naming it" "$out_v" "::error::ghcr.io/owner/app/dashboard-messages:v1.3.0: expected $D_DASHM, registry answered '$D_DASH'"
out_v=$(CHANNEL=dev REGISTRIES=ghcr DASHBOARDS="$TWO_DASH" SERVE_ghcr="$D_IDX" SERVE_dashm="$D_DASHM" \
  DENY_TOKEN='*repository:owner/app/dashboard:pull' vp_image)
chk "D-X6 a package GHCR gives no anonymous token for fails, the others still read" \
  "$(printf '%s' "$out_v" | sed -n 's/^EXIT=//p')|$(grep -cx dash "$VCURL_LOG" || true)|$(grep -cx dashm "$VCURL_LOG" || true)" "1|0|1"
chk_has "D-X6 saying what the owner does" "$out_v" \
  "::error::ghcr.io/owner/app/dashboard: no anonymous pull token. A package's first publish leaves it private until its owner makes it public. Then rerun this job."

# ── A version's claim: its git tag before any registry write under it ───────
# A release run replayed (scripts/workflow_replay.py): release.yaml's claim job,
# right after detect, then docker-release's finalize through its channel tags,
# in a fixture repository whose dev holds A then B. The fake
# GitHub keeps the tags in CL/refs (CL/refs/.refuse refuses every create, as
# GitHub does once a workflow-editing push lands past the run's commit, and
# CL/refs/.head is dev's head); the fake docker records each registry write.
# Both append to one event log, so order across them is visible.
CL="$WORK/claim"
mkdir -p "$CL/bin" "$CL/refs" "$CL/digests"
export CL_EVENTS="$CL/events" CL_REFS="$CL/refs" CL_REPO="$CL/repo"
sed -e "s|/tmp/digests|$CL/digests|g" -e "s|/tmp/manifest-meta.json|$CL/manifest-meta.json|g" "$WORKFLOW" >"$CL/docker-release.yaml"
grep -q "$CL/digests/\*" "$CL/docker-release.yaml" || fail "D-CL0 the channel-tag step no longer reads /tmp/digests"
git init -q -b dev "$CL_REPO"
git -C "$CL_REPO" -c commit.gpgsign=false commit -q --allow-empty -m "fix: merge A"
CL_A=$(git -C "$CL_REPO" rev-parse HEAD)
git -C "$CL_REPO" -c commit.gpgsign=false commit -q --allow-empty -m "chore: sync the shared workflows (B)"
CL_B=$(git -C "$CL_REPO" rev-parse HEAD)
echo "sha256:$(printf '1%.0s' $(seq 64))" >"$CL/digests/amd64"
cat >"$CL/bin/gh" <<'SH'
#!/usr/bin/env bash
printf 'gh %s\n' "$*" >>"$CL_EVENTS"
R=repos/owner/app
nf() { echo "gh: Not Found (HTTP 404)" >&2; exit 1; }
case "$*" in
  "api $R/git/ref/tags/"*" --jq .object.sha")
    t=${2#"$R"/git/ref/tags/}
    [ -f "$CL_REFS/$t" ] || nf
    cat "$CL_REFS/$t" ;;
  "api $R/git/refs -f ref=refs/tags/"*" -f sha="*)
    t=${4#ref=refs/tags/}
    if [ -f "$CL_REFS/.refuse" ]; then echo "gh: Reference update failed (HTTP 422)" >&2; exit 1; fi
    [ ! -f "$CL_REFS/$t" ] || { echo "gh: Reference already exists (HTTP 422)" >&2; exit 1; }
    printf '%s\n' "${6#sha=}" >"$CL_REFS/$t"
    git -C "$CL_REPO" tag "$t" "${6#sha=}"
    echo '{}' ;;
  "api $R/git/ref/heads/"*" --jq .object.sha") cat "$CL_REFS/.head" ;;
  "api $R/compare/"*"..."*" --jq .status")
    range=${2#"$R"/compare/} base=${range%...*} head=${range#*...}
    if git -C "$CL_REPO" merge-base --is-ancestor "$head" "$base"; then echo behind
    elif git -C "$CL_REPO" merge-base --is-ancestor "$base" "$head"; then echo ahead
    else echo diverged; fi ;;
  "api -X POST $R/statuses/"*)
    for a in "$@"; do
      case "$a" in context=*) printf '%s\n' "${a#context=}" >>"$CL_REFS/.statuses-${4##*/}" ;; esac
    done
    echo '{}' ;;
  # The unclaim job reads them through ghrest.py walk: one page, `-i` on its absolute URL.
  "api -i https://api.github.com/$R/commits/"*"/statuses?per_page=100&page=1")
    c=${3#https://api.github.com/"$R"/commits/}
    printf 'HTTP/2.0 200 OK\n\r\n'
    f="$CL_REFS/.statuses-${c%%/*}"
    [ -f "$f" ] || f=/dev/null
    jq -Rn '[inputs | {context: ., state: "success"}]' <"$f" ;;
  "api -X DELETE $R/git/refs/tags/"*)
    if [ -f "$CL_REFS/.refuse" ]; then echo "gh: Resource not accessible by integration (HTTP 403)" >&2; exit 1; fi
    t=${4#"$R"/git/refs/tags/}
    rm -f "$CL_REFS/$t"
    git -C "$CL_REPO" tag -d "$t" >/dev/null 2>&1 || true ;;
  *) printf 'stub: unexpected gh %s\n' "$*" >&2; exit 22 ;;
esac
SH
cat >"$CL/bin/docker" <<'SH'
#!/usr/bin/env bash
case "$1 ${2:-} ${3:-}" in
  "login "*) cat >/dev/null; exit 0 ;;
  "buildx imagetools create")
    shift 3
    meta="" tags=()
    while [ "$#" -gt 0 ]; do
      case "$1" in
        --metadata-file) meta=$2; shift 2 ;;
        -t) tags+=("$2"); shift 2 ;;
        *) shift ;;
      esac
    done
    printf 'write %s\n' "${tags[*]}" >>"$CL_EVENTS"
    if [ -f "$CL_REFS/.fail-write" ]; then echo "registry: 503 Service Unavailable" >&2; exit 1; fi
    printf '{"containerimage.descriptor":{"digest":"sha256:%s"}}\n' "$(printf '2%.0s' $(seq 64))" >"$meta" ;;
  *) printf 'stub: unexpected docker %s\n' "$*" >&2; exit 22 ;;
esac
SH
chmod 755 "$CL/bin/gh" "$CL/bin/docker"
python3 "$ROOT/scripts/gh_stub.py" "$CL/bin" --walks
cl_branch() { # <commit> <branch head> [channel]: dev's or main's head is <branch head>, the checkout at <commit>
  local branch=dev
  [ "${3:-dev}" = dev ] || branch=main
  printf '%s\n' "$2" >"$CL_REFS/.head"
  git -C "$CL_REPO" update-ref "refs/remotes/origin/$branch" "$2"
  git -C "$CL_REPO" checkout -q --detach "$1"
}
claim_at() { # <commit> <version tag> <branch head> [channel]: replays release.yaml's claim job at the commit, appending to CL/events and CL/replay.log; its outputs in CL/claim-out.json, rc echoed
  local rc=0 channel=${4:-dev} branch=dev
  [ "$channel" = dev ] || branch=main
  cl_branch "$1" "$3" "$channel"
  jq -n --arg sha "$1" --arg tag "$2" --arg channel "$channel" --arg branch "$branch" '{
    github: {repository: "owner/app", repository_owner: "owner", sha: $sha, ref: "refs/heads/\($branch)", ref_name: $branch,
      server_url: "https://gh", run_id: "7", actor: "probe", token: "t", event: {}},
    job: {workflow_repository: "cplieger/ci", workflow_sha: "0000000000000000000000000000000000000000"},
    needs: {detect: {result: "success", outputs: {release: "true", type: "docker", root_changed: "true", subpackages_to_publish: "[]",
      version: $tag, channel: $channel, lane_state: "{}"}}},
    inputs: {}, secrets: {}, matrix: {}}' >"$CL/claim-ctx.json"
  PATH="$CL/bin:$PATH" GITHUB_SHA="$1" GITHUB_REPOSITORY=owner/app GITHUB_REF_NAME="$branch" GITHUB_SERVER_URL=https://gh \
    GITHUB_RUN_ID=7 READBACK_SLEEP=0 python3 "$ROOT/scripts/workflow_replay.py" --workflow "$RELEASE_YAML" \
    --job claim --actions-root "$ROOT" --context "$CL/claim-ctx.json" --cwd "$CL_REPO" --out "$CL/claim-out.json" \
    >>"$CL/replay.log" 2>&1 || rc=$?
  echo "$rc"
}
claimed_out() { jq -r '.steps.claim.outputs.claimed // "absent"' "$CL/claim-out.json"; }
unclaim_at() { # <commit> <version tag>: replays release.yaml's unclaim job at the commit, appending to CL/events and CL/replay.log; rc echoed
  local rc=0
  jq -n --arg sha "$1" --arg tag "$2" '{
    github: {repository: "owner/app", repository_owner: "owner", sha: $sha, server_url: "https://gh", run_id: "7", actor: "probe", token: "t", event: {}},
    job: {workflow_repository: "cplieger/ci", workflow_sha: "0000000000000000000000000000000000000000"},
    needs: {detect: {result: "success", outputs: {version: $tag}}},
    inputs: {}, secrets: {}, matrix: {}}' >"$CL/unclaim-ctx.json"
  PATH="$CL/bin:$PATH" GITHUB_SHA="$1" GITHUB_REPOSITORY=owner/app GITHUB_SERVER_URL=https://gh GITHUB_RUN_ID=7 \
    READBACK_SLEEP=0 python3 "$ROOT/scripts/workflow_replay.py" --workflow "$RELEASE_YAML" --job unclaim --actions-root "$ROOT" \
    --context "$CL/unclaim-ctx.json" --cwd "$CL_REPO" --out "$CL/unclaim-out.json" >>"$CL/replay.log" 2>&1 || rc=$?
  echo "$rc"
}
unclaim_rc() { cat "$CL/unclaim-rc"; }
release_at() { # <commit> <version tag> <branch head at the claim> [channel] [branch head at finalize]: one release run, the claim job then, on a claim, finalize (CL_BUILD_FAIL=true: the build failed, so finalize never ran), then unclaim (its rc in CL/unclaim-rc); rc echoed
  local rc
  : >"$CL_EVENTS"
  : >"$CL/replay.log"
  rm -f "$CL/claim-out.json" "$CL/out.json" "$CL/unclaim-rc"
  rc=$(claim_at "$1" "$2" "$3" "${4:-dev}")
  if [ "$rc" = 0 ] && [ "$(claimed_out)" = true ]; then
    if [ "${CL_BUILD_FAIL:-}" = true ]; then
      rc=1
    else
      rc=$(finalize_at "$1" "$2" "${5:-$3}" "${4:-dev}")
    fi
  fi
  unclaim_at "$1" "$2" >"$CL/unclaim-rc"
  echo "$rc"
}
finalize_at() { # <commit> <version tag> <branch head> [channel]: replays finalize at the commit (CL_GATE_SKIP=true: the rebuild gate skipped it), appending to CL/events and CL/replay.log; the result in CL/out.json, rc echoed
  local rc=0 channel=${4:-dev} branch=dev
  [ "$channel" = dev ] || branch=main
  cl_branch "$1" "$3" "$channel"
  jq -n --arg sha "$1" --arg tag "$2" --arg channel "$channel" --arg branch "$branch" --arg skip "${CL_GATE_SKIP:-}" '{
    github: {repository: "owner/app", repository_owner: "owner", sha: $sha, ref: "refs/heads/\($branch)", ref_name: $branch,
      server_url: "https://gh", run_id: "7", actor: "probe", token: "t", event: {}},
    job: {workflow_repository: "cplieger/ci", workflow_sha: "0000000000000000000000000000000000000000"},
    inputs: {channel: $channel, "image-name": "app", registries: "ghcr", "exclude-re": "", subpackages: "[]", binaries: "",
      version: ($tag | sub("-dev\\..*"; ""))},
    needs: {
      prepare: {result: "success", outputs: {publish: "true", tag: $tag, version: ($tag | sub("-dev\\..*"; "")),
        tags: (if $channel == "dev" then "ghcr.io/owner/app:\($tag)\nghcr.io/owner/app:dev\nghcr.io/owner/app:sha-\($sha)"
          else "ghcr.io/owner/app:\($tag)\nghcr.io/owner/app:latest" end),
        promote_digest: "", promote_source: "", "runner-images": ""}},
      "rebuild-gate": (if $skip == "true" then {result: "success", outputs: {skip: "true"}} else {result: "skipped", outputs: {}} end),
      build: {result: "success"}, "image-test": {result: "success"},
      "runner-publish": {result: "skipped"}},
    secrets: {}, matrix: {}}' >"$CL/ctx.json"
  PATH="$CL/bin:$PATH" GITHUB_SHA="$1" GITHUB_REPOSITORY=owner/app GITHUB_REF_NAME="$branch" GITHUB_SERVER_URL=https://gh \
    GITHUB_RUN_ID=7 READBACK_SLEEP=0 python3 "$ROOT/scripts/workflow_replay.py" --workflow "$CL/docker-release.yaml" \
    --job finalize --actions-root "$ROOT" --context "$CL/ctx.json" --cwd "$CL_REPO" --out "$CL/out.json" \
    --skip "Download digests" --skip "Set up Docker Buildx" --skip "Install Cosign" \
    --stop-before "Publish the runner images' channel tags on GHCR" >>"$CL/replay.log" 2>&1 || rc=$?
  echo "$rc"
}
writes_of() { grep -c "^write .*ghcr.io/owner/app:$1\( \|$\)" "$CL_EVENTS" || true; }
line_of() { grep -n -m1 "$1" "$CL_EVENTS" | cut -d: -f1; }
claim_order() { # <tag> <commit> -> "claim<write" when the tag's create precedes the first registry write
  local c w
  c=$(line_of "^gh api repos/owner/app/git/refs -f ref=refs/tags/$1 -f sha=$2\$")
  w=$(line_of '^write ')
  if [ -n "$c" ] && [ -n "$w" ] && [ "$c" -lt "$w" ]; then echo "claim<write"; else echo "create line '${c}', first write line '${w}'"; fi
}
claimed_unmarked() { # <tag> <commit>: a claim at the commit that nothing was written under
  printf '%s\n' "$2" >"$CL_REFS/$1"
  git -C "$CL_REPO" tag -f "$1" "$2" >/dev/null
}
tagged() { # <tag> <commit>: the version as an earlier run left it, tagged at the commit and written under
  claimed_unmarked "$1" "$2"
  printf 'release/claim/%s\n' "$1" >>"$CL_REFS/.statuses-$2"
}
marked() { # <tag> <commit> -> 1 when the commit carries the tag's release/claim status, else 0
  if grep -qsxF "release/claim/$1" "$CL_REFS/.statuses-$2"; then echo 1; else echo 0; fi
}
deletes_of() { grep -c "^gh api -X DELETE repos/owner/app/git/refs/tags/$1\$" "$CL_EVENTS" || true; }
receipt_on() { grep -c "^gh api -X POST repos/owner/app/statuses/$1 -f state=success -f context=release/tag/$2 " "$CL_EVENTS" || true; }
statuses_posted() { grep '^gh api -X POST repos/owner/app/statuses/' "$CL_EVENTS" | grep -vc 'context=release/claim/' || true; }
# knell's sequence: B lands (a workflow-editing sync) while A's run is queued
# behind nothing, so A's create is refused; A publishes nothing under the
# version and records where it went, and B's run then claims and publishes it.
touch "$CL_REFS/.refuse"
rc=$(release_at "$CL_A" v1.3.0-dev.1 "$CL_B")
rm "$CL_REFS/.refuse"
chk "D-CL1 a run whose claim is refused after dev moved hands off green" "$rc" "0"
chk "D-CL1 and writes no image under the version" "$(writes_of v1.3.0-dev.1)|$(grep -c '^write ' "$CL_EVENTS" || true)" "0|0"
chk "D-CL1 with no receipt, and a handoff record on its commit naming dev's new head" \
  "$(receipt_on "$CL_A" v1.3.0-dev.1)|$(grep -c "^gh api -X POST repos/owner/app/statuses/$CL_A -f state=success -f context=release/handoff/v1.3.0-dev.1 -f description=.*$CL_B" "$CL_EVENTS" || true)" "0|1"
chk "D-CL1 its claim output says so" "$(claimed_out)" "false"
rc=$(release_at "$CL_B" v1.3.0-dev.1 "$CL_B")
chk "D-CL1 the run on the new head then claims the version at its commit and publishes it, its proof left to dev-receipt" \
  "$rc|$(cat "$CL_REFS/v1.3.0-dev.1")|$(claim_order v1.3.0-dev.1 "$CL_B")|$(writes_of v1.3.0-dev.1)|$(receipt_on "$CL_B" v1.3.0-dev.1)" \
  "0|$CL_B|claim<write|1|0"
rm -f "$CL_REFS/v1.3.0-dev.1"
git -C "$CL_REPO" tag -d v1.3.0-dev.1 >/dev/null 2>&1 || true
# Two queued dev runs on consecutive commits: A claims dev.1 before it writes,
# so B's run, admitted after A's, numbers the next version. The numbers guard
# kept behaviour (detect already numbers inside the queue); claim_order is the
# fix, and fails where the image is written before the tag.
# shellcheck source=SCRIPTDIR/release-tag.sh
. "$ROOT/scripts/release-tag.sh"
eval "$(sed -n '/^dev_version() {/,/^}/p' "$ROOT/actions/git-cliff-version/compute.sh")"
declare -F dev_version >/dev/null || fail "D-CL2 compute.sh has no dev_version to number with"
rc=$(release_at "$CL_A" "$(cd "$CL_REPO" && dev_version v1.3.0)" "$CL_B")
chk "D-CL2 the first queued run takes dev.1, claimed at A before its first write" \
  "$rc|$(cat "$CL_REFS/v1.3.0-dev.1" 2>/dev/null)|$(claim_order v1.3.0-dev.1 "$CL_A")|$(writes_of v1.3.0-dev.1)" \
  "0|$CL_A|claim<write|1"
b_ver=$(cd "$CL_REPO" && dev_version v1.3.0)
rc=$(release_at "$CL_B" "$b_ver" "$CL_B")
chk "D-CL2 the second takes dev.2, claimed at B before its first write" \
  "$b_ver|$rc|$(cat "$CL_REFS/v1.3.0-dev.2" 2>/dev/null)|$(claim_order v1.3.0-dev.2 "$CL_B")|$(writes_of v1.3.0-dev.1)|$(writes_of v1.3.0-dev.2)" \
  "v1.3.0-dev.2|0|$CL_B|claim<write|0|1"
# A different commit arriving with a version already published at A refuses,
# naming both commits, and writes nothing.
tagged v1.3.0-dev.1 "$CL_A"
rc=$(release_at "$CL_B" v1.3.0-dev.1 "$CL_B")
chk "D-CL3 a newer commit holding a version published at an older one is refused" "$rc|$(grep -c '^write ' "$CL_EVENTS" || true)" "1|0"
chk "D-CL3 and creates no tag" "$(grep -c '^gh api repos/owner/app/git/refs ' "$CL_EVENTS" || true)|$(cat "$CL_REFS/v1.3.0-dev.1")" "0|$CL_A"
chk_has "D-CL3 naming the commit that holds it" "$(grep '::error::' "$CL/replay.log")" "$CL_A"
chk_has "D-CL3 and the one this run built" "$(grep '::error::' "$CL/replay.log")" "$CL_B"
# The existing rerun guard: an older run rerun after its successor took the
# version refuses too.
tagged v1.3.0-dev.2 "$CL_B"
rc=$(release_at "$CL_A" v1.3.0-dev.2 "$CL_B")
chk "D-CL4 a rerun of an older run whose version names a newer commit is refused" \
  "$rc|$(grep -c '^write ' "$CL_EVENTS" || true)|$(cat "$CL_REFS/v1.3.0-dev.2")" "1|0|$CL_B"
# A rerun of the same commit, with no later dev tag on dev, reuses its tag and
# publishes again.
rm -f "$CL_REFS/v1.3.0-dev.2"
git -C "$CL_REPO" tag -d v1.3.0-dev.2 >/dev/null
tagged v1.3.0-dev.1 "$CL_A"
rc=$(release_at "$CL_A" v1.3.0-dev.1 "$CL_B")
chk "D-CL5 a rerun of the commit the version names publishes it again" \
  "$rc|$(writes_of v1.3.0-dev.1)|$(grep -c '^gh api repos/owner/app/git/refs ' "$CL_EVENTS" || true)" "0|1|0"
# A claim left unproven at A after B's run published dev.2, which ships A's
# changes: rerunning A's run would move :dev back to A's older build, so it
# publishes nothing and records dev.2 as the version carrying A.
tagged v1.3.0-dev.2 "$CL_B"
rc=$(release_at "$CL_A" v1.3.0-dev.1 "$CL_B")
chk "D-CL14 a rerun of an unproven claim a later dev tag supersedes ends green, writing no image and no :dev" \
  "$rc|$(grep -c '^write ' "$CL_EVENTS" || true)|$(claimed_out)" "0|0|false"
chk "D-CL14 recording on A the later version and its commit, and no receipt" \
  "$(grep -c "^gh api -X POST repos/owner/app/statuses/$CL_A -f state=success -f context=release/handoff/v1.3.0-dev.1 -f description=v1.3.0-dev.2 at $CL_B " "$CL_EVENTS" || true)|$(receipt_on "$CL_A" v1.3.0-dev.1)" "1|0"
# "Re-run failed jobs" reruns finalize alone, the claim job keeping its first
# claimed=true, so finalize's own check hands off too.
: >"$CL_EVENTS"
rc=$(finalize_at "$CL_A" v1.3.0-dev.1 "$CL_B")
chk "D-CL14 a finalize-only rerun under the later dev tag ends green, writing no image and no :dev" \
  "$rc|$(grep -c '^write ' "$CL_EVENTS" || true)|$(jq -r '.steps.claim.outputs.claimed // "absent"' "$CL/out.json")" "0|0|false"
chk "D-CL14 the finalize-only rerun records on A the later version, and neither marks the claim nor posts a receipt" \
  "$(grep -c "^gh api -X POST repos/owner/app/statuses/$CL_A -f state=success -f context=release/handoff/v1.3.0-dev.1 -f description=v1.3.0-dev.2 at $CL_B " "$CL_EVENTS" || true)|$(grep -c "context=release/claim/v1.3.0-dev.1 " "$CL_EVENTS" || true)|$(receipt_on "$CL_A" v1.3.0-dev.1)" "1|0|0"
# The same supersession with the version untagged: a rerun of an older run
# that failed before its claim numbers past B's tag (compute.sh counts every
# dev tag), and a claim at A would rank A's older tree above B's.
rc=$(release_at "$CL_A" v1.3.0-dev.3 "$CL_B")
chk "D-CL17 an older run under a later dev tag, its version untagged, ends green creating no tag and writing no image" \
  "$rc|$(grep -c '^gh api repos/owner/app/git/refs ' "$CL_EVENTS" || true)|$(grep -c '^write ' "$CL_EVENTS" || true)|$([ -f "$CL_REFS/v1.3.0-dev.3" ] && echo tagged)|$(claimed_out)" "0|0|0||false"
chk "D-CL17 recording on A the later version and its commit, and no receipt" \
  "$(grep -c "^gh api -X POST repos/owner/app/statuses/$CL_A -f state=success -f context=release/handoff/v1.3.0-dev.3 -f description=v1.3.0-dev.2 at $CL_B " "$CL_EVENTS" || true)|$(receipt_on "$CL_A" v1.3.0-dev.3)" "1|0"
rm -f "$CL_REFS/v1.3.0-dev.2"
git -C "$CL_REPO" tag -d v1.3.0-dev.2 >/dev/null
# A failure after the first write keeps the claim: the verify step marked it,
# so the tag stays at the commit, unproven (no receipt), and the commit's next
# attempt republishes it (compute.sh).
rm -f "$CL_REFS/v1.3.0-dev.1" "$CL_REFS/v1.3.0-dev.2"
git -C "$CL_REPO" tag -d v1.3.0-dev.1 v1.3.0-dev.2 >/dev/null 2>&1 || true
touch "$CL_REFS/.fail-write"
rc=$(release_at "$CL_A" v1.3.0-dev.1 "$CL_A")
rm "$CL_REFS/.fail-write"
chk "D-CL10 a dev run whose registry write fails after its claim fails, keeping the tag at its commit unproven" \
  "$rc|$(cat "$CL_REFS/v1.3.0-dev.1" 2>/dev/null)|$(statuses_posted)|$(grep -c -- '-X DELETE' "$CL_EVENTS" || true)" "1|$CL_A|0|0"
chk "D-CL10 marked before that write, so the run's end keeps it" "$(marked v1.3.0-dev.1 "$CL_A")|$(unclaim_rc)" "1|0"
rc=$(release_at "$CL_A" v1.3.0-dev.1 "$CL_A")
chk "D-CL10 and the commit's next attempt reuses the claim and publishes" \
  "$rc|$(writes_of v1.3.0-dev.1)|$(grep -c '^gh api repos/owner/app/git/refs ' "$CL_EVENTS" || true)" "0|1|0"
# Stable: the same claim, whose proof is the Release (Create release, later).
rc=$(release_at "$CL_B" v1.3.0 "$CL_B" stable)
chk "D-CL11 a stable run claims its version at its commit before its first write, posting no status but the claim's mark" \
  "$rc|$(cat "$CL_REFS/v1.3.0" 2>/dev/null)|$(claim_order v1.3.0 "$CL_B")|$(writes_of v1.3.0)|$(statuses_posted)" "0|$CL_B|claim<write|1|0"
rc=$(release_at "$CL_A" v1.3.0 "$CL_B" stable)
chk "D-CL12 a stable run holding a version tagged at another commit is refused, writing nothing" \
  "$rc|$(grep -c '^write ' "$CL_EVENTS" || true)|$(grep -c '^gh api repos/owner/app/git/refs ' "$CL_EVENTS" || true)|$(cat "$CL_REFS/v1.3.0")" "1|0|0|$CL_B"
chk_has "D-CL12 naming both commits" "$(grep '::error::' "$CL/replay.log")" "Tag v1.3.0 exists at $CL_B, not $CL_A."
touch "$CL_REFS/.fail-write"
rc=$(release_at "$CL_B" v1.3.0 "$CL_B" stable)
rm "$CL_REFS/.fail-write"
chk "D-CL13 a stable rerun at the tagged commit whose write fails keeps the claim, marked, through the run's end" \
  "$rc|$(cat "$CL_REFS/v1.3.0")|$(grep -c -- '-X DELETE' "$CL_EVENTS" || true)|$(marked v1.3.0 "$CL_B")|$(unclaim_rc)" "1|$CL_B|0|1|0"
rc=$(release_at "$CL_B" v1.3.0 "$CL_B" stable)
chk "D-CL13 and the next one reuses it and publishes" \
  "$rc|$(writes_of v1.3.0)|$(grep -c '^gh api repos/owner/app/git/refs ' "$CL_EVENTS" || true)" "0|1|0"
# knell's stable sequence: a sync merges on main right after the promotion,
# so GitHub refuses the promotion run's tag create. That run writes no image
# tag under the version and records the head whose run releases it.
touch "$CL_REFS/.refuse"
rc=$(release_at "$CL_A" v1.4.0 "$CL_B" stable)
rm "$CL_REFS/.refuse"
chk "D-CL16 a stable claim refused after main moved hands off green, writing nothing" \
  "$rc|$(grep -c '^write ' "$CL_EVENTS" || true)|$(claimed_out)|$([ -f "$CL_REFS/v1.4.0" ] && echo tagged)" "0|0|false|"
chk "D-CL16 recording on the promotion the head whose run releases it" \
  "$(grep -c "^gh api -X POST repos/owner/app/statuses/$CL_A -f state=success -f context=release/handoff/v1.4.0 -f description=the run on $CL_B releases this commit's changes " "$CL_EVENTS" || true)" "1"
rc=$(release_at "$CL_B" v1.4.0 "$CL_B" stable)
chk "D-CL16 and that run claims the version at its own commit before its first write" \
  "$rc|$(cat "$CL_REFS/v1.4.0" 2>/dev/null)|$(claim_order v1.4.0 "$CL_B")" "0|$CL_B|claim<write"
# The sync race the claim job exists for: a promotion or dev merge A claims its
# version right after detect, a workflow-editing sync B lands while A builds,
# so GitHub refuses A's ref creates from then on. finalize only reads the
# claim, so A still publishes under its own version.
cl_race() { # <version tag> <channel>: A's claim job with A the head, then finalize after B landed; "claim rc|claimed|finalize rc"
  local c f
  : >"$CL_EVENTS"
  : >"$CL/replay.log"
  rm -f "$CL/claim-out.json" "$CL/out.json"
  c=$(claim_at "$CL_A" "$1" "$CL_A" "$2")
  touch "$CL_REFS/.refuse"
  f=$(finalize_at "$CL_A" "$1" "$CL_B" "$2")
  u=$(unclaim_at "$CL_A" "$1")
  rm "$CL_REFS/.refuse"
  echo "$c|$(claimed_out)|$f|$u"
}
for race in "stable v1.5.0" "dev v1.5.0-dev.1"; do
  ch=${race% *} v=${race#* }
  what=promotion && [ "$ch" = stable ] || what="dev merge"
  chk "D-CL19 a $what claims $v at its own commit before the sync lands, and publishes it after" \
    "$(cl_race "$v" "$ch")|$(cat "$CL_REFS/$v" 2>/dev/null)|$(writes_of "$v")|$(deletes_of "$v")" "0|true|0|0|$CL_A|1|0"
  chk "D-CL19 the $what's run sends one ref create, the claim, and hands nothing off" \
    "$(grep -c '^gh api repos/owner/app/git/refs ' "$CL_EVENTS" || true)|$(grep -c 'context=release/handoff/' "$CL_EVENTS" || true)" "1|0"
  rc=$(release_at "$CL_B" "$v" "$CL_B" "$ch")
  chk "D-CL20 the sync's run at the $what's version is refused at its claim, before any build, and writes nothing" \
    "$rc|$(grep -c '^write ' "$CL_EVENTS" || true)|$(cat "$CL_REFS/$v")|$([ -f "$CL/out.json" ] && echo finalized)" "1|0|$CL_A|"
  chk_has "D-CL20 naming the $what's commit" "$(grep '::error::' "$CL/replay.log")" "Tag $v exists at $CL_A, not $CL_B."
  rm -f "$CL_REFS/$v"
  git -C "$CL_REPO" tag -d "$v" >/dev/null
done
# When the sync lands before the claim job's create, the claim is refused: the
# run records the head that releases it, creates no tag and never reaches the
# image job (release-needed is the claim's claimed output, D-CL23).
touch "$CL_REFS/.refuse"
rc=$(release_at "$CL_A" v1.6.0 "$CL_B" stable)
rm "$CL_REFS/.refuse"
chk "D-CL21 a refused early claim hands off green, creating no tag and running no publish" \
  "$rc|$(claimed_out)|$([ -f "$CL_REFS/v1.6.0" ] && echo tagged)|$([ -f "$CL/out.json" ] && echo finalized)|$(grep -c '^write ' "$CL_EVENTS" || true)" "0|false|||0"
chk "D-CL21 and its end deletes nothing" "$(unclaim_rc)|$(deletes_of v1.6.0)" "0|0"
chk "D-CL21 recording the handoff on its commit" \
  "$(grep -c "^gh api -X POST repos/owner/app/statuses/$CL_A -f state=success -f context=release/handoff/v1.6.0 -f description=the run on $CL_B releases this commit's changes " "$CL_EVENTS" || true)" "1"
# A rebuild the gate skips publishes nothing, so the run's end deletes its
# claim rather than leave it unproven to stop the next stable run, whether
# this attempt created the tag or reused one an earlier attempt left unmarked.
rc=$(CL_GATE_SKIP=true release_at "$CL_A" v1.7.0 "$CL_A" stable)
chk "D-CL22 a skipped rebuild claims, writes and marks nothing, and its end deletes the claim" \
  "$rc|$(unclaim_rc)|$(grep -c '^gh api repos/owner/app/git/refs ' "$CL_EVENTS" || true)|$(grep -c '^write ' "$CL_EVENTS" || true)|$(marked v1.7.0 "$CL_A")|$([ -f "$CL_REFS/v1.7.0" ] && echo tagged)|$(deletes_of v1.7.0)" \
  "0|0|1|0|0||1"
claimed_unmarked v1.7.0 "$CL_A"
rc=$(CL_GATE_SKIP=true release_at "$CL_A" v1.7.0 "$CL_A" stable)
chk "D-CL22 a rerun that reuses an earlier attempt's unmarked tag and skips again deletes it too" \
  "$rc|$(unclaim_rc)|$(grep -c '^gh api repos/owner/app/git/refs ' "$CL_EVENTS" || true)|$([ -f "$CL_REFS/v1.7.0" ] && echo tagged)|$(deletes_of v1.7.0)" \
  "0|0|0||1"
# A build, image test or gate that fails after the claim ends the run before
# its first write: its end deletes the claim, so the next commit's run takes
# the version instead of stopping at an unproven tag (release-state.sh
# receipts).
for case in "stable v1.8.0" "dev v1.9.0-dev.1"; do
  ch=${case% *} v=${case#* }
  rc=$(CL_BUILD_FAIL=true release_at "$CL_A" "$v" "$CL_A" "$ch")
  chk "D-CL24 a $ch run whose build fails after its claim writes nothing, and its end deletes the claim" \
    "$rc|$(unclaim_rc)|$([ -f "$CL_REFS/$v" ] && echo tagged)|$(grep -c '^write ' "$CL_EVENTS" || true)|$(deletes_of "$v")" "1|0||0|1"
  rc=$(release_at "$CL_B" "$v" "$CL_B" "$ch")
  chk "D-CL24 the next $ch commit's run then claims $v at its own commit and publishes it" \
    "$rc|$(cat "$CL_REFS/$v" 2>/dev/null)|$(claim_order "$v" "$CL_B")|$(writes_of "$v")|$(unclaim_rc)|$(deletes_of "$v")" "0|$CL_B|claim<write|1|0|0"
  rm -f "$CL_REFS/$v"
  git -C "$CL_REPO" tag -d "$v" >/dev/null
done
# When GitHub refuses the delete, the run's end fails red, naming the tag to
# delete by hand.
rc=$(claim_at "$CL_A" v1.10.0 "$CL_A" stable)
touch "$CL_REFS/.refuse"
u=$(unclaim_at "$CL_A" v1.10.0)
rm "$CL_REFS/.refuse"
chk "D-CL25 an unused claim whose delete GitHub refuses stays, and the run's end fails" \
  "$rc|$u|$(cat "$CL_REFS/v1.10.0")" "0|1|$CL_A"
chk_has "D-CL25 naming the manual delete" "$(grep '::error::' "$CL/replay.log")" "Delete refs/tags/v1.10.0 by hand"
rm -f "$CL_REFS/v1.10.0"
git -C "$CL_REPO" tag -d v1.10.0 >/dev/null
chk "D-CL23 the claim job runs right after detect, with the ref and status scopes alone" \
  "$(jq -c '[.needs, .permissions]' "$WORK/claim-job.json")" '["detect",{"contents":"write","statuses":"write"}]'
chk "D-CL23 and only claims, passing on the claim alone" \
  "$(jq -c '[.steps, (.outputs | keys)]' "$WORK/claim-job.json")" '[["Checkout","Check out the ci source","Setup Python","Claim the version"],["claimed"]]'
chk "D-CL23 the image job publishes only on its claim, and passes it nothing else" \
  "$(jq -r '."release-needed"' "$WORK/docker-with.json")|$(jq -r 'keys | map(select(test("claim"))) | join(",")' "$WORK/docker-with.json")" \
  "\${{ needs.claim.outputs.claimed == 'true' && 'true' || 'false' }}|"
chk "D-CL23 the unclaim job follows every writer under the claim, whatever their result, with the ref scope and a statuses read" \
  "$(jq -c '[.needs, .permissions, .if]' "$WORK/unclaim-job.json")" \
  '[["detect","claim","docker","ts","subpackage"],{"contents":"write","statuses":"read"},"${{ always() && needs.claim.result != '"'"'skipped'"'"' }}"]'
python3 - "$WORKFLOW" >"$CL/structure.txt" <<'PY'
import sys, yaml
jobs = yaml.safe_load(open(sys.argv[1]))["jobs"]
fin = jobs["finalize"]["steps"]
names = [s.get("name") for s in fin]
at = next((i for i, s in enumerate(fin) if s.get("id") == "claim"), None)
if at is None:
    print("no claim step")
    sys.exit()
later = [s.get("name") for s in fin[at + 1:] if "env.PUBLISH" in str(s.get("if", ""))]
print("|".join([
    names[at + 1],
    ",".join(later),
    jobs["finalize"]["outputs"].get("claimed", ""),
    str("needs.finalize.outputs.claimed == 'true'" in " ".join(str(jobs["verify-publish"]["if"]).split())),
]))
PY
chk "D-CL6 the claim is the step before the first registry write, and every later step reads it, not PUBLISH" \
  "$(cat "$CL/structure.txt")" "Publish channel tags on GHCR||\${{ steps.claim.outputs.claimed }}|True"
# A TS root's version is claimed by the same claim job before npm, which keeps
# every version it receives, and the ts job verifies it first.
python3 - "$RELEASE_YAML" "$CL" >"$CL/ts-claim.json" <<'PY'
import json, sys, yaml
jobs = yaml.safe_load(open(sys.argv[1]))["jobs"]
steps = jobs["ts"]["steps"]
names = [s.get("name") for s in steps]
claim = next((s for s in steps if s.get("id") == "claim"), None)
early = next((s for s in jobs["claim"]["steps"] if s.get("id") == "claim"), None)
open(f"{sys.argv[2]}/ts-claim.sh", "w").write(early["run"] if early else "echo 'no claim step'; exit 99\n")
open(f"{sys.argv[2]}/ts-verify.sh", "w").write(claim["run"] if claim else "echo 'no verify step'; exit 99\n")
pub = names.index("Publish to npm + JSR")
print(json.dumps({
    "before-publish": claim is not None and names.index(claim["name"]) < pub and "claim_held " in claim["run"],
    "early-if": " ".join(str((early or {}).get("if", "")).split()),
    "publish-if": " ".join(str(steps[pub].get("if", "")).split()),
    "handoff-readers": [s.get("name") for s in steps if "steps.handoff" in str(s.get("if", ""))],
}))
PY
ts_claim() { # <commit> <dev's head> [step file, default ts-claim.sh] -> rc|claimed, the step's output in CL/ts-claim.log
  local rc=0
  : >"$CL_EVENTS"
  : >"$CL/ts-out"
  printf '%s\n' "$2" >"$CL_REFS/.head"
  git -C "$CL_REPO" update-ref refs/remotes/origin/dev "$2"
  (cd "$CL_REPO" && PATH="$CL/bin:$PATH" GITHUB_OUTPUT="$CL/ts-out" CI_TOOLS="$ROOT/scripts" GITHUB_REPOSITORY=owner/app \
    GITHUB_SHA="$1" GITHUB_REF_NAME=dev GITHUB_SERVER_URL=https://gh GITHUB_RUN_ID=7 READBACK_SLEEP=0 VERSION=v1.4.0-dev.1 \
    CHANNEL=dev bash "$CL/${3:-ts-claim.sh}") >"$CL/ts-claim.log" 2>&1 || rc=$?
  echo "$rc|$(sed -n 's/^claimed=//p' "$CL/ts-out")"
}
chk "D-CL7 a ts run whose branch moved but whose create succeeds claims its version, its proof left to after the publish" \
  "$(ts_claim "$CL_A" "$CL_B")|$(cat "$CL_REFS/v1.4.0-dev.1" 2>/dev/null)|$(receipt_on "$CL_A" v1.4.0-dev.1)" "0|true|$CL_A|0"
rm -f "$CL_REFS/v1.4.0-dev.1"
touch "$CL_REFS/.refuse"
chk "D-CL8 one whose create is refused after the branch moved hands off, claiming nothing" \
  "$(ts_claim "$CL_A" "$CL_B")|$(receipt_on "$CL_A" v1.4.0-dev.1)|$(grep -c "statuses/$CL_A -f state=success -f context=release/handoff/v1.4.0-dev.1 " "$CL_EVENTS" || true)" \
  "0|false|0|1"
rm "$CL_REFS/.refuse"
tagged v1.4.0-dev.2 "$CL_B"
chk "D-CL18 a ts run under a later dev tag, its version untagged, creates no tag, recording the later version" \
  "$(ts_claim "$CL_A" "$CL_B")|$(grep -c '^gh api repos/owner/app/git/refs ' "$CL_EVENTS" || true)|$([ -f "$CL_REFS/v1.4.0-dev.1" ] && echo tagged)|$(grep -c "statuses/$CL_A -f state=success -f context=release/handoff/v1.4.0-dev.1 -f description=v1.4.0-dev.2 at $CL_B " "$CL_EVENTS" || true)" \
  "0|false|0||1"
tagged v1.4.0-dev.1 "$CL_A"
chk "D-CL15 a ts rerun of an unproven claim a later dev tag supersedes claims nothing, recording the later version" \
  "$(ts_claim "$CL_A" "$CL_B")|$(receipt_on "$CL_A" v1.4.0-dev.1)|$(grep -c "statuses/$CL_A -f state=success -f context=release/handoff/v1.4.0-dev.1 -f description=v1.4.0-dev.2 at $CL_B " "$CL_EVENTS" || true)" \
  "0|false|0|1"
chk "D-CL15 a ts-only rerun's verify under the later dev tag publishes nothing, recording the later version and marking nothing" \
  "$(ts_claim "$CL_A" "$CL_B" ts-verify.sh)|$(receipt_on "$CL_A" v1.4.0-dev.1)|$(grep -c "statuses/$CL_A -f state=success -f context=release/handoff/v1.4.0-dev.1 -f description=v1.4.0-dev.2 at $CL_B " "$CL_EVENTS" || true)|$(grep -c "context=release/claim/v1.4.0-dev.1 " "$CL_EVENTS" || true)" \
  "0|false|0|1|0"
rm -f "$CL_REFS/v1.4.0-dev.1" "$CL_REFS/v1.4.0-dev.2"
git -C "$CL_REPO" tag -d v1.4.0-dev.1 v1.4.0-dev.2 >/dev/null
chk "D-CL9 the claim's check precedes npm's publish, which runs only on a held claim" \
  "$(jq -r '[."before-publish", ."publish-if", (."handoff-readers" | join(","))] | join("|")' "$CL/ts-claim.json")" \
  "true|\${{ steps.claim.outputs.claimed == 'true' }}|"
chk "D-CL9 the claim job claims an image root and its subpackages, a TS root's own change, and no Go root" \
  "$(jq -r 'to_entries | map("\(.key)=\(.value)") | join(" ")' "$WORK/claim-gate.json")" \
  "docker/root=true docker/sub=true docker/none=false ts/root=true ts/sub=false ts/none=false go/root=false go/sub=false go/none=false"
chk "D-CL9 and its claim step runs whenever the job does" "$(jq -r '."early-if"' "$CL/ts-claim.json")" ""

echo "PASS ($PASS checks)"
