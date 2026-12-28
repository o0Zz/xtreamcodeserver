import socket
import threading
import time
from http import HTTPStatus

import requests

from xtreamcodeserver.activestreams import IDLE_SECONDS, XTreamCodeActiveStreams
from xtreamcodeserver.credentials.credentials import XTreamCodeCredentials
from xtreamcodeserver.entry.category import XTreamCodeCategory
from xtreamcodeserver.entry.entry import XTreamCodeType
from xtreamcodeserver.entry.live import XTreamCodeLive
from xtreamcodeserver.entry.vod import XTreamCodeVod
from xtreamcodeserver.providers.inmemory.credentials_provider import XTreamCodeCredentialsMemoryProvider
from xtreamcodeserver.providers.inmemory.entry_provider import XTreamCodeEntryMemoryProvider
from xtreamcodeserver.providers.inmemory.proxy_registry import XTreamCodeProxyMemoryRegistry
from xtreamcodeserver.server import XTreamCodeServer
from xtreamcodeserver.stream.memorystream import XTreamCodeMemoryStream


class EndlessStream(XTreamCodeMemoryStream):
    """A live channel: always something to read, never the end."""

    def clone(self):
        return EndlessStream(self.m_data, self.m_mimetype, self.m_url)

    def is_end_of_stream(self):
        return False

    def get_http_headers(self):
        return {"content-type": "video/mp2t"}

    def read_chunk(self, chunk_size=8192):
        time.sleep(0.01)
        return b"x" * 1000


class PerUserEntryProvider(XTreamCodeEntryMemoryProvider):
    def __init__(self):
        XTreamCodeEntryMemoryProvider.__init__(self)
        self.m_restricted = {}  # username -> provider

    def for_user(self, username):
        return self.m_restricted.get(username, self)


def wait_until(condition, seconds=5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


class TestRegistry:

    def test_connections_of_one_client_on_one_entry_are_one_stream(self):
        streams = XTreamCodeActiveStreams()
        a = streams.open("alice", "10.0.0.1", 7, "vlc", "c1")
        b = streams.open("alice", "10.0.0.1", 7, "vlc", "c2")
        streams.open("alice", "10.0.0.2", 7, "vlc", "c3")
        assert a is b
        assert [stream["connections"] for stream in streams.get_list()] == [2, 1]

    def test_hls_client_stays_listed_between_segments_then_expires(self):
        clock = Clock()
        streams = XTreamCodeActiveStreams(clock)
        streams.close(streams.open("alice", "10.0.0.1", 7, "vlc", "c1"), "c1")
        clock.now += IDLE_SECONDS - 1
        segment = streams.open("alice", "10.0.0.1", None, "vlc", "c2")  # /proxy/ request: no entry id
        assert segment.entry_id == 7
        streams.close(segment, "c2")
        assert len(streams.get_list()) == 1
        clock.now += IDLE_SECONDS + 1
        assert streams.get_list() == []

    def test_a_segment_is_never_attributed_to_another_client(self):
        streams = XTreamCodeActiveStreams()
        streams.open("alice", "10.0.0.1", 7, "vlc", "c1")
        assert streams.open("alice", "10.0.0.2", None, "vlc", "c2").entry_id is None
        assert streams.open("bob", "10.0.0.1", None, "vlc", "c3").entry_id is None

    def test_disconnect_refuses_the_client_for_a_while(self):
        clock = Clock()
        streams = XTreamCodeActiveStreams(clock)
        left, right = socket.socketpair()
        stream = streams.open("alice", "10.0.0.1", 7, "vlc", left)
        assert streams.disconnect(stream.stream_id, refuse_seconds=60)
        assert right.recv(1) == b""  # Cut
        assert streams.get_list() == []
        assert streams.is_refused("alice", "10.0.0.1")
        assert not streams.is_refused("alice", "10.0.0.2")
        assert not streams.is_refused("bob", "10.0.0.1")
        clock.now += 61
        assert not streams.is_refused("alice", "10.0.0.1")
        assert not streams.disconnect(stream.stream_id)
        left.close()
        right.close()


class TestServer:

    def setup_method(self):
        self.credentials = XTreamCodeCredentialsMemoryProvider()
        self.alice = XTreamCodeCredentials("alice", "pass1", max_connections=0)
        self.credentials.add_or_update_credentials(self.alice)
        self.credentials.add_or_update_credentials(XTreamCodeCredentials("kid", "pass2", max_connections=2))

        self.entries = PerUserEntryProvider()
        films = XTreamCodeCategory(name="films", category_type=XTreamCodeType.VOD, category_id=1)
        films.add_entry(XTreamCodeVod(name="adult film", extension="mkv", stream=XTreamCodeMemoryStream(b"movie", "video/x-matroska"), vod_id=2))
        live = XTreamCodeCategory(name="live", category_type=XTreamCodeType.LIVE, category_id=3)
        live.add_entry(XTreamCodeLive(name="cartoons", stream=EndlessStream(b"", "video/mp2t"), live_id=4))
        self.entries.set_categories({1: films, 3: live})
        kid = XTreamCodeEntryMemoryProvider()
        kid.set_categories({3: live})
        self.entries.m_restricted["kid"] = kid

        self.server = XTreamCodeServer(self.entries, None, self.credentials, XTreamCodeProxyMemoryRegistry())
        self.server.setup(bind_addr="127.0.0.1", bind_port=0, max_auth_failures=0)
        self.server.start()
        assert wait_until(lambda: self.server.m_http_server is not None)
        self.url = f"http://127.0.0.1:{self.server.m_http_server.server_address[1]}"

    def teardown_method(self):
        self.server.stop()

    def read_until_cut(self, response):
        cut = threading.Event()

        def read():
            try:
                for _ in response.iter_content(1000):
                    pass
            except requests.RequestException:
                pass
            cut.set()
        threading.Thread(target=read, daemon=True).start()
        return cut

    def test_active_stream_is_listed_then_disconnected(self):
        response = requests.get(f"{self.url}/live/alice/pass1/4.ts", stream=True, headers={"User-Agent": "player/1"}, timeout=5)
        cut = self.read_until_cut(response)
        assert wait_until(lambda: any(stream["bytes_sent"] for stream in self.server.get_active_streams()))
        [stream] = self.server.get_active_streams()
        assert (stream["username"], stream["client_ip"], stream["entry_id"], stream["user_agent"]) == ("alice", "127.0.0.1", 4, "player/1")

        assert self.server.disconnect_stream(stream["stream_id"])
        assert cut.wait(5)
        assert self.server.get_active_streams() == []
        assert wait_until(lambda: self.server.get_active_stream_count("alice") == 0)

        # The player tries again: refused, but another user of the same house is not
        assert requests.get(f"{self.url}/live/alice/pass1/4.ts", timeout=5).status_code == HTTPStatus.FORBIDDEN
        with requests.get(f"{self.url}/live/kid/pass2/4.ts", stream=True, timeout=5) as other:
            assert other.status_code == HTTPStatus.OK

    def test_disconnect_user(self):
        cut = self.read_until_cut(requests.get(f"{self.url}/live/alice/pass1/4.ts", stream=True, timeout=5))
        assert wait_until(lambda: self.server.get_active_streams())
        self.credentials.remove_credentials("alice")
        assert self.server.disconnect_user("alice") == 1
        assert cut.wait(5)
        assert requests.get(f"{self.url}/live/alice/pass1/4.ts", timeout=5).status_code == HTTPStatus.UNAUTHORIZED

    def test_the_limit_counts_the_media_not_the_connections(self):
        streams = XTreamCodeActiveStreams()
        first = streams.open("kid", "10.0.0.1", 7, "vlc", "c1", 1)
        assert streams.open("kid", "10.0.0.1", 7, "vlc", "c2", 1) is first
        assert streams.open("kid", "10.0.0.1", 8, "vlc", "c3", 1) is None  # Another media
        assert streams.open("kid", "10.0.0.2", 7, "vlc", "c4", 1) is None  # Another client
        assert streams.open("alice", "10.0.0.1", 8, "vlc", "c5", 1) is not None
        assert streams.count("kid") == 1
        streams.close(first, "c1")
        assert streams.count("kid") == 1
        streams.close(first, "c2")
        assert streams.count("kid") == 0
        assert streams.open("kid", "10.0.0.1", 8, "vlc", "c6", 1) is not None

    def test_user_info_tells_the_streams_in_progress(self):
        with requests.get(f"{self.url}/live/alice/pass1/4.ts", stream=True, timeout=5):
            info = requests.get(f"{self.url}/player_api.php?username=alice&password=pass1", timeout=5).json()
            assert info["user_info"]["active_cons"] == 1

    def test_a_user_only_reaches_its_own_catalog(self):
        def get(path, user):
            return requests.get(f"{self.url}/{path}{'&' if '?' in path else '?'}username={user[0]}&password={user[1]}", timeout=5)

        alice, kid = ("alice", "pass1"), ("kid", "pass2")
        for path in ("player_api.php?action=get_vod_streams", "player_api.php?action=get_vod_info&vod_id=2", "get.php", "get.php?filter=vod"):
            assert "adult film" in get(path, alice).text, path
            assert "adult film" not in get(path, kid).text, path
        assert "films" not in get("player_api.php?action=get_vod_categories", kid).text
        assert "cartoons" in get("player_api.php?action=get_live_streams", kid).text

        assert requests.get(f"{self.url}/movie/alice/pass1/2.mkv", timeout=5).content == b"movie"
        assert requests.get(f"{self.url}/movie/kid/pass2/2.mkv", timeout=5).status_code == HTTPStatus.NOT_FOUND

    def test_the_query_cannot_claim_another_user(self):
        # The path authenticates "kid", the query names "alice"
        for path in ("movie/kid/pass2/2.mkv?username=alice", "x/kid/pass2/player_api.php?action=get_vod_streams&username=alice", "x/kid/pass2/get.php?username=alice"):
            response = requests.get(f"{self.url}/{path}", timeout=5)
            assert response.status_code in (HTTPStatus.OK, HTTPStatus.NOT_FOUND)
            assert "adult film" not in response.text and response.content != b"movie", path

    def test_stop_frees_the_port(self):
        port = self.server.m_http_server.server_address[1]
        self.server.stop()
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", port))

    def test_stop_right_after_start(self):
        server = XTreamCodeServer(self.entries, None, self.credentials, XTreamCodeProxyMemoryRegistry())
        server.setup(bind_addr="127.0.0.1", bind_port=0)
        server.start()
        stopper = threading.Thread(target=server.stop, daemon=True)
        stopper.start()
        stopper.join(5)
        assert not stopper.is_alive()
