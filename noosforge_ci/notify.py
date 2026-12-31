"""Messages when a check turns red and when it is green again (Telegram, webhook). Off unless [notify] is configured.

Only the change is told, never every run. A message that could not be sent is tried again on the next cycle, per
channel, so a channel that works does not get it twice. Tokens and addresses are read from files at the moment of
sending; they never show up in an error, because the error names only the kind of failure.
"""
from __future__ import annotations

import json
import re
import stat
import urllib.error
import urllib.parse
import urllib.request

from .config import Host
from .redact import add_literal, redact
from .util import trim

TELEGRAM_RE = re.compile(r"\d{5,20}:[A-Za-z0-9_-]{20,}")
RED = ("failure", "error")


class NotifyError(Exception):
    """Says what went wrong without the address (it holds the secret)."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a):
        return None


def post_json(url, payload):
    """One POST; a redirect is refused, so the message only ever goes to the configured address."""
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "noosforge-ci"})
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=10) as r:
            r.read(4096)
    except urllib.error.HTTPError as e:
        e.close()
        raise NotifyError(f"HTTP {e.code}") from None
    except (OSError, ValueError) as e:
        raise NotifyError(type(getattr(e, "reason", None) or e).__name__) from None


def read_secret(path):
    try:
        if stat.S_IMODE(path.stat().st_mode) & 0o077:
            raise NotifyError(f"{path.name} can be read by others; run chmod 600 on it")
        value = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as e:
        raise NotifyError(f"cannot read {path.name}: {type(e).__name__}") from None
    if not value:
        raise NotifyError(f"{path.name} is empty")
    add_literal(value)
    return value


def allowed_url(url):
    """https anywhere; plain http only to this machine."""
    try:
        u = urllib.parse.urlsplit(url)
        return bool(u.hostname) and (u.scheme == "https" or (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost", "::1")))
    except ValueError:
        return False


def telegram(cfg, event):
    token = read_secret(cfg.telegram_token_file)
    if not TELEGRAM_RE.fullmatch(token):
        raise NotifyError(f"{cfg.telegram_token_file.name} does not hold a Telegram bot token")
    cfg.post(f"https://api.telegram.org/bot{token}/sendMessage",
             {"chat_id": cfg.telegram_chat, "text": event["text"], "link_preview_options": {"is_disabled": True}})


def webhook(cfg, event):
    url = read_secret(cfg.webhook_url_file)
    if not allowed_url(url):
        raise NotifyError(f"{cfg.webhook_url_file.name} must hold an https address")
    body = {"discord": {"content": event["text"], "allowed_mentions": {"parse": []}}, "slack": {"text": event["text"]}}
    cfg.post(url, body.get(cfg.webhook_format, event))


def channels(cfg):
    return ([("telegram", telegram)] if cfg.telegram_token_file else []) + ([("webhook", webhook)] if cfg.webhook_url_file else [])


def make_event(repo, target, verdict):
    """The words of one message. Descriptions come from job output, so they are redacted and cut."""
    red = verdict["state"] == "red"
    where = f"PR #{target[3:]}" if target.startswith("pr-") else f"scheduled job {target[9:]}" if target.startswith("schedule:") else target
    url = f"https://github.com/{repo}/commit/{verdict['sha']}"
    lines = [f"{'❌' if red else '✅'} {repo} · {where}: {'red' if red else 'green again'} ({verdict['sha'][:8]})"]
    failed = [{"check": c, "description": trim(redact(d), 200)} for c, d in verdict["failed"]]
    lines += [f"{f['check']}: {f['description']}" for f in failed[:5]]
    if len(failed) > 5:
        lines.append(f"+{len(failed) - 5} more")
    return {"text": "\n".join([*lines, url]), "repo": repo, "target": target, "sha": verdict["sha"], "state": verdict["state"],
            "failed": failed, "url": url}


def verdict_of(sha, results):
    failed = sorted((c, d) for c, (s, d) in results.items() if s in RED)
    return {"sha": sha, "state": "red" if failed else "green", "failed": [list(f) for f in failed]}


def deliver(host: Host, repo, state, out):
    """Send what changed since each channel was last told. A target never told counts as green: the first green is silent."""
    for name, send in channels(host.notify) if host.notify else ():
        for target, verdict in sorted(state.data["verdicts"].items()):
            key = f"{name}|{target}"
            if state.data["told"].get(key, "green") == verdict["state"]:
                continue
            try:
                send(host.notify, make_event(repo, target, verdict))
            except NotifyError as e:
                out(f"  {name} message not sent, will retry next cycle: {e}")
                break                            # the channel is down: the others wait for the next cycle too
            state.set_map("told", key, verdict["state"])


def send_test(host: Host, out):
    """`notify-test`: one message per channel. Returns True when every channel took it."""
    todo = channels(host.notify) if host.notify else []
    if not todo:
        out("no channel is configured; see [notify] in the reference")
        return False
    ok = True
    for name, send in todo:
        try:
            send(host.notify, {"text": "noosforge-ci: test message", "state": "test"})
            out(f"{name}: sent")
        except NotifyError as e:
            out(f"{name}: not sent: {e}")
            ok = False
    return ok
