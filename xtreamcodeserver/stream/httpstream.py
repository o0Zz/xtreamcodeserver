from http import HTTPStatus
import ipaddress
import logging
import socket
import time
import urllib.parse
import requests
from xtreamcodeserver.interfaces.stream import IXTreamCodeStream
from xtreamcodeserver.utils.http_utils import HTTPUtils

_LOGGER = logging.getLogger(__name__)

LOG_HEADERS = False

# Only these client request headers are forwarded upstream. Everything else
# (cookies, authorization, x-forwarded-*, hop-by-hop headers, ...) is dropped so
# a client cannot use the server to relay arbitrary headers to the upstream.
FORWARDED_REQUEST_HEADERS = frozenset([
    "range",
    "if-range",
    "if-modified-since",
    "if-none-match",
    "user-agent",
    "accept",
    "accept-language",
    "accept-encoding",
    "icy-metadata",
])

# Only these upstream response headers are relayed to the client. Cookies, CSP, CORS, "server",
# hop-by-hop headers and anything else the upstream sends stay on the server.
FORWARDED_RESPONSE_HEADERS = frozenset([
    "content-type",
    "content-length",
    "content-range",
    "accept-ranges",
    "last-modified",
    "etag",
    "cache-control",
    "expires",
    "pragma",
    "icy-name",
    "icy-genre",
    "icy-url",
    "icy-br",
    "icy-metaint",
    "icy-description",
])

MAX_REDIRECTS = 5

# Between two attempts to reopen a live stream, the first one is immediate
RETRY_DELAY_SECONDS = 1


def is_url_target_allowed(url: str, allow_private: bool = False) -> bool:
    """True when `url` is http(s) and, unless allow_private, resolves only to public (global) addresses.

    Used to validate redirect targets: an upstream must not be able to bounce the server onto
    localhost, the LAN or a cloud metadata address.
    """
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False

    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False

    if allow_private:
        return True

    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(parts.hostname, parts.port or 0, proto=socket.IPPROTO_TCP)}
    except (socket.gaierror, UnicodeError, ValueError):
        return False

    if not addresses:
        return False

    for address in addresses:
        try:
            if not ipaddress.ip_address(address).is_global:
                return False
        except ValueError:
            return False

    return True

class XTreamCodeHTTPStream(IXTreamCodeStream):
    def __init__(self, url: str, max_retry: int=3, allow_private_redirects: bool=False):
        """
        url: upstream URL.
        max_retry: reconnection attempts on a live stream.
        allow_private_redirects: let the upstream redirect to loopback / private / link-local addresses.
            Off by default (SSRF through redirects), only enable for an upstream you run on your own LAN.
        """
        self.m_uri = url
        self.m_req_headers = {}
        self.m_rsp_header = {}
        self.m_max_retry = max_retry
        self.m_allow_private_redirects = allow_private_redirects
        self.m_resp = None
        self.m_chunks = None  # iter_content() of m_resp
        self.m_is_live = False
        self.m_byte_received = 0

    def clone(self) -> "XTreamCodeHTTPStream":
        return XTreamCodeHTTPStream(self.m_uri, self.m_max_retry, self.m_allow_private_redirects)

    def get_uri(self) -> str:
        if self.m_resp is not None:
            return self.m_resp.url
        
        return self.m_uri
    
    def set_uri(self, uri: str) -> None:
        self.m_uri = uri

    def is_available(self) -> bool:
        try:
            resp = self.__open(timeout_connect_read=2)
            if resp is None:
                return False
            with resp:
                stream_alive = bool(next(resp.iter_content(128), None))
        except requests.exceptions.RequestException as e:
            _LOGGER.debug(f"'{HTTPUtils.redact_url(self.m_uri)}' is down ({type(e).__name__})")
            return False

        if not stream_alive:
            _LOGGER.warning(f"'{HTTPUtils.redact_url(self.m_uri)}' is down (No data received !)")
        return stream_alive

    def open(self, http_req_path: str, http_req_headers: dict) -> bool:
        """False when the upstream refuses the request. Raises requests.RequestException when it cannot be reached."""
        req_headers = {}
        for key, value in (http_req_headers or {}).items():
            if key.lower() in FORWARDED_REQUEST_HEADERS:
                req_headers[key.lower()] = value
        
        self.m_byte_received = 0
        self.m_chunks = None
        self.m_req_headers = req_headers

        #Timeout must be bigger than 2 seconds, because the server can take a while to respond during live streaming
        self.m_resp = self.__open(req_headers, timeout_connect_read=30)
        if self.m_resp:

            upstream_headers = {key.lower(): value for key, value in self.m_resp.headers.items()}

            self.m_is_live = "content-length" not in upstream_headers  # If the stream is live, the content-length is not provided, thus we need to use chunked transfer encoding
            #_LOGGER.debug("HTTPStream: Stream is live: %s" % ("True" if self.m_is_live else "False"))

            # Forward only a known-safe subset of the upstream response headers ("date" and "server" are
            # added by the server, "transfer-encoding" must not be relayed since we send a plain body).
            self.m_rsp_header = {key: value for key, value in upstream_headers.items() if key in FORWARDED_RESPONSE_HEADERS}

            # iter_content() transparently decodes gzip/deflate, so the body we forward is already decompressed.
            # The upstream "content-encoding" is never relayed (else the client decodes again and fails) and the
            # now-stale "content-length" (it was the compressed length) is dropped when the upstream compressed.
            if "content-encoding" in upstream_headers:
                self.m_rsp_header.pop("content-length", None)

            return True

        return False

    def close(self) -> None:
        if self.m_resp:
            self.m_resp.close()
            self.m_resp = None
        self.m_chunks = None

        self.m_rsp_header = {}

    def read_chunk(self, chunk_size: int=8192) -> bytes:
        """chunk_size: the one of the first read is used until the stream is closed."""
        safe_uri = HTTPUtils.redact_url(self.m_uri)
        for attempt in range(self.m_max_retry):
            if not self.is_opened():
                if not self.m_is_live:
                    break
                if attempt > 1:
                    time.sleep(RETRY_DELAY_SECONDS)
                _LOGGER.warning(f"HTTPStream: Retrying to open live stream '{safe_uri}' (Retry: {attempt}/{self.m_max_retry})")

            try:
                if not self.is_opened() and not self.open(None, self.m_req_headers):
                    continue

                # One iterator per response: a dropped iterator closes the connection of a chunked response
                if self.m_chunks is None:
                    self.m_chunks = self.m_resp.iter_content(chunk_size)
                ret = next(self.m_chunks, None)
                if ret:
                    self.m_byte_received += len(ret)
                    return ret

                _LOGGER.debug(f"HTTPStream: End of stream (Bytes received: {self.m_byte_received}) !")
                break #Normal case, end of stream
            except requests.exceptions.RequestException as e:
                # The text of these exceptions can hold the URL and its credentials
                _LOGGER.error(f"HTTPStream: {type(e).__name__} for URL: '{safe_uri}'")
            except Exception as e:
                # Raised by urllib3 / the socket when the stream is closed by another thread
                _LOGGER.error(f"HTTPStream: unexpected {type(e).__name__} for URL: '{safe_uri}'")
            self.close()  # A live stream is opened again by the next attempt

        self.close()
        return None
    
    def is_end_of_stream(self) -> bool:
        return self.m_resp is None

    def is_opened(self) -> bool:
        return (self.m_resp is not None) and (int(self.m_resp.status_code / 100) == 2)

    def get_http_headers(self) -> dict:
        return self.m_rsp_header

    def get_http_status_code(self) -> HTTPStatus:
        if self.m_resp is None:
            return HTTPStatus.NOT_ACCEPTABLE

        return self.m_resp.status_code
    
    @staticmethod
    def __log_headers(header_type: str, headers: dict) -> None:
        if LOG_HEADERS:
            _LOGGER.debug(f"******************** Headers {header_type} ********************")
            for key, value in headers.items():
                _LOGGER.debug(f"{key}: {value}")
            _LOGGER.debug("******************************************************")
        
    def __open(self, http_req_headers: dict=None, timeout_connect_read: int=2) -> requests.Response:
        XTreamCodeHTTPStream.__log_headers("Req", http_req_headers)
        # Redirects are followed by hand so every hop can be validated (see is_url_target_allowed)
        url = self.m_uri
        for _ in range(MAX_REDIRECTS + 1):
            resp = requests.request("GET", url, headers=http_req_headers, stream=True, timeout=timeout_connect_read, allow_redirects=False)
            if resp is None:
                return None

            if resp.is_redirect or resp.is_permanent_redirect:
                location = resp.headers.get("location")
                resp.close()
                if not location:
                    return None

                url = urllib.parse.urljoin(url, location)
                if not is_url_target_allowed(url, self.m_allow_private_redirects):
                    _LOGGER.error(f"HTTPStream: refusing redirect to '{HTTPUtils.redact_url(url)}' (not a public http(s) address)")
                    return None
                continue

            if int(resp.status_code / 100) == 2:
                XTreamCodeHTTPStream.__log_headers("Res", resp.headers)
                return resp

            resp.close()
            return None

        _LOGGER.error(f"HTTPStream: too many redirects for '{HTTPUtils.redact_url(self.m_uri)}'")
        return None
