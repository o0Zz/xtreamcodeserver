import logging
import zlib

from xtreamcodeserver.entry.entry import XTreamCodeEntry, XTreamCodeType, normalize_name_for_id, XTREAMCODE_ID_MAX_VALUE

_LOGGER = logging.getLogger(__name__)

class XTreamCodeContainer:
    def __init__(self, name: str, type: XTreamCodeType, entry_id: int=None, extra_id: int=0):
        self.m_id = entry_id
        self.m_type = type
        self.m_name = name
        
        if extra_id is None:
            extra_id = 0

        if self.m_id is None:
            self.m_id = zlib.crc32(("%s#%d#%d" % (normalize_name_for_id(name), type, extra_id)).encode('utf-8')) & XTREAMCODE_ID_MAX_VALUE  # If the id is not provided use a crc of the crc of the name as ID to be able to have everytime the same id
        if self.m_id > XTREAMCODE_ID_MAX_VALUE:
            _LOGGER.error("Invalid entry ID (%d), ID value bigger than the maximum allowed (%d)" % (self.m_id, XTREAMCODE_ID_MAX_VALUE))

        self.m_entry_list = {}

    def get_type(self) -> XTreamCodeType:
        return self.m_type
        
    def get_name(self) -> str:
        return self.m_name

    def get_entry_id(self) -> int:
        return self.m_id

    def is_container(self) -> bool:
        return True
    
    def get_entries(self) -> list[XTreamCodeEntry]:
        return list(self.m_entry_list.values())
    
    def get_accepted_type(self) -> XTreamCodeType:
        """Type of the entries this container holds, None: any."""
        return None

    # An entry is found by its id: `container[entry]` returns the one of the container that has the id of `entry`

    def __len__(self) -> int:
        return len(self.m_entry_list)

    def __iter__(self):
        return iter(self.get_entries())

    def __contains__(self, entry: XTreamCodeEntry) -> bool:
        return entry.get_entry_id() in self.m_entry_list

    def __getitem__(self, entry: XTreamCodeEntry) -> XTreamCodeEntry:
        return self.m_entry_list[entry.get_entry_id()]

    def __delitem__(self, entry: XTreamCodeEntry) -> None:
        del self.m_entry_list[entry.get_entry_id()]

    def _add(self, entry: XTreamCodeEntry) -> None:
        if self.get_accepted_type() not in (None, entry.get_type()):
            raise ValueError(f"Invalid entry type ({entry.get_type()}) for container ({self.get_type()}) (Entry: {entry.get_name()})")
        self.m_entry_list[entry.get_entry_id()] = entry

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.m_name!r}, {len(self)} entries)"
