#!/usr/bin/env python3
"""Open a finished brief in the reviewer's default app for .md files.

  open_brief.py <path/to/brief.md> [--force]

Before opening, every file:line the brief cites is checked against the PR head (check_brief.py).
If a citation is wrong (file missing, line past the end of the file), the brief is NOT opened and
the problems are printed, so they get fixed first. --force opens it anyway.

macOS uses `open`, Linux `xdg-open`, Windows `start`. Set REVIEW_BRIEF_NO_OPEN=1 to skip opening
(for example on a remote machine or in CI); the path is printed either way.
"""
import os
import platform
import subprocess
import sys


def main():
    args = [x for x in sys.argv[1:] if x != "--force"]
    force = "--force" in sys.argv[1:]
    if len(args) != 1:
        sys.exit(__doc__)
    path = os.path.abspath(os.path.expanduser(args[0]))
    if not os.path.isfile(path):
        sys.exit("No such file: " + path)
    checker = os.path.join(os.path.dirname(os.path.abspath(__file__)), "check_brief.py")
    res = subprocess.run([sys.executable, checker, path], capture_output=True, text=True)
    print(res.stdout.strip())
    if res.returncode != 0 and not force:
        print("Not opening: fix the citations above (use head line numbers from focus.patch), then run again.")
        sys.exit(2)
    print(path)
    if os.environ.get("REVIEW_BRIEF_NO_OPEN"):
        return
    system = platform.system()
    if system == "Darwin":
        cmd = ["open", path]
    elif system == "Windows":
        cmd = ["cmd", "/c", "start", "", path]
    else:
        cmd = ["xdg-open", path]
    try:
        subprocess.run(cmd, check=True, timeout=15, capture_output=True)
    except (OSError, subprocess.SubprocessError) as e:
        print("Could not open it automatically (%s); open the path above." % e.__class__.__name__)


if __name__ == "__main__":
    main()
