import base64
import threading
import time
import requests
from http import HTTPStatus
from xtreamcodeserver.credentials.credentials import XTreamCodeCredentials
from xtreamcodeserver.entry.category import XTreamCodeCategory
from xtreamcodeserver.entry.entry import XTreamCodeType
from xtreamcodeserver.entry.vod import XTreamCodeVod
from xtreamcodeserver.providers.inmemory.credentials_provider import XTreamCodeCredentialsMemoryProvider
from xtreamcodeserver.providers.inmemory.entry_provider import XTreamCodeEntryMemoryProvider
from xtreamcodeserver.server import XTreamCodeServer, xml_escape, m3u_escape
from xtreamcodeserver.stream.httpstream import XTreamCodeHTTPStream, is_url_target_allowed
from http.server import BaseHTTPRequestHandler, HTTPServer
from xtreamcodeserver.stream.memorystream import XTreamCodeMemoryStream
from xtreamcodeserver.providers.inmemory.proxy_registry import XTreamCodeProxyMemoryRegistry
from xtreamcodeserver.utils.http_utils import HTTPUtils


class SlowMemoryStream(XTreamCodeMemoryStream):
    """Memory stream that blocks until released, to keep a stream slot busy."""
    gate = threading.Event()

    def clone(self):
        return SlowMemoryStream(self.m_data, self.m_mimetype, self.m_url)

    def read_chunk(self, chunk_size=8192):
        SlowMemoryStream.gate.wait(5)
        return super().read_chunk(chunk_size)


class TestSecurity:

    def setup_class(self):
        self.bind_port = 8087
        self.credentials = XTreamCodeCredentialsMemoryProvider()
        self.credentials.add_or_update_credentials(XTreamCodeCredentials("user1", "pass1", max_connections=1))
        self.credentials.add_or_update_credentials(XTreamCodeCredentials("user2", "pass2", max_connections=0))
        self.entry_provider = XTreamCodeEntryMemoryProvider()
        self.registry = XTreamCodeProxyMemoryRegistry(max_entries=2)
        self.server = XTreamCodeServer(self.entry_provider, None, self.credentials, self.registry)
        self.server.setup(bind_port=self.bind_port, max_auth_failures=3, auth_lockout_seconds=2)
        self.server.start()
        self.base_url = f"http://127.0.0.1:{self.bind_port}"

        category = XTreamCodeCategory(name="test", category_type=XTreamCodeType.VOD, category_id=1)
        category.add_entry(XTreamCodeVod(name="slow", extension="mkv", stream=SlowMemoryStream(b"0123456789", "video/x-matroska"), vod_id=2))
        category.add_entry(XTreamCodeVod(name="fast", extension="mkv", stream=XTreamCodeMemoryStream(b"movie_stream", "video/x-matroska"), vod_id=3))
        category.add_entry(XTreamCodeVod(name='evil" tvg-logo="x\nhttp://injected.example/injected.ts', extension="mkv", stream=XTreamCodeMemoryStream(b"x", "video/x-matroska"), vod_id=4))
        self.entry_provider.set_categories({1: category})

    def teardown_class(self):
        self.server.stop()

    # ---------------------------------------------------------------- /proxy/ SSRF

    def test_proxy_rejects_client_supplied_url(self):
        # The old scheme: base64(url) chosen by the client -> must not be accepted anymore
        for url in (f"{self.base_url}/user1/pass1", "http://127.0.0.1:1", "http://192.168.1.1"):
            b64 = base64.b64encode(url.encode()).decode()
            r = requests.get(f"{self.base_url}/proxy/user1/pass1/{b64}/segment.ts")
            assert r.status_code == HTTPStatus.NOT_FOUND
            b64url = base64.urlsafe_b64encode(url.encode()).decode()
            r = requests.get(f"{self.base_url}/proxy/user1/pass1/{b64url}/segment.ts")
            assert r.status_code == HTTPStatus.NOT_FOUND

    def test_proxy_rejects_unknown_token(self):
        r = requests.get(f"{self.base_url}/proxy/user1/pass1/doesnotexist/segment.ts")
        assert r.status_code == HTTPStatus.NOT_FOUND

    def test_proxy_rejects_unsafe_filename(self):
        token = self.registry.register(f"{self.base_url}/user1/pass1")
        r = requests.get(f"{self.base_url}/proxy/user1/pass1/{token}/..")
        assert r.status_code == HTTPStatus.NOT_FOUND

    def test_proxy_accepts_registered_token(self):
        token = self.registry.register(f"{self.base_url}/user1/pass1")
        r = requests.get(f"{self.base_url}/proxy/user1/pass1/{token}/xmltv.php")
        assert r.status_code == HTTPStatus.OK
        assert r.text.startswith("<?xml")

    def test_proxy_registry_is_bounded_and_opaque(self):
        registry = XTreamCodeProxyMemoryRegistry(max_entries=2)
        t1 = registry.register("http://upstream/live/u/p")
        assert registry.register("http://upstream/live/u/p") == t1
        assert "upstream" not in t1 and "u/p" not in t1
        registry.register("http://upstream/2")
        registry.register("http://upstream/3")
        assert registry.resolve(t1) is None  # Evicted (LRU)
        assert registry.resolve("http://upstream/3") is None  # A URL is not a token

    # ---------------------------------------------------------------- brute force

    def test_bruteforce_lockout(self):
        for _ in range(3):
            r = requests.get(f"{self.base_url}/player_api.php?username=user1&password=wrong")
            assert r.status_code == HTTPStatus.UNAUTHORIZED

        # Locked out: even the right password is refused during the lockout window
        r = requests.get(f"{self.base_url}/player_api.php?username=user1&password=pass1")
        assert r.status_code == HTTPStatus.TOO_MANY_REQUESTS

        time.sleep(2.2)
        r = requests.get(f"{self.base_url}/player_api.php?username=user1&password=pass1")
        assert r.status_code == HTTPStatus.OK

    def test_client_ip_behind_trusted_proxy(self):
        trusted = HTTPUtils.parse_networks(["127.0.0.0/8", "172.22.0.0/16"])
        # Peer is not a proxy: header ignored (forgeable)
        assert HTTPUtils.get_client_ip("8.8.8.8", "1.2.3.4", trusted) == "8.8.8.8"
        # Peer is the proxy: rightmost non-proxy hop is the client, a forged prefix is ignored
        assert HTTPUtils.get_client_ip("172.22.0.2", "1.2.3.4", trusted) == "1.2.3.4"
        assert HTTPUtils.get_client_ip("172.22.0.2", "9.9.9.9, 1.2.3.4", trusted) == "1.2.3.4"
        assert HTTPUtils.get_client_ip("172.22.0.2", "1.2.3.4, 172.22.0.3", trusted) == "1.2.3.4"
        # No header / malformed header / no trusted proxies: peer address
        assert HTTPUtils.get_client_ip("172.22.0.2", None, trusted) == "172.22.0.2"
        assert HTTPUtils.get_client_ip("172.22.0.2", "not-an-ip", trusted) == "172.22.0.2"
        assert HTTPUtils.get_client_ip("172.22.0.2", "1.2.3.4", []) == "172.22.0.2"

    # ---------------------------------------------------------------- base url / forwarded headers

    def test_forwarded_host_from_query_or_untrusted_peer_is_ignored(self):
        url = f"{self.base_url}/get.php?username=user1&password=pass1&X-Forwarded-Host=evil.example&X-Forwarded-Proto=https"
        r = requests.get(url, headers={"X-Forwarded-Host": "evil.example", "X-Forwarded-Proto": "https"})
        assert r.status_code == HTTPStatus.OK
        assert "evil.example" not in r.text
        assert f"{self.base_url}/user1/pass1/3.mkv" in r.text

        r = requests.get(f"{self.base_url}/player_api.php?username=user1&password=pass1", headers={"X-Forwarded-Host": "evil.example", "X-Forwarded-Proto": "https"})
        assert r.json()["server_info"]["url"] == "127.0.0.1"

    # ---------------------------------------------------------------- injection from upstream data

    def test_escaping_helpers(self):
        assert xml_escape('a"<b>&') == "a&quot;&lt;b&gt;&amp;"
        assert xml_escape(None) == ""
        assert m3u_escape('na"me\r\nhttp://x') == "na'me  http://x"
        assert m3u_escape(None) == ""

    def test_m3u_entry_name_cannot_inject_lines(self):
        r = requests.get(f"{self.base_url}/get.php?username=user1&password=pass1")
        lines = r.text.split("\n")
        assert not any(line.startswith("http://injected.example") for line in lines)
        # Every #EXTINF line is directly followed by one URL of this server
        for i, line in enumerate(lines):
            if line.startswith("#EXTINF"):
                assert lines[i + 1].startswith(self.base_url), lines[i + 1]
                assert 'tvg-logo="x' not in line

    # ---------------------------------------------------------------- log redaction

    def test_credentials_are_redacted_for_logs(self):
        redact = HTTPUtils.redact_credentials
        assert redact("/get.php?username=bob&password=s3cret&output=ts", "s3cret") == "/get.php?username=bob&password=***&output=ts"
        assert redact("/player_api.php?u=bob&p=s3cret", "s3cret") == "/player_api.php?u=bob&p=***"
        assert redact("/live/bob/s3cret/12.ts", "s3cret") == "/live/bob/***/12.ts"
        assert redact("/bob/s3cret/12.ts", "s3cret") == "/bob/***/12.ts"
        assert redact("/proxy/bob/s3cret/token/seg.ts", "s3cret") == "/proxy/bob/***/token/seg.ts"
        # Credentials unknown (failed login): every candidate segment is masked
        assert redact("/live/bob/guess/12.ts", mask_path_segments=True) == "/live/***/***/12.ts"
        assert redact("/get.php?username=bob&password=guess", mask_path_segments=True) == "/get.php?username=bob&password=***"

    # ---------------------------------------------------------------- upstream response headers / redirects

    def test_redirect_targets_must_be_public(self):
        assert is_url_target_allowed("http://127.0.0.1/x") is False
        assert is_url_target_allowed("http://localhost/x") is False
        assert is_url_target_allowed("http://192.168.1.1/x") is False
        assert is_url_target_allowed("http://169.254.169.254/latest/meta-data") is False
        assert is_url_target_allowed("ftp://8.8.8.8/x") is False
        assert is_url_target_allowed("http://8.8.8.8/x") is True
        assert is_url_target_allowed("http://127.0.0.1/x", allow_private=True) is True

    def test_upstream_response_headers_are_filtered_and_private_redirect_refused(self):
        class Upstream(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_GET(self):
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/data")
                    self.end_headers()
                    return
                body = b"data"
                self.send_response(200)
                self.send_header("Content-Type", "video/mp2t")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Set-Cookie", "session=secret")
                self.send_header("Content-Security-Policy", "default-src 'none'")
                self.send_header("X-Upstream-Internal", "leak")
                self.end_headers()
                self.wfile.write(body)

        upstream = HTTPServer(("127.0.0.1", 0), Upstream)
        upstream_url = f"http://127.0.0.1:{upstream.server_port}"
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        try:
            stream = XTreamCodeHTTPStream(f"{upstream_url}/data")
            assert stream.open("/live/user1/pass1/1.ts", {"Range": "bytes=0-", "Cookie": "mine=1", "X-Forwarded-For": "1.2.3.4"})
            headers = stream.get_http_headers()
            stream.close()
            assert headers["content-type"] == "video/mp2t"
            assert headers["content-length"] == "4"
            assert "set-cookie" not in headers
            assert "content-security-policy" not in headers
            assert "x-upstream-internal" not in headers

            # Redirect to a loopback address: refused by default, followed when explicitly allowed
            assert XTreamCodeHTTPStream(f"{upstream_url}/redirect").open("/x.ts", {}) is False
            stream = XTreamCodeHTTPStream(f"{upstream_url}/redirect", allow_private_redirects=True)
            assert stream.open("/x.ts", {}) is True
            assert stream.get_uri() == f"{upstream_url}/data"
            stream.close()
        finally:
            upstream.shutdown()
            upstream.server_close()

    def test_bruteforce_lockout_is_per_forwarded_client(self):
        server = XTreamCodeServer(self.entry_provider, None, self.credentials, XTreamCodeProxyMemoryRegistry())
        server.setup(bind_port=8089, max_auth_failures=2, auth_lockout_seconds=30, trusted_proxies=["127.0.0.0/8"])
        server.start()
        try:
            time.sleep(0.2)
            url_bad = "http://127.0.0.1:8089/player_api.php?username=user1&password=wrong"
            url_ok = "http://127.0.0.1:8089/player_api.php?username=user1&password=pass1"
            for _ in range(2):
                assert requests.get(url_bad, headers={"X-Forwarded-For": "10.1.1.1"}).status_code == HTTPStatus.UNAUTHORIZED
            # 10.1.1.1 is locked out ...
            assert requests.get(url_ok, headers={"X-Forwarded-For": "10.1.1.1"}).status_code == HTTPStatus.TOO_MANY_REQUESTS
            # ... another client behind the same proxy is not
            assert requests.get(url_ok, headers={"X-Forwarded-For": "10.2.2.2"}).status_code == HTTPStatus.OK
            # ... and a client forging the locked IP in front of its own does not get locked either
            assert requests.get(url_ok, headers={"X-Forwarded-For": "10.1.1.1, 10.3.3.3"}).status_code == HTTPStatus.OK

            # From a trusted proxy, X-Forwarded-Host/Proto define the public base url of the playlist
            r = requests.get("http://127.0.0.1:8089/get.php?username=user2&password=pass2",
                             headers={"X-Forwarded-Host": "iptv.example", "X-Forwarded-Proto": "https", "X-Forwarded-Port": "443"})
            assert "https://iptv.example/user2/pass2/3.mkv" in r.text
            r = requests.get("http://127.0.0.1:8089/get.php?username=user2&password=pass2",
                             headers={"X-Forwarded-Host": "evil.example/../", "X-Forwarded-Proto": "javascript"})
            assert "evil.example" not in r.text and "http://127.0.0.1:8089/user2/pass2/3.mkv" in r.text
        finally:
            server.stop()

    # ---------------------------------------------------------------- max_connections

    def test_max_connections_enforced(self):
        SlowMemoryStream.gate.clear()
        results = {}

        def first_stream():
            results["first"] = requests.get(f"{self.base_url}/movies/user1/pass1/2.mkv")

        t = threading.Thread(target=first_stream)
        t.start()

        for _ in range(50):  # Wait until the first stream holds its slot
            if self.server.get_active_stream_count("user1") == 1:
                break
            time.sleep(0.05)
        assert self.server.get_active_stream_count("user1") == 1

        # Second concurrent stream for the same account -> refused
        r = requests.get(f"{self.base_url}/movies/user1/pass1/3.mkv")
        assert r.status_code == HTTPStatus.TOO_MANY_REQUESTS

        # Non-stream endpoints are not counted
        r = requests.get(f"{self.base_url}/player_api.php?username=user1&password=pass1")
        assert r.status_code == HTTPStatus.OK

        SlowMemoryStream.gate.set()
        t.join(5)
        assert results["first"].status_code == HTTPStatus.OK
        for _ in range(50):  # The slot is released right after the last byte is sent
            if self.server.get_active_stream_count("user1") == 0:
                break
            time.sleep(0.05)
        assert self.server.get_active_stream_count("user1") == 0

        # Slot released -> stream allowed again
        r = requests.get(f"{self.base_url}/movies/user1/pass1/3.mkv")
        assert r.status_code == HTTPStatus.OK

    def test_max_connections_unlimited(self):
        SlowMemoryStream.gate.set()
        for _ in range(3):
            r = requests.get(f"{self.base_url}/movies/user2/pass2/3.mkv")
            assert r.status_code == HTTPStatus.OK

    # ---------------------------------------------------------------- connection cap

    def test_max_concurrent_connections(self):
        server = XTreamCodeServer(self.entry_provider, None, self.credentials, XTreamCodeProxyMemoryRegistry())
        server.setup(bind_port=8188, max_concurrent_connections=1, request_timeout_seconds=2)
        server.start()
        try:
            time.sleep(0.2)
            SlowMemoryStream.gate.clear()
            results = {}

            def holder():
                try:
                    results["first"] = requests.get("http://127.0.0.1:8188/movies/user2/pass2/2.mkv", timeout=10)
                except Exception as e:
                    results["first"] = e

            t = threading.Thread(target=holder)
            t.start()
            for _ in range(50):
                if server.get_active_stream_count("user2") or self.server.get_active_stream_count("user2"):
                    break
                time.sleep(0.05)
            time.sleep(0.2)

            # Second connection is dropped immediately (not queued forever)
            try:
                requests.get("http://127.0.0.1:8188/player_api.php?username=user2&password=pass2", timeout=3)
                refused = False
            except requests.exceptions.RequestException:
                refused = True
            assert refused

            SlowMemoryStream.gate.set()
            t.join(5)
            assert getattr(results["first"], "status_code", None) == HTTPStatus.OK

            # Slot freed -> accepted again
            r = requests.get("http://127.0.0.1:8188/player_api.php?username=user2&password=pass2", timeout=3)
            assert r.status_code == HTTPStatus.OK
        finally:
            SlowMemoryStream.gate.set()
            server.stop()
