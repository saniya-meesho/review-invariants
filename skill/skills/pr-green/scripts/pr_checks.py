#!/usr/bin/env python3
"""pr-green: read every check on a PR, find out WHY each one failed, and print the fix plan.

  pr_checks.py <PR number or URL> [--repo OWNER/REPO] [--out DIR]
  pr_checks.py <PR number> --fixture DIR      # offline: read saved gh/jenkins/sonar output (for testing)

Read-only: this script never pushes, comments or edits labels (pr_act.py does that).
It writes report.json and report.md to ~/.cache/pr-green/<owner>__<repo>/pr-<N>/ and prints report.md.

Categories (one per problem found):
  fix-tests      unit/service tests fail in CI                       -> fix, verify locally (code step)
  fix-build      compile/build error in the PR's own files           -> fix, verify locally (code step)
  fix-coverage   Sonar gate: coverage on new code below the bar      -> write tests (auto if small, else ask)
  fix-dup        Sonar gate: duplication on new code                 -> de-duplicate within the PR's files
  fix-smell      Sonar: mechanical code smells (empty fn, unused var) -> fix
  fix-blitz      AI-Blitz file/doc rows                              -> fix files
  fix-cac        CAC: key missing from the schema                    -> add schema entries
  fix-ctxm       Context Maintainer drift                            -> /m-ctxm:fix-my-drift, LAST
  label          `automatic-cicd-paused` label is on the PR          -> remove it
  rerun          infra/flaky failure (Sonar upload 500, no queue id, flaky) -> /tt rerun ftr (once per commit)
  ask            needs the user's go-ahead first (big coverage gap)
  tell           the user must decide/fix (bugs, vulns, hotspots, semgrep, m-review, complexity, unknown)
  form           PR Validation form: user fills it, once everything else is green
"""
import argparse
import glob
import json
import math
import os
import re
import subprocess
import sys
import urllib.request
import base64

PAUSED_LABEL = "automatic-cicd-paused"
STUCK_MINUTES = 60                 # a check running longer than this is stuck
COVERAGE_AUTO_LIMIT = 150          # uncovered new lines we will cover without asking
RERUN_PHRASE = "/tt rerun ftr"
FAIL = {"failure", "error", "timed_out", "cancelled", "action_required", "startup_failure", "stale"}
PASS = {"success", "neutral", "skipped"}
PENDING = {"pending", "queued", "in_progress", "requested", "waiting", "expected"}
# Sonar rules that are safe, mechanical fixes. Everything else is reported, not auto-fixed.
MECHANICAL_SMELLS = {
    "S1186": "empty function: add a comment saying why it is empty",
    "S1481": "unused local variable",
    "S1172": "unused function parameter",
    "S1128": "unused import",
    "S1854": "useless assignment",
    "S1116": "empty statement",
    "S1192": "repeated string literal: extract a constant",
    "S125": "commented-out code",
    "S1135": "TODO left in code",
}
FIXTURE = None  # set by --fixture


# ---------------------------------------------------------------- helpers
def run(cmd, timeout=120, cwd=None):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd)
        return p.returncode, p.stdout, p.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, "", str(e)


def gh_json(args):
    code, out, _ = run(["gh"] + args)
    if code != 0 or not out.strip():
        return None
    try:
        return json.loads(out)
    except ValueError:  # --paginate: several JSON documents back to back
        docs, dec, i, text = [], json.JSONDecoder(), 0, out.strip()
        while i < len(text):
            d, i = dec.raw_decode(text, i)
            docs.append(d)
            while i < len(text) and text[i].isspace():
                i += 1
        return docs


def load(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def read_env_file(path):
    vals = {}
    try:
        with open(os.path.expanduser(path)) as fh:
            for line in fh:
                m = re.match(r"\s*(?:export\s+)?([A-Z_][A-Z0-9_]*)\s*=\s*(.*)$", line)
                if m:
                    vals[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    except OSError:
        pass
    return vals


# ---------------------------------------------------------------- GitHub
def checks_for(repo, sha):
    """Every check run (all attempts) and commit status for a commit, normalised."""
    if FIXTURE:
        runs = load(os.path.join(FIXTURE, "runs-%s.json" % sha)) or {}
        st = load(os.path.join(FIXTURE, "status-%s.json" % sha)) or {}
        pages = [runs]
    else:
        data = gh_json(["api", "--paginate", "repos/%s/commits/%s/check-runs?filter=all&per_page=100" % (repo, sha)])
        pages = data if isinstance(data, list) else [data] if data else []
        st = gh_json(["api", "repos/%s/commits/%s/status" % (repo, sha)]) or {}
    out = []
    for page in pages:
        for c in (page or {}).get("check_runs", []):
            o = c.get("output") or {}
            out.append({"name": c.get("name", ""), "source": "check",
                        "state": (c.get("conclusion") or c.get("status") or "").lower(),
                        "when": c.get("completed_at") or c.get("started_at") or "",
                        "text": "\n".join(x for x in (o.get("title"), o.get("summary"), o.get("text")) if x)[:8000],
                        "url": c.get("details_url") or c.get("html_url")})
    for s in st.get("statuses", []) if isinstance(st, dict) else []:
        out.append({"name": s.get("context", ""), "source": "status", "state": (s.get("state") or "").lower(),
                    "when": s.get("updated_at") or "", "text": s.get("description") or "", "url": s.get("target_url")})
    return out


def me():
    if FIXTURE:
        return os.environ.get("PR_GREEN_ME", "")
    code, out, _ = run(["gh", "api", "user", "-q", ".login"])
    return out.strip() if code == 0 else ""


def rerun_already_requested(pr, head_date):
    """True if someone already commented /tt rerun ftr after the head commit was pushed."""
    for c in pr.get("comments") or []:
        if RERUN_PHRASE in (c.get("body") or "") and (c.get("createdAt") or "") >= (head_date or ""):
            return True
    return False


# ---------------------------------------------------------------- Jenkins
def jenkins_auth():
    user = os.environ.get("JENKINS_USER")
    tok = os.environ.get("JENKINS_API_TOKEN") or os.environ.get("JENKINS_TOKEN")
    env = read_env_file("~/.cache/m-test/jenkins.env")  # same token as m-test:ai-blitz-jenkins-debug
    user = user or env.get("JENKINS_USER")
    tok = tok or env.get("JENKINS_API_TOKEN") or env.get("JENKINS_TOKEN")
    for p in ("~/.jenkins-token", "~/.config/stk-doctor/jenkins-token"):
        if not tok and os.path.exists(os.path.expanduser(p)):
            tok = open(os.path.expanduser(p)).read().strip()
    return (user, tok) if user and tok else None


def jenkins_log(build_url, out_dir):
    """consoleText of a Jenkins build, saved to out_dir. None if unreachable (VPN?) or no creds."""
    m = re.search(r"/job/[^/]+/job/PR-(\d+)/(\d+)", build_url or "")
    if not m:
        return None, "no Jenkins build URL"
    if FIXTURE:
        for d in (FIXTURE, os.path.dirname(FIXTURE.rstrip("/"))):
            p = os.path.join(d, "jenkins-%s-%s.log" % m.groups())
            if os.path.exists(p):
                return open(p, errors="replace").read(), ""
        return None, "no saved log"
    auth = jenkins_auth()
    if not auth:
        return None, "no Jenkins token (set up m-test's ~/.cache/m-test/jenkins.env)"
    url = build_url.split("/console")[0].rstrip("/") + "/consoleText"
    req = urllib.request.Request(url)
    req.add_header("Authorization", "Basic " + base64.b64encode(("%s:%s" % auth).encode()).decode())
    try:
        text = urllib.request.urlopen(req, timeout=60).read().decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001 - report any network/auth failure as "couldn't read"
        return None, "couldn't fetch Jenkins log (%s; on VPN?)" % str(e)[:80]
    with open(os.path.join(out_dir, "jenkins-%s-%s.log" % m.groups()), "w") as fh:
        fh.write(text)
    return text, ""


ANSI = re.compile(r"\x1b\[[0-9;]*m|\[[0-9;]*m")


def read_jenkins(text):
    """What a Jenkins PR build log says went wrong. Returns dict."""
    t = ANSI.sub("", text)
    r = {"finished": (re.findall(r"^Finished: (\w+)", t, re.M) or ["?"])[-1], "problems": [], "sonar": {}}
    m = re.search(r"-Dsonar\.projectKey=(\S+)", t)
    if m:
        r["sonar"]["project"] = m.group(1)
    m = re.search(r"(https?://[^\s/]*sonar[^\s/]*)/", t)
    if m:
        r["sonar"]["server"] = m.group(1)
    m = re.search(r"-Dsonar\.pullrequest\.key=(\d+)", t)
    if m:
        r["sonar"]["pr"] = m.group(1)
    # unit/service tests (Go, Java/Maven/Gradle, pytest, jest)
    fails = re.findall(r"--- FAIL: (\S+)", t)
    fails += re.findall(r"^\S*\s*FAIL\s+(\S+)\s+[\d.]+s", t, re.M)
    # Maven surefire summary: "[ERROR]   FooTest.bar:58 expected: <true> but was: <false>"
    block = re.search(r"\[ERROR\] (?:Failures|Errors):\s*\n(.*?)\n\S*\s*\[(?:INFO|ERROR)\] Tests run:", t, re.S)
    if block:
        fails += [x.strip() for x in re.findall(r"\[ERROR\]\s{2,}(\S+:\d+.*)$", block.group(1), re.M)]
    if not block:  # per-test lines: "[ERROR] com.x.FooTest.bar(String, ...)[2]  Time elapsed: 0.1 s  <<< FAILURE!"
        fails += ["%s.%s" % m for m in re.findall(r"\[ERROR\] (?:[\w$]+\.)*([\w$]+)\.(\w+)(?:\(.*?\))?(?:\[\d+\])?\s+Time elapsed.*<<< (?:FAILURE|ERROR)!", t)]
    fails += re.findall(r"^FAILED (\S+::\S+)", t, re.M)          # pytest
    fails += re.findall(r"\u25cf\s+(.+?) \u203a ", t)            # jest
    tests_failed = bool(fails) or bool(re.search(r"Tests run: \d+, Failures: [1-9]|Tests run: \d+, Failures: \d+, Errors: [1-9]|There are test failures", t))
    if tests_failed:
        r["problems"].append({"kind": "tests", "detail": sorted(set(fails))[:30]})
    # build / compile (needs real compiler output; Maven says BUILD FAILURE for test failures too)
    comp = re.findall(r"^\S*\s*(\S+\.(?:go|java|kt|ts|tsx|js):\d+:\d+: .+)$", t, re.M)  # needs a column: t.Log lines have none
    comp += re.findall(r"\[ERROR\] (/\S+\.(?:java|kt):\[\d+,\d+\] .+)", t)
    if comp or re.search(r"COMPILATION ERROR|cannot find symbol|Build did NOT complete successfully|compilation failed", t) or (
            re.search(r"BUILD FAILURE", t) and not tests_failed):
        r["problems"].append({"kind": "build", "detail": [ANSI.sub("", c)[:200] for c in comp[:20]]})
    # Sonar
    if re.search(r"Failed to upload report: Error 5\d\d", t):
        r["problems"].append({"kind": "sonar-infra", "detail": ["Sonar server error while uploading the report"]})
    elif re.search(r"SonarQube analysis '[^']+' failed|status is 'FAILED'", t):
        r["problems"].append({"kind": "sonar-infra", "detail": ["Sonar failed to process the analysis"]})
    elif re.search(r"Quality gate is 'ERROR'|Quality gate failed", t):
        r["problems"].append({"kind": "sonar-gate", "detail": []})
    # image scan
    if re.search(r"Trivy.*(?:CRITICAL|HIGH)[^\n]*[1-9]|Trivy scan failed", t, re.I):
        r["problems"].append({"kind": "trivy", "detail": []})
    return r


# ---------------------------------------------------------------- Sonar
def sonar_get(server, path):
    """GET a Sonar API path. Tries the SonarQube CLI's saved login, then $SONAR_TOKEN / ~/.config/pr-green/sonar.env."""
    if FIXTURE:
        return None
    code, out, _ = run(["sonar", "api", "get", path], timeout=60)
    if code == 0 and out.strip().startswith("{"):
        try:
            return json.loads(out)
        except ValueError:
            pass
    tok = os.environ.get("SONAR_TOKEN") or read_env_file("~/.config/pr-green/sonar.env").get("SONAR_TOKEN")
    if not tok or not server:
        return None
    req = urllib.request.Request(server.rstrip("/") + path)
    req.add_header("Authorization", "Basic " + base64.b64encode((tok + ":").encode()).decode())
    try:
        return json.loads(urllib.request.urlopen(req, timeout=60).read())
    except Exception:  # noqa: BLE001
        return None


def sonar_report(server, project, pr):
    q = "projectKey=%s&pullRequest=%s" % (project, pr)
    if FIXTURE:
        f = lambda k: load(os.path.join(os.path.dirname(FIXTURE.rstrip("/")), "sonar-%s-%s.json" % (k, pr)))  # noqa: E731
        gate, issues, files = f("gate"), f("issues"), f("files")
    else:
        gate = sonar_get(server, "/api/qualitygates/project_status?" + q)
        issues = sonar_get(server, "/api/issues/search?componentKeys=%s&pullRequest=%s&resolved=false&ps=200" % (project, pr))
        files = sonar_get(server, "/api/measures/component_tree?component=%s&pullRequest=%s&qualifiers=FIL"
                          "&metricKeys=new_coverage,new_uncovered_lines,new_lines_to_cover&ps=500" % (project, pr))
    if not gate:
        return None
    rows = []
    for c in (files or {}).get("components", []):
        m = {x["metric"]: (x.get("period") or {}).get("value", x.get("value")) for x in c.get("measures", [])}
        if float(m.get("new_lines_to_cover") or 0) > 0:
            rows.append({"path": c.get("path"), "uncovered": int(float(m.get("new_uncovered_lines") or 0)),
                         "to_cover": int(float(m.get("new_lines_to_cover") or 0))})
    rows.sort(key=lambda r: -r["uncovered"])
    iss = [{"rule": (i.get("rule") or "").split(":")[-1], "type": i.get("type"), "severity": i.get("severity"),
            "file": (i.get("component") or "").split(":", 1)[-1], "line": i.get("line"), "message": i.get("message")}
           for i in (issues or {}).get("issues", [])]
    return {"status": gate.get("projectStatus", {}).get("status"),
            "conditions": [c for c in gate.get("projectStatus", {}).get("conditions", []) if c.get("status") == "ERROR"],
            "files": rows, "issues": iss,
            "dashboard": "%s/dashboard?id=%s&pullRequest=%s" % (server, project, pr) if server else ""}


def sonar_items(s, changed):
    """Turn failed gate conditions + issues into plan items."""
    items = []
    for c in s["conditions"]:
        key, actual, thr = c.get("metricKey", ""), c.get("actualValue"), c.get("errorThreshold")
        label = "%s is %s (gate: %s %s)" % (key, actual, {"LT": ">=", "GT": "<="}.get(c.get("comparator"), "?"), thr)
        if key == "new_coverage":
            to_cover = sum(r["to_cover"] for r in s["files"])
            covered = to_cover - sum(r["uncovered"] for r in s["files"])
            need = max(0, math.ceil(float(thr) / 100 * to_cover) - covered) if to_cover else None
            files = ["%s (%d/%d uncovered)" % (r["path"], r["uncovered"], r["to_cover"]) for r in s["files"] if r["uncovered"]]
            cat = "fix-coverage" if need is not None and need <= COVERAGE_AUTO_LIMIT else "ask"
            items.append({"name": "Sonar coverage", "category": cat,
                          "reason": label + ("; about %d more new lines need tests" % need if need is not None else ""),
                          "detail": files[:15], "need_lines": need})
        elif key in ("new_duplicated_lines_density", "new_duplicated_lines", "new_duplicated_blocks"):
            items.append({"name": "Sonar duplication", "category": "fix-dup", "reason": label, "detail": []})
        elif key in ("new_code_smells", "new_maintainability_rating", "new_technical_debt", "new_sqale_debt_ratio"):
            items.append({"name": "Sonar maintainability", "category": "tell", "reason": label, "detail": []})
        else:  # bugs, vulnerabilities, hotspots, security/reliability ratings, anything new
            items.append({"name": "Sonar %s" % key, "category": "tell", "reason": label + " (needs your judgement)", "detail": []})
    gate_keys = {c.get("metricKey") for c in s["conditions"]}
    mech = [i for i in s["issues"] if i["type"] == "CODE_SMELL" and i["rule"] in MECHANICAL_SMELLS and i["file"] in changed]
    if mech:
        items.append({"name": "Sonar small smells", "category": "fix-smell",
                      "reason": "%d mechanical smell(s) in this PR's files" % len(mech),
                      "detail": ["%s:%s %s (%s)" % (i["file"], i["line"], MECHANICAL_SMELLS[i["rule"]], i["rule"]) for i in mech][:20]})
    other = [i for i in s["issues"] if i not in mech]
    serious = [i for i in other if i["type"] in ("BUG", "VULNERABILITY", "SECURITY_HOTSPOT")]
    if serious:
        items.append({"name": "Sonar bugs/vulnerabilities", "category": "tell",
                      "reason": "%d bug/vulnerability/hotspot issue(s): not auto-fixed" % len(serious),
                      "detail": ["%s:%s %s" % (i["file"], i["line"], i["message"]) for i in serious][:15]})
    smells = [i for i in other if i["type"] == "CODE_SMELL"]
    if smells and not (gate_keys & {"new_code_smells", "new_maintainability_rating"}):
        rules = {}
        for i in smells:
            rules[i["rule"]] = rules.get(i["rule"], 0) + 1
        items.append({"name": "Sonar other smells", "category": "info",
                      "reason": "%d other smell(s), not blocking the gate (%s); left for you" % (
                          len(smells), ", ".join("%s x%d" % kv for kv in sorted(rules.items(), key=lambda kv: -kv[1]))),
                      "detail": []})
    return items


def minutes_since(ts):
    import datetime as dt
    try:
        t = dt.datetime.strptime((ts or "").replace("Z", "+0000"), "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        return 0
    return (dt.datetime.now(dt.timezone.utc) - t).total_seconds() / 60


# ---------------------------------------------------------------- classification
def latest(attempts):
    return sorted(attempts, key=lambda a: a.get("when") or "")[-1]


def form_details(text):
    link = re.search(r"\((https://ready-to-review[^)\s]+)\)", text)
    missing = re.findall(r"^\s*-\s+(.+)$", text.split("Issues found", 1)[-1], re.M)
    return (link.group(1) if link else ""), [m.strip() for m in missing if "Fill out" not in m][:10]


def classify(by_name, labels, out_dir, changed):
    items, jenkins_urls = [], []
    for name, attempts in sorted(by_name.items()):
        last = latest(attempts)
        state, text, n = last["state"], last["text"] or "", name.lower()
        states = {a["state"] for a in attempts}
        if state in PENDING and PAUSED_LABEL not in labels and minutes_since(last["when"]) > STUCK_MINUTES:
            items.append({"name": name, "category": "rerun",
                          "reason": "stuck: running for %d min" % minutes_since(last["when"]), "detail": []})
            continue
        if state in PASS or state in PENDING:
            continue  # running checks are left alone; a paused PR is handled by the label step
        if n == "pr validation":
            link, missing = form_details(text)
            items.append({"name": name, "category": "form", "reason": "PR Validation form not complete",
                          "detail": missing, "link": link})
            continue
        if "context-maintainer" in n or "ctxm" in n:
            items.append({"name": name, "category": "fix-ctxm", "reason": "code changed since the last reconcile",
                          "detail": re.findall(r"`([^`]+\.\w+)`", text)[:10]})
            continue
        if "ai-blitz" in n:
            if re.search(r"(?i)scenario[s]? fail|assert|expected .* got|tests? failed", text):
                items.append({"name": name, "category": "fix-tests", "reason": "AI-Blitz scenarios fail", "detail": []})
            else:
                items.append({"name": name, "category": "fix-blitz", "reason": "AI-Blitz file/doc rows", "detail": [text[-300:]]})
            continue
        if re.search(r"\bcac\b|config-as-code", n):
            cat = "fix-cac" if re.search(r"(?i)schema|not (declared|defined)|unknown key|missing key", text) else "tell"
            items.append({"name": name, "category": cat, "reason": "CAC validation failed", "detail": [text[-300:]]})
            continue
        if "m-review" in n:
            items.append({"name": name, "category": "tell", "reason": "m-review comments not addressed", "detail": []})
            continue
        if "semgrep" in n or "trufflehog" in n or "secret" in n:
            items.append({"name": name, "category": "tell", "reason": "security scan found issues", "detail": [last["url"] or ""]})
            continue
        if "ftr-env-check" in n:
            if "Auto CICD disabled" in text or PAUSED_LABEL in text:
                continue  # handled by the label step
            if re.search(r"no queue id|TriggerJenkinsJobActivity", text):
                items.append({"name": name, "category": "rerun", "reason": "turbo-turtle couldn't start Jenkins (infra)", "detail": []})
                continue
            m = re.search(r"(https://jenkins[^\s)]+/job/PR-\d+/\d+/?)", text)
            if m:
                jenkins_urls.append(m.group(1))
                continue
        if n.startswith("[ftr]") or n.startswith("[stg]") or n.startswith("continuous-integration/jenkins"):
            if last["url"] and re.search(r"/PR-\d+/\d+", last["url"]):
                jenkins_urls.append(last["url"])
            continue
        if states & PASS and states & FAIL:
            items.append({"name": name, "category": "rerun", "reason": "flaky: passed and failed on this commit", "detail": []})
            continue
        items.append({"name": name, "category": "tell", "reason": "%s: %s" % (state, text.strip().splitlines()[0][:150] if text.strip() else "no details"),
                      "detail": [last["url"] or ""]})
    # One Jenkins build explains all [ftr]/[stg]/pr-merge statuses: read its log once.
    if jenkins_urls:
        url = sorted(set(u.split("/console")[0].rstrip("/") for u in jenkins_urls),
                     key=lambda u: int(re.search(r"/(\d+)$", u).group(1)) if re.search(r"/(\d+)$", u) else 0)[-1]
        text, why = jenkins_log(url, out_dir)
        if not text:
            items.append({"name": "Jenkins", "category": "tell", "reason": "build failed; " + why, "detail": [url]})
        else:
            j = read_jenkins(text)
            if not j["problems"]:
                items.append({"name": "Jenkins", "category": "tell",
                              "reason": "build %s; couldn't tell why from the log" % j["finished"], "detail": [url]})
            for p in j["problems"]:
                if p["kind"] == "tests":
                    items.append({"name": "Jenkins tests", "category": "fix-tests", "reason": "unit/service tests fail", "detail": p["detail"]})
                elif p["kind"] == "build":
                    items.append({"name": "Jenkins build", "category": "fix-build", "reason": "compile/build error", "detail": p["detail"]})
                elif p["kind"] == "sonar-infra":
                    items.append({"name": "Sonar", "category": "rerun", "reason": p["detail"][0] + " (infra, not your code)", "detail": [url]})
                elif p["kind"] == "trivy":
                    items.append({"name": "Trivy image scan", "category": "tell", "reason": "image has HIGH/CRITICAL CVEs", "detail": [url]})
                elif p["kind"] == "sonar-gate":
                    sj = j["sonar"]
                    s = sonar_report(sj.get("server"), sj.get("project"), sj.get("pr")) if sj.get("project") else None
                    if not s:
                        items.append({"name": "Sonar quality gate", "category": "tell",
                                      "reason": "gate failed; couldn't read Sonar (run `sonar auth login`)",
                                      "detail": ["%s/dashboard?id=%s&pullRequest=%s" % (sj.get("server"), sj.get("project"), sj.get("pr"))]})
                    else:
                        with open(os.path.join(out_dir, "sonar.json"), "w") as fh:
                            json.dump(s, fh, indent=1)
                        items += sonar_items(s, changed)
    return items


# ---------------------------------------------------------------- plan
CODE_STEPS = ("fix-tests", "fix-build", "fix-coverage", "fix-dup", "fix-smell")


def plan(items, labels, mine, rerun_done):
    cats = {}
    for it in items:
        cats.setdefault(it["category"], []).append(it)
    steps = []
    if not mine:
        steps.append(("report-only", "You didn't author this PR, so pr-green only reports. Nothing is pushed or commented."))
    code = [i for c in CODE_STEPS for i in cats.get(c, [])]
    for i in code:
        steps.append(("code", "%s: %s. Fix, run the tests locally (max 2 attempts, never weaken a test)." % (i["name"], i["reason"])))
    for i in cats.get("ask", []):
        steps.append(("ask", "%s: %s. Write the tests locally, show the summary, push only after the user says yes." % (i["name"], i["reason"])))
    for c in ("fix-blitz", "fix-cac"):
        for i in cats.get(c, []):
            steps.append(("files", "%s: %s. Fix and commit." % (i["name"], i["reason"])))
    will_commit = bool(code or cats.get("ask") or cats.get("fix-blitz") or cats.get("fix-cac"))
    if cats.get("fix-ctxm") or will_commit:
        steps.append(("ctxm", "Run /m-ctxm:fix-my-drift on the final HEAD. Nothing is committed after it."))
    if will_commit or cats.get("fix-ctxm"):
        steps.append(("push", "One push of everything above."))
    if PAUSED_LABEL in labels:
        steps.append(("label", "Remove the `%s` label so CI runs again." % PAUSED_LABEL))
    pushed = any(s[0] == "push" for s in steps)
    if cats.get("rerun"):
        names = ", ".join(i["name"] for i in cats["rerun"])
        if pushed or PAUSED_LABEL in labels:
            steps.append(("info", "%s will re-run on the push/label change; no /tt rerun needed." % names))
        elif rerun_done:
            steps.append(("tell", "%s still failing after a `/tt rerun ftr` on this commit: tell the user (likely infra; ask #devops)." % names))
        else:
            steps.append(("rerun", "Comment `/tt rerun ftr` for: %s." % names))
    for i in cats.get("tell", []):
        steps.append(("tell", "%s: %s" % (i["name"], i["reason"])))
    for i in cats.get("info", []):
        steps.append(("info", "%s: %s" % (i["name"], i["reason"])))
    for i in cats.get("form", []):
        others = [x for x in items if x["category"] not in ("form", "info")]
        when = "now (it's the only check left)" if not others else "once the other checks are green"
        steps.append(("form", "Ask the user to fill the PR Validation form %s. Missing: %s. Link: %s" % (
            when, "; ".join(i["detail"]) or "see the check", i.get("link") or "in the PR Validation check")))
    if not mine:  # someone else's PR: every action becomes a suggestion for its author
        steps = [steps[0]] + [("suggest" if k not in ("tell", "info", "form") else k,
                               ("Ask the author to: " + t) if k not in ("tell", "info", "form") else t)
                              for k, t in steps[1:]]
    return steps


# ---------------------------------------------------------------- main
def main():
    global FIXTURE
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pr")
    ap.add_argument("--repo")
    ap.add_argument("--out")
    ap.add_argument("--fixture")
    a = ap.parse_args()
    FIXTURE = a.fixture
    m = re.search(r"github\.com/([^/]+/[^/]+)/pull/(\d+)", a.pr)
    number = int(m.group(2) if m else a.pr)
    repo = a.repo or (m.group(1) if m else None)
    if not repo and not FIXTURE:
        url = run(["git", "remote", "get-url", "origin"])[1].strip()
        mm = re.search(r"github\.com[:/]+([^/]+/[^/]+?)(\.git)?$", url)
        repo = mm.group(1) if mm else None
    if not repo and not FIXTURE:
        sys.exit("Can't tell the repo: pass a PR URL or --repo OWNER/REPO.")
    if FIXTURE:
        pr = load(os.path.join(FIXTURE, "pr.json")) or {}
        commits = pr.get("commits") or []
        pr.setdefault("headRefOid", commits[-1]["oid"] if commits else "")
        pr.setdefault("author", {"login": os.environ.get("PR_GREEN_ME", "")})
        pr.setdefault("url", "(fixture)")
        changed = []
    else:
        pr = gh_json(["pr", "view", str(number), "--repo", repo, "--json",
                      "number,title,url,author,headRefName,headRefOid,baseRefName,labels,state,comments,commits"])
        if not pr:
            sys.exit("Couldn't read PR %s in %s (is gh logged in?)." % (number, repo))
        changed = (run(["gh", "pr", "diff", str(number), "--repo", repo, "--name-only"])[1] or "").split()
    labels = [l["name"] for l in pr.get("labels", [])]
    head = pr["headRefOid"]
    commits = pr.get("commits") or []
    head_date = (commits[-1].get("committedDate") if commits else "") or ""
    out = a.out or os.path.expanduser("~/.cache/pr-green/%s/pr-%d" % ((repo or "fixture").replace("/", "__"), number))
    os.makedirs(out, exist_ok=True)

    by_name = {}
    for r in checks_for(repo, head):
        by_name.setdefault(r["name"], []).append(r)
    items = classify(by_name, labels, out, set(changed))
    running = sorted(n for n, v in by_name.items() if latest(v)["state"] in PENDING
                     and minutes_since(latest(v)["when"]) <= STUCK_MINUTES)
    if running:
        items.append({"name": "Still running", "category": "info", "reason": ", ".join(running) +
                      ": not judged yet; wait for them (pr_wait.py)", "detail": []})
    if PAUSED_LABEL in labels:
        items.append({"name": "Jenkins/Sonar", "category": "info", "reason": "not run on this commit (CI paused by `%s`); "
                      "tests, build and coverage are unknown until CI runs" % PAUSED_LABEL, "detail": []})
    login = me()
    mine = bool(login) and login == (pr.get("author") or {}).get("login")
    rerun_done = rerun_already_requested(pr, head_date)
    steps = plan(items, labels, mine, rerun_done)

    watch = set()  # checks to see re-run before judging again (used by pr_wait.py)
    for n, v in by_name.items():
        if latest(v)["state"] not in PASS:
            watch.add("Jenkins" if re.search(r"^\[(ftr|stg)\]|^continuous-integration/jenkins", n) else n)
    report = {"repo": repo, "watch": sorted(watch), "pr": number, "title": pr.get("title"), "url": pr.get("url"), "head": head,
              "head_ref": pr.get("headRefName"), "author": (pr.get("author") or {}).get("login"), "me": login,
              "mine": mine, "labels": labels, "rerun_already_requested": rerun_done,
              "changed_files": changed, "items": items, "plan": steps}
    with open(os.path.join(out, "report.json"), "w") as fh:
        json.dump(report, fh, indent=2)
    L = ["# pr-green: #%d %s" % (number, pr.get("title") or ""), "",
         "%s · head `%s` · author %s%s · labels: %s" % (pr.get("url"), head[:10], report["author"] or "?",
                                                      " (you)" if mine else "", ", ".join(labels) or "none"), ""]
    if items:
        L += ["| Check | What | Why |", "|---|---|---|"]
        for i in items:
            L.append("| %s | %s | %s |" % (i["name"], i["category"], i["reason"].replace("|", "/")))
            for d in i.get("detail") or []:
                if d:
                    L.append("| | | · %s |" % str(d).replace("|", "/")[:180])
    elif PAUSED_LABEL in labels:
        L.append("No results to read: CI is paused by `%s`, so checks haven't run on this commit." % PAUSED_LABEL)
    elif any(a["state"] in PENDING for v in by_name.values() for a in v):
        L.append("Nothing failing yet; some checks are still running.")
    else:
        L.append("All checks green.")
    L += ["", "## Plan, in this order"]
    L += ["%d. [%s] %s" % (k, s[0], s[1]) for k, s in enumerate(steps, 1)] or ["Nothing to do."]
    with open(os.path.join(out, "report.md"), "w") as fh:
        fh.write("\n".join(L) + "\n")
    print("\n".join(L))
    print("\n(report: %s)" % os.path.join(out, "report.json"))


if __name__ == "__main__":
    main()
