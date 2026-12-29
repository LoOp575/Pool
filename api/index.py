"""Handler serverless Vercel untuk /api/scan, /api/review, /api/healthz."""

import pathlib
import sys
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse

# Vercel membundel fungsi dari folder api/; modul di root repo (scanner.py,
# dlmm_lp_engine.py, server.py) tetap harus bisa diimpor.
ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server import handle  # noqa: E402


class handler(BaseHTTPRequestHandler):
    def _send(self, status, body):
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        status, body = handle(parsed.path, parsed.query)
        self._send(status, body)

    def do_HEAD(self):
        parsed = urlparse(self.path)
        status, body = handle(parsed.path, parsed.query)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()

    def log_message(self, fmt, *args):
        return
