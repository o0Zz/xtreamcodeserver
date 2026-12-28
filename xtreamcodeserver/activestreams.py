import itertools
import logging
import socket
import threading
import time

_LOGGER = logging.getLogger(__name__)

# A HLS player makes one short request per segment: between two of them it has no connection open but is still watching
IDLE_SECONDS = 30
# A player reconnects at once when its connection is cut: it is refused for this long after a disconnection
REFUSE_SECONDS = 60


class XTreamCodeActiveStream:
    """One client playing one entry, whatever the count of connections it opens for it."""

    def __init__(self, stream_id: int, username: str, client_ip: str, entry_id: int, user_agent: str, now: float):
        self.stream_id = stream_id
        self.username = username
        self.client_ip = client_ip
        self.entry_id = entry_id  # None: unknown
        self.user_agent = user_agent
        self.started = now  # time.time()
        self.last_seen = now
        self.bytes_sent = 0
        self.m_connections = set()

    def get_json(self) -> dict:
        return {"stream_id": self.stream_id, "username": self.username, "client_ip": self.client_ip, "entry_id": self.entry_id,
                "user_agent": self.user_agent, "started": int(self.started), "bytes_sent": self.bytes_sent,
                "connections": len(self.m_connections)}


class XTreamCodeActiveStreams:
    """Who is watching what, in memory only. Thread safe."""

    def __init__(self, clock=time.time):
        self.m_clock = clock
        self.m_lock = threading.Lock()
        self.m_ids = itertools.count(1)
        self.m_streams = {}  # (username, client_ip, entry_id) -> XTreamCodeActiveStream
        self.m_refused = {}  # (username, client_ip) -> refused until

    def is_refused(self, username: str, client_ip: str) -> bool:
        with self.m_lock:
            until = self.m_refused.get((username, client_ip))
            if until is None:
                return False
            if until <= self.m_clock():
                del self.m_refused[(username, client_ip)]
                return False
            return True

    def open(self, username: str, client_ip: str, entry_id: int, user_agent: str, connection, max_streams: int = None) -> XTreamCodeActiveStream:
        """Returns None when the user already receives max_streams (<= 0 or None: unlimited) other streams.

        entry_id: None for a proxied segment, it then belongs to the last entry this client played.
        A player opens several connections for one media (probe, seek, playlist and segments): they count for one.
        """
        with self.m_lock:
            now = self.m_clock()
            self.__purge(now)

            if entry_id is None:
                same_client = [stream for stream in self.m_streams.values() if (stream.username, stream.client_ip) == (username, client_ip)]
                if same_client:
                    entry_id = max(same_client, key=lambda stream: stream.last_seen).entry_id

            key = (username, client_ip, entry_id)
            stream = self.m_streams.get(key)
            if max_streams is not None and max_streams > 0 and self.__count(username, ignored=stream) >= max_streams:
                return None
            if stream is None:
                stream = XTreamCodeActiveStream(next(self.m_ids), username, client_ip, entry_id, user_agent, now)
                self.m_streams[key] = stream
            stream.last_seen = now
            stream.m_connections.add(connection)
            return stream

    def close(self, stream: XTreamCodeActiveStream, connection) -> None:
        with self.m_lock:
            stream.m_connections.discard(connection)
            stream.last_seen = self.m_clock()

    def count(self, username: str) -> int:
        """Streams of this user with a connection open now."""
        with self.m_lock:
            return self.__count(username)

    def __count(self, username: str, ignored: XTreamCodeActiveStream = None) -> int:
        return sum(1 for stream in self.m_streams.values() if stream.username == username and stream.m_connections and stream is not ignored)

    def add_bytes_sent(self, stream: XTreamCodeActiveStream, count: int) -> None:
        with self.m_lock:
            stream.bytes_sent += count

    def get_list(self) -> list[dict]:
        with self.m_lock:
            self.__purge(self.m_clock())
            return [stream.get_json() for stream in self.m_streams.values()]

    def disconnect(self, stream_id: int, refuse_seconds: int = REFUSE_SECONDS) -> bool:
        """Cut a stream and refuse every stream of the same user on the same IP for refuse_seconds. False: unknown stream."""
        with self.m_lock:
            key = next((key for key, stream in self.m_streams.items() if stream.stream_id == stream_id), None)
            if key is None:
                return False
            stream = self.m_streams.pop(key)
            self.m_refused[(stream.username, stream.client_ip)] = self.m_clock() + refuse_seconds
            self.__cut(stream)
        return True

    def disconnect_user(self, username: str) -> int:
        """Cut every stream of a user, without refusing the next ones (see the credentials for that). Returns their count."""
        with self.m_lock:
            keys = [key for key in self.m_streams if key[0] == username]
            for key in keys:
                self.__cut(self.m_streams.pop(key))
        return len(keys)

    @staticmethod
    def __cut(stream: XTreamCodeActiveStream) -> None:
        _LOGGER.info(f"{stream.client_ip} -> Stream of user '{stream.username}' disconnected on request")
        for connection in stream.m_connections:
            try:
                # Not close(): the thread serving this client owns the socket, its next write fails and it cleans up
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # Already gone

    def __purge(self, now: float) -> None:
        for key in [key for key, stream in self.m_streams.items() if not stream.m_connections and stream.last_seen + IDLE_SECONDS < now]:
            del self.m_streams[key]
        for key in [key for key, until in self.m_refused.items() if until <= now]:
            del self.m_refused[key]
