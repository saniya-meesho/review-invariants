#!/usr/bin/env python3
"""Open a finished brief in the reviewer's default app for .md files.

  open_brief.py <path/to/brief.md>

macOS uses `open`, Linux `xdg-open`, Windows `start`. Set REVIEW_BRIEF_NO_OPEN=1 to skip opening
(for example on a remote machine or in CI); the path is printed either way.
"""
import os
import platform
import subprocess
import sys


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    path = os.path.abspath(os.path.expanduser(sys.argv[1]))
    if not os.path.isfile(path):
        sys.exit("No such file: " + path)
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
