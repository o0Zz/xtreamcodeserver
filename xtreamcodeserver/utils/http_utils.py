import ipaddress
import re
import urllib.parse

class RangeNotSatisfiable(Exception):
    """The client asked for bytes the resource does not have (HTTP 416)."""


class HTTPUtils:

    @staticmethod
    def parse_range(http_req_headers: dict, total_size: int):
        """Returns the (first, last) byte asked by the Range header, None when the whole resource is asked.

        Several ranges at once, or a malformed header, count as no range: the RFC allows to ignore them.
        Raises RangeNotSatisfiable when the range starts after the end.
        """
        match = re.fullmatch(r"\s*bytes\s*=\s*([0-9]*)\s*-\s*([0-9]*)\s*", (http_req_headers or {}).get("range") or "", re.IGNORECASE)
        if match is None or match.group(1) == match.group(2) == "":
            return None

        if match.group(1) == "":  # "bytes=-500": the last 500 bytes
            count = min(int(match.group(2)), total_size)
            if count == 0:
                raise RangeNotSatisfiable()
            return total_size - count, total_size - 1

        first = int(match.group(1))
        last = int(match.group(2)) if match.group(2) else total_size - 1
        if last < first and match.group(2):
            return None
        if first >= total_size:
            raise RangeNotSatisfiable()
        return first, min(last, total_size - 1)

    @staticmethod
    def redact_url(url: str) -> str:
        """Returns an upstream URL safe for logging: host and file name only, the rest can hold the credentials of the provider."""
        try:
            parts = urllib.parse.urlsplit(url or "")
        except ValueError:
            return "***"
        if not parts.netloc:
            return url  # A local path

        host = parts.netloc.rsplit("@", 1)[-1]
        folder, _, filename = parts.path.rpartition("/")
        return f"{parts.scheme}://{host}{'/***' if folder else ''}/{filename}{'?***' if parts.query else ''}"

    @staticmethod
    def redact_credentials(path: str, password: str = None, mask_path_segments: bool = False) -> str:
        """Returns a copy of a request path/URL safe for logging.

        The values of the "password" / "p" query parameters are masked. When `password` is given every path
        segment equal to it is masked (/live/user/password/1.ts -> /live/user/***/1.ts). When
        `mask_path_segments` is set (credentials unknown, e.g. failed login) every segment between the first
        and the last one is masked, since the password may be any of them.
        """
        parts = urllib.parse.urlsplit(path or "")

        query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        query = [(key, "***" if key.lower() in ("password", "p") else value) for key, value in query]

        segments = parts.path.split("/")
        if mask_path_segments and len(segments) > 3:
            segments = [segments[0], segments[1]] + ["***"] * (len(segments) - 3) + [segments[-1]]
        elif password:
            segments = ["***" if password in (segment, urllib.parse.unquote(segment)) else segment for segment in segments]

        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, "/".join(segments), urllib.parse.urlencode(query, safe="*"), parts.fragment))

    @staticmethod
    def parse_networks(cidr_list: list) -> list:
        """Parses ["192.168.1.0/24", "10.0.0.1", ...] into ip_network objects. Raises ValueError on bad input."""
        networks = []
        for cidr in (cidr_list or []):
            networks.append(ipaddress.ip_network(str(cidr).strip(), strict=False))
        return networks

    @staticmethod
    def is_ip_in_networks(ip: str, networks: list) -> bool:
        try:
            address = ipaddress.ip_address(ip)
        except ValueError:
            return False

        return any(address in network for network in networks)

    @staticmethod
    def get_client_ip(peer_ip: str, x_forwarded_for: str, trusted_proxies: list) -> str:
        """Returns the real client IP.

        peer_ip: address of the TCP peer (what the socket sees).
        x_forwarded_for: value of the X-Forwarded-For header, or None.
        trusted_proxies: ip_network list (see parse_networks) of reverse proxies allowed to set X-Forwarded-For.

        When the peer is not a trusted proxy the header is ignored (a client could forge it).
        Otherwise the header is walked from the right (the last hop appended by our proxy is the most
        trustworthy): the first address that is not itself a trusted proxy is the client.
        """
        if not trusted_proxies or not x_forwarded_for or not HTTPUtils.is_ip_in_networks(peer_ip, trusted_proxies):
            return peer_ip

        hops = [hop.strip() for hop in x_forwarded_for.split(",") if hop.strip()]
        for hop in reversed(hops):
            try:
                ipaddress.ip_address(hop)
            except ValueError:
                return peer_ip  # Malformed header: do not trust any of it

            if not HTTPUtils.is_ip_in_networks(hop, trusted_proxies):
                return hop

        return peer_ip
    