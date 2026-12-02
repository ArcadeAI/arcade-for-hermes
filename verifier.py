"""A small custom user verifier for Arcade's consent flow. Experimental: only per-role principals use it.

When an Arcade project uses "Custom user verifier", Arcade sends the person's browser to the verifier
URL with a ``flow_id`` once they have signed in to the app. The verifier decides which ``user_id``
that flow belongs to, calls ``POST /v1/auth/confirm_user`` with the project's API key, and forwards
the person to the returned ``next_uri``. Arcade's docs expect the verifier to know who is in front
of it from a signed-in session. This one has no accounts, so it makes its own session:

1. ``/arcade connect`` asks Arcade for each role's consent link and hands it to ``start_link``,
   which returns a local link, ``http://127.0.0.1:8765/start/<secret>``. Only that link is printed.
2. Opening it marks this browser (a cookie) as having started a sign-in for that role, then sends
   the browser on to Arcade's consent link.
3. When Arcade sends the browser back with a ``flow_id``, the verifier offers only the roles this
   browser started, and confirms on a button press. A browser that started nothing gets a refusal.

What that defends against:

- A web page you visit cannot confirm a flow. Confirming is a POST from the verifier's own page with
  this browser's cookie and a token for that flow; pages cannot be framed or read by another site.
- Another program on this machine cannot confirm a flow just by talking to the port: without a start
  link, which is printed only in your own Hermes session, it has no session here.
- Someone who holds an Arcade consent link cannot use the verifier to bind their account, unless
  your browser is in the middle of a sign-in for that same role at that moment and you press the
  button for a sign-in you did not just come back from. In per-role mode the plugin's tools do not
  return Arcade's consent link to the agent, so the usual way a link leaks is closed.
- It binds to 127.0.0.1 or localhost only, has no tunnel mode, accepts requests only while started
  (a TTL), and never starts by itself.

What it does not defend against:

- A server on another loopback port that your browser visits while a sign-in is under way is sent
  the same cookie, because cookies ignore ports. With it, that server's owner (another user of this
  machine, say) can finish a flow of their choosing for the role you started, with no button press.
  Do not run the verifier on a machine you share.
- A "sign-in under way" lasts until it is finished or the verifier stops, even if you abandoned it.
- Anything running as you on this machine can read the API key and needs no verifier at all.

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
MAX_STARTS = 256            # start links alive at once; /arcade connect makes one per role per app
MAX_SESSIONS = 64           # browsers with a sign-in under way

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
        self._state = threading.Lock()              # guards _confirmed, _starts and _sessions
        self._secret = b""                          # per run: signs each flow's token
        self._confirmed: set[str] = set()           # flow ids already confirmed (or being confirmed)
        self._starts: dict[str, tuple[str, str]] = {}       # start secret -> (role, Arcade consent link)
        self._sessions: dict[str, list[str]] = {}           # browser session id -> roles it started, oldest first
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

    @property
    def cookie_name(self) -> str:
        return f"afh_verifier_{self._bound_port}"   # cookies ignore ports, so the name carries it

    def _netlocs(self, hosts) -> set[str]:
        port = self._bound_port
        names = {f"{h}:{port}" for h in hosts}
        return names | set(hosts) if port == 80 else names      # browsers leave :80 out

    def _canonical_netlocs(self) -> set[str]:
        """The one ``host:port`` this run's links and cookie use. The port is part of it."""
        return self._netlocs((self.host.lower(),))

    def _allowed_netlocs(self) -> set[str]:
        """Every loopback name for this port. The other name is only ever redirected to the canonical one."""
        return self._netlocs(LOOPBACK_HOSTS)

    def start_link(self, role: str, consent_url: str) -> str:
        """A local link that starts ``role``'s sign-in in whichever browser opens it, then goes to ``consent_url``.

        This is the only way a browser gets a session here, so hand out these links and never the consent
        link itself. Raises ValueError when the verifier is not running or the arguments are not usable."""
        if not self.running:
            raise ValueError("the verifier is not running; start it with /arcade verifier start")
        if role not in self.principals:
            raise ValueError(f"{role} is not a role in the policy")
        target = safe_next_uri(consent_url)
        if not target:
            raise ValueError("Arcade's consent link is not a plain https URL")
        secret = secrets.token_urlsafe(32)
        with self._state:
            self._starts[secret] = (role, target)
            while len(self._starts) > MAX_STARTS:
                del self._starts[next(iter(self._starts))]
        return f"{self.url}/start/{secret}"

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

                def log_message(self, fmt, *args):  # nothing: the request line carries a start secret or a flow id
                    return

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
            with self._state:
                self._starts.clear()                # nor can a start link or a browser session from it
                self._sessions.clear()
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
            with self._state:
                self._starts.clear()
                self._sessions.clear()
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

    # ------------------------------------------------------------------ sessions and tokens
    def _session_id(self, req: BaseHTTPRequestHandler) -> str:
        """This browser's session id from its cookie, or "" when it has none that this run issued."""
        name = self.cookie_name + "="
        sent = [part.strip()[len(name):] for part in (req.headers.get("Cookie") or "").split(";") if part.strip().startswith(name)]
        with self._state:       # another loopback server can plant a same-named cookie; only one this run issued counts
            return next((sid for sid in sent if sid in self._sessions), "")

    def _started(self, sid: str) -> list[str]:
        """The roles this browser has started and not yet confirmed."""
        with self._state:
            return [r for r in self._sessions.get(sid, []) if r in self.principals] if sid else []

    def _token(self, sid: str, flow_id: str) -> str:
        """This run's token for one flow in one browser. Nothing is stored, so loading a page cannot knock out another."""
        secret = self._secret
        if not secret or not sid:
            return ""
        return hmac.new(secret, f"{len(sid)}:{sid}{flow_id}".encode("utf-8"), hashlib.sha256).hexdigest()

    def _redeem(self, sid: str, role: str, flow_id: str, token: str) -> bool:
        """True once per flow, and only for a role this browser started, with this browser's token for the flow."""
        secret, expected = self._secret, self._token(sid, flow_id)
        if not flow_id or not secret or not expected or not hmac.compare_digest(expected.encode(), token.encode("utf-8", "replace")):
            return False
        with self._state:
            if flow_id in self._confirmed or self._secret != secret:     # stopped (or restarted) meanwhile
                return False
            started = self._sessions.get(sid, [])
            if role not in started:
                return False
            started.remove(role)                    # one started sign-in finishes one flow, even with two at once
            self._confirmed.add(flow_id)
            return True

    def _give_back(self, sid: str, role: str, flow_id: str) -> None:
        """Arcade definitely did not confirm: the flow and the started sign-in are both usable again."""
        with self._state:
            self._confirmed.discard(flow_id)
            if sid in self._sessions and role not in self._sessions[sid]:
                self._sessions[sid].append(role)

    # ------------------------------------------------------------------ requests
    def _host_ok(self, req: BaseHTTPRequestHandler, canonical: bool = False) -> bool:
        host = (req.headers.get("Host") or "").strip().lower()
        return host in (self._canonical_netlocs() if canonical else self._allowed_netlocs())

    def _same_origin(self, req: BaseHTTPRequestHandler) -> bool:
        """A confirm must come from this verifier's own page: its Origin, and no cross-site fetch metadata."""
        origin = (req.headers.get("Origin") or "").strip().lower()
        if origin not in {f"http://{n}" for n in self._canonical_netlocs()}:
            return False
        return (req.headers.get("Sec-Fetch-Site") or "same-origin").strip().lower() == "same-origin"

    def _redirect(self, req: BaseHTTPRequestHandler, status: int, location: str, cookie: str = "") -> None:
        req.send_response(status)
        req.send_header("Location", location)
        if cookie:
            req.send_header("Set-Cookie", cookie)
        for name, value in SECURITY_HEADERS:
            req.send_header(name, value)
        req.send_header("Content-Length", "0")
        req.end_headers()

    def _handle_get(self, req: BaseHTTPRequestHandler) -> None:
        if not self._host_ok(req):
            return self._page(req, 421, "Wrong host", "<p>This verifier does not serve that host name.</p>")
        if not self._host_ok(req, canonical=True):
            # The other loopback name (localhost for 127.0.0.1): same machine, but the cookie lives on one name only.
            if any(ch <= " " or ch == "\x7f" or not ch.isascii() for ch in req.path) or not req.path.startswith("/") \
                    or req.path.startswith("//"):
                return self._page(req, 400, "Bad request", "<p>Nothing here.</p>")
            return self._redirect(req, 307, self.url + req.path)
        parsed = urlparse(req.path)
        path = parsed.path.rstrip("/")
        if path.startswith("/start/"):
            return self._handle_start(req, path[len("/start/"):])
        if path != "":
            if path.startswith("/confirm"):
                return self._page(req, 405, "Use the page", "<p>Confirming needs the button on the verifier's own page. "
                                  "Open the link from <code>/arcade connect</code> again.</p>", allow="POST")
            return self._page(req, 404, "Not found", "<p>Nothing here.</p>")
        flow_id = (parse_qs(parsed.query).get("flow_id") or [""])[0].strip()
        if len(flow_id) > MAX_FLOW_ID:
            return self._page(req, 400, "Bad flow", "<p>That flow id is not one Arcade sends.</p>")
        if flow_id:
            sid = self._session_id(req)
            roles = self._started(sid)
            if not roles:
                return self._page(req, 403, "Not started here",
                                  "<p>This browser has no sign-in under way with this verifier, so nothing was confirmed.</p>"
                                  "<p>Start from a link that <code>/arcade connect</code> printed (it begins with this "
                                  "verifier's address), in this browser. If a link or another site sent you here, close this tab.</p>")
            with self._state:
                done = flow_id in self._confirmed
            if done:
                return self._page(req, 409, "Already confirmed", "<p>This sign-in was already confirmed. For another one, "
                                  "open its link from <code>/arcade connect</code>.</p>")
            token = self._token(sid, flow_id)
            buttons = "".join(
                '<form method="post" action="/confirm">'
                f'<input type="hidden" name="flow_id" value="{html.escape(flow_id, quote=True)}">'
                f'<input type="hidden" name="token" value="{html.escape(token, quote=True)}">'
                f'<input type="hidden" name="role" value="{html.escape(r, quote=True)}">'
                f'<p><button class="btn" type="submit">Finish the sign-in for <b>{html.escape(r)}</b> '
                f'({html.escape(self.principals[r])})</button></p>'
                "</form>"
                for r in roles)
            which = ("A sign-in for this role was started in this browser:" if len(roles) == 1 else
                     "Sign-ins for these roles were started in this browser. Pick the one you just came back from:")
            return self._page(req, 200, "Finish the sign-in",
                              f"<p>Arcade for Hermes. {which}</p>" + buttons +
                              "<p><b>Only continue if you just signed in to the app yourself.</b> If a link or another site "
                              "brought you here, close this tab: continuing would connect someone else's account to the role.</p>")
        return self._page(req, 200, "Arcade for Hermes verifier",
                          f"<p>Running, {self.seconds_left()}s left. Open a link from <code>/arcade connect</code>; "
                          f"Arcade will send you back here when you have signed in.</p><p>Confirmed so far: {len(self.confirmations)}</p>")

    def _handle_start(self, req: BaseHTTPRequestHandler, secret: str) -> None:
        """A link from /arcade connect: mark this browser as having started that role, then go to Arcade."""
        old = self._session_id(req)
        sid = role = target = ""
        with self._state:
            entry = None
            for known in self._starts:
                if hmac.compare_digest(known.encode(), secret.encode("utf-8", "replace")):
                    entry = self._starts[known]
            if entry is not None:
                role, target = entry
                # A fresh id on every start: a cookie value someone learned or planted earlier stops working.
                started = [r for r in self._sessions.pop(old, []) if r != role] + [role]
                sid = secrets.token_urlsafe(32)
                self._sessions[sid] = started
                while len(self._sessions) > MAX_SESSIONS:
                    del self._sessions[next(iter(self._sessions))]
        if not target:
            return self._page(req, 403, "Link expired", "<p>That link is not one this verifier gave out, or the verifier was "
                              "restarted since. Run <code>/arcade connect</code> for fresh links.</p>")
        cookie = (f"{self.cookie_name}={sid}; Path=/; Max-Age={max(60, self.seconds_left())}; HttpOnly; SameSite=Lax")
        return self._redirect(req, 303, target, cookie=cookie)

    def _handle_post(self, req: BaseHTTPRequestHandler) -> None:
        if not self._host_ok(req, canonical=True):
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
        sid = self._session_id(req)
        role = form.get("role", "").strip()
        principal = self.principals.get(role)
        flow_id = form.get("flow_id", "").strip()
        if not sid or not principal or len(flow_id) > MAX_FLOW_ID or not self._redeem(sid, role, flow_id, form.get("token", "")):
            return self._page(req, 403, "Refused", "<p>That button was already used, has expired, or is not for a sign-in "
                              "this browser started. Open the link from <code>/arcade connect</code> again.</p>")
        if getattr(req, "server", None) is not self._server:
            self._give_back(sid, role, flow_id)
            return self._page(req, 503, "Stopped", "<p>This verifier was stopped.</p>")
        try:
            resp = self._client_factory().auth.confirm_user(flow_id=flow_id, user_id=principal)
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            refused = isinstance(status, int) and 400 <= status < 500
            if refused:
                self._give_back(sid, role, flow_id)      # Arcade said no: the person may pick again
            # Anything else (a timeout, a 5xx) may have gone through, so neither this flow nor that started
            # sign-in is offered again here.
            self.errors.append(f"{flow_id}: {type(exc).__name__}: {exc}")
            hint = ("If you started more than one role, go back and pick the one this sign-in was for." if refused else
                    "It may or may not have gone through. Run <code>/arcade connect</code> to see, and use its fresh link if needed.")
            return self._page(req, 502, "Arcade did not confirm",
                              f"<p>{html.escape(type(exc).__name__)}: {html.escape(str(exc)[:300])}</p><p>{hint}</p>")
        with self._state:
            if sid in self._sessions and not self._sessions[sid]:
                del self._sessions[sid]              # nothing left under way: the cookie is worth nothing now
        self.confirmations.append({"flow_id": flow_id, "user_id": principal, "auth_id": resp.auth_id, "ts": time.time()})
        next_uri = safe_next_uri(getattr(resp, "next_uri", None))
        if next_uri:
            return self._redirect(req, 303, next_uri)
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
