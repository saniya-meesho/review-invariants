#!/usr/bin/env python3
"""Central store of review invariants (team background knowledge tied to code).

The store is a git repo (e.g. Meesho/review-invariants) cloned locally. One JSON file per
service repo:  <store>/invariants/<owner>__<repo>.json

    {"repo": "Meesho/catalog-file-search",
     "invariants": [
        {"id": "inv-3f2a1c",
         "paths": ["src/main/java/**/pricing/**"],
         "symbols": ["PriceValidator"],
         "rule": "Key price lookups on system catalog ID, never on seller Style Code.",
         "why": "Style codes are seller-entered and collide; caused non-deterministic price errors.",
         "source": "https://github.com/Meesho/catalog-file-search/pull/812#discussion_r1",
         "author": "saniya", "added": "2026-11-26"}]}

Where the store is: --store, else $REVIEW_BRIEF_STORE, else "store" in
~/.config/review-brief/config.json.

Commands:
  add    --repo OWNER/REPO --rule TEXT [--path GLOB ...] [--symbol NAME ...] [--why TEXT]
         [--source URL] [--author NAME] [--commit | --pr]
         --pr: on a fresh branch from the store's default branch, commit, push and open a PR
         (gh), then switch back. Use this to share a rule with the team.
  list   --repo OWNER/REPO
  match  --repo OWNER/REPO --files F1 F2 ... [--text-file PATCH]   (prints JSON)
"""
import argparse
import datetime as dt
import fnmatch
import hashlib
import json
import os
import subprocess
import sys

CONFIG = os.path.expanduser("~/.config/review-brief/config.json")


def store_dir(explicit=None):
    if explicit:
        return explicit
    if os.environ.get("REVIEW_BRIEF_STORE"):
        return os.environ["REVIEW_BRIEF_STORE"]
    if os.path.exists(CONFIG):
        try:
            with open(CONFIG) as fh:
                return json.load(fh).get("store")
        except (OSError, ValueError):
            return None
    return None


def repo_file(store, repo):
    return os.path.join(store, "invariants", repo.replace("/", "__") + ".json")


def load(store, repo):
    path = repo_file(store, repo)
    if not os.path.exists(path):
        return {"repo": repo, "invariants": []}
    with open(path) as fh:
        return json.load(fh)


def save(store, repo, data):
    path = repo_file(store, repo)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    return path


def glob_match(path, pattern):
    # fnmatch's '*' already crosses '/', so '**' behaves like '*'. Also allow a bare
    # directory prefix ("src/pricing/") to match everything under it.
    if pattern.endswith("/"):
        return path.startswith(pattern)
    return fnmatch.fnmatch(path, pattern) or fnmatch.fnmatch(path, pattern.replace("**/", ""))


def match(store, repo, files, text=""):
    """Return invariants whose path globs match a changed file or whose symbol appears in text."""
    if not store or not os.path.isdir(store):
        return None  # store not configured / not cloned
    hits = []
    for inv in load(store, repo).get("invariants", []):
        why = []
        for pat in inv.get("paths", []):
            matched = [f for f in files if glob_match(f, pat)]
            if matched:
                why.append("path " + pat + " -> " + ", ".join(matched[:3]))
        for sym in inv.get("symbols", []):
            if sym and sym in text:
                why.append("symbol " + sym)
        if why:
            hits.append(dict(inv, matched_by=why))
    return hits


def git_store(store, *a, check=True):
    p = subprocess.run(["git", "-C", store] + list(a), capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError("git " + " ".join(a) + ": " + (p.stderr or p.stdout).strip())
    return p.stdout.strip()


def add_with_pr(store, args, inv):
    """Branch from the store's default branch, save the rule, push, open a PR, switch back."""
    if git_store(store, "status", "--porcelain", "--untracked-files=no"):
        sys.exit("The invariant store has uncommitted changes; commit or stash them first.")
    prev = git_store(store, "rev-parse", "--abbrev-ref", "HEAD")
    git_store(store, "fetch", "-q", "origin")
    default = git_store(store, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False) or "origin/main"
    branch = "invariant/" + inv["id"]
    url = None
    try:
        git_store(store, "checkout", "-q", "-B", branch, default)
        data = load(store, args.repo)
        if any(i["id"] == inv["id"] for i in data["invariants"]):
            print("Already in %s: %s" % (default, inv["id"]))
            return
        data["invariants"].append(inv)
        path = save(store, args.repo, data)
        git_store(store, "add", os.path.relpath(path, store))
        git_store(store, "commit", "-q", "-m", "Add invariant %s for %s\n\n%s" % (inv["id"], args.repo, inv["rule"]))
        git_store(store, "push", "-q", "-u", "origin", branch)
        body = "Rule: %s\n\nWhy: %s\n\nApplies to: %s\n\nSource: %s" % (
            inv["rule"], inv["why"] or "-", ", ".join(inv["paths"] + inv["symbols"]), inv["source"] or "-")
        p = subprocess.run(["gh", "pr", "create", "--base", default.split("/", 1)[1], "--head", branch,
                            "--title", "Invariant for %s: %s" % (args.repo, inv["rule"][:60]), "--body", body],
                           cwd=store, capture_output=True, text=True)
        url = p.stdout.strip() if p.returncode == 0 else None
        if not url:
            print("Pushed branch %s but could not open the PR: %s" % (branch, (p.stderr or "").strip()))
    finally:
        git_store(store, "checkout", "-q", prev, check=False)
    print("Saved %s on branch %s%s" % (inv["id"], branch, ("; PR: " + url) if url else ""))


def cmd_add(args):
    store = store_dir(args.store)
    if not store:
        sys.exit("No invariant store configured. Clone the central repo and set "
                 "REVIEW_BRIEF_STORE or ~/.config/review-brief/config.json {\"store\": PATH}.")
    if not args.path and not args.symbol:
        sys.exit("Give at least one --path glob or --symbol so the rule is tied to code.")
    seed = args.repo + args.rule + ",".join(args.path or []) + ",".join(args.symbol or [])
    inv = {
        "id": "inv-" + hashlib.sha1(seed.encode()).hexdigest()[:6],
        "paths": args.path or [],
        "symbols": args.symbol or [],
        "rule": args.rule.strip(),
        "why": (args.why or "").strip(),
        "source": args.source or "",
        "author": args.author or os.environ.get("USER", ""),
        "added": dt.date.today().isoformat(),
    }
    if args.pr:
        add_with_pr(store, args, inv)
        return
    data = load(store, args.repo)
    if any(i["id"] == inv["id"] for i in data["invariants"]):
        print("Already saved: " + inv["id"])
        return
    data["invariants"].append(inv)
    path = save(store, args.repo, data)
    print("Saved " + inv["id"] + " to " + path)
    if args.commit:
        rel = os.path.relpath(path, store)
        subprocess.run(["git", "-C", store, "add", rel], check=True)
        subprocess.run(["git", "-C", store, "commit", "-m",
                        "Add invariant " + inv["id"] + " for " + args.repo], check=True)
        print("Committed locally. Push or open a PR on the central repo to share it.")


def cmd_list(args):
    store = store_dir(args.store)
    if not store:
        sys.exit("No invariant store configured.")
    for inv in load(store, args.repo)["invariants"]:
        where = ", ".join(inv.get("paths", []) + inv.get("symbols", []))
        print("%s  [%s]  %s" % (inv["id"], where, inv["rule"]))


def cmd_match(args):
    text = ""
    if args.text_file and os.path.exists(args.text_file):
        with open(args.text_file, errors="replace") as fh:
            text = fh.read()
    print(json.dumps(match(store_dir(args.store), args.repo, args.files, text), indent=2))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--store")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add")
    a.add_argument("--repo", required=True)
    a.add_argument("--rule", required=True)
    a.add_argument("--path", action="append")
    a.add_argument("--symbol", action="append")
    a.add_argument("--why")
    a.add_argument("--source")
    a.add_argument("--author")
    a.add_argument("--commit", action="store_true")
    a.add_argument("--pr", action="store_true")
    a.set_defaults(fn=cmd_add)
    l = sub.add_parser("list")
    l.add_argument("--repo", required=True)
    l.set_defaults(fn=cmd_list)
    m = sub.add_parser("match")
    m.add_argument("--repo", required=True)
    m.add_argument("--files", nargs="+", required=True)
    m.add_argument("--text-file")
    m.set_defaults(fn=cmd_match)
    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
