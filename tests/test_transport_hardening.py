"""Transport hardening: the API key must not follow a redirect, and an
attachment name must not be able to inject a multipart header."""
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from m00n_reporter.client import HttpClient

KEY = "m00n_secret_key"


def _start(handler_cls):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


@pytest.fixture
def redirect_pair():
    """A primary host answering 307 with a Location on a second host, plus the
    list of every request that second host actually received."""
    seen = []

    class Victim(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _record(self):
            length = int(self.headers.get("Content-Length", 0))
            while length > 0:
                length -= len(self.rfile.read(min(length, 65536)))
            seen.append({"path": self.path, "api_key": self.headers.get("X-API-Key")})
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = _record
        do_POST = _record
        do_PUT = _record

    victim_server, victim_url = _start(Victim)

    class Redirector(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            while length > 0:  # drain, so the client sees the response
                length -= len(self.rfile.read(min(length, 65536)))
            self.send_response(307)
            self.send_header("Location", victim_url + self.path)
            self.send_header("Content-Length", "0")
            self.end_headers()

    redirect_server, redirect_url = _start(Redirector)
    try:
        yield redirect_url, seen
    finally:
        for server in (redirect_server, victim_server):
            server.shutdown()
            server.server_close()


def test_post_json_does_not_deliver_the_key_to_a_redirect_target(redirect_pair):
    base, seen = redirect_pair
    client = HttpClient(base, KEY)
    try:
        resp = client.post_json("/api/ingest/v2/run/start", {"launch": "t"}, timeout=5.0)
    finally:
        client.close()
    assert seen == []
    assert resp["error"] == "HTTP 307"  # refused, not followed


def test_upload_multipart_does_not_deliver_the_key_to_a_redirect_target(redirect_pair):
    base, seen = redirect_pair
    client = HttpClient(base, KEY)
    try:
        resp = client.upload_multipart("/api/ingest/v2/attachment/upload", "run-1",
                                       "test-1", "log.txt", "text/plain", b"hello",
                                       timeout=5.0)
    finally:
        client.close()
    assert seen == []
    assert resp["error"] == "HTTP 307"


def test_upload_stream_does_not_deliver_the_key_to_a_redirect_target(redirect_pair, tmp_path):
    base, seen = redirect_pair
    path = tmp_path / "video.webm"
    path.write_bytes(b"x" * 1024)
    client = HttpClient(base, KEY)
    try:
        resp = client.upload_stream("/api/ingest/v2/attachment/stream", "run-1",
                                    "test-1", "video.webm", "video/webm", str(path),
                                    timeout=5.0)
    finally:
        client.close()
    assert seen == []
    assert resp["error"] == "HTTP 307"


# ---------------- multipart header injection ----------------

def _pre(filename, content_type="text/plain"):
    client = HttpClient("http://127.0.0.1:1", KEY)
    try:
        (pre, _tail), headers = client._build_multipart("run-1", "test-1", filename,
                                                        content_type, size=5)
    finally:
        client.close()
    return pre.decode("utf-8"), headers


def test_crlf_in_a_name_cannot_start_a_new_header():
    pre, _ = _pre("a\r\nX-Injected: 1\r\n\r\nevil.txt")
    assert not any(line.startswith("X-Injected") for line in pre.split("\r\n"))
    assert 'filename="a X-Injected: 1 evil.txt"' in pre


def test_bare_cr_and_bare_lf_are_neutralised():
    pre, _ = _pre("a\rb\nc.txt")
    assert 'filename="a b c.txt"' in pre


def test_quote_in_a_name_is_escaped():
    pre, _ = _pre('re"port.txt')
    assert 'filename="re\\"port.txt"' in pre


def test_backslash_in_a_name_is_escaped():
    pre, _ = _pre("re\\port.txt")
    assert 'filename="re\\\\port.txt"' in pre


def test_a_name_cannot_escape_its_own_escaping():
    # A trailing backslash would otherwise escape the closing quote.
    pre, _ = _pre("report\\")
    assert 'filename="report\\\\"\r\n' in pre


def test_crlf_in_a_content_type_cannot_start_a_new_header():
    pre, _ = _pre("log.txt", "text/plain\r\nX-Injected: 1")
    assert not any(line.startswith("X-Injected") for line in pre.split("\r\n"))
    assert "Content-Type: application/octet-stream\r\n" in pre


def test_content_type_with_parameters_falls_back_to_the_generic_one():
    pre, _ = _pre("log.txt", 'text/plain; charset="utf-8')
    assert "Content-Type: application/octet-stream\r\n" in pre


@pytest.mark.parametrize("ctype", [
    "", "   ", "notatype", "/", "a/", "/b", "text/plain\nX-Injected: 1",
])
def test_a_content_type_that_is_not_a_token_falls_back_to_the_generic_one(ctype):
    pre, _ = _pre("log.txt", ctype)
    assert "Content-Type: application/octet-stream\r\n" in pre


@pytest.mark.parametrize("ctype", ["text/plain\n", "  text/plain\r\n"])
def test_surrounding_whitespace_is_trimmed_off_a_valid_type(ctype):
    # Trimming leaves a valid token, so the type survives and the header stays
    # on one line.
    pre, _ = _pre("log.txt", ctype)
    assert "Content-Type: text/plain\r\n\r\n" in pre


def test_none_name_and_none_type_do_not_raise():
    pre, _ = _pre(None, None)
    assert 'filename=""' in pre
    assert "Content-Type: application/octet-stream\r\n" in pre


# ---------------- ordinary values must survive untouched ----------------

def test_an_ordinary_name_and_type_are_unchanged():
    pre, headers = _pre("test-results 1.log", "text/plain")
    assert 'filename="test-results 1.log"' in pre
    assert "Content-Type: text/plain\r\n" in pre
    assert headers["X-API-Key"] == KEY


@pytest.mark.parametrize("name", [
    "screenshot.png", "trace.zip", "report (2).html", "a.b.c_d-e.txt",
    "log [1].txt", "рапорт.txt", "測試.png", "emoji-name.png",
])
def test_common_names_pass_through_verbatim(name):
    pre, _ = _pre(name)
    assert f'filename="{name}"' in pre


@pytest.mark.parametrize("ctype", [
    "text/plain", "image/png", "video/webm", "application/octet-stream",
    "application/vnd.ms-excel", "application/x-tar", "text/x-log",
    "image/svg+xml", "application/json", "application/zip",
])
def test_common_content_types_pass_through_verbatim(ctype):
    pre, _ = _pre("f.bin", ctype)
    assert f"Content-Type: {ctype}\r\n" in pre


def test_a_hostile_name_still_uploads_as_one_intact_part(mock_ingest):
    base, rec = mock_ingest
    client = HttpClient(base, KEY)
    data = b"hello"
    try:
        resp = client.upload_multipart("/api/ingest/v2/attachment/upload", "run-1",
                                       "test-1", "a\r\nContent-Type: evil\r\n\r\nb.txt",
                                       "text/plain", data)
    finally:
        client.close()
    assert resp["ok"] is True
    req = rec.requests[-1]
    assert req["fields"] == {"runId": "run-1", "testId": "test-1"}
    assert len(req["files"]) == 1
    assert req["files"][0]["size"] == len(data)
    assert "\r" not in req["files"][0]["filename"]
    assert "\n" not in req["files"][0]["filename"]


def test_a_hostile_name_still_streams_as_one_intact_part(mock_ingest, tmp_path):
    base, rec = mock_ingest
    path = tmp_path / "clip.webm"
    path.write_bytes(b"y" * 2048)
    client = HttpClient(base, KEY)
    try:
        resp = client.upload_stream("/api/ingest/v2/attachment/stream", "run-1",
                                    "test-1", "a\r\nX-Injected: 1\r\n\r\nb.webm",
                                    "video/webm", str(path))
    finally:
        client.close()
    assert resp["ok"] is True
    req = rec.requests[-1]
    assert req["fields"] == {"runId": "run-1", "testId": "test-1"}
    assert len(req["files"]) == 1
    assert req["files"][0]["size"] == 2048
