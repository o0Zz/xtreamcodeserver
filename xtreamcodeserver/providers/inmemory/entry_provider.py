import logging
import threading
from xtreamcodeserver.entry.category import XTreamCodeCategory
from xtreamcodeserver.entry.entry import XTreamCodeEntry, XTreamCodeType
from xtreamcodeserver.interfaces.entryprovider import IXTreamCodeEntryProvider

_LOGGER = logging.getLogger(__name__)

class XTreamCodeEntryMemoryProvider(IXTreamCodeEntryProvider):

    def __init__(self):
        self.m_lock = threading.RLock()
        self.m_categories = {}
        self.m_index = None  # entry id -> entry, built when first needed after a change of the categories

    # ------------------------------------------------------------

    def get_entry(self, entry_id: int) -> XTreamCodeEntry:
        """An entry added to a category after its publication is found too, but slowly: publish the category again."""
        try:
            entry_id = int(entry_id)
        except (TypeError, ValueError):
            return None

        with self.m_lock:
            if self.m_index is None or entry_id not in self.m_index:
                self.m_index = {}
                for category in self.m_categories.values():
                    self.__index(category)
            return self.m_index.get(entry_id)

    def __index(self, entry: XTreamCodeEntry) -> None:
        self.m_index.setdefault(entry.get_entry_id(), entry)
        if entry.is_container():
            for child in entry.get_entries():
                self.__index(child)

    # ------------------------------------------------------------
    
    def get_entries(self, category_type: XTreamCodeType=None, category_id: int=None) -> list[XTreamCodeEntry]:
        entry_list = []
        with self.m_lock:
            for _category_id, category in self.m_categories.items():
                if (category_id is None) or int(category_id) == _category_id:
                    if (category_type is None) or category.get_type() == category_type:
                        entry_list.extend(category.get_entries())

        return entry_list
     
    # ------------------------------------------------------------

    def get_category(self, category_id: int=None) -> XTreamCodeCategory:
        with self.m_lock:
            if category_id in self.m_categories:
                return  self.m_categories[category_id]
        return None
    
    # ------------------------------------------------------------

    def get_categories(self, type: XTreamCodeType) -> list[dict]:
        category_list = []

        with self.m_lock:
            for category_id, category in self.m_categories.items():
                if category.get_type() == type:
                    category_list.append(category.get_json())

        return category_list
   
    # ------------------------------------------------------------

    def clear_categories(self) -> None:
        with self.m_lock:
            self.m_categories.clear()
            self.m_index = None

    # ------------------------------------------------------------

    def set_categories(self, category_list: dict[int, XTreamCodeCategory]) -> None:
        with self.m_lock:
            self.m_categories.clear()
            self.m_index = None
            for category_id, category in category_list.items():
                self.m_categories[category.get_entry_id()] = category

    # ------------------------------------------------------------

    def add_category(self, category: XTreamCodeCategory) -> None:
        with self.m_lock:
            self.m_index = None
            self.m_categories[category.get_entry_id()] = category
