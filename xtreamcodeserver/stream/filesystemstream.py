import logging
import os
import mimetypes
from xtreamcodeserver.interfaces.stream import IXTreamCodeStream
from http import HTTPStatus

from xtreamcodeserver.utils.http_utils import HTTPUtils, RangeNotSatisfiable

_LOGGER = logging.getLogger(__name__)

#Add few mimetypes not present in default python mimetypes
mimetypes.add_type('video/x-matroska', '.mkv')

class XTreamCodeFileSystemStream(IXTreamCodeStream):
    def __init__(self, file_path: str):
        self.m_uri = file_path
        self.m_file = None
        self.m_remaining = 0  # Bytes still to send
        self.m_http_status = HTTPStatus.OK
        self.m_http_headers = {}

    def clone(self) -> "XTreamCodeFileSystemStream":
        return XTreamCodeFileSystemStream(self.m_uri)

    def get_uri(self) -> str:
        return self.m_uri
    
    def set_uri(self, uri: str) -> None:
        self.m_uri = uri

    def is_available(self) -> bool:
        return os.path.isfile(self.m_uri)

    def open(self, http_req_path: str, http_req_headers: dict) -> bool:
        """Raises OSError when the file cannot be read."""
        self.m_file = open(self.m_uri, "rb")
        total_size = os.fstat(self.m_file.fileno()).st_size
        self.m_http_headers = {"accept-ranges": "bytes"}

        try:
            byte_range = HTTPUtils.parse_range(http_req_headers, total_size)
        except RangeNotSatisfiable:
            self.m_http_status = HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE
            self.m_http_headers["content-range"] = f"bytes */{total_size}"
            self.m_http_headers["content-length"] = 0
            self.m_remaining = 0
            return True

        first, last = byte_range if byte_range is not None else (0, total_size - 1)
        self.m_http_status = HTTPStatus.OK
        if byte_range is not None:
            self.m_http_status = HTTPStatus.PARTIAL_CONTENT
            self.m_http_headers["content-range"] = f"bytes {first}-{last}/{total_size}"

        self.m_remaining = last - first + 1
        extension = os.path.splitext(self.m_uri)[1].lower()
        self.m_http_headers["content-type"] = mimetypes.types_map.get(extension, "application/octet-stream")
        self.m_http_headers["content-length"] = self.m_remaining
        self.m_file.seek(first)
        return True

    def close(self) -> None:
        if self.m_file:
            self.m_file.close()
            self.m_file = None

    def is_opened(self) -> bool:
        return self.m_file is not None

    def is_end_of_stream(self) -> bool:
        return self.m_remaining <= 0

    def read_chunk(self, chunk_size: int=8192) -> bytes:
        ret = self.m_file.read(min(chunk_size, self.m_remaining))
        self.m_remaining -= len(ret)
        if not ret:  # The file was truncated meanwhile
            self.m_remaining = 0
        return ret

    def get_http_headers(self) -> dict:
        return self.m_http_headers

    def get_http_status_code(self) -> HTTPStatus:
        if self.m_file is None:
            return HTTPStatus.NOT_ACCEPTABLE

        return self.m_http_status
