import json
from http.server import BaseHTTPRequestHandler
from http import HTTPStatus
import logging
import urllib.parse
import os
from xtreamcodeserver.activestreams import XTreamCodeActiveStreams
from xtreamcodeserver.stream.httpstream import XTreamCodeHTTPStream
from xtreamcodeserver.interfaces.stream import IXTreamCodeStream
from xtreamcodeserver.interfaces.proxyregistry import IXTreamCodeProxyRegistry
from xtreamcodeserver.stream.playlistproxystream import XTreamCodePlaylistProxyStream, join_upstream_url
from xtreamcodeserver.utils.http_utils import HTTPUtils

_LOGGER = logging.getLogger(__name__)

class XTreamCodeHTTPRequestHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def __init__(self, xtreamcode_server, active_streams: XTreamCodeActiveStreams, proxy_registry: IXTreamCodeProxyRegistry, allow_all_origin: bool, chunk_size: int, request_timeout_seconds: int, trusted_proxies: list, *args):
        self.m_xtreamcode_server = xtreamcode_server
        self.m_active_streams = active_streams
        self.m_proxy_registry = proxy_registry
        self.m_allow_all_origin = allow_all_origin
        self.m_chunk_size = chunk_size
        self.m_trusted_proxies = trusted_proxies  # ip_network list, see HTTPUtils.get_client_ip
        # Socket timeout (seconds) while reading the request. Without it an idle client
        # (slowloris) holds a handler thread forever. None disables it.
        self.timeout = request_timeout_seconds
        BaseHTTPRequestHandler.__init__(self, *args)

    def log_message(self, format, *args):
        # _LOGGER.info(format % args)
        return

    def close(self):
        self.close_connection = True  # Request BaseHTTPRequestHandler to close connection

    def __send_response_json(self, http_status_code, reply):
        reply_json = json.dumps(reply)
        reply_json = reply_json.encode('utf-8')
        http_headers = dict()
        http_headers["content-type"] = "application/json"
        http_headers["content-length"] = len(reply_json)

        self.__send_response(http_status_code, http_headers, reply_json)

    def __send_response(self, http_status_code, http_headers, body=None):
        if int(http_status_code) // 100 != 2:
            _LOGGER.warning(
                "%s:%d HTTP RESPONSE ERROR: %s !" % (self.client_address[0], self.client_address[1], http_status_code))

        _LOGGER.debug("%s:%d HTTP RESPONSE: %d (Headers: %s)" % (
            self.client_address[0], self.client_address[1], http_status_code, http_headers))
        # _LOGGER.debug("HTTP BODY: %s" % body)

        BaseHTTPRequestHandler.send_response(self, int(http_status_code))
        self.send_headers(http_headers)

        if body and self.command != "HEAD":
            self.wfile.write(body)

    def __send_error(self, http_status_code, message=None):
        _LOGGER.error("%s:%d HTTP RESPONSE ERROR: %s (%s)" % (self.client_address[0], self.client_address[1], http_status_code, message))
        BaseHTTPRequestHandler.send_error(self, int(http_status_code), message)

    def send_headers(self, http_headers):
        http_headers_lower = {k.lower(): v for k, v in http_headers.items()}

        for key in http_headers_lower:
            BaseHTTPRequestHandler.send_header(self, key, http_headers_lower[key])

        if self.m_allow_all_origin:
            if "access-control-allow-origin" not in http_headers_lower:
                self.send_header("access-control-allow-origin", "*")

        BaseHTTPRequestHandler.end_headers(self)

    def get_headers(self):
        return self.headers

    def get_query(self):
        return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query))

    def get_path(self):
        return urllib.parse.urlparse(self.path).path

    def stream(self, stream: IXTreamCodeStream, on_bytes_sent=None) -> None:
        client_info = "%s:%d" % (self.client_address[0], self.client_address[1])

        # Never the URL itself: it holds the credentials of the upstream provider
        safe_uri = HTTPUtils.redact_url(stream.get_uri())
        _LOGGER.info(f"{client_info} -> Streaming uri -> {safe_uri}")

        total_bytes_sent = 0
        try:
            # The request is parsed and the client authenticated: lift the request read timeout so a
            # paused player (TCP window full) does not get cut off. Concurrency is bounded by max_connections.
            self.connection.settimeout(None)

            if self.command == "HEAD" and not stream.is_open_harmless():
                self.send_response(HTTPStatus.OK)
                self.send_headers(stream.get_http_headers())
                return

            try:
                opened = stream.open(self.get_path(), self.get_headers())
            except FileNotFoundError:
                opened = False
            except OSError as e:
                # Upstream that cannot be reached, unreadable file. The text of the exception can hold the URL
                _LOGGER.error(f"{client_info} -> Unable to open stream: {safe_uri} ({type(e).__name__})")
                self.send_error(HTTPStatus.BAD_GATEWAY)
                return

            if opened:
                self.send_response(stream.get_http_status_code())
                self.send_headers(stream.get_http_headers())

                if self.command == "HEAD":
                    return

                while stream.is_opened() and not stream.is_end_of_stream():
                    chunk = stream.read_chunk(chunk_size=self.m_chunk_size)
                    if chunk:
                        total_bytes_sent += len(chunk)
                        try:
                            self.wfile.write(chunk)
                            if on_bytes_sent is not None:
                                on_bytes_sent(len(chunk))
                        except (ConnectionAbortedError, ConnectionResetError, IOError):
                            _LOGGER.info(f"{client_info} -> Client disconnected !")
                            break
                        except Exception:
                            _LOGGER.exception(f"{client_info} -> Streaming exception during streaming")
                            break

                if stream.is_end_of_stream():
                    _LOGGER.info(f"{client_info} -> Streaming stopped - Stream reach end of stream (Bytes sent: {total_bytes_sent})")
                elif not stream.is_opened():
                    _LOGGER.warning(f"{client_info} -> Streaming stopped - Stream closed (Bytes sent: {total_bytes_sent})")
            else:
                _LOGGER.error(f"{client_info} -> Unable to open stream: {safe_uri} (Return 404)")
                self.send_error(HTTPStatus.NOT_FOUND)
        except Exception:
            _LOGGER.exception(f"{client_info} -> Unexpected streaming exception")
        finally:
            stream.close()

    def __stream_if_allowed(self, credentials, stream: IXTreamCodeStream, client_ip: str, entry_id: int=None) -> None:
        username = credentials.get_username() if credentials is not None else None
        if self.m_active_streams.is_refused(username, client_ip):
            _LOGGER.info(f"{client_ip} -> Stream refused, user '{username}' was just disconnected")
            stream.close()
            return self.__send_error(HTTPStatus.FORBIDDEN, "Disconnected by the administrator !")

        max_connections = credentials.get_max_connections() if credentials is not None else None
        active_stream = self.m_active_streams.open(username, client_ip, entry_id, self.headers.get("user-agent"), self.connection, max_connections)
        if active_stream is None:
            _LOGGER.warning("%s:%d -> Max connections reached for user '%s'" % (self.client_address[0], self.client_address[1], credentials.get_username()))
            stream.close()
            return self.__send_error(HTTPStatus.TOO_MANY_REQUESTS, "Max connections reached !")

        try:
            self.stream(stream, lambda count: self.m_active_streams.add_bytes_sent(active_stream, count))
        finally:
            self.m_active_streams.close(active_stream, self.connection)

    def __authenticate(self, query: dict, path_splitted: list):
        # Check credentials for /xxxx/username/password/stream_id or get.php?username=username&password=password
        candidates = [(query.get("username"), query.get("password"))]
        if len(path_splitted) >= 3:
            candidates.append((path_splitted[0], path_splitted[1]))
            candidates.append((path_splitted[1], path_splitted[2]))

        # In a path, a client writes "p@ss/word" as "p%40ss%2Fword"
        for username, password in candidates[1:]:
            decoded = (urllib.parse.unquote(username), urllib.parse.unquote(password))
            if decoded != (username, password):
                candidates.append(decoded)

        for username, password in candidates:
            authenticated, credentials = self.m_xtreamcode_server.authenticate(username, password)
            if authenticated:
                return True, credentials

        return False, None

    @staticmethod
    def __is_safe_filename(filename: str) -> bool:
        return bool(filename) and ("/" not in filename) and ("\\" not in filename) and (filename not in (".", ".."))

    def do_OPTIONS(self):
        http_headers = {"Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
                        "Access-Control-Allow-Headers": "Content-Type"}

        self.__send_response(HTTPStatus.OK, http_headers)
        self.close()

    def do_HEAD(self):
        self.do_GET()  # The body is left out where it would be sent

    def do_GET(self):
        try:
            # X-Forwarded-* headers are honoured only when the peer is a trusted reverse proxy
            peer_is_trusted_proxy = HTTPUtils.is_ip_in_networks(self.client_address[0], self.m_trusted_proxies)
            client_ip = HTTPUtils.get_client_ip(self.client_address[0], self.headers.get("x-forwarded-for"), self.m_trusted_proxies)
            client_info = "%s:%d" % (self.client_address[0], self.client_address[1])
            if client_ip != self.client_address[0]:
                client_info += f" (client {client_ip})"
            range = self.headers.get("range")

            interface_ip = self.request.getsockname()[0]
            forwarded = None
            if peer_is_trusted_proxy:
                forwarded = {"proto": self.headers.get("x-forwarded-proto"),
                             "host": self.headers.get("x-forwarded-host"),
                             "port": self.headers.get("x-forwarded-port")}
            base_url = self.m_xtreamcode_server.get_base_url(forwarded, interface_ip)
            query = self.get_query()
            path_splitted = self.get_path().split('/')[1:]

            if query.get("u") and not query.get("username"):
                query["username"] = query.get("u")
            if query.get("p") and not query.get("password"):
                query["password"] = query.get("p")

            # Brute-force protection: clients with too many failed logins are locked out for a while
            if self.m_xtreamcode_server.is_client_locked_out(client_ip):
                _LOGGER.info(f"{client_info} HTTP GET: {HTTPUtils.redact_credentials(self.path, mask_path_segments=True)} (Locked out)")
                return self.__send_error(HTTPStatus.TOO_MANY_REQUESTS, "Too many failed login attempts, try again later !")

            authenticated, credentials = self.__authenticate(query, path_splitted)
            if not authenticated:
                _LOGGER.info(f"{client_info} HTTP GET: {HTTPUtils.redact_credentials(self.path, mask_path_segments=True)} (Unauthorized)")
                self.m_xtreamcode_server.on_authentication_failed(client_ip)
                return self.__send_error(HTTPStatus.UNAUTHORIZED, "Invalid username/password, inactive or expired !")

            self.m_xtreamcode_server.on_authentication_succeeded(client_ip)

            if credentials is not None:
                # The account that authenticated, not the one the query claims: they differ when the URL path holds
                # the credentials, and the catalog depends on the user
                query["username"] = credentials.get_username()
                query["password"] = credentials.get_password()

            # Never write the password to the log file
            password = credentials.get_password() if credentials is not None else query.get("password")
            _LOGGER.info(f"{client_info} HTTP GET: {HTTPUtils.redact_credentials(self.path, password)} (Range: {range})")

            if path_splitted[-1] == "get.php" or path_splitted[-1] == "playlist.m3u":
                m3u_str = self.m_xtreamcode_server.get_m3u(query, base_url).encode('utf-8')
                self.__send_response(HTTPStatus.OK,
                                     http_headers={"Content-Disposition": "attachment; filename=\"playlist.m3u\"",
                                                   "Content-Type": "audio/x-mpegurl",
                                                   "Content-Length": len(m3u_str)}, body=m3u_str)

            elif path_splitted[-1] == "player_api.php":
                reply = self.m_xtreamcode_server.invoke_action(query.get("action"), query)
                if reply is None:
                    reply = self.m_xtreamcode_server.get_server_info(query, base_url)

                self.__send_response_json(HTTPStatus.OK, reply)

            elif path_splitted[-1] == "xmltv.php":
                reply = self.m_xtreamcode_server.get_xmltv(query, base_url).encode('utf-8')
                http_headers = dict()
                http_headers["content-type"] = "application/xml"
                http_headers["content-length"] = len(reply)

                self.__send_response(HTTPStatus.OK, http_headers, reply)

                # Stream file for /proxy/username/password/<token>/<filename>
                # The token is an opaque id registered by the playlist proxy (see IXTreamCodeProxyRegistry):
                # clients cannot make the server fetch arbitrary URLs.
            elif path_splitted[0] == "proxy":
                if len(path_splitted) < 5 or not self.__is_safe_filename(path_splitted[4]):
                    return self.__send_error(HTTPStatus.NOT_FOUND, "File not found !")

                upstream_base_url = self.m_proxy_registry.resolve(path_splitted[3])
                if upstream_base_url is None:
                    _LOGGER.warning(f"{client_info} -> Unknown proxy token (Return 404)")
                    return self.__send_error(HTTPStatus.NOT_FOUND, "File not found !")

                upstream = XTreamCodeHTTPStream(join_upstream_url(upstream_base_url, path_splitted[4]))
                if path_splitted[4].endswith(".m3u8"):  # A playlist listed by another one: its links are rewritten too
                    upstream = XTreamCodePlaylistProxyStream(upstream, self.m_proxy_registry)
                self.__stream_if_allowed(credentials, upstream, client_ip)

                # Stream file for /xxxx/username/password/stream_id or /username/password/stream_id
            elif (entry_id := os.path.splitext(path_splitted[-1])[0]).isdecimal() and (stream := self.m_xtreamcode_server.get_stream(int(entry_id), query.get("username"))):
                self.__stream_if_allowed(credentials, stream, client_ip, int(entry_id))

            else:
                self.__send_error(HTTPStatus.NOT_FOUND, "File not found !")

        except (ConnectionAbortedError, ConnectionResetError):
            _LOGGER.info(f"{client_info} Client disconnected !")
        except Exception:
            _LOGGER.exception(f"{client_info} EXCEPTION while replying to GET")
            self.__send_error(HTTPStatus.INTERNAL_SERVER_ERROR, 'An exception occured !')

        finally:
            self.close()

    def do_POST(self):
        _LOGGER.debug("%s:%d HTTP POST: %s" % (self.client_address[0], self.client_address[1], HTTPUtils.redact_credentials(self.path, mask_path_segments=True)))
        self.__send_error(HTTPStatus.NOT_IMPLEMENTED)
