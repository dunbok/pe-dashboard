"""Is the live site behind the repository?

The publish action writes docs/version.txt (git's fingerprint of the docs/ folder) into the site.
If a publish failed, the live fingerprint differs from the repository's, and the next run of the
daily workflow publishes again even when it has no new data.

Run:  python -m src.publish_check     prints "true" (publish needed) or "false"
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
import urllib.request


def live_version(url: str) -> str | None:
    """Fingerprint of the live site, or None if it can't be read."""
    try:
        # The query string avoids an old cached copy.
        with urllib.request.urlopen(f"{url}?t={int(time.time())}", timeout=20) as r:
            return r.read(200).decode("utf-8", "replace").strip()
    except OSError as e:
        print(f"[publish] could not read {url}: {e}", file=sys.stderr)
        return None


def publish_needed(repo_version: str, live: str | None) -> bool:
    """Publishing the same site again is harmless, so an unreadable live version also publishes."""
    return live != repo_version


def main() -> int:
    owner, _, name = os.environ["GITHUB_REPOSITORY"].partition("/")
    repo_version = subprocess.check_output(["git", "rev-parse", "HEAD:docs"], text=True).strip()
    live = live_version(f"https://{owner}.github.io/{name}/version.txt")
    needed = publish_needed(repo_version, live)
    print(f"[publish] live site {'is behind or unreadable, publishing' if needed else 'is up to date'} "
          f"(repository {repo_version[:7]}, live {(live or 'none')[:7]})", file=sys.stderr)
    print("true" if needed else "false")
    return 0


if __name__ == "__main__":
    sys.exit(main())
