"""The server in front of an upstream HTTP server that behaves like the ones of the IPTV providers."""
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from xtreamcodeserver import (XTreamCodeCategory, XTreamCodeCredentials, XTreamCodeEPGChannel, XTreamCodeEPGProgram, XTreamCodeFileSystemStream,
                              XTreamCodeHTTPStream, XTreamCodeLive, XTreamCodePlaylistProxyStream, XTreamCodeProxyMemoryRegistry, XTreamCodeServer,
                              XTreamCodeType, XTreamCodeVod)
from xtreamcodeserver.providers.inmemory.credentials_provider import XTreamCodeCredentialsMemoryProvider
from xtreamcodeserver.providers.inmemory.entry_provider import XTreamCodeEntryMemoryProvider
from xtreamcodeserver.providers.inmemory.epg_provider import XTreamCodeEPGMemoryProvider
from xtreamcodeserver.stream import httpstream
from xtreamcodeserver.utils.http_utils import HTTPUtils

FOLDER = "/live/upuser/upsecret"
MASTER = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nsub/variant.m3u8\n"
PLAYLIST = ('#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="key.bin",IV=0x1\n#EXTINF:1,\nrel.ts?tok=a/b\n#EXTINF:1,\n/abs/a.ts\n'
            '#EXTINF:1,\n{base}/full/f.ts\n#EXTINF:1,\nhttp://192.168.77.77/private.ts\n')


class Upstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        return

    def send_chunks(self, chunks, complete=True):
        self.send_response(200)
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        for chunk in chunks:
            self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
            self.wfile.flush()
            time.sleep(0.02)
        if complete:
            self.wfile.write(b"0\r\n\r\n")
        else:
            self.close_connection = True

    def send_body(self, body):
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.server.asked.append(self.path)
        name = self.path.split("?")[0].rsplit("/", 1)[1]
        if name == "chunked.ts":
            self.send_chunks([b"a" * 1000] * 5)
        elif name == "dropped.ts":  # Cut the first time, complete the second
            first = self.server.asked.count(self.path) == 1
            self.send_chunks([b"b" * 1000], complete=not first)
        elif name == "chunked.m3u8":
            self.send_chunks([b"#EXTM3U\n#EXTINF:1,\ns1.t", b"s\n#EXTINF:1,\ns2.ts\n"])
        elif name == "master.m3u8":
            self.send_body(MASTER.encode())
        elif name.endswith(".m3u8"):
            self.send_body(PLAYLIST.format(base=self.server.base_url).encode())
        else:
            self.send_body(b"data of " + self.path.encode())


@pytest.fixture(scope="module")
def upstream():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    server.asked = []
    server.base_url = f"http://127.0.0.1:{server.server_port}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture(autouse=True)
def forget_requests(upstream):
    upstream.asked.clear()


@pytest.fixture(scope="module")
def site(upstream, tmp_path_factory):
    """Entries: 1 to 4 live, 10 a file, 11 a missing file, 12 an upstream that is down."""
    tmp_path = tmp_path_factory.mktemp("media")
    registry = XTreamCodeProxyMemoryRegistry()
    live = XTreamCodeCategory("live", XTreamCodeType.LIVE, 100)
    for live_id, name in ((1, "plain"), (2, "chunked"), (3, "master"), (4, "dropped")):
        stream = XTreamCodePlaylistProxyStream(XTreamCodeHTTPStream(f"{upstream.base_url}{FOLDER}/{name}.ts"), registry, override_stream_ext=True)
        live.add_entry(XTreamCodeLive(name, stream, live_id=live_id))

    file = tmp_path / "film.mkv"
    file.write_bytes(bytes(range(100)))
    vod = XTreamCodeCategory("vod", XTreamCodeType.VOD, 101)
    vod.add_entry(XTreamCodeVod("film", "mkv", XTreamCodeFileSystemStream(str(file)), vod_id=10))
    vod.add_entry(XTreamCodeVod("gone", "mkv", XTreamCodeFileSystemStream(str(tmp_path / "gone.mkv")), vod_id=11))
    vod.add_entry(XTreamCodeVod("down", "mkv", XTreamCodeHTTPStream("http://127.0.0.1:1/movie/upuser/upsecret/5.mkv"), vod_id=12))

    entries = XTreamCodeEntryMemoryProvider()
    entries.set_categories({100: live, 101: vod})
    credentials = XTreamCodeCredentialsMemoryProvider()
    credentials.add_or_update_credentials(XTreamCodeCredentials("u", "p", max_connections=0))
    credentials.add_or_update_credentials(XTreamCodeCredentials("j d", "a/b@c#%41", max_connections=0))
    server = XTreamCodeServer(entries, None, credentials, registry)
    server.setup("127.0.0.1", 0, max_auth_failures=0)
    server.start()
    yield f"http://127.0.0.1:{server.m_http_server.server_port}"
    server.stop()


def links(playlist: str) -> list:
    return [line for line in playlist.splitlines() if not line.startswith("#")]


def test_every_chunk_of_a_chunked_answer_is_relayed(site):
    assert requests.get(f"{site}/live/u/p/2.ts", timeout=5).content == b"a" * 5000


def test_a_dropped_live_stream_is_opened_again(site, upstream):
    assert requests.get(f"{site}/live/u/p/4.ts", timeout=5).content == b"b" * 2000
    assert len(upstream.asked) == 2


def test_reopening_gives_up_when_the_upstream_is_gone(upstream, monkeypatch):
    monkeypatch.setattr(httpstream, "RETRY_DELAY_SECONDS", 0)
    stream = XTreamCodeHTTPStream(f"{upstream.base_url}/dropped.ts")
    assert stream.open(None, {})
    assert stream.read_chunk() == b"b" * 1000
    stream.set_uri("http://127.0.0.1:1/x.ts")
    assert stream.read_chunk() is None
    assert stream.is_end_of_stream()


def test_every_kind_of_link_of_a_playlist_is_proxified(site, upstream):
    playlist = requests.get(f"{site}/live/u/p/1.m3u8", timeout=5).text
    assert "upsecret" not in playlist and "tok=" not in playlist

    relative, absolute, full, private = links(playlist)
    key = playlist.split('URI="')[1].split('"')[0]
    assert private == "http://192.168.77.77/private.ts"  # Never read by this server
    assert ",IV=0x1" in playlist

    upstream.asked.clear()
    for link in (key, relative, absolute, full):
        assert requests.get(site + link, timeout=5).content.startswith(b"data of ")
    assert upstream.asked == [f"{FOLDER}/key.bin", f"{FOLDER}/rel.ts?tok=a/b", "/abs/a.ts", "/full/f.ts"]


def test_a_playlist_received_in_several_chunks_is_complete(site):
    playlist = requests.get(f"{site}/live/u/p/2.m3u8", timeout=5)
    assert [link.rsplit("/", 1)[1] for link in links(playlist.text)] == ["s1.ts", "s2.ts"]
    assert int(playlist.headers["content-length"]) == len(playlist.content)


def test_the_links_of_a_playlist_inside_a_playlist_are_proxified(site, upstream):
    [variant] = links(requests.get(f"{site}/live/u/p/3.m3u8", timeout=5).text)
    relative = links(requests.get(site + variant, timeout=5).text)[0]
    assert relative.startswith("/proxy/u/p/")
    requests.get(site + relative, timeout=5)
    assert upstream.asked[-1] == f"{FOLDER}/sub/rel.ts?tok=a/b"


@pytest.mark.parametrize("asked, status, content_range, size", [
    (None, 200, None, 100),
    ("bytes=0-", 206, "bytes 0-99/100", 100),
    ("bytes=10-19", 206, "bytes 10-19/100", 10),
    ("bytes=90-500", 206, "bytes 90-99/100", 10),
    ("bytes=-10", 206, "bytes 90-99/100", 10),
    ("bytes=0-1,5-6", 200, None, 100),
    ("bytes=-", 200, None, 100),
    ("bytes=100-", 416, "bytes */100", 0),
])
def test_ranges(site, asked, status, content_range, size):
    response = requests.get(f"{site}/movie/u/p/10.mkv", headers={"Range": asked} if asked else {}, timeout=5)
    assert (response.status_code, response.headers.get("content-range"), len(response.content)) == (status, content_range, size)
    assert response.headers["accept-ranges"] == "bytes"
    if size:
        start = int(content_range.split()[1].split("-")[0]) if content_range else 0
        assert response.content == bytes(range(start, start + size))


def test_a_stream_that_cannot_be_opened_gets_an_answer(site):
    assert requests.get(f"{site}/movie/u/p/11.mkv", timeout=5).status_code == 404
    assert requests.get(f"{site}/movie/u/p/12.mkv", timeout=5).status_code == 502
    assert requests.get(f"{site}/movie/u/p/favicon.ico", timeout=5).status_code == 404


def test_head_answers_the_headers_only(site):
    response = requests.head(f"{site}/movie/u/p/10.mkv", timeout=5)
    assert (response.status_code, response.headers["content-length"], response.content) == (200, "100", b"")
    assert requests.head(f"{site}/player_api.php?username=u&password=p", timeout=5).status_code == 200


def test_head_does_not_start_an_action():
    class Action(XTreamCodeFileSystemStream):
        def clone(self):
            return self

        def is_open_harmless(self):
            return False

        def open(self, http_req_path, http_req_headers):
            raise AssertionError("opened")

    entries = XTreamCodeEntryMemoryProvider()
    category = XTreamCodeCategory("vod", XTreamCodeType.VOD)
    category.add_entry(XTreamCodeVod("action", "mp4", Action("x"), vod_id=1))
    entries.add_category(category)
    server = XTreamCodeServer(entries, None, None, XTreamCodeProxyMemoryRegistry())
    server.setup("127.0.0.1", 0)
    server.start()
    try:
        assert requests.head(f"http://127.0.0.1:{server.m_http_server.server_port}/movie/u/p/1.mp4", timeout=5).status_code == 200
    finally:
        server.stop()


def test_credentials_with_special_characters(site):
    playlist = requests.get(f"{site}/get.php", params={"username": "j d", "password": "a/b@c#%41", "filter": "vod"}, timeout=5).text
    url = links(playlist)[0]
    assert "/j%20d/a%2Fb%40c%23%2541/" in url
    assert len(requests.get(url, timeout=5).content) == 100


def test_the_credentials_of_the_provider_are_never_logged(site, caplog):
    caplog.set_level(logging.DEBUG, logger="xtreamcodeserver")
    for path in ("live/u/p/1.m3u8", "live/u/p/2.ts", "live/u/p/4.ts", "movie/u/p/12.mkv"):
        requests.get(f"{site}/{path}", timeout=5)
    text = "\n".join(record.getMessage() for record in caplog.records if record.name.startswith("xtreamcodeserver"))
    assert "Streaming uri" in text
    assert "upsecret" not in text and "upuser" not in text


def test_redact_url():
    assert HTTPUtils.redact_url("http://a:b@host:80/live/u/p/1.ts?token=x") == "http://host:80/***/1.ts?***"
    assert HTTPUtils.redact_url("http://host/1.ts") == "http://host/1.ts"
    assert HTTPUtils.redact_url("/media/film.mkv") == "/media/film.mkv"


def test_information_of_an_entry_of_another_type_is_empty(site):
    api = f"{site}/player_api.php?username=u&password=p"
    for query in ("get_vod_info&vod_id=1", "get_vod_info", "get_vod_info&vod_id=x", "get_series_info&series_id=10"):
        response = requests.get(f"{api}&action={query}", timeout=5)
        assert (response.status_code, response.json()) == (200, []), query


def test_an_entry_added_after_the_publication_is_found():
    entries = XTreamCodeEntryMemoryProvider()
    category = XTreamCodeCategory("vod", XTreamCodeType.VOD)
    entries.add_category(category)
    assert entries.get_entry(5) is None
    category.add_entry(XTreamCodeVod("late", "mkv", None, vod_id=5))
    assert entries.get_entry("5").get_name() == "late"
    entries.clear_categories()
    assert entries.get_entry(5) is None


def test_programmes_are_sorted_whatever_their_order():
    import datetime
    start = datetime.datetime(2024, 1, 1, tzinfo=datetime.timezone.utc)
    channel = XTreamCodeEPGChannel("c")
    for hour in (3, 1, 2, 5, 4):
        channel.add_programme(XTreamCodeEPGProgram(start + datetime.timedelta(hours=hour), start + datetime.timedelta(hours=hour + 1), str(hour)))
    assert [programme.get_title() for programme in channel.get_programme_list()] == ["1", "2", "3", "4", "5"]


def test_the_channels_of_the_guide_are_replaced_at_once():
    guide = XTreamCodeEPGMemoryProvider()
    guide.add_channel(XTreamCodeEPGChannel("old"))
    guide.set_channels([XTreamCodeEPGChannel("new")])
    assert guide.get_channel("old") is None
    assert [channel.get_channel_id() for channel in guide.get_channels()] == ["new"]


def test_start_reports_a_port_already_used():
    servers = [XTreamCodeServer(XTreamCodeEntryMemoryProvider(), None, None, XTreamCodeProxyMemoryRegistry()) for _ in range(2)]
    servers[0].setup("127.0.0.1", 0)
    servers[0].start()
    try:
        servers[1].setup("127.0.0.1", servers[0].m_http_server.server_port)
        with pytest.raises(OSError):
            servers[1].start()
    finally:
        servers[0].stop()


def test_start_reports_an_address_that_cannot_be_used():
    server = XTreamCodeServer(XTreamCodeEntryMemoryProvider(), None, None, XTreamCodeProxyMemoryRegistry())
    server.setup("256.0.0.1", 1)
    with pytest.raises(OSError):
        server.start()
    assert not server.is_running()
    server.stop()  # Does not wait forever
