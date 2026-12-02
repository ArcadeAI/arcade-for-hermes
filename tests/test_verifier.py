"""The custom user verifier: picks a role for a flow, confirms it with Arcade, forwards to next_uri. No network.

Confirming is a POST from the verifier's own page with a one-time token for that flow. Everything a
second site could send (a bare GET, a guessed or replayed token, a foreign Origin or Host) is refused.
"""

from __future__ import annotations

import re
import time
import urllib.error
import urllib.parse
import urllib.request
from types import SimpleNamespace

import pytest

from arcade_for_hermes.verifier import SECURITY_HEADERS, Verifier, safe_next_uri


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


def _open_flow(url, flow_id="f-123"):
    """What the browser does when Arcade sends it back: load the page for this flow, read its form."""
    status, _, body = _get(url + f"/?flow_id={flow_id}")
    assert status == 200
    return {"flow_id": flow_id, "token": _tokens(body)[0]}


# ------------------------------------------------------------------ the normal path
def test_status_page_without_flow(verifier):
    v, url, auth = verifier
    status, _, body = _get(url + "/")
    assert status == 200 and "Running" in body and auth.calls == []


def test_status_page_does_not_name_who_was_confirmed(verifier):
    v, url, auth = verifier
    _post(url + "/confirm", {**_open_flow(url), "role": "cio"})
    status, _, body = _get(url + "/")
    assert "Confirmed so far: 1" in body and "bowser/cio" not in body


def test_flow_page_lists_roles_as_post_forms(verifier):
    v, url, auth = verifier
    status, _, body = _get(url + "/?flow_id=f-123")
    assert status == 200 and "bowser/cio" in body and "bowser/reporter" in body
    assert body.count('<form method="post" action="/confirm">') == 2
    assert 'name="role" value="cio"' in body and 'name="role" value="reporter"' in body
    assert "href=" not in body                      # no link confirms anything
    assert "Only continue if you opened this sign-in yourself" in body
    assert auth.calls == []


def test_confirm_calls_arcade_and_redirects(verifier):
    v, url, auth = verifier
    status, headers, _ = _post(url + "/confirm", {**_open_flow(url), "role": "cio"})
    assert status == 303 and headers["Location"] == "https://cloud.arcade.dev/continue/f-123"
    assert auth.calls == [("f-123", "bowser/cio")]
    assert v.confirmations[0]["user_id"] == "bowser/cio"


def test_a_next_uri_that_is_not_https_is_not_followed(verifier):
    v, url, auth = verifier
    auth.confirm_user = lambda *, flow_id, user_id: SimpleNamespace(auth_id="ar_1", next_uri="javascript:alert(1)")
    status, headers, body = _post(url + "/confirm", {**_open_flow(url), "role": "cio"})
    assert status == 200 and "Location" not in headers and "Confirmed" in body


def test_unknown_role_is_refused_and_does_not_spend_the_token(verifier):
    v, url, auth = verifier
    token = _open_flow(url, "f-1")
    status, _, _ = _post(url + "/confirm", {**token, "role": "intern"})
    assert status == 400 and auth.calls == []
    status, _, _ = _post(url + "/confirm", {**token, "role": "cio"})
    assert status == 303 and auth.calls == [("f-1", "bowser/cio")]


def test_start_is_idempotent_and_stop_ends_it(verifier):
    v, url, auth = verifier
    assert v.start() == url and v.running
    v.stop()
    assert not v.running


# ------------------------------------------------------------------ what another site can send
def test_the_reported_attack_a_bare_cross_site_get_confirms_nothing(verifier):
    """Pylon #2411: GET /confirm?flow_id=...&role=... from any page used to confirm an attacker's flow."""
    v, url, auth = verifier
    token = _open_flow(url, "f-1")
    for path in ("/confirm?flow_id=f-1&role=cio", "/confirm/guess?flow_id=f-1&role=cio",
                 f"/confirm/{token['token']}?flow_id=f-1&role=cio", f"/confirm?flow_id=f-1&token={token['token']}&role=cio"):
        status, headers, _ = _get(url + path)
        assert status == 405 and headers["Allow"] == "POST"
    assert auth.calls == [] and v.confirmations == []


def test_a_post_without_a_token_or_with_a_guess_is_refused(verifier):
    v, url, auth = verifier
    _open_flow(url, "f-1")
    for fields in ({"role": "cio"}, {"flow_id": "f-1", "role": "cio"}, {"flow_id": "f-1", "token": "", "role": "cio"},
                   {"flow_id": "f-1", "token": "guess", "role": "cio"}, {"token": "guess", "role": "cio"},
                   {"flow_id": "f-1", "token": "é" * 64, "role": "cio"}):
        status, _, _ = _post(url + "/confirm", fields)
        assert status == 403
    assert auth.calls == []


def test_a_token_works_once(verifier):
    v, url, auth = verifier
    token = _open_flow(url, "f-1")
    assert _post(url + "/confirm", {**token, "role": "cio"})[0] == 303
    assert _post(url + "/confirm", {**token, "role": "reporter"})[0] == 403
    assert auth.calls == [("f-1", "bowser/cio")]


def test_a_flow_confirms_once_even_from_a_fresh_page(verifier):
    v, url, auth = verifier
    assert _post(url + "/confirm", {**_open_flow(url, "f-1"), "role": "cio"})[0] == 303
    status, _, body = _get(url + "/?flow_id=f-1")
    assert status == 409 and _tokens(body) == []
    assert auth.calls == [("f-1", "bowser/cio")]


def test_a_token_is_for_its_own_flow_only(verifier):
    v, url, auth = verifier
    mine, theirs = _open_flow(url, "f-mine"), _open_flow(url, "f-theirs")
    assert mine["token"] != theirs["token"]
    assert _post(url + "/confirm", {"flow_id": "f-theirs", "token": mine["token"], "role": "cio"})[0] == 403
    assert auth.calls == []


def test_loading_pages_cannot_knock_out_a_page_that_is_already_open(verifier):
    """Another site can make the browser load pages here; that must not spoil the real one."""
    v, url, auth = verifier
    mine = _open_flow(url, "f-mine")
    assert _open_flow(url, "f-mine") == mine         # the same flow again, a second tab
    for i in range(200):
        _get(url + f"/?flow_id=noise-{i}")
    assert _post(url + "/confirm", {**mine, "role": "cio"})[0] == 303
    assert auth.calls == [("f-mine", "bowser/cio")]


def test_a_cross_site_post_is_refused_even_with_a_valid_token(verifier):
    v, url, auth = verifier
    token = _open_flow(url, "f-1")
    port = url.rsplit(":", 1)[1]
    for origin in ("https://evil.example", "null", "http://127.0.0.1:1", "http://127.0.0.1", f"https://127.0.0.1:{port}",
                   f"http://127.0.0.1:{port}.evil.example", f"http://[::1]:{port}", None):
        assert _post(url + "/confirm", {**token, "role": "cio"}, origin=origin)[0] == 403
    for site in ("cross-site", "same-site", "none"):
        assert _post(url + "/confirm", {**token, "role": "cio"}, headers={"Sec-Fetch-Site": site})[0] == 403
    assert auth.calls == []
    # None of those spent the token: the real page still works.
    assert _post(url + "/confirm", {**token, "role": "cio"}, headers={"Sec-Fetch-Site": "same-origin"})[0] == 303


def test_a_post_that_is_not_a_form_is_refused(verifier):
    v, url, auth = verifier
    token = _open_flow(url, "f-1")
    for ctype in ("text/plain", "multipart/form-data; boundary=x", "application/json"):
        assert _post(url + "/confirm", {**token, "role": "cio"}, content_type=ctype)[0] == 415
    assert auth.calls == []


def test_an_oversized_post_is_refused(verifier):
    v, url, auth = verifier
    assert _post(url + "/confirm", {"token": "x" * 10000, "role": "cio"})[0] == 413
    assert auth.calls == []


def test_a_foreign_host_header_is_refused(verifier):
    v, url, auth = verifier
    token = _open_flow(url, "f-1")
    port = url.rsplit(":", 1)[1]
    for host in ("evil.example", f"evil.example:{port}", "127.0.0.1", "127.0.0.1:1", f"127.0.0.1.evil.example:{port}"):
        assert _get(url + "/?flow_id=f-2", headers={"Host": host})[0] == 421
        assert _post(url + "/confirm", {**token, "role": "cio"}, headers={"Host": host})[0] == 421
    assert auth.calls == []


def test_every_page_forbids_framing_and_caching(verifier):
    v, url, auth = verifier
    token = _open_flow(url, "f-1")
    pages = [_get(url + "/"), _get(url + "/?flow_id=f-9"), _get(url + "/confirm"), _get(url + "/nope"),
             _post(url + "/confirm", {"token": "guess", "role": "cio"}),
             _post(url + "/confirm", {**token, "role": "cio"})]
    assert [p[0] for p in pages] == [200, 200, 405, 404, 403, 303]
    for _, headers, _ in pages:
        for name, value in SECURITY_HEADERS:
            assert headers[name] == value
        assert headers["X-Frame-Options"] == "DENY"
        assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
        assert headers["Cache-Control"] == "no-store"


def test_the_flow_id_is_escaped_and_bounded(verifier):
    v, url, auth = verifier
    status, _, body = _get(url + "/?flow_id=" + urllib.parse.quote('"><script>alert(1)</script>'))
    assert status == 200 and "<script>" not in body and "&lt;script&gt;" in body
    assert _get(url + "/?flow_id=" + "a" * 600)[0] == 400


def test_arcade_refusing_leaves_the_flow_open_for_another_try(verifier):
    v, url, auth = verifier
    auth.fail = 400                                  # Arcade's user_mismatch: the wrong role was picked
    form = _open_flow(url, "f-1")
    assert _post(url + "/confirm", {**form, "role": "cio"})[0] == 502
    assert v.confirmations == [] and len(v.errors) == 1
    auth.fail = False
    assert _post(url + "/confirm", {**form, "role": "reporter"})[0] == 303


def test_an_unclear_answer_from_arcade_closes_the_flow_here(verifier):
    """A timeout may have gone through, so the same flow is not sent to Arcade a second time."""
    v, url, auth = verifier
    auth.fail = True
    form = _open_flow(url, "f-1")
    status, _, body = _post(url + "/confirm", {**form, "role": "cio"})
    assert status == 502 and "may or may not have gone through" in body
    auth.fail = False
    assert _post(url + "/confirm", {**form, "role": "reporter"})[0] == 403
    assert _get(url + "/?flow_id=f-1")[0] == 409
    assert auth.calls == [("f-1", "bowser/cio")]


def test_a_confirm_that_arrives_as_the_run_stops_is_not_sent(verifier):
    v, url, auth = verifier
    form = _open_flow(url, "f-1")
    secret = v._secret
    v._secret = b""                                  # what stop() does
    assert _post(url + "/confirm", {**form, "role": "cio"})[0] == 403
    v._secret = secret
    assert auth.calls == []


def test_a_token_from_an_earlier_run_does_not_work_in_the_next(verifier):
    v, url, auth = verifier
    token = _open_flow(url, "f-1")
    v.stop()
    url = v.start()
    assert _post(url + "/confirm", {**token, "role": "cio"})[0] == 403
    assert auth.calls == []


def test_a_connection_held_open_across_stop_cannot_act_afterwards(verifier):
    """Open a socket, let the run stop, then send the request: it gets 503 and confirms nothing."""
    import socket
    v, url, auth = verifier
    token = _open_flow(url, "f-1")
    host, port = url.split("//")[1].split(":")
    body = urllib.parse.urlencode({**token, "role": "cio"}).encode()
    with socket.create_connection((host, int(port)), timeout=5) as held:
        time.sleep(0.2)                              # the server has accepted it and is waiting for the request
        v._server, live = None, v._server            # what stop() does first
        try:
            held.sendall(b"POST /confirm HTTP/1.1\r\nHost: " + f"{host}:{port}".encode() + b"\r\nOrigin: " + url.encode()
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
    import socket
    v, url, auth = verifier
    host, port = url.split("//")[1].split(":")
    for raw, code in ((f"HEAD / HTTP/1.1\r\nHost: {host}:{port}\r\nConnection: close\r\n\r\n", b"405"), ("GET / HTTP/1.1\r\nX: " + "a" * 70000 + "\r\n\r\n", b"431")):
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
    import socket
    v, url, auth = verifier
    host, port = url.split("//")[1].split(":")
    handler = v._server.RequestHandlerClass
    monkeypatch.setattr(handler, "timeout", 0.3)
    with socket.create_connection((host, int(port)), timeout=5) as slow:
        slow.sendall(b"POST /confirm HTTP/1.1\r\nHost: x\r\n")       # never finishes its headers
        assert slow.recv(64) == b""                                    # closed by the server


@pytest.mark.parametrize("uri,ok", [
    ("https://cloud.arcade.dev/continue/f-1?x=1", True),
    ("http://cloud.arcade.dev/continue", False), ("javascript:alert(1)", False), ("//evil.example", False),
    ("https://cloud.arcade.dev/\r\nX-Injected: yes", False), ("https://cloud.arcade.dev/ a", False),
    ("https://cloud.arcade.dev/\u00e9", False), ("https://", False), ("https://[bad", False), ("", False), (None, False),
])
def test_only_a_plain_https_next_uri_is_followed(uri, ok):
    assert bool(safe_next_uri(uri)) is ok


# ------------------------------------------------------------------ where it may run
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


# ------------------------------------------------------------------ it never starts by itself
def _commands(tmp_path, monkeypatch):
    from pathlib import Path

    import arcade_for_hermes.commands as commands_mod
    from arcade_for_hermes.commands import Commands
    from arcade_for_hermes.runtime import Runtime

    def authorize(*, tool_name, user_id):
        return SimpleNamespace(status="pending", url=f"https://consent/{tool_name}")

    monkeypatch.setattr(commands_mod, "get_client", lambda: SimpleNamespace(tools=SimpleNamespace(authorize=authorize)))
    policy = Path(__file__).resolve().parent / "fixtures" / "bowser_policy.yaml"
    runtime = Runtime(policy_path=str(policy), receipts_path=str(tmp_path / "r.jsonl"), verifier_port=0)
    return Commands(runtime), runtime


def test_connect_does_not_start_the_verifier_and_says_per_role_is_experimental(tmp_path, monkeypatch):
    cmds, runtime = _commands(tmp_path, monkeypatch)
    out = cmds.connect()
    assert "EXPERIMENTAL" in out and "NOT running" in out and "/arcade verifier start" in out
    assert runtime._verifier is not None and not runtime._verifier.running


def test_the_verifier_starts_only_when_asked(tmp_path, monkeypatch):
    cmds, runtime = _commands(tmp_path, monkeypatch)
    try:
        assert "Verifier running at http://127.0.0.1:" in cmds.verifier("start")
        assert "Custom user verifier running at" in cmds.connect()
    finally:
        cmds.verifier("stop")
    assert not runtime._verifier.running


def test_status_says_per_role_principals_are_experimental(tmp_path, monkeypatch):
    cmds, _ = _commands(tmp_path, monkeypatch)
    assert "per-role principals are experimental" in cmds.status()
