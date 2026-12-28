
from abc import ABC, abstractmethod
from xtreamcodeserver.entry.category import XTreamCodeCategory
from xtreamcodeserver.entry.entry import XTreamCodeEntry, XTreamCodeType

class IXTreamCodeEntryProvider(ABC):

    def for_user(self, username: str) -> "IXTreamCodeEntryProvider":
        """What this user is allowed to see and play (username: None when the server has no authentication).
        By default every user shares the same catalog. Called for each request: must be fast."""
        return self

    @abstractmethod
    def get_entry(self, entry_id: int) -> XTreamCodeEntry:
        raise NotImplementedError("Must be implemented by Subclasses !")

    @abstractmethod
    def get_entries(self, category_type: XTreamCodeType=None, category_id: int=None) -> list[XTreamCodeEntry]:
        raise NotImplementedError("Must be implemented by Subclasses !")

    @abstractmethod
    def get_category(self, category_id: int=None) -> XTreamCodeCategory:
        raise NotImplementedError("Must be implemented by Subclasses !")
    
    @abstractmethod
    def get_categories(self, type: XTreamCodeType) -> list[XTreamCodeCategory]:
        raise NotImplementedError("Must be implemented by Subclasses !")
