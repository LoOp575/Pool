"""Server dashboard lokal (stdlib only).

Seluruh logika API ada di `server.py` dan dipakai bersama dengan handler
Vercel, jadi perilaku lokal dan produksi tidak lagi berbeda.
"""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from server import handle

STATIC = Path(__file__).resolve().parent / "static"


class Handler(BaseHTTPRequestHandler):
    server_version = "PoolIntelligence/1.0"

    def _send(self, status, body, content_type="application/json; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _serve_dashboard(self):
        try:
            body = (STATIC / "index.html").read_bytes()
        except OSError:
            self._send(500, b'{"error":"static/index.html tidak ditemukan"}')
            return
        self._send(200, body, "text/html; charset=utf-8")

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            self._serve_dashboard()
            return
        status, body = handle(parsed.path, parsed.query)
        self._send(status, body)

    def do_HEAD(self):
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            self._serve_dashboard()
            return
        status, body = handle(parsed.path, parsed.query)
        self._send(status, body)

    def log_message(self, fmt, *args):
        print("%s - %s" % (self.address_string(), fmt % args))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Pool Intelligence di http://{args.host}:{args.port}")
    server.serve_forever()


if __name__ == "__main__":
    main()
