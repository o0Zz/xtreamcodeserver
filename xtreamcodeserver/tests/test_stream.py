import re
import requests
from xtreamcodeserver.entry.live import XTreamCodeLive
from xtreamcodeserver.entry.vod import XTreamCodeVod
from xtreamcodeserver.entry.category import XTreamCodeCategory
from xtreamcodeserver.entry.entry import XTreamCodeType
from xtreamcodeserver.providers.inmemory.entry_provider import XTreamCodeEntryMemoryProvider
from xtreamcodeserver.providers.inmemory.proxy_registry import XTreamCodeProxyMemoryRegistry
from xtreamcodeserver.server import XTreamCodeServer
from xtreamcodeserver.stream.filesystemstream import XTreamCodeFileSystemStream
from xtreamcodeserver.stream.httpredirectstream import XTreamCodeHTTPRedirectStream
from xtreamcodeserver.stream.httpstream import XTreamCodeHTTPStream
from xtreamcodeserver.stream.playlistproxystream import MEMORIZED_SECONDS, XTreamCodePlaylistProxyStream, _RedirectionState
from xtreamcodeserver.stream.memorystream import XTreamCodeMemoryStream

PLAYLIST = b"#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:1\n#EXTINF:9.6,\n/path/1.ts\n"

class TestStream:
    
    def setup_class(self):
        self.bind_port = 8085
        self.entry_provider = XTreamCodeEntryMemoryProvider()
        self.proxy_registry = XTreamCodeProxyMemoryRegistry()
        self.server = XTreamCodeServer(self.entry_provider, None, None, self.proxy_registry)
        self.server.setup(bind_port=self.bind_port)
        self.server.start()
        self.test_url = f"http://127.0.0.1:{self.bind_port}"
        self.test_url_m3u8 = "https://demo.unified-streaming.com/k8s/vod2live/stable/unified-learning.isml/unified-learning-audio_eng=128000-video=2200000.m3u8"
 
    def teardown_class(self):
        self.server.stop()

    def test_filesystem_stream(self):
        category = XTreamCodeCategory(name="test", category_type=XTreamCodeType.VOD, category_id=1)
        category.add_entry(XTreamCodeVod(name="test", extension="mkv", stream=XTreamCodeFileSystemStream(__file__), vod_id=2))
        self.entry_provider.set_categories({1: category})

        r = requests.get(self.test_url + "/movies/test/test/2.mkv")
        file_content = open(__file__, "rb").read()
        assert r.content == file_content
    
    def test_http_stream_correct_content(self):
        category = XTreamCodeCategory(name="test", category_type=XTreamCodeType.VOD, category_id=1)
        category.add_entry(XTreamCodeVod(name="test", extension="mkv", stream=XTreamCodeHTTPStream("https://www.google.com"), vod_id=2))
        self.entry_provider.set_categories({1: category})

        r = requests.get(self.test_url + "/movies/test/test/2.mkv")
        assert r.status_code == 200
        assert b"<html" in r.content.lower()

    def test_http_stream_retry_live(self):
        stream = XTreamCodeHTTPStream(self.test_url_m3u8)
        stream.open(None, {})
        stream.m_is_live = True #Fake live stream

        ret = stream.read_chunk(128)
        assert len(ret) > 0

        stream.close() #Force close to simulate remote disconnection
        ret = stream.read_chunk(128) #Should reconnect and read 1 more chunk
        assert len(ret) > 0
        stream.close()

    def test_http_stream_no_retry_not_live(self):
        stream = XTreamCodeHTTPStream(self.test_url_m3u8)
        stream.open(None, {})

        ret = stream.read_chunk(128)
        assert len(ret) > 0

        stream.close() #Force close to simulate remote disconnection
        ret = stream.read_chunk(128) #Should return None
        assert ret is None
        stream.close()

    def test_httpredirect_stream(self):
        category = XTreamCodeCategory(name="test", category_type=XTreamCodeType.VOD, category_id=1)
        category.add_entry(XTreamCodeVod(name="test", extension="mkv", stream=XTreamCodeHTTPRedirectStream(self.test_url_m3u8), vod_id=2))
        self.entry_provider.set_categories({1: category})

        r = requests.get(self.test_url + "/movies/test/test/2.mkv", allow_redirects=False)
        assert r.status_code == 302
        assert r.headers['Location'] == self.test_url_m3u8

    def test_playlist_proxy_stream_m3u8(self):
        category = XTreamCodeCategory(name="test", category_type=XTreamCodeType.LIVE, category_id=1)
        category.add_entry(XTreamCodeLive(name="test", stream=XTreamCodePlaylistProxyStream(proxy_registry=self.proxy_registry, stream=XTreamCodeMemoryStream(
b"""
#EXTM3U
#EXT-X-VERSION:3
#EXT-X-MEDIA-SEQUENCE:1093
#EXT-X-ALLOW-CACHE:YES
#EXT-X-TARGETDURATION:12
#EXTINF:9.640000,
/path/to/file/1_1.ts
#EXTINF:11.520000,
/path/to/file/1_2.ts
#EXTINF:9.600000,
/path/to/file/1_3.ts
""", "application/x-mpegURL", "memory://test/file.m3u8")), live_id=2))
        self.entry_provider.set_categories({1: category})

        r = requests.get(self.test_url + "/live/test/test/2.m3u8")
        # Segment URLs carry an opaque token (not the upstream URL): resolve it through the registry
        token = self.proxy_registry.register("memory://test/path/to/file")
        assert r.content == f"""#EXTM3U
#EXT-X-VERSION:3
#EXT-X-MEDIA-SEQUENCE:1093
#EXT-X-ALLOW-CACHE:YES
#EXT-X-TARGETDURATION:12
#EXTINF:9.640000,
/proxy/test/test/{token}/1_1.ts
#EXTINF:11.520000,
/proxy/test/test/{token}/1_2.ts
#EXTINF:9.600000,
/proxy/test/test/{token}/1_3.ts
""".encode("utf-8")
        assert b"memory://" not in r.content
        assert b"bWVtb3J5" not in r.content  # base64 of "memory" must not leak anymore

    def test_playlist_proxy_memorize_m3u8_redirection(self):
        # This test is to check if the redirection is memorized by the playlist proxy stream
        # This is useful to avoid to jump from server1 to server2 during streaming that cause playback issue.
        # The server hands each request its own clone (see server.get_stream), so we record the uri each
        # opened clone is pointed at into a list shared across clones, and assert on what was actually opened.
        opened_uris = []

        class XTreamCodeMemoryStreamRedirect(XTreamCodeMemoryStream):
            def __init__(self, data, mime_type, uri):
                super().__init__(b"#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:1093\n#EXTINF:9.640000,\n/path/to/file/1_1094.ts\n", mime_type, uri)

            def clone(self):
                return XTreamCodeMemoryStreamRedirect(self.m_data, self.m_mimetype, self.m_url)

            def open(self, http_req_path, http_req_headers):
                opened_uris.append(self.m_url)
                return super().open(http_req_path, http_req_headers)

            def get_uri(self):
                if self.is_opened():
                    return "memory://redirected_url/redirected_file" #Fake a redirection
                return super().get_uri()

        memory_stream = XTreamCodeMemoryStreamRedirect("", "application/x-mpegURL", "memory://original_url/original_path")
        category = XTreamCodeCategory(name="test", category_type=XTreamCodeType.LIVE, category_id=1)
        category.add_entry(XTreamCodeLive(name="test", stream=XTreamCodePlaylistProxyStream(memory_stream, self.proxy_registry, override_stream_ext=True), live_id=2))
        self.entry_provider.set_categories({1: category})

        r = requests.get(self.test_url + "/live/test/test/2.m3u8")
        assert r.status_code == 200
        assert opened_uris[-1] == "memory://original_url/original_path.m3u8"

        # Second request is a brand new clone: it must reuse the memorized redirected server.
        r = requests.get(self.test_url + "/live/test/test/2.m3u8")
        assert r.status_code == 200
        assert opened_uris[-1] == "memory://redirected_url/redirected_file"

    class RedirectedStream(XTreamCodeMemoryStream):
        """A provider whose load balancer sends each request to another server. `down`: the servers that refuse."""

        def __init__(self, state, uri="memory://balancer/1"):
            super().__init__(state["data"], "video/mp2t", uri)
            self.m_state = state
            self.m_server = None

        def clone(self):
            return type(self)(self.m_state, self.m_url)

        def open(self, http_req_path, http_req_headers):
            self.m_state["opened"].append(self.m_url)
            if self.m_url in self.m_state["down"]:
                raise requests.ConnectionError()
            if self.m_url.startswith("memory://balancer"):
                self.m_state["count"] += 1
                self.m_server = f"memory://server{self.m_state['count']}/1"
            else:
                self.m_server = self.m_url
            self.m_data = self.m_state["data"]
            return super().open(http_req_path, http_req_headers)

        def get_uri(self):
            return self.m_server if self.is_opened() else super().get_uri()

    def redirected(self, data, clock=None):
        state = {"data": data, "opened": [], "down": set(), "count": 0}
        redirection_state = _RedirectionState(clock) if clock else None
        return state, XTreamCodePlaylistProxyStream(self.RedirectedStream(state), self.proxy_registry, override_stream_ext=True, redirection_state=redirection_state)

    @staticmethod
    def play(stream, path):
        clone = stream.clone()
        assert clone.open(path, {})
        clone.read_chunk()
        clone.close()

    def test_playlist_proxy_ts_reopened_on_the_same_server(self):
        state, stream = self.redirected(b"video")
        self.play(stream, "/live/u/p/2.ts")
        self.play(stream, "/live/u/p/2.ts")
        assert state["opened"] == ["memory://balancer/1.ts", "memory://server1/1"]

        # The address of the video is not the one of a playlist
        state["data"] = PLAYLIST
        self.play(stream, "/live/u/p/2.m3u8")
        assert state["opened"][-1] == "memory://balancer/1.m3u8"

    def test_playlist_proxy_same_server_for_simultaneous_requests(self):
        for path, data in (("/live/u/p/2.m3u8", PLAYLIST), ("/live/u/p/2.ts", b"video")):
            state, stream = self.redirected(data)
            self.play(stream, path)

            class SecondRequest(self.RedirectedStream):
                def open(self, http_req_path, http_req_headers):
                    TestStream.play(stream, path)  # Another request, while this one is being opened
                    return super().open(http_req_path, http_req_headers)

            first = XTreamCodePlaylistProxyStream(SecondRequest(state), self.proxy_registry, True, True, stream.m_redirection_state)
            assert first.open(path, {})
            first.close()
            assert state["opened"][1:] == ["memory://server1/1"] * 2

    def test_playlist_proxy_dead_server_goes_back_to_the_balancer(self):
        for path, data in (("/live/u/p/2.m3u8", PLAYLIST), ("/live/u/p/2.ts", b"video")):
            state, stream = self.redirected(data)
            self.play(stream, path)
            state["down"].add("memory://server1/1")
            self.play(stream, path)  # The player does not see the failure
            self.play(stream, path)
            assert state["opened"][1:] == ["memory://server1/1", "memory://balancer/1" + path[path.index("."):], "memory://server2/1"]

    def test_playlist_proxy_server_without_video_is_forgotten(self):
        state, stream = self.redirected(b"")
        self.play(stream, "/live/u/p/2.ts")
        self.play(stream, "/live/u/p/2.ts")
        assert state["opened"] == ["memory://balancer/1.ts"] * 2

    def test_playlist_proxy_server_is_forgotten_after_a_while(self):
        now = [0]
        state, stream = self.redirected(b"video", clock=lambda: now[0])
        self.play(stream, "/live/u/p/2.ts")
        now[0] = MEMORIZED_SECONDS - 1
        self.play(stream, "/live/u/p/2.ts")
        now[0] += MEMORIZED_SECONDS
        self.play(stream, "/live/u/p/2.ts")
        assert state["opened"] == ["memory://balancer/1.ts", "memory://server1/1", "memory://balancer/1.ts"]

    def test_playlist_proxy_stream_download(self):
        category = XTreamCodeCategory(name="test", category_type=XTreamCodeType.LIVE, category_id=1)
        category.add_entry(XTreamCodeLive(name="test", stream=XTreamCodePlaylistProxyStream(XTreamCodeHTTPStream(self.test_url_m3u8), self.proxy_registry), live_id=2))
        self.entry_provider.set_categories({1: category})

        r = requests.get(self.test_url + "/live/test/test/2.m3u8")
        assert r.text.startswith("#EXTM3U")

        url = "/proxy/" + re.search('/proxy/(.*)\n', r.text).group(1)
        r = requests.get(self.test_url + url)
        assert r.status_code//100 == 2
        assert len(r.content) > 0

    def test_memory_stream(self):
        category = XTreamCodeCategory(name="test", category_type=XTreamCodeType.VOD, category_id=1)
        category.add_entry(XTreamCodeVod(name="test", extension="mkv", stream=XTreamCodeMemoryStream(b'movie_stream', "video/x-matroska"), vod_id=2))
        self.entry_provider.set_categories({1: category})

        r = requests.get(self.test_url + "/movies/test/test/2.mkv")
        assert r.content == b'movie_stream'
