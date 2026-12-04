#!/usr/bin/env python3
"""pr-green actions. Each one re-checks that the PR is yours before touching GitHub.

  pr_act.py push    <PR> [--repo R]   # git push the current branch (must be the PR's head branch)
  pr_act.py unlabel <PR> [--repo R]   # remove `automatic-cicd-paused`
  pr_act.py rerun   <PR> [--repo R]   # comment `/tt rerun ftr` (at most once per head commit)
  add --dry-run (or PR_GREEN_DRY_RUN=1) to print what would happen and change nothing.
"""
import argparse
import json
import os
import re
import subprocess
import sys

PAUSED_LABEL = "automatic-cicd-paused"
RERUN_PHRASE = "/tt rerun ftr"
LEDGER = os.path.expanduser("~/.cache/pr-green/reruns.json")


def run(cmd, timeout=180):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def gh_json(args):
    code, out, err = run(["gh"] + args)
    if code != 0:
        sys.exit("gh failed: " + err[:300])
    return json.loads(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["push", "unlabel", "rerun"])
    ap.add_argument("pr")
    ap.add_argument("--repo")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    dry = a.dry_run or os.environ.get("PR_GREEN_DRY_RUN") == "1"
    m = re.search(r"github\.com/([^/]+/[^/]+)/pull/(\d+)", a.pr)
    number = m.group(2) if m else a.pr
    repo = a.repo or (m.group(1) if m else None)
    base = ["--repo", repo] if repo else []
    pr = gh_json(["pr", "view", number] + base + ["--json", "author,headRefName,headRefOid,labels,comments,commits,state,url"])
    me = run(["gh", "api", "user", "-q", ".login"])[1]
    if not me or me != pr["author"]["login"]:
        sys.exit("Not your PR (author %s, you %s): pr-green only reports on it." % (pr["author"]["login"], me or "?"))
    if pr["state"] != "OPEN":
        sys.exit("PR is %s." % pr["state"])
    say = (lambda s: print("[dry-run] would " + s)) if dry else (lambda s: print(s))

    if a.action == "push":
        branch = run(["git", "rev-parse", "--abbrev-ref", "HEAD"])[1]
        if branch != pr["headRefName"]:
            sys.exit("Current branch is %s, PR branch is %s: not pushing." % (branch, pr["headRefName"]))
        if run(["git", "status", "--porcelain", "--untracked-files=no"])[1]:
            sys.exit("Uncommitted changes: commit or stash them first.")
        code, ahead, _ = run(["git", "rev-list", "--count", "origin/%s..HEAD" % branch])
        say("push %s commit(s) to %s" % (ahead or "?", branch))
        if not dry:
            code, out, err = run(["git", "push", "origin", "HEAD:%s" % branch])
            if code != 0:
                sys.exit("push failed (not forcing): " + err[-400:])
            print(err[-300:] or out)
    elif a.action == "unlabel":
        if PAUSED_LABEL not in [l["name"] for l in pr["labels"]]:
            print("label not on the PR")
            return
        say("remove label %s" % PAUSED_LABEL)
        if not dry:
            code, _, err = run(["gh", "pr", "edit", number] + base + ["--remove-label", PAUSED_LABEL])
            if code != 0:
                sys.exit("couldn't remove label: " + err[:300])
    elif a.action == "rerun":
        head = pr["headRefOid"]
        when = (pr.get("commits") or [{}])[-1].get("committedDate", "")
        if any(RERUN_PHRASE in (c.get("body") or "") and (c.get("createdAt") or "") >= when for c in pr.get("comments") or []):
            sys.exit("`%s` was already commented for this commit: not repeating. Tell the user instead." % RERUN_PHRASE)
        ledger = {}
        try:
            ledger = json.load(open(LEDGER))
        except (OSError, ValueError):
            pass
        key = "%s#%s@%s" % (repo or "", number, head)
        if key in ledger:
            sys.exit("Already re-ran this commit (%s): not repeating." % ledger[key])
        say("comment `%s` on %s" % (RERUN_PHRASE, pr["url"]))
        if not dry:
            code, _, err = run(["gh", "pr", "comment", number] + base + ["--body", RERUN_PHRASE])
            if code != 0:
                sys.exit("couldn't comment: " + err[:300])
            ledger[key] = run(["date", "-u", "+%Y-%m-%dT%H:%M:%SZ"])[1]
            os.makedirs(os.path.dirname(LEDGER), exist_ok=True)
            json.dump(ledger, open(LEDGER, "w"), indent=1)


if __name__ == "__main__":
    main()
