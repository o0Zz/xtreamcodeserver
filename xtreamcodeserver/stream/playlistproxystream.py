import logging
import os
import re
import time
import urllib.parse
from http import HTTPStatus

from xtreamcodeserver.interfaces.stream import IXTreamCodeStream
from xtreamcodeserver.interfaces.proxyregistry import IXTreamCodeProxyRegistry
from xtreamcodeserver.stream.httpstream import is_url_target_allowed
from xtreamcodeserver.utils.http_utils import HTTPUtils

_LOGGER = logging.getLogger(__name__)

# URL provided by server is:
# http://127.0.0.1:8081/username/password/1383663399
# However, the URL that should be used is:
# http://127.0.0.1:8081/live/username/password/1383663399.ts
# http://127.0.0.1:8081/live/username/password/1383663399.m3u8

# A playlist is held in memory to be rewritten: anything bigger is not a playlist
MAX_PLAYLIST_BYTES = 8 * 1024 * 1024

# The server of the provider is kept this long after its last use, then the load balancer chooses again
MEMORIZED_SECONDS = 60

# #EXT-X-KEY, #EXT-X-MAP, #EXT-X-MEDIA... : keys, init segments and alternative playlists
_URI_ATTRIBUTE = re.compile(r'(?<=[:,])URI="([^"]*)"')


def split_upstream_url(url: str) -> tuple:
    """Returns (what is registered for the token, file name shown to the client). The query stays with the first one:
    it can hold a secret of the provider."""
    parts = urllib.parse.urlsplit(url)
    folder, _, filename = parts.path.rpartition("/")
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, folder, parts.query, "")), filename


def join_upstream_url(registered_url: str, filename: str) -> str:
    """Inverse of split_upstream_url()."""
    parts = urllib.parse.urlsplit(registered_url)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path + "/" + filename, parts.query, ""))


def _resolve_link(playlist_url: str, link: str) -> str:
    if urllib.parse.urlsplit(link).scheme:
        return link
    # urljoin() only knows the usual schemes
    base = urllib.parse.urlsplit(playlist_url)
    return base.scheme + urllib.parse.urljoin(base._replace(scheme="http").geturl(), link)[len("http"):]


class _RedirectionState:
    """The server the load balancer of the provider sent us to, one per extension (.m3u8, .ts).

    The servers of a provider are not at the same time of the same channel: going from one to another makes the
    picture jump. Shared by reference between a stream and all its clones (see clone()), the server hands out one
    clone per request.
    """

    def __init__(self, clock=time.monotonic):
        self.m_clock = clock
        self.m_uris = {}  # extension -> (uri, last use)

    def get(self, extension: str) -> str:
        uri, last_use = self.m_uris.get(extension, (None, 0))
        return uri if uri is not None and self.m_clock() - last_use < MEMORIZED_SECONDS else None

    def set(self, extension: str, uri: str) -> None:
        self.m_uris[extension] = (uri, self.m_clock())

    def forget(self, extension: str, uri: str) -> None:
        """Nothing to do when another request already memorized another server."""
        if self.m_uris.get(extension, (None, 0))[0] == uri:
            self.m_uris.pop(extension, None)


class XTreamCodePlaylistProxyStream(IXTreamCodeStream):
    def __init__(self, stream: IXTreamCodeStream, proxy_registry: IXTreamCodeProxyRegistry, override_stream_ext: bool=False, memorize_m3u8_redirection: bool=True, redirection_state: "_RedirectionState"=None):
        """
        stream: the upstream stream (playlist or segment) to proxify.
        proxy_registry: registry shared with the XTreamCodeServer that serves this stream. The rewritten
            playlist references segments by tokens from this registry, and the server resolves them back.
        memorize_m3u8_redirection: stay on the server the load balancer chose, for a playlist and for a .ts.
        """
        if proxy_registry is None:
            raise ValueError("XTreamCodePlaylistProxyStream requires the proxy registry shared with the XTreamCodeServer")

        self.m_stream = stream
        self.m_proxy_registry = proxy_registry
        self.m_override_stream_ext = override_stream_ext
        self.m_original_uri = self.m_stream.get_uri()
        self.m_playlist = None  # The rewritten playlist, None when the stream is relayed as it is
        self.m_playlist_sent = False
        self.m_playlist_headers = {}
        self.m_relayed = None  # (extension, uri, bytes received) of the video relayed, to memorize its server
        self.m_memorize_m3u8_redirection = memorize_m3u8_redirection
        self.m_redirection_state = redirection_state if redirection_state is not None else _RedirectionState()

    def clone(self) -> "XTreamCodePlaylistProxyStream":
        # Clone the wrapped stream too so the copy shares no per-request state,
        # but keep sharing the redirection holder so server affinity persists.
        return XTreamCodePlaylistProxyStream(self.m_stream.clone(), self.m_proxy_registry, self.m_override_stream_ext, self.m_memorize_m3u8_redirection, self.m_redirection_state)

    def get_uri(self) -> str:
        return self.m_stream.get_uri()
    
    def set_uri(self, uri: str) -> None:
        self.m_stream.set_uri(uri)
        self.m_original_uri = uri

    def is_available(self) -> bool:
        return self.m_playlist is not None or self.m_stream.is_available()

    def open(self, http_req_path: str, http_req_headers: dict) -> bool:
        http_req_extension = os.path.splitext(http_req_path)[1]
        original_uri_wo_ext, stream_extension = os.path.splitext(self.m_original_uri)
        if self.m_override_stream_ext:
            stream_extension = http_req_extension

        uri = original_uri_wo_ext + stream_extension

        memorized_uri = self.m_redirection_state.get(http_req_extension) if self.m_memorize_m3u8_redirection else None
        if memorized_uri is not None:
            try:
                if self.__open_uri(memorized_uri, True, http_req_path, http_req_headers):
                    return True
            except OSError as e:
                # The text of the exception can hold the URL
                _LOGGER.warning(f"Memorized server cannot be reached ({type(e).__name__})")
            self.m_stream.close()
            self.m_redirection_state.forget(http_req_extension, memorized_uri)

        return self.__open_uri(uri, False, http_req_path, http_req_headers)

    def __open_uri(self, uri: str, memorized: bool, http_req_path: str, http_req_headers: dict) -> bool:
        extension = os.path.splitext(http_req_path)[1]
        is_playlist = extension == ".m3u8"
        if is_playlist:
            # A player can ask a part of the playlist, the rewritten one has another size
            http_req_headers = {key: value for key, value in (http_req_headers or {}).items() if key.lower() not in ("range", "if-range")}

        self.m_stream.set_uri(uri)
        _LOGGER.debug(f"XTreamCode Stream Opening {HTTPUtils.redact_url(uri)} (Memorized: {memorized})")

        if not self.m_stream.open(http_req_path, http_req_headers):
            return False
        if not is_playlist:
            if self.m_memorize_m3u8_redirection:
                self.m_relayed = (extension, self.m_stream.get_uri(), False)
                self.m_redirection_state.set(extension, self.m_relayed[1])
            return True

        # Everything is taken before the body is read: a stream forgets it at its end
        playlist_url = self.m_stream.get_uri()
        headers = dict(self.m_stream.get_http_headers())
        data = self.__read_playlist()
        if data is None:
            _LOGGER.error(f"Not a playlist: {HTTPUtils.redact_url(playlist_url)}")
            self.m_stream.close()
            return False

        self.m_playlist = self.__proxify_m3u8(data, playlist_url, http_req_path)
        self.m_playlist_sent = False
        headers.pop("content-range", None)
        headers.pop("accept-ranges", None)
        headers["content-length"] = str(len(self.m_playlist))
        self.m_playlist_headers = headers

        if self.m_memorize_m3u8_redirection:
            self.m_redirection_state.set(extension, playlist_url)
        return True
    
    def close(self) -> None:
        self.m_stream.close()
        self.m_playlist = None
        if self.m_relayed is not None:
            extension, uri, received = self.m_relayed
            self.m_relayed = None
            if received:
                self.m_redirection_state.set(extension, uri)  # The delay starts when the player leaves
            else:
                self.m_redirection_state.forget(extension, uri)  # A server that answers without any video

    def read_chunk(self, chunk_size: int=8192) -> bytes:
        if self.m_playlist is not None:
            if self.m_playlist_sent:
                return None
            self.m_playlist_sent = True
            return self.m_playlist
        
        chunk = self.m_stream.read_chunk(chunk_size=chunk_size)
        if chunk and self.m_relayed is not None and not self.m_relayed[2]:
            self.m_relayed = (*self.m_relayed[:2], True)
        return chunk

    def is_end_of_stream(self) -> bool:
        if self.m_playlist is not None:
            return self.m_playlist_sent
        
        return self.m_stream.is_end_of_stream()

    def is_opened(self) -> bool:
        return self.m_playlist is not None or self.m_stream.is_opened()

    def get_http_headers(self) -> dict:
        return self.m_playlist_headers if self.m_playlist is not None else self.m_stream.get_http_headers()
    
    def get_http_status_code(self) -> HTTPStatus:
        return HTTPStatus.OK if self.m_playlist is not None else self.m_stream.get_http_status_code()

    def __read_playlist(self) -> bytes:
        """The whole body, None when it is not a playlist (some servers answer the video itself, endless for a live one)."""
        data = b""
        while self.m_stream.is_opened() and not self.m_stream.is_end_of_stream():
            chunk = self.m_stream.read_chunk(chunk_size=128*1024)
            if not chunk:
                break
            data += chunk
            if len(data) > MAX_PLAYLIST_BYTES or (len(data) >= 188 and b"#EXTM3U" not in data[:188]):
                return None
        return data if b"#EXTM3U" in data[:188] else None

    def __proxify_m3u8(self, data: bytes, playlist_url: str, http_req_path: str) -> bytes:
        # /xxxx/user/password/xxxx.m3u8, /user/password/xxxx.m3u8 or, for a playlist inside a playlist, /proxy/user/password/token/xxxx.m3u8
        segments = http_req_path.split("/")[1:]
        username, password = segments[1:3] if segments[0] == "proxy" else segments[-3:-1]
        playlist_host = urllib.parse.urlsplit(playlist_url).hostname
        allowed_hosts = {playlist_host: True}

        def proxify(link: str) -> str:
            url = _resolve_link(playlist_url, link)
            parts = urllib.parse.urlsplit(url)
            if parts.scheme not in ("http", "https", urllib.parse.urlsplit(playlist_url).scheme):
                return link  # data:, skd:...
            if parts.hostname not in allowed_hosts:
                # As for the redirections: an upstream must not make this server read the local network
                allowed_hosts[parts.hostname] = is_url_target_allowed(url)
                if not allowed_hosts[parts.hostname]:
                    _LOGGER.warning(f"Not proxified, not a public address: {HTTPUtils.redact_url(url)}")
            registered_url, filename = split_upstream_url(url)
            if not allowed_hosts[parts.hostname] or not filename:
                return link

            # Opaque token: never expose the upstream URL (and its credentials) to the client,
            # and only server-registered URLs can be reached through /proxy/.
            return f"/proxy/{username}/{password}/{self.m_proxy_registry.register(registered_url)}/{filename}"

        lines = []
        for line in data.decode("utf-8-sig", errors="replace").splitlines():
            line = line.strip()
            if line.startswith("#EXT-X-"):
                line = _URI_ATTRIBUTE.sub(lambda match: f'URI="{proxify(match.group(1))}"', line)
            elif line and not line.startswith("#"):
                line = proxify(line)
            if line:
                lines.append(line + "\n")
        return "".join(lines).encode("utf-8")
