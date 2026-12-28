import logging
import threading
import time

_LOGGER = logging.getLogger(__name__)


class AuthThrottle:
    """Per client IP lock-out after too many failed logins (brute-force protection)."""

    def __init__(self, max_failures: int, lockout_seconds: int):
        self.m_lock = threading.Lock()
        self.m_max_failures = max_failures
        self.m_lockout_seconds = lockout_seconds
        self.m_clients = {}  # ip -> [failure_count, window_start, locked_until]

    def is_enabled(self) -> bool:
        return self.m_max_failures > 0 and self.m_lockout_seconds > 0

    def is_locked(self, client_ip: str) -> bool:
        if not self.is_enabled():
            return False

        now = time.monotonic()
        with self.m_lock:
            state = self.m_clients.get(client_ip)
            if state is None:
                return False

            if state[2] > now:
                return True

            if state[1] + self.m_lockout_seconds < now:  # Window expired, forget it
                self.m_clients.pop(client_ip, None)

            return False

    def record_failure(self, client_ip: str) -> None:
        if not self.is_enabled():
            return

        now = time.monotonic()
        with self.m_lock:
            state = self.m_clients.get(client_ip)
            if state is None or state[1] + self.m_lockout_seconds < now:
                state = [0, now, 0.0]
                self.m_clients[client_ip] = state

            state[0] += 1
            if state[0] >= self.m_max_failures:
                state[2] = now + self.m_lockout_seconds
                _LOGGER.warning(f"{client_ip} -> Locked out for {self.m_lockout_seconds}s after {state[0]} failed login attempts")

            if len(self.m_clients) > 10000:  # Bound memory: purge expired entries
                for ip in [ip for ip, s in self.m_clients.items() if s[2] <= now and s[1] + self.m_lockout_seconds < now]:
                    self.m_clients.pop(ip, None)

    def record_success(self, client_ip: str) -> None:
        if not self.is_enabled():
            return

        with self.m_lock:
            state = self.m_clients.get(client_ip)
            if state is not None and state[2] <= time.monotonic():
                self.m_clients.pop(client_ip, None)
