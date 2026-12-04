#!/usr/bin/env python3
"""Check every file:line a brief cites against the file at the PR head.

  check_brief.py <out>/brief.md [--digest <out>/digest.json]

Understands `path/to/file.go:143`, `file.go:22-37`, and the shorthand `(:22-37)` / `, :175` that refers
to the last file named in the same line or list item. Ignores links, `old :12` and `o97`.

FAIL (exit 1): the file isn't at the PR head, or a cited line is past the end of the file.
WARN: the line is outside every changed hunk (±3 lines) and isn't an open review-thread line; often
fine (context elsewhere in a file), but a common sign of a patch-file line number.
"""
import argparse
import json
import os
import re
import subprocess
import sys

EXT = r"(?:go|java|kt|py|pyi|ts|tsx|js|jsx|mjs|vue|yml|yaml|json|sql|proto|properties|xml|gradle|toml|cfg|sh|rb|rs|scala|swift|md)"
REF = re.compile(r"(?P<file>[\w@][\w./@-]*\.[A-Za-z][A-Za-z0-9]{0,5}):(?P<a>\d+)(?:\s*[-–]\s*(?P<b>\d+))?"
                 r"|(?<![\w/.:])(?P<old>old\s+|o)?:(?P<sa>\d+)(?:\s*[-–]\s*(?P<sb>\d+))?"
                 r"|(?P<mention>[\w@][\w./@-]*\." + EXT + r")(?![\w.-]|:\d)")
URL = re.compile(r"https?://\S+")


def git(repo_dir, *args):
    p = subprocess.run(["git", "-C", repo_dir] + list(args), capture_output=True, text=True)
    return p.returncode, p.stdout


class Head:
    def __init__(self, digest):
        meta = digest.get("meta", {})
        self.dir, self.ref = meta.get("repo_dir"), meta.get("head_ref")
        self.pr_files = {f["path"]: f for f in digest.get("files", [])}
        self._all, self._len = None, {}
        threads = (digest.get("existing_comments") or {}).get("open", []) or []
        self.thread_lines = {(t.get("path"), t.get("line")) for t in threads}

    def all_paths(self):
        if self._all is None:
            code, out = git(self.dir, "ls-tree", "-r", "--name-only", self.ref) if self.dir else (1, "")
            self._all = out.split("\n") if code == 0 else []
        return self._all

    def resolve(self, name):
        """A cited name (full path, partial path or basename) -> candidate paths at the head."""
        for pool in (list(self.pr_files), self.all_paths()):
            hits = [p for p in pool if p and (p == name or p.endswith("/" + name))]
            if hits:
                return hits
        if "/" in name:  # an abbreviated path ("services/utils/x.ts"): fall back to the file name
            return self.resolve(name.rsplit("/", 1)[-1])
        return []

    def length(self, path):
        if path not in self._len:
            code, out = git(self.dir, "show", "%s:%s" % (self.ref, path)) if self.dir else (1, "")
            self._len[path] = (out.count("\n") + (0 if out.endswith("\n") or not out else 1)) if code == 0 else None
        return self._len[path]

    def in_hunk(self, path, n):
        f = self.pr_files.get(path)
        if not f:
            return True  # not changed in this PR: citing context is fine
        if f.get("status") == "A":
            return True
        return any(s - 3 <= n <= s + max(c, 1) + 3 for s, c in f.get("hunks", [])) or (path, n) in self.thread_lines


def check(brief, digest):
    head = Head(digest)
    if not head.dir or not head.ref:
        return [], ["digest has no repo_dir/head_ref (re-run gather.py, or it ran without a clone): nothing checked"]
    fails, warns, current = [], [], None
    for lineno, raw in enumerate(open(brief).read().splitlines(), 1):
        line = URL.sub(" ", raw)
        if line.startswith("#") or re.match(r"\s*\d+\.\s", line):
            current = None  # new section or list item: the shorthand needs a fresh file
        for m in REF.finditer(line):
            if m.group("mention"):
                current = m.group("mention")  # a file named without a line: later ":N" refer to it
                continue
            if m.group("file"):
                name, a, b = m.group("file"), int(m.group("a")), int(m.group("b") or m.group("a"))
                current = name
            else:
                if m.group("old") or not current:
                    continue
                name, a, b = current, int(m.group("sa")), int(m.group("sb") or m.group("sa"))
            cands = head.resolve(name)
            where = "brief line %d: %s:%s" % (lineno, name, a if a == b else "%d-%d" % (a, b))
            if not cands:
                fails.append("%s: no file with that name at the PR head" % where)
                continue
            if len(cands) > 1:  # e.g. the same file name in two packages: fail only if no candidate fits
                lens = [head.length(c) for c in cands]
                if all(n is not None and max(a, b) > n for n in lens):
                    fails.append("%s: past the end of every %s at the head (%s lines)" % (where, name, "/".join(str(n) for n in lens)))
                continue
            path = cands[0]
            n = head.length(path)
            if n is None:
                if path in head.all_paths():
                    warns.append("%s: couldn't read %s at the head to check its length" % (where, path))
                else:
                    fails.append("%s: %s is not in the PR head" % (where, path))
            elif max(a, b) > n:
                fails.append("%s: past the end of %s (%d lines). Was this a focus.patch line number?" % (where, path, n))
            elif b < a:
                warns.append("%s: range is backwards" % where)
            elif not (head.in_hunk(path, a) or head.in_hunk(path, b)):
                warns.append("%s: outside the changed lines of %s (fine if it's deliberate context)" % (where, path))
    return fails, warns


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("brief")
    ap.add_argument("--digest")
    a = ap.parse_args()
    digest_path = a.digest or os.path.join(os.path.dirname(os.path.abspath(a.brief)), "digest.json")
    if not os.path.exists(digest_path):
        print("No digest.json next to the brief: line numbers not checked.")
        return 0
    fails, warns = check(a.brief, json.load(open(digest_path)))
    for f in fails:
        print("FAIL " + f)
    for w in warns:
        print("WARN " + w)
    print("%d failed, %d warnings" % (len(fails), len(warns)))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
