"""Check the "is the live site behind?" test against a small local web server.

Run:  python tests/test_publish_check.py
"""
import sys
import tempfile
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.publish_check import live_version, publish_needed  # noqa: E402


class Quiet(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def main() -> int:
    results = []

    def expect(label, got, want):
        results.append(got == want)
        print(f"{'PASS' if got == want else 'FAIL'}  {label}: publish={got}")

    with tempfile.TemporaryDirectory() as tmp:
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Quiet, directory=tmp))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}/version.txt"

        expect("site has no version file yet", publish_needed("abc123", live_version(url)), True)
        Path(tmp, "version.txt").write_text("abc123\n")
        expect("site is up to date", publish_needed("abc123", live_version(url)), False)
        expect("last publish failed, site is behind", publish_needed("def456", live_version(url)), True)
        server.shutdown()
        server.server_close()
        expect("site can't be reached", publish_needed("abc123", live_version(url)), True)

    print(f"{sum(results)}/{len(results)} passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
