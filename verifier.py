"""A small custom user verifier for Arcade's consent flow. Experimental: only per-role principals use it.

When an Arcade project uses "Custom user verifier", Arcade sends the person's browser to the verifier
URL with a ``flow_id`` once they have signed in to the app. The verifier decides which ``user_id``
that flow belongs to, calls ``POST /v1/auth/confirm_user`` with the project's API key, and forwards
the person to the returned ``next_uri``. Arcade does not say which principal a flow was started for,
so this verifier shows the policy's roles and lets the founder pick the badge they are consenting for.

What it defends against:

- It binds to 127.0.0.1 or localhost only and refuses to start anywhere else. There is no tunnel
  mode: a page that other machines can fetch hands them the form and its token.
- It runs only while started (a TTL), and never starts by itself.
- Confirming is a POST from the verifier's own page. The form carries a token that is good for that
  one flow in this one run. A flow this verifier has confirmed, or sent to Arcade without a clear
  answer, is not offered again. The request must carry this verifier's Host and Origin, and its
  pages cannot be framed or read by another site. So a web page you visit cannot confirm a flow, on its own or by borrowing a click.

What it does NOT defend against, which is why it is experimental:

- It has no sign-in of its own, so it cannot tell that the flow in front of it is one this browser
  started. Someone who holds one of your consent links can finish the app sign-in with their own
  account and then send you to this page with that flow id; the page looks like every other one.
  Pick a role only for a link you opened yourself from ``/arcade connect``, moments ago.
- Any program on this machine, including another user's, can talk to a loopback port and can send
  the same requests a browser would. Do not run it on a machine you share.

``shared_principal`` avoids all of this: it uses Arcade's own verifier and nothing runs locally.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import logging
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Mapping, Optional
from urllib.parse import parse_qs, urlparse

logger = logging.getLogger(__name__)

DEFAULT_PORT = 8765
DEFAULT_TTL = 15 * 60
LOOPBACK_HOSTS = ("127.0.0.1", "localhost")     # IPv4 loopback: http.server does not bind ::1
REQUEST_TIMEOUT = 15        # seconds a connection may sit idle before it is dropped
MAX_BODY = 4096             # a confirm form is three short fields
MAX_FLOW_ID = 512

SECURITY_HEADERS = (
    ("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'"),
    ("X-Frame-Options", "DENY"),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "same-origin"),     # no-referrer would turn the form's Origin into "null"
    ("Cache-Control", "no-store"),
    ("Cross-Origin-Opener-Policy", "same-origin"),
    ("Cross-Origin-Resource-Policy", "same-origin"),
)


def is_loopback(host: str) -> bool:
    return (host or "").strip().lower() in LOOPBACK_HOSTS


def safe_next_uri(value: Any) -> str:
    """Arcade's next_uri when it is a plain https URL; "" for anything that could bend the response."""
    uri = str(value or "")
    if not uri.isascii() or any(ch <= " " or ch == "\x7f" for ch in uri):
        return ""
    try:
        parsed = urlparse(uri)
        return uri if parsed.scheme == "https" and parsed.hostname else ""
    except ValueError:
        return ""


class Verifier:
    def __init__(self, client_factory: Callable[[], Any], principals: Mapping[str, str], *, host: str = "127.0.0.1",
                 port: int = DEFAULT_PORT, ttl_seconds: int = DEFAULT_TTL, public_url: str = "") -> None:
        self._client_factory = client_factory
        self.principals = dict(principals)          # role -> Arcade user_id
        self.host, self.port, self.ttl = host, int(port), int(ttl_seconds)
        self._public_url = (public_url or "").strip()
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._timer: Optional[threading.Timer] = None
        self._lock = threading.Lock()
        self._state = threading.Lock()              # guards _confirmed
        self._secret = b""                          # per run: signs each flow's token
        self._confirmed: set[str] = set()           # flow ids already confirmed (or being confirmed)
        self.started_at: Optional[float] = None
        self.confirmations: list[dict[str, Any]] = []
        self.errors: list[str] = []

    # ------------------------------------------------------------------ lifecycle
    @property
    def running(self) -> bool:
        return self._server is not None and self._thread is not None and self._thread.is_alive()

    @property
    def _bound_port(self) -> int:
        return self._server.server_address[1] if self._server else self.port

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self._bound_port}"

    def _allowed_netlocs(self) -> set[str]:
        """Every ``host:port`` a browser can legitimately use for this verifier. The port is part of it."""
        port = self._bound_port
        names = {f"127.0.0.1:{port}", f"localhost:{port}"}
        return names | {"127.0.0.1", "localhost"} if port == 80 else names     # browsers leave :80 out

    def start(self) -> str:
        with self._lock:
            if self.running:
                return self.url
            if not is_loopback(self.host):
                raise ValueError(f"the verifier only binds to loopback (127.0.0.1 or localhost), not {self.host}; "
                                 "run scripts/arcade_verifier.py on the machine with the browser instead")
            if self._public_url:
                raise ValueError("verifier_public_url is no longer supported: behind a tunnel anyone who can fetch the page "
                                 "can confirm a flow. Run scripts/arcade_verifier.py on the machine with the browser instead")
            verifier = self

            class Handler(BaseHTTPRequestHandler):
                timeout = REQUEST_TIMEOUT           # a connection that never finishes its request is dropped

                def log_message(self, fmt, *args):  # quiet
                    logger.debug("verifier: " + fmt, *args)

                def _live(self) -> bool:
                    """False once this connection's run was stopped: a held-open socket cannot act later."""
                    if verifier._server is self.server:
                        return True
                    verifier._page(self, 503, "Stopped", "<p>This verifier was stopped.</p>")
                    return False

                def do_GET(self):
                    if self._live():
                        verifier._handle_get(self)

                def do_POST(self):
                    if self._live():
                        verifier._handle_post(self)

                def _refuse(self):
                    verifier._page(self, 405, "Not allowed", "<p>Nothing here.</p>", allow="GET, POST")

                do_HEAD = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _refuse

                def send_error(self, code, message=None, explain=None):
                    # http.server's own errors (bad request line, unknown method) get the same headers as every page
                    self.close_connection = True
                    verifier._page(self, int(code), "Refused", "<p>Nothing here.</p>")

            self._secret = secrets.token_bytes(32)  # a token from an earlier run cannot confirm in this one
            server = ThreadingHTTPServer((self.host, self.port), Handler)
            server.daemon_threads = True
            self._server = server
            self._thread = threading.Thread(target=server.serve_forever, name="arcade-verifier", daemon=True)
            self._thread.start()
            self.started_at = time.time()
            self._timer = threading.Timer(self.ttl, self._stop, args=(server,))
            self._timer.daemon = True
            self._timer.start()
            return self.url

    def stop(self) -> None:
        self._stop(None)

    def _stop(self, only: Optional[ThreadingHTTPServer]) -> None:
        """Stop the current run. With ``only`` (a run's TTL firing), stop it only if it is still that run."""
        with self._lock:
            if only is not None and self._server is not only:
                return
            server, self._server = self._server, None
            timer, self._timer = self._timer, None
            self._secret = b""
        if timer is not None:
            timer.cancel()
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass

    def seconds_left(self) -> int:
        if not self.running or self.started_at is None:
            return 0
        return max(0, int(self.ttl - (time.time() - self.started_at)))

    # ------------------------------------------------------------------ tokens
    def _token(self, flow_id: str) -> str:
        """This run's token for one flow. Nothing is stored, so loading a page cannot knock out another page."""
        secret = self._secret
        return hmac.new(secret, flow_id.encode("utf-8"), hashlib.sha256).hexdigest() if secret else ""

    def _redeem(self, flow_id: str, token: str) -> bool:
        """True once per flow, and only with that flow's token from this run."""
        secret, expected = self._secret, self._token(flow_id)
        if not flow_id or not secret or not expected or not hmac.compare_digest(expected.encode(), token.encode("utf-8", "replace")):
            return False
        with self._state:
            if flow_id in self._confirmed or self._secret != secret:     # stopped (or restarted) meanwhile
                return False
            self._confirmed.add(flow_id)
            return True

    # ------------------------------------------------------------------ requests
    def _host_ok(self, req: BaseHTTPRequestHandler) -> bool:
        return (req.headers.get("Host") or "").strip().lower() in self._allowed_netlocs()

    def _same_origin(self, req: BaseHTTPRequestHandler) -> bool:
        """A confirm must come from this verifier's own page: its Origin, and no cross-site fetch metadata."""
        origin = (req.headers.get("Origin") or "").strip().lower()
        if origin not in {f"http://{n}" for n in self._allowed_netlocs()}:
            return False
        return (req.headers.get("Sec-Fetch-Site") or "same-origin").strip().lower() == "same-origin"

    def _handle_get(self, req: BaseHTTPRequestHandler) -> None:
        if not self._host_ok(req):
            return self._page(req, 421, "Wrong host", "<p>This verifier does not serve that host name.</p>")
        parsed = urlparse(req.path)
        if parsed.path.rstrip("/") != "":
            if parsed.path.rstrip("/").startswith("/confirm"):
                return self._page(req, 405, "Use the page", "<p>Confirming needs the button on the verifier's own page. "
                                  "Open the consent link from <code>/arcade connect</code> again.</p>", allow="POST")
            return self._page(req, 404, "Not found", "<p>Nothing here.</p>")
        flow_id = (parse_qs(parsed.query).get("flow_id") or [""])[0].strip()
        if len(flow_id) > MAX_FLOW_ID:
            return self._page(req, 400, "Bad flow", "<p>That flow id is not one Arcade sends.</p>")
        if flow_id:
            with self._state:
                done = flow_id in self._confirmed
            if done:
                return self._page(req, 409, "Already confirmed", "<p>This sign-in was already confirmed. For another one, "
                                  "open its link from <code>/arcade connect</code>.</p>")
            token = self._token(flow_id)
            buttons = "".join(
                '<form method="post" action="/confirm">'
                f'<input type="hidden" name="flow_id" value="{html.escape(flow_id, quote=True)}">'
                f'<input type="hidden" name="token" value="{html.escape(token, quote=True)}">'
                f'<input type="hidden" name="role" value="{html.escape(r, quote=True)}">'
                f'<p><button class="btn" type="submit">I am consenting as <b>{html.escape(r)}</b> ({html.escape(p)})</button></p>'
                "</form>"
                for r, p in self.principals.items())
            return self._page(req, 200, "Which badge is this for?",
                              "<p>Arcade for Hermes: pick the role whose sign-in you are completing. "
                              "Each role is a separate Arcade principal; your app account is the same for all of them.</p>"
                              "<p><b>Only continue if you opened this sign-in yourself from <code>/arcade connect</code> just now.</b> "
                              "If a link or another site brought you here, close this tab: picking a role would connect "
                              "someone else's account to it.</p>" + buttons)
        return self._page(req, 200, "Arcade for Hermes verifier",
                          f"<p>Running, {self.seconds_left()}s left. Open a consent link from <code>/arcade connect</code>; "
                          f"Arcade will send you back here with a flow id.</p><p>Confirmed so far: {len(self.confirmations)}</p>")

    def _handle_post(self, req: BaseHTTPRequestHandler) -> None:
        if not self._host_ok(req):
            return self._page(req, 421, "Wrong host", "<p>This verifier does not serve that host name.</p>")
        if urlparse(req.path).path.rstrip("/") != "/confirm":
            return self._page(req, 404, "Not found", "<p>Nothing here.</p>")
        if not self._same_origin(req):
            return self._page(req, 403, "Refused", "<p>Confirming only works from the verifier's own page.</p>")
        if (req.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/x-www-form-urlencoded":
            return self._page(req, 415, "Refused", "<p>Confirming only works from the verifier's own page.</p>")
        try:
            length = int(req.headers.get("Content-Length") or "")
        except ValueError:
            return self._page(req, 411, "Refused", "<p>Confirming only works from the verifier's own page.</p>")
        if length < 0 or length > MAX_BODY:
            return self._page(req, 413, "Refused", "<p>That request is too large.</p>")
        try:
            form = {k: v[0] for k, v in parse_qs(req.rfile.read(length).decode("utf-8")).items() if v}
        except (UnicodeDecodeError, ValueError):
            return self._page(req, 400, "Refused", "<p>Confirming only works from the verifier's own page.</p>")
        role = form.get("role", "").strip()
        principal = self.principals.get(role)
        if not principal:
            # Checked before the token is spent, so a stale page does not burn the flow.
            return self._page(req, 400, "Unknown role", f"<p>{html.escape(role)} is not a role in the policy.</p>")
        flow_id = form.get("flow_id", "").strip()
        if len(flow_id) > MAX_FLOW_ID or not self._redeem(flow_id, form.get("token", "")):
            return self._page(req, 403, "Link expired", "<p>That button was already used or has expired. "
                              "Open the consent link from <code>/arcade connect</code> again.</p>")
        if getattr(req, "server", None) is not self._server:
            with self._state:
                self._confirmed.discard(flow_id)
            return self._page(req, 503, "Stopped", "<p>This verifier was stopped.</p>")
        try:
            resp = self._client_factory().auth.confirm_user(flow_id=flow_id, user_id=principal)
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            refused = isinstance(status, int) and 400 <= status < 500
            if refused:
                with self._state:
                    self._confirmed.discard(flow_id)     # Arcade said no: the person may pick again
            # Anything else (a timeout, a 5xx) may have gone through, so this flow is not offered again here.
            self.errors.append(f"{flow_id}: {type(exc).__name__}: {exc}")
            hint = ("Pick the role this sign-in was started for." if refused else
                    "It may or may not have gone through. Run <code>/arcade connect</code> to see, and use its fresh link if needed.")
            return self._page(req, 502, "Arcade did not confirm",
                              f"<p>{html.escape(type(exc).__name__)}: {html.escape(str(exc)[:300])}</p><p>{hint}</p>")
        self.confirmations.append({"flow_id": flow_id, "user_id": principal, "auth_id": resp.auth_id, "ts": time.time()})
        next_uri = safe_next_uri(getattr(resp, "next_uri", None))
        if next_uri:
            req.send_response(303)
            req.send_header("Location", next_uri)
            for name, value in SECURITY_HEADERS:
                req.send_header(name, value)
            req.send_header("Content-Length", "0")
            req.end_headers()
            return None
        return self._page(req, 200, "Confirmed", f"<p>Confirmed {html.escape(principal)}. You can close this tab.</p>")

    @staticmethod
    def _page(req: BaseHTTPRequestHandler, status: int, title: str, body: str, allow: str = "") -> None:
        doc = (f"<!doctype html><meta charset=utf-8><title>{html.escape(title)}</title>"
               "<style>body{font:16px system-ui;max-width:40em;margin:3em auto;padding:0 1em}"
               ".btn{display:inline-block;padding:.6em 1em;border:1px solid #888;border-radius:6px;background:none;"
               "font:inherit;color:inherit;cursor:pointer}</style>"
               f"<h1>{html.escape(title)}</h1>{body}").encode("utf-8")
        req.send_response(status)
        req.send_header("Content-Type", "text/html; charset=utf-8")
        req.send_header("Content-Length", str(len(doc)))
        for name, value in SECURITY_HEADERS:
            req.send_header(name, value)
        if allow:
            req.send_header("Allow", allow)
        req.end_headers()
        if getattr(req, "command", "") != "HEAD":
            req.wfile.write(doc)
