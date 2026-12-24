"""Read-only local status page. Binds to 127.0.0.1 only; GET only; logs are redacted before they are served."""
from __future__ import annotations

import html
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .config import Host
from .redact import redact
from .state import State

BIND = "127.0.0.1"
ID_RE = re.compile(r"[0-9a-f]{7,40}")
LOG_SERVE_CAP = 512 * 1024

CSS = """
:root{--bg:#f7f6f3;--fg:#1b1b1f;--mut:#6b6b73;--card:#fff;--line:#e2e0da;--ok:#1a7f4b;--bad:#b3261e;--warn:#946200;--acc:#2f5fd0}
@media (prefers-color-scheme:dark){:root{--bg:#121316;--fg:#e8e8ec;--mut:#9a9aa5;--card:#1b1c20;--line:#2c2d33;--ok:#4cc38a;--bad:#ff7b72;--warn:#e3b341;--acc:#7aa2ff}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif}
main{max-width:1000px;margin:0 auto;padding:20px 16px 48px}h1{font-size:1.4rem;margin:0 0 4px}h2{font-size:1.1rem;margin:28px 0 8px}
.sub{color:var(--mut);margin:0 0 16px}.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px;overflow-x:auto}
table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:6px 10px 6px 0;border-bottom:1px solid var(--line);vertical-align:top;font-size:.9rem}
th{color:var(--mut);font-weight:600}a{color:var(--acc)}code{font:13px ui-monospace,monospace}
.success{color:var(--ok)}.failure,.error{color:var(--bad)}.pending{color:var(--warn)}.mut{color:var(--mut)}
"""


def page(title, body):
    return (f"<!doctype html><html lang=en><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>{html.escape(title)}</title><style>{CSS}</style></head><body><main>{body}</main></body></html>")


def e(s):
    return html.escape(str(s))


def repo_snapshot(host: Host, repo):
    paths = host.paths(repo)
    st = State(paths.state_file)
    checked = sorted(st.data["checked"].items(), key=lambda kv: kv[1].get("at", ""), reverse=True)[:25]
    plans = {p.stem for p in paths.plan_dir.glob("*.json")} if paths.plan_dir.is_dir() else set()
    return {
        "repo": repo.name, "slug": repo.slug, "queued": st.data["queued"],
        "running": [{"sha": s, **v} for s, v in st.data["running"].items()],
        "retrying": st.data["attempts"],
        "recent": [{"sha": s, "kind": v.get("kind"), "at": v.get("at"),
                    "results": {k: {"state": r[0], "description": redact(str(r[1]))} for k, r in v.get("results", {}).items()},
                    "has_log": (paths.log_dir / f"{s}.log").exists(), "has_plan": s in plans} for s, v in checked],
    }


def snapshot(host: Host):
    return {"repos": [repo_snapshot(host, r) for r in host.repos]}


def render_repo(snap, full=True):
    out = [f"<h2>{e(snap['repo'])}</h2>"]
    if snap["running"]:
        out.append("<p><strong>Running:</strong> " + ", ".join(f"<code>{e(r['sha'][:10])}</code> ({e(r.get('kind'))}) since {e(r.get('at'))}" for r in snap["running"]) + "</p>")
    if snap["queued"]:
        out.append("<p><strong>Queue:</strong> " + ", ".join(f"<code>{e(q['sha'][:10])}</code> ({e(q['kind'])})" for q in snap["queued"]) + "</p>")
    if not snap["running"] and not snap["queued"]:
        out.append("<p class=mut>Nothing queued or running.</p>")
    rows = []
    for r in snap["recent"]:
        res = "<br>".join(f"<span class='{e(v['state'])}'>{e(k)}: {e(v['state'])}</span> <span class=mut>{e(v['description'])}</span>" for k, v in r["results"].items()) or "<span class=mut>no jobs</span>"
        links = []
        if r["has_log"]:
            links.append(f"<a href='/log/{e(snap['slug'])}/{e(r['sha'])}'>log</a>")
        if r["has_plan"]:
            links.append(f"<a href='/plan/{e(snap['slug'])}/{e(r['sha'])}'>release plan</a>")
        rows.append(f"<tr><td><code>{e(r['sha'][:10])}</code></td><td>{e(r['kind'])}</td><td class=mut>{e(r['at'])}</td><td>{res}</td><td>{' · '.join(links)}</td></tr>")
    out.append("<div class=card><table><tr><th>Commit</th><th>Kind</th><th>When</th><th>Results</th><th></th></tr>" + "".join(rows) + "</table></div>")
    return "".join(out)


def render_plan(plan):
    parts = "".join(f"<tr><td>{e(n)}</td><td>{'<strong>changed</strong>' if v['changed'] else '<span class=mut>unchanged</span>'}</td><td class=mut>{e(v['file_count'])} file(s)</td></tr>" for n, v in plan["parts"].items())
    mig = plan["migrations"]
    new = "".join(f"<li><code>{e(m)}</code></li>" for m in mig["new"]) or "<li class=mut>none</li>"
    rb = "".join(f"<li>{e(n)}: <code>{e(v)}</code></li>" for n, v in plan["rollback_names"].items()) or "<li class=mut>nothing to roll back</li>"
    arts = "".join(f"<tr><td><code>{e(a['path'])}</code></td><td>{e(a['bytes'])} B</td><td><code>{e(a.get('sha256', '')[:16])}</code></td></tr>" for a in plan["artifacts"]) or "<tr><td class=mut>no artifacts listed</td></tr>"
    return (f"<h1>Release plan</h1><p class=sub>{e(plan['repo'])} · <code>{e(plan['sha'][:12])}</code> · base <code>{e((plan.get('base') or 'previous commit')[:12])}</code> · {e(plan['generated_at'])}</p>"
            f"<p><strong>Nothing was deployed.</strong> {e(plan['note'])}</p>"
            f"<p>Build: <span class='{e(plan['build']['state'])}'>{e(plan['build']['state'])}</span> <span class=mut>{e(redact(plan['build']['description']))}</span></p>"
            f"<h2>Parts</h2><div class=card><table>{parts}</table></div>"
            f"<h2>Migrations</h2><p class=mut>{e(mig['total'])} in total, latest <code>{e(mig['latest'])}</code></p><ul>{new}</ul>"
            f"<h2>Rollback names to use</h2><ul>{rb}</ul><h2>Artifacts</h2><div class=card><table>{arts}</table></div>")


def make_handler(host: Host):
    slugs = {r.slug: r for r in host.repos}

    class H(BaseHTTPRequestHandler):
        server_version = "noosforge-ci"
        sys_version = ""

        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="text/html; charset=utf-8"):
            data = body.encode("utf-8", "replace")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)           # HEAD: headers only

        def _deny(self):
            self.send_response(405)
            self.send_header("Allow", "GET, HEAD")
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _deny

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            hostname = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
            if hostname not in ("127.0.0.1", "localhost"):          # DNS-rebinding guard
                return self._send(403, "forbidden host", "text/plain; charset=utf-8")
            path = self.path.split("?", 1)[0]
            try:
                if path == "/":
                    body = "<h1>noosforge-ci</h1><p class=sub>Read-only status of the self-hosted CI bot. Local only (127.0.0.1).</p>" + \
                           "".join(render_repo(s) for s in snapshot(host)["repos"])
                    return self._send(200, page("noosforge-ci status", body))
                if path == "/api/status":
                    return self._send(200, json.dumps(snapshot(host), indent=1), "application/json")
                if path == "/healthz":
                    return self._send(200, "ok\n", "text/plain; charset=utf-8")
                m = re.fullmatch(r"/(log|plan|repo)/([A-Za-z0-9_.-]+)(?:/([0-9a-f]{7,40}))?", path)
                if m and m.group(2) in slugs:
                    kind, repo, sid = m.group(1), slugs[m.group(2)], m.group(3)
                    paths = host.paths(repo)
                    if kind == "repo" and not sid:
                        return self._send(200, page(repo.name, render_repo(repo_snapshot(host, repo))))
                    if kind == "log" and sid:
                        f = next(iter(sorted(paths.log_dir.glob(f"{sid}*.log"))), None) if paths.log_dir.is_dir() else None
                        if f and f.is_file() and not f.is_symlink():
                            data = f.read_bytes()[-LOG_SERVE_CAP:].decode("utf-8", "replace")
                            return self._send(200, redact(data), "text/plain; charset=utf-8")
                    if kind == "plan" and sid:
                        f = next(iter(sorted(paths.plan_dir.glob(f"{sid}*.json"))), None) if paths.plan_dir.is_dir() else None
                        if f and f.is_file() and not f.is_symlink():
                            return self._send(200, page("Release plan", render_repo_link(repo) + render_plan(json.loads(f.read_text()))))
                return self._send(404, page("Not found", "<h1>Not found</h1>"))
            except Exception:
                return self._send(500, page("Error", "<h1>Could not read the state</h1>"))

    return H


def render_repo_link(repo):
    return f"<p><a href='/repo/{e(repo.slug)}'>← {e(repo.name)}</a></p>"


def make_server(host: Host, port: int | None = None):
    return ThreadingHTTPServer((BIND, host.serve_port if port is None else port), make_handler(host))


def serve(host: Host, port: int | None = None, out=print):
    srv = make_server(host, port)
    out(f"status page on http://{BIND}:{srv.server_address[1]}/ (read-only, local only)")
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
