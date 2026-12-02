"""The custom user verifier: a sign-in is started from a local link, and finished only in that browser. No Arcade calls.

``Browser`` below is a cookie jar plus the headers a real browser sends. A sign-in goes: open the start
link (cookie, redirect to Arcade), come back with a flow id (the page for the roles this browser
started), press the button (a POST). Everything else that can reach the port is refused: a browser that
started nothing, another site's GET or POST, a guessed or replayed token, a foreign Origin or Host.
"""

from __future__ import annotations

import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from types import SimpleNamespace

import pytest

from arcade_for_hermes.verifier import SECURITY_HEADERS, Verifier, safe_next_uri

CONSENT = "https://cloud.arcade.dev/consent/abc"


class FakeAuth:
    def __init__(self):
        self.calls = []
        self.fail = False

    def confirm_user(self, *, flow_id, user_id):
        self.calls.append((flow_id, user_id))
        if self.fail:
            exc = RuntimeError("user_mismatch" if self.fail == 400 else "timed out")
            if self.fail == 400:
                exc.status_code = 400
            raise exc
        return SimpleNamespace(auth_id="ar_1", next_uri=f"https://cloud.arcade.dev/continue/{flow_id}")


@pytest.fixture
def verifier():
    auth = FakeAuth()
    client = SimpleNamespace(auth=auth)
    v = Verifier(lambda: client, {"cio": "bowser/cio", "reporter": "bowser/reporter"}, port=0, ttl_seconds=30)
    url = v.start()
    try:
        yield v, url, auth
    finally:
        v.stop()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def _send(req):
    try:
        resp = urllib.request.build_opener(_NoRedirect).open(req, timeout=5)
        return resp.status, dict(resp.headers), resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode()


def _get(url, headers=None):
    return _send(urllib.request.Request(url, headers=headers or {}))


def _post(url, fields, origin="", headers=None, content_type="application/x-www-form-urlencoded"):
    hdrs = {"Content-Type": content_type}
    if origin is not None:
        hdrs["Origin"] = origin or url.split("/confirm")[0]
    hdrs.update(headers or {})
    return _send(urllib.request.Request(url, data=urllib.parse.urlencode(fields).encode(), headers=hdrs, method="POST"))


def _tokens(body):
    return re.findall(r'name="token" value="([^"]+)"', body)


class Browser:
    """One browser: it keeps the verifier's cookie and sends it back, as a real one does."""

    def __init__(self, v, url):
        self.v, self.url, self.cookie = v, url, ""

    def _headers(self, extra=None):
        return {**({"Cookie": self.cookie} if self.cookie else {}), **(extra or {})}

    def start(self, role, consent=CONSENT):
        """Open a link from /arcade connect. Returns where the verifier sent the browser."""
        status, headers, _ = _get(self.v.start_link(role, consent), self._headers())
        assert status == 303
        if "Set-Cookie" in headers:
            self.cookie = headers["Set-Cookie"].split(";")[0]
        return headers["Location"]

    def back(self, flow_id="f-123"):
        """Arcade sends the browser back with a flow id. Returns (status, body)."""
        status, _, body = _get(self.url + f"/?flow_id={flow_id}", self._headers())
        return status, body

    def form(self, flow_id="f-123"):
        status, body = self.back(flow_id)
        assert status == 200, body
        return {"flow_id": flow_id, "token": _tokens(body)[0]}

    def press(self, fields, **kw):
        kw["headers"] = self._headers(kw.get("headers"))
        return _post(self.url + "/confirm", fields, **kw)

    def sign_in(self, role, flow_id="f-123"):
        self.start(role)
        return self.press({**self.form(flow_id), "role": role})


@pytest.fixture
def browser(verifier):
    v, url, _ = verifier
    return Browser(v, url)


# ------------------------------------------------------------------ the normal path
def test_status_page_without_flow(verifier):
    v, url, auth = verifier
    status, _, body = _get(url + "/")
    assert status == 200 and "Running" in body and auth.calls == []


def test_a_start_link_marks_the_browser_and_goes_to_arcade(verifier, browser):
    v, url, auth = verifier
    link = v.start_link("cio", CONSENT)
    assert link.startswith(url + "/start/") and len(link.rsplit("/", 1)[1]) >= 32
    status, headers, _ = _get(link)
    assert status == 303 and headers["Location"] == CONSENT
    cookie = headers["Set-Cookie"]
    assert cookie.startswith(v.cookie_name + "=") and "HttpOnly" in cookie and "SameSite=Lax" in cookie and "Path=/" in cookie
    assert auth.calls == []


def test_the_page_offers_only_the_role_this_browser_started(verifier, browser):
    v, url, auth = verifier
    browser.start("cio")
    status, body = browser.back()
    assert status == 200 and body.count('<form method="post" action="/confirm">') == 1
    assert 'name="role" value="cio"' in body and "bowser/cio" in body and "reporter" not in body
    assert "href=" not in body                      # no link confirms anything
    assert "Only continue if you just signed in to the app yourself" in body
    assert auth.calls == []


def test_a_full_sign_in_confirms_and_redirects(verifier, browser):
    v, url, auth = verifier
    status, headers, _ = browser.sign_in("cio")
    assert status == 303 and headers["Location"] == "https://cloud.arcade.dev/continue/f-123"
    assert auth.calls == [("f-123", "bowser/cio")]
    assert v.confirmations[0]["user_id"] == "bowser/cio"


def test_two_roles_started_in_one_browser_are_both_offered_and_each_finishes_once(verifier, browser):
    v, url, auth = verifier
    browser.start("cio")
    browser.start("reporter")
    status, body = browser.back("f-1")
    assert status == 200 and body.count("<form") == 2 and "Pick the one you just came back from" in body
    assert browser.press({**browser.form("f-1"), "role": "reporter"})[0] == 303
    status, body = browser.back("f-2")
    assert body.count("<form") == 1 and 'value="cio"' in body      # reporter is finished
    assert browser.press({**browser.form("f-2"), "role": "cio"})[0] == 303
    assert browser.back("f-3")[0] == 403                           # nothing left under way
    assert auth.calls == [("f-1", "bowser/reporter"), ("f-2", "bowser/cio")]


def test_a_start_link_can_be_opened_again(verifier, browser):
    """A browser may prefetch a link before the real visit; the second open must still work."""
    v, url, auth = verifier
    link = v.start_link("cio", CONSENT)
    assert _get(link)[0] == 303 and _get(link)[0] == 303


def test_status_page_does_not_name_who_was_confirmed(verifier, browser):
    v, url, auth = verifier
    browser.sign_in("cio")
    status, _, body = _get(url + "/")
    assert "Confirmed so far: 1" in body and "bowser/cio" not in body


def test_the_other_loopback_name_is_sent_to_the_one_the_cookie_lives_on(verifier):
    v, url, auth = verifier
    port = url.rsplit(":", 1)[1]
    status, headers, _ = _get(url + "/?flow_id=f-1", headers={"Host": f"localhost:{port}"})
    assert status == 307 and headers["Location"] == url + "/?flow_id=f-1"
    # Whatever the path, the redirect stays on this verifier.
    for path in ("//evil.example/", "/start/x?next=https://evil.example"):
        status, headers, _ = _get(url + path, headers={"Host": f"localhost:{port}"})
        assert status == 307 and headers["Location"].startswith(url + "/") and not headers["Location"].startswith(url + "//")


# ------------------------------------------------------------------ a browser that started nothing
def test_a_flow_arriving_in_a_browser_that_started_nothing_is_refused(verifier):
    """The link-holder attack: their flow id, your browser, no sign-in of yours under way."""
    v, url, auth = verifier
    status, _, body = _get(url + "/?flow_id=ATTACKER-FLOW")
    assert status == 403 and "Not started here" in body and _tokens(body) == [] and "<form" not in body
    assert auth.calls == []


def test_another_program_cannot_confirm_by_talking_to_the_port(verifier, browser):
    """It can forge every header a browser sends, but with no start link and no cookie it has no session."""
    v, url, auth = verifier
    forged = {"Origin": url, "Sec-Fetch-Site": "same-origin"}
    for cookie in ("", f"{v.cookie_name}=guess", f"{v.cookie_name}=" + "A" * 43):
        hdrs = {**forged, **({"Cookie": cookie} if cookie else {})}
        assert _get(url + "/?flow_id=f-1", headers=hdrs)[0] == 403
        for fields in ({"flow_id": "f-1", "token": "guess", "role": "cio"}, {"flow_id": "f-1", "role": "cio"}):
            assert _post(url + "/confirm", fields, headers=hdrs)[0] == 403
    for guess in ("", "guess", "A" * 43, "../x"):
        assert _get(url + f"/start/{guess}")[0] in (403, 404)
    assert auth.calls == [] and v._sessions == {}


def test_a_session_cannot_confirm_a_role_it_did_not_start(verifier, browser):
    v, url, auth = verifier
    browser.start("cio")
    form = browser.form("f-1")
    assert browser.press({**form, "role": "reporter"})[0] == 403
    assert browser.press({**form, "role": "intern"})[0] == 403
    assert auth.calls == []
    assert browser.press({**form, "role": "cio"})[0] == 303       # the refusals did not spend the token


def test_one_started_sign_in_finishes_one_flow_even_with_two_at_once(verifier, browser):
    """Two flows racing for the same started role: the second is refused before it reaches Arcade."""
    v, url, auth = verifier
    browser.start("cio")
    sid = browser.cookie.split("=", 1)[1]
    assert v._redeem(sid, "cio", "f-1", v._token(sid, "f-1")) is True
    assert v._redeem(sid, "cio", "f-2", v._token(sid, "f-2")) is False
    v._give_back(sid, "cio", "f-1")                  # Arcade said no to the first: the sign-in is usable again
    assert v._redeem(sid, "cio", "f-2", v._token(sid, "f-2")) is True


def test_every_start_gives_the_browser_a_new_session_id(verifier, browser):
    """A cookie value someone learned earlier stops working the next time the browser starts a sign-in."""
    v, url, auth = verifier
    browser.start("cio")
    stolen = browser.cookie
    browser.start("reporter")
    assert browser.cookie != stolen
    assert _get(url + "/?flow_id=f-1", headers={"Cookie": stolen})[0] == 403
    status, body = browser.back("f-1")
    assert status == 200 and body.count("<form") == 2             # both roles carried over to the new id


def test_a_finished_session_is_forgotten(verifier, browser):
    v, url, auth = verifier
    browser.sign_in("cio")
    assert v._sessions == {}


def test_a_planted_cookie_of_the_same_name_does_not_block_the_real_one(verifier, browser):
    v, url, auth = verifier
    browser.start("cio")
    real = browser.cookie
    browser.cookie = f"{v.cookie_name}=planted; {real}"
    assert browser.press({**browser.form("f-1"), "role": "cio"})[0] == 303


def test_a_cookie_another_loopback_server_saw_still_works_and_that_is_the_known_limit(verifier, browser):
    """Cookies ignore ports. This pins the documented limit so nobody reads the suite as proving otherwise."""
    v, url, auth = verifier
    browser.start("cio")
    thief = Browser(v, url)
    thief.cookie = browser.cookie
    assert thief.press({**thief.form("THEIR-FLOW"), "role": "cio"})[0] == 303
    assert auth.calls == [("THEIR-FLOW", "bowser/cio")]


def test_one_browsers_token_does_not_work_in_another(verifier):
    v, url, auth = verifier
    mine, theirs = Browser(v, url), Browser(v, url)
    mine.start("cio")
    theirs.start("cio")
    form = mine.form("f-1")
    assert theirs.form("f-1")["token"] != form["token"]
    assert theirs.press({**form, "role": "cio"})[0] == 403
    assert auth.calls == []


def test_a_finished_sign_in_cannot_be_reused_for_another_flow(verifier, browser):
    v, url, auth = verifier
    assert browser.sign_in("cio", "f-mine")[0] == 303
    assert browser.back("ATTACKER-FLOW")[0] == 403
    assert auth.calls == [("f-mine", "bowser/cio")]


def test_start_link_refuses_what_it_cannot_stand_behind(verifier):
    v, url, auth = verifier
    for role, consent in (("intern", CONSENT), ("cio", "http://cloud.arcade.dev/x"), ("cio", "javascript:alert(1)"),
                          ("cio", "https://cloud.arcade.dev/\r\nX: y"), ("cio", "")):
        with pytest.raises(ValueError):
            v.start_link(role, consent)
    v.stop()
    with pytest.raises(ValueError, match="not running"):
        v.start_link("cio", CONSENT)


# ------------------------------------------------------------------ what another site can send
def test_the_reported_attack_a_bare_cross_site_get_confirms_nothing(verifier, browser):
    """Pylon #2411: GET /confirm?flow_id=...&role=... from any page used to confirm an attacker's flow."""
    v, url, auth = verifier
    browser.start("cio")
    token = browser.form("f-1")["token"]
    for path in ("/confirm?flow_id=f-1&role=cio", "/confirm/guess?flow_id=f-1&role=cio",
                 f"/confirm/{token}?flow_id=f-1&role=cio", f"/confirm?flow_id=f-1&token={token}&role=cio"):
        status, headers, _ = _get(url + path, browser._headers())
        assert status == 405 and headers["Allow"] == "POST"
    assert auth.calls == [] and v.confirmations == []


def test_a_post_without_a_token_or_with_a_guess_is_refused(verifier, browser):
    v, url, auth = verifier
    browser.start("cio")
    browser.form("f-1")
    for fields in ({"role": "cio"}, {"flow_id": "f-1", "role": "cio"}, {"flow_id": "f-1", "token": "", "role": "cio"},
                   {"flow_id": "f-1", "token": "guess", "role": "cio"}, {"token": "guess", "role": "cio"},
                   {"flow_id": "f-1", "token": "é" * 64, "role": "cio"}):
        assert browser.press(fields)[0] == 403
    assert auth.calls == []


def test_a_token_works_once(verifier, browser):
    v, url, auth = verifier
    browser.start("cio")
    browser.start("reporter")
    form = browser.form("f-1")
    assert browser.press({**form, "role": "cio"})[0] == 303
    assert browser.press({**form, "role": "reporter"})[0] == 403
    assert auth.calls == [("f-1", "bowser/cio")]


def test_a_flow_confirms_once_even_from_a_fresh_page(verifier, browser):
    v, url, auth = verifier
    browser.start("cio")
    browser.start("reporter")
    assert browser.press({**browser.form("f-1"), "role": "cio"})[0] == 303
    status, body = browser.back("f-1")
    assert status == 409 and _tokens(body) == []
    assert auth.calls == [("f-1", "bowser/cio")]


def test_a_token_is_for_its_own_flow_only(verifier, browser):
    v, url, auth = verifier
    browser.start("cio")
    mine, theirs = browser.form("f-mine"), browser.form("f-theirs")
    assert mine["token"] != theirs["token"]
    assert browser.press({"flow_id": "f-theirs", "token": mine["token"], "role": "cio"})[0] == 403
    assert auth.calls == []


def test_loading_pages_cannot_knock_out_a_page_that_is_already_open(verifier, browser):
    """Another site can make the browser load pages here; that must not spoil the real one."""
    v, url, auth = verifier
    browser.start("cio")
    mine = browser.form("f-mine")
    assert browser.form("f-mine") == mine            # the same flow again, a second tab
    for i in range(200):
        _get(url + f"/?flow_id=noise-{i}")
        _get(url + f"/start/noise-{i}")
    assert browser.press({**mine, "role": "cio"})[0] == 303
    assert auth.calls == [("f-mine", "bowser/cio")]


def test_a_cross_site_post_is_refused_even_with_the_cookie_and_a_valid_token(verifier, browser):
    v, url, auth = verifier
    browser.start("cio")
    form = {**browser.form("f-1"), "role": "cio"}
    port = url.rsplit(":", 1)[1]
    for origin in ("https://evil.example", "null", "http://127.0.0.1:1", "http://127.0.0.1", f"https://127.0.0.1:{port}",
                   f"http://127.0.0.1:{port}.evil.example", f"http://[::1]:{port}", f"http://localhost:{port}", None):
        assert browser.press(form, origin=origin)[0] == 403
    for site in ("cross-site", "same-site", "none"):
        assert browser.press(form, headers={"Sec-Fetch-Site": site})[0] == 403
    assert auth.calls == []
    # None of those spent the token: the real page still works.
    assert browser.press(form, headers={"Sec-Fetch-Site": "same-origin"})[0] == 303


def test_a_post_that_is_not_a_form_is_refused(verifier, browser):
    v, url, auth = verifier
    browser.start("cio")
    form = {**browser.form("f-1"), "role": "cio"}
    for ctype in ("text/plain", "multipart/form-data; boundary=x", "application/json"):
        assert browser.press(form, content_type=ctype)[0] == 415
    assert auth.calls == []


def test_an_oversized_post_is_refused(verifier, browser):
    v, url, auth = verifier
    assert browser.press({"token": "x" * 10000, "role": "cio"})[0] == 413
    assert auth.calls == []


def test_a_foreign_host_header_is_refused(verifier, browser):
    v, url, auth = verifier
    browser.start("cio")
    form = {**browser.form("f-1"), "role": "cio"}
    port = url.rsplit(":", 1)[1]
    for host in ("evil.example", f"evil.example:{port}", "127.0.0.1", "127.0.0.1:1", f"127.0.0.1.evil.example:{port}"):
        assert _get(url + "/?flow_id=f-2", headers=browser._headers({"Host": host}))[0] == 421
        assert browser.press(form, headers={"Host": host})[0] == 421
    assert browser.press(form, headers={"Host": f"localhost:{port}"})[0] == 421     # a POST is never redirected
    assert auth.calls == []


def test_every_page_forbids_framing_and_caching(verifier, browser):
    v, url, auth = verifier
    link = v.start_link("cio", CONSENT)
    browser.start("cio")
    form = {**browser.form("f-1"), "role": "cio"}
    pages = [_get(url + "/"), _get(url + "/?flow_id=f-9"), _get(url + "/?flow_id=f-9", browser._headers()),
             _get(url + "/confirm"), _get(url + "/nope"), _get(link), _get(url + "/start/guess"),
             browser.press({"flow_id": "f-1", "token": "guess", "role": "cio"}), browser.press(form)]
    assert [p[0] for p in pages] == [200, 403, 200, 405, 404, 303, 403, 403, 303]
    for _, headers, _ in pages:
        for name, value in SECURITY_HEADERS:
            assert headers[name] == value
        assert headers["X-Frame-Options"] == "DENY"
        assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
        assert headers["Cache-Control"] == "no-store"


def test_the_flow_id_is_escaped_and_bounded(verifier, browser):
    v, url, auth = verifier
    browser.start("cio")
    status, body = browser.back(urllib.parse.quote('"><script>alert(1)</script>'))
    assert status == 200 and "<script>" not in body and "&lt;script&gt;" in body
    assert browser.back("a" * 600)[0] == 400


def test_arcade_refusing_leaves_the_flow_open_for_another_try(verifier, browser):
    v, url, auth = verifier
    browser.start("cio")
    browser.start("reporter")
    auth.fail = 400                                  # Arcade's user_mismatch: the wrong role was picked
    form = browser.form("f-1")
    assert browser.press({**form, "role": "cio"})[0] == 502
    assert v.confirmations == [] and len(v.errors) == 1
    auth.fail = False
    assert browser.press({**form, "role": "reporter"})[0] == 303
    assert 'value="cio"' in browser.back("f-2")[1]   # the role Arcade refused is still under way


def test_an_unclear_answer_from_arcade_closes_the_flow_here(verifier, browser):
    """A timeout may have gone through, so the same flow is not sent to Arcade a second time."""
    v, url, auth = verifier
    browser.start("cio")
    browser.start("reporter")
    auth.fail = True
    form = browser.form("f-1")
    status, _, body = browser.press({**form, "role": "cio"})
    assert status == 502 and "may or may not have gone through" in body
    auth.fail = False
    assert browser.press({**form, "role": "reporter"})[0] == 403
    assert browser.back("f-1")[0] == 409
    assert auth.calls == [("f-1", "bowser/cio")]


def test_a_confirm_that_arrives_as_the_run_stops_is_not_sent(verifier, browser):
    v, url, auth = verifier
    browser.start("cio")
    form = browser.form("f-1")
    secret = v._secret
    v._secret = b""                                  # what stop() does
    assert browser.press({**form, "role": "cio"})[0] == 403
    v._secret = secret
    assert auth.calls == []


def test_nothing_from_an_earlier_run_works_in_the_next(verifier, browser):
    v, url, auth = verifier
    link = v.start_link("cio", CONSENT)
    browser.start("cio")
    form = browser.form("f-1")
    v.stop()
    url = browser.url = v.start()
    assert _get(link.replace(link.split("/start/")[0], url))[0] == 403          # the start link
    assert browser.back("f-1")[0] == 403                                         # the browser session
    assert browser.press({**form, "role": "cio"})[0] == 403                      # the token
    assert auth.calls == []


def test_a_connection_held_open_across_stop_cannot_act_afterwards(verifier, browser):
    """Open a socket, let the run stop, then send the request: it gets 503 and confirms nothing."""
    v, url, auth = verifier
    browser.start("cio")
    form = browser.form("f-1")
    host, port = url.split("//")[1].split(":")
    body = urllib.parse.urlencode({**form, "role": "cio"}).encode()
    with socket.create_connection((host, int(port)), timeout=5) as held:
        time.sleep(0.2)                              # the server has accepted it and is waiting for the request
        v._server, live = None, v._server            # what stop() does first
        try:
            held.sendall(b"POST /confirm HTTP/1.1\r\nHost: " + f"{host}:{port}".encode() + b"\r\nOrigin: " + url.encode()
                         + b"\r\nCookie: " + browser.cookie.encode()
                         + b"\r\nContent-Type: application/x-www-form-urlencoded\r\nContent-Length: "
                         + str(len(body)).encode() + b"\r\n\r\n" + body)
            assert held.recv(64).split(b" ")[1] == b"503"
        finally:
            v._server = live
    assert auth.calls == []


def test_other_methods_are_refused_with_the_same_headers(verifier):
    v, url, auth = verifier
    for method in ("HEAD", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "BREW"):
        status, headers, _ = _send(urllib.request.Request(url + "/confirm", method=method))
        assert status in (405, 501) and headers["X-Frame-Options"] == "DENY" and headers["Cache-Control"] == "no-store"
    assert auth.calls == []


def test_a_head_response_has_no_body_and_a_malformed_request_gets_the_headers(verifier):
    v, url, auth = verifier
    host, port = url.split("//")[1].split(":")
    for raw, code in ((f"HEAD / HTTP/1.1\r\nHost: {host}:{port}\r\nConnection: close\r\n\r\n", b"405"),
                      ("GET / HTTP/1.1\r\nX: " + "a" * 70000 + "\r\n\r\n", b"431")):
        with socket.create_connection((host, int(port)), timeout=5) as c:
            c.sendall(raw.encode())
            data = b""
            while chunk := c.recv(4096):
                data += chunk
        head, _, body = data.partition(b"\r\n\r\n")
        assert head.split(b" ")[1] == code and b"X-Frame-Options: DENY" in head
        if code == b"405":
            assert body == b""


def test_a_slow_request_is_dropped(verifier, monkeypatch):
    v, url, auth = verifier
    host, port = url.split("//")[1].split(":")
    monkeypatch.setattr(v._server.RequestHandlerClass, "timeout", 0.3)
    with socket.create_connection((host, int(port)), timeout=5) as slow:
        slow.sendall(b"POST /confirm HTTP/1.1\r\nHost: x\r\n")       # never finishes its headers
        assert slow.recv(64) == b""                                  # closed by the server


@pytest.mark.parametrize("uri,ok", [
    ("https://cloud.arcade.dev/continue/f-1?x=1", True),
    ("http://cloud.arcade.dev/continue", False), ("javascript:alert(1)", False), ("//evil.example", False),
    ("https://cloud.arcade.dev/\r\nX-Injected: yes", False), ("https://cloud.arcade.dev/ a", False),
    ("https://cloud.arcade.dev/é", False), ("https://", False), ("https://[bad", False), ("", False), (None, False),
])
def test_only_a_plain_https_next_uri_is_followed(uri, ok):
    assert bool(safe_next_uri(uri)) is ok


def test_a_next_uri_that_is_not_https_is_not_followed(verifier, browser):
    v, url, auth = verifier
    auth.confirm_user = lambda *, flow_id, user_id: SimpleNamespace(auth_id="ar_1", next_uri="javascript:alert(1)")
    status, headers, body = browser.sign_in("cio")
    assert status == 200 and "Location" not in headers and "Confirmed" in body


def test_sessions_and_start_links_are_capped(verifier):
    v, url, auth = verifier
    first = Browser(v, url)
    first.start("cio")
    for _ in range(70):
        Browser(v, url).start("cio")
    assert len(v._sessions) == 64 and first.back("f-1")[0] == 403
    for _ in range(300):
        v.start_link("cio", CONSENT)
    assert len(v._starts) == 256


# ------------------------------------------------------------------ where and when it may run
def test_start_is_idempotent_and_stop_ends_it(verifier):
    v, url, auth = verifier
    assert v.start() == url and v.running
    v.stop()
    assert not v.running


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.20", "example.com", "::", "::1", "[::1]"])
def test_it_refuses_to_start_off_loopback(host):
    v = Verifier(lambda: None, {"cio": "bowser/cio"}, host=host, port=0)
    with pytest.raises(ValueError, match="loopback"):
        v.start()
    assert not v.running


def test_it_refuses_to_start_behind_a_public_url():
    v = Verifier(lambda: None, {"cio": "bowser/cio"}, port=0, public_url="https://abc.ngrok.app")
    with pytest.raises(ValueError, match="verifier_public_url"):
        v.start()
    assert not v.running


def test_an_old_runs_ttl_does_not_stop_a_later_run():
    v = Verifier(lambda: None, {"cio": "bowser/cio"}, port=0, ttl_seconds=30)
    v.start()
    old = v._server
    v.stop()
    v.start()
    try:
        v._stop(old)                                 # the first run's TTL firing late, after a restart
        assert v.running
        v._stop(v._server)                           # this run's own TTL
        assert not v.running
    finally:
        v.stop()


def test_the_ttl_stops_it():
    v = Verifier(lambda: None, {"cio": "bowser/cio"}, port=0, ttl_seconds=1)
    v.start()
    time.sleep(1.5)
    assert not v.running


def test_a_non_loopback_verifier_host_warns(caplog):
    from arcade_for_hermes.runtime import Runtime
    with caplog.at_level("WARNING"):
        Runtime(verifier_host="0.0.0.0")
    assert "not loopback" in caplog.text
    caplog.clear()
    with caplog.at_level("WARNING"):
        Runtime(verifier_public_url="https://abc.ngrok.app")
    assert "verifier_public_url is no longer supported" in caplog.text
    caplog.clear()
    with caplog.at_level("WARNING"):
        Runtime()
    assert caplog.text == ""


# ------------------------------------------------------------------ /arcade connect and the links it gives out
def _commands(tmp_path, monkeypatch):
    from pathlib import Path

    import arcade_for_hermes.commands as commands_mod
    from arcade_for_hermes.commands import Commands
    from arcade_for_hermes.runtime import Runtime

    def authorize(*, tool_name, user_id):
        return SimpleNamespace(status="pending", url=f"https://cloud.arcade.dev/consent/{tool_name}/{user_id}")

    monkeypatch.setattr(commands_mod, "get_client", lambda: SimpleNamespace(tools=SimpleNamespace(authorize=authorize)))
    policy = Path(__file__).resolve().parent / "fixtures" / "bowser_policy.yaml"
    runtime = Runtime(policy_path=str(policy), receipts_path=str(tmp_path / "r.jsonl"), verifier_port=0)
    return Commands(runtime), runtime


def test_connect_without_the_verifier_gives_no_links_and_says_why(tmp_path, monkeypatch):
    cmds, runtime = _commands(tmp_path, monkeypatch)
    out = cmds.connect()
    assert "EXPERIMENTAL" in out and "NOT running" in out and "/arcade verifier start" in out
    assert "https://" not in out and "0 link(s)" in out
    assert not runtime._verifier.running


def test_connect_with_the_verifier_gives_start_links_never_arcades_own(tmp_path, monkeypatch):
    cmds, runtime = _commands(tmp_path, monkeypatch)
    try:
        assert "Verifier running at http://127.0.0.1:" in cmds.verifier("start")
        out = cmds.connect()
        v = runtime._verifier
        links = re.findall(r"open as (\S+): (\S+)", out)
        assert links and all(link.startswith(v.url + "/start/") for _, link in links)
        assert "cloud.arcade.dev" not in out and f"{len(links)} link(s)" in out
        # Each link starts its own role and goes on to that role's consent link.
        principal, link = links[0]
        status, headers, _ = _get(link)
        assert status == 303 and headers["Location"].endswith("/" + principal)
    finally:
        cmds.verifier("stop")
    assert not runtime._verifier.running


def test_status_says_per_role_principals_are_experimental(tmp_path, monkeypatch):
    cmds, _ = _commands(tmp_path, monkeypatch)
    assert "per-role principals are experimental" in cmds.status()


def test_connect_takes_a_tool_name_for_scopes_the_connect_tool_did_not_ask_for(tmp_path, monkeypatch):
    cmds, runtime = _commands(tmp_path, monkeypatch)
    try:
        cmds.verifier("start")
        out = cmds.connect("GoogleDocs.GetDocumentById")
        links = re.findall(r"open as (\S+): (\S+)", out)
        assert links and "/ github" not in out
        principal, link = links[0]
        assert _get(link)[1]["Location"].endswith(f"/GoogleDocs.GetDocumentById/{principal}")
        assert "not a tool of any toolkit" in cmds.connect("Nope.Tool")
    finally:
        cmds.verifier("stop")
