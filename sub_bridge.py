#!/usr/bin/env python3
"""Answer old 3x-ui subscription links (/subs/<subId>) with the content PasarGuard serves.

PasarGuard is not modified. The subId -> token map is read from the migration state file.
"""
import argparse, json, os, re, ssl, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PATH = re.compile(r"/(?:subs|sub)/([A-Za-z0-9_-]{6,64})(/[A-Za-z0-9_-]+)?/?")
FORWARD = ("User-Agent", "Accept", "Accept-Language", "X-Hwid", "X-Device-Os", "X-Ver-Os", "X-Device-Model")
SKIP = {"connection", "keep-alive", "transfer-encoding", "content-length", "server", "date", "upgrade"}
cache = [None, {}]


def tokens():
    mtime = os.stat(ARGS.state).st_mtime_ns
    if mtime != cache[0]:
        with open(ARGS.state) as f:
            cache[1] = {v["sub_id"]: v["token"] for v in json.load(f).values() if v.get("sub_id")}
        cache[0] = mtime
    return cache[1]


class Handler(BaseHTTPRequestHandler):
    server_version, sys_version, timeout = "sub", "", 30

    def do_GET(self):
        path, _, query = self.path.partition("?")
        m = PATH.fullmatch(path)
        token = m and tokens().get(m[1])
        if not token:
            return self.send_error(404)
        url = f"{ARGS.upstream}/{token}{m[2] or ''}" + (f"?{query}" if query else "")
        headers = {k: self.headers[k] for k in FORWARD if self.headers.get(k)}
        headers["X-Forwarded-For"] = self.client_address[0]
        try:
            r = urllib.request.urlopen(urllib.request.Request(url, headers=headers, method=self.command),
                                       context=UPSTREAM_CTX, timeout=20)
        except urllib.error.HTTPError as e:
            r = e
        except OSError:
            return self.send_error(502)
        body = r.read()
        self.send_response(r.getcode())
        for k, v in r.headers.items():
            if k.lower() not in SKIP:
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_HEAD = do_GET

    def log_message(self, fmt, *args):      # never log a full subscription id
        print(self.client_address[0], re.sub(r"(/subs?/.{4})[^/ ?]+", r"\1...", fmt % args), flush=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", default="/root/migration/state.json")
    ap.add_argument("--upstream", default="https://127.0.0.1:8000/sub")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=1010)
    ap.add_argument("--cert")
    ap.add_argument("--key")
    ARGS = ap.parse_args()
    # certificate checks are skipped only for the panel on this machine
    UPSTREAM_CTX = ssl._create_unverified_context() if "//127.0.0.1" in ARGS.upstream else None
    server = ThreadingHTTPServer((ARGS.host, ARGS.port), Handler)
    if ARGS.cert:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(ARGS.cert, ARGS.key)
        server.socket = ctx.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
    server.serve_forever()
