#!/usr/bin/env python3
"""Wait for a PR's CI to finish after pr-green acted (push / label removal / rerun comment).

  pr_wait.py <PR> [--repo R] --since <ISO time of the action> [--watch name,name] [--max-minutes 9]

Exit codes:
  0  CI finished: every check on the (current) head is done, and every watched check has a result
     newer than --since. Run pr_checks.py again.
  3  still running when --max-minutes ran out. Call again with the same --since (Bash calls are capped at 10 min).
  1  error (gh failed, PR closed).

--watch: checks that were red/paused before the action (from report.json). We wait until each of them has
re-run; otherwise a check that hasn't been re-queued yet would look "done".
"""
import argparse
import datetime as dt
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pr_checks as pc  # noqa: E402

POLL_SECONDS = 60
GRACE_MINUTES = 3        # CI may take a few minutes to even register after a label change or push
JENKINS_STATUS = re.compile(r"^\[(ftr|stg)\]|^continuous-integration/jenkins")


def now():
    return dt.datetime.now(dt.timezone.utc)


def parse(ts):
    try:
        return dt.datetime.strptime(ts.replace("Z", "+0000"), "%Y-%m-%dT%H:%M:%S%z")
    except (ValueError, AttributeError):
        return None


def snapshot(repo, number):
    pr = pc.gh_json(["pr", "view", str(number), "--repo", repo, "--json", "headRefOid,state,labels"])
    if not pr:
        return None, None, None
    by = {}
    for r in pc.checks_for(repo, pr["headRefOid"]):
        by.setdefault(r["name"], []).append(r)
    return pr, by, [l["name"] for l in pr.get("labels", [])]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pr")
    ap.add_argument("--repo")
    ap.add_argument("--since", required=True)
    ap.add_argument("--watch", default="")
    ap.add_argument("--max-minutes", type=float, default=9)
    a = ap.parse_args()
    m = re.search(r"github\.com/([^/]+/[^/]+)/pull/(\d+)", a.pr)
    number = int(m.group(2) if m else a.pr)
    repo = a.repo or (m.group(1) if m else None)
    if not repo:
        url = pc.run(["git", "remote", "get-url", "origin"])[1].strip()
        mm = re.search(r"github\.com[:/]+([^/]+/[^/]+?)(\.git)?$", url)
        repo = mm.group(1) if mm else None
    since = parse(a.since)
    if not repo or not since:
        sys.exit("need the repo and --since (e.g. --since %s)" % now().strftime("%Y-%m-%dT%H:%M:%SZ"))
    watch = [w.strip() for w in a.watch.split(",") if w.strip()]
    deadline = time.time() + a.max_minutes * 60
    while True:
        pr, by, labels = snapshot(repo, number)
        if pr is None:
            print("couldn't read the PR")
            return 1
        if pr["state"] != "OPEN":
            print("PR is %s" % pr["state"])
            return 1
        running = sorted(n for n, v in by.items() if pc.latest(v)["state"] in pc.PENDING
                         and pc.minutes_since(pc.latest(v)["when"]) <= pc.STUCK_MINUTES)  # stuck ones don't block
        stale = []
        for w in watch:
            if w == "Jenkins":  # pr_checks folds all Jenkins statuses into one item
                v = [x for n, xs in by.items() if JENKINS_STATUS.search(n) for x in xs]
            else:
                v = by.get(w, [])
            last = pc.latest(v) if v else None
            if not last or (parse(last["when"]) or since) <= since:
                stale.append(w)
        waited = (now() - since).total_seconds() / 60
        if pc.PAUSED_LABEL in labels:
            print("`%s` is back on the PR; CI won't run." % pc.PAUSED_LABEL)
            return 0
        if stale and not running and waited >= 20:
            stale = []  # a watched check that never re-queued in 20 min isn't coming; judge what we have
        if not running and not stale and waited >= GRACE_MINUTES:
            print("CI finished on %s after %d min." % (pr["headRefOid"][:10], waited))
            return 0
        if time.time() >= deadline:
            print("Still running after %d min: %s%s" % (waited, ", ".join(running) or "-",
                  ("; not re-run yet: " + ", ".join(stale)) if stale else ""))
            return 3
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
