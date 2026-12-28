from abc import ABC, abstractmethod
import datetime

class IXTreamCodeDateTimeProvider(ABC):

    @abstractmethod
    def utcnow(self) -> datetime.datetime:
        raise NotImplementedError("Must be implemented by Subclasses !")
