import importlib.metadata
import pytest
import requests
import datetime
from xtreamcodeserver.credentials.credentials import XTreamCodeCredentials
from xtreamcodeserver.interfaces.datetimeprovider import IXTreamCodeDateTimeProvider
from xtreamcodeserver.providers.inmemory.credentials_provider import XTreamCodeCredentialsMemoryProvider
from xtreamcodeserver.server import XTreamCodeServer
from xtreamcodeserver.providers.inmemory.proxy_registry import XTreamCodeProxyMemoryRegistry
from xtreamcodeserver.version import get_version

class DateTimeProviderTest(IXTreamCodeDateTimeProvider):
    def __init__(self) -> None:
        self.dt = datetime.datetime(year=2024, month=1, day=1, tzinfo=datetime.timezone.utc)

    def utcnow(self) -> datetime.datetime:
        return self.dt
    
class TestInfos:
    
    def setup_class(self):
        self.bind_port = 8084
        self.credentials = XTreamCodeCredentialsMemoryProvider()
        self.datetime_provider = DateTimeProviderTest()
        self.server = XTreamCodeServer(None, None, self.credentials, XTreamCodeProxyMemoryRegistry(), self.datetime_provider)
        self.server.setup(bind_port=self.bind_port)
        self.server.start()
        self.test_url = f"http://127.0.0.1:{self.bind_port}/player_api.php?username=test&password=test"
        
    def teardown_class(self):
        self.server.stop()

    def test_correct_expiration_date(self):
        self.credentials.add_or_update_credentials(XTreamCodeCredentials("test", "test", datetime.datetime(year=2034, month=1, day=1, tzinfo=datetime.timezone.utc)))
        r = requests.get(self.test_url)
        assert r.json()["user_info"]["exp_date"] == 2019686400

    def test_registered_action_is_invoked_once_authenticated(self):
        self.credentials.add_or_update_credentials(XTreamCodeCredentials("test", "test"))
        queries = []

        def on_refresh(query):
            queries.append(query)
            return {"refresh": "requested"}

        self.server.register_action("refresh", on_refresh)

        r = requests.get(self.test_url + "&action=refresh&provider=local")
        assert r.status_code == 200
        assert r.json() == {"refresh": "requested"}
        assert queries[0]["provider"] == "local"

        r = requests.get(self.test_url.replace("password=test", "password=wrong") + "&action=refresh")
        assert r.status_code == 401
        assert len(queries) == 1

    def test_correct_user_info(self):
        self.credentials.add_or_update_credentials(XTreamCodeCredentials("test", "test"))
        r = requests.get(self.test_url)
        assert r.json()["user_info"] == {
            "username": "test",
            "password": "test",
            "message": "",
            "auth": 1,
            "status": "Active",
            "is_trial": 0,
            "active_cons": 0,
            "created_at": 0,
            "max_connections": 1,
            "allowed_output_formats": ["m3u8", "ts"]
        }

    def test_correct_server_info(self):
        self.credentials.add_or_update_credentials(XTreamCodeCredentials("test", "test"))
        r = requests.get(self.test_url)
        assert r.json()["server_info"]["port"] == str(self.bind_port)
        assert r.json()["server_info"]["https_port"] == str(self.bind_port)
        assert r.json()["server_info"]["server_protocol"] == "http"
        assert r.json()["server_info"]["rtmp_port"] == "0"
        assert r.json()["server_info"]["timezone"] == "GMT"
        assert r.json()["server_info"]["timestamp_now"] == 1704067200
        assert r.json()["server_info"]["time_now"] == "2024-01-01 00:00:00"
        assert r.json()["server_info"]["version"] == get_version()

    @pytest.mark.parametrize("offset_minutes, name, time_now", [
        (0, "GMT", "2024-01-01 00:00:00"),
        (120, "Etc/GMT-2", "2024-01-01 02:00:00"),
        (-300, "Etc/GMT+5", "2023-12-31 19:00:00"),
        (330, "GMT+05:30", "2024-01-01 05:30:00"),
        (-210, "GMT-03:30", "2023-12-31 20:30:00"),
    ])
    def test_time_is_in_the_timezone_of_the_server(self, offset_minutes, name, time_now):
        server = XTreamCodeServer(None, None, None, XTreamCodeProxyMemoryRegistry(), DateTimeProviderTest())
        server.setup(timezone=datetime.timezone(datetime.timedelta(minutes=offset_minutes), name="custom"))
        info = server.get_server_info({}, "http://127.0.0.1:8084")["server_info"]
        assert (info["timezone"], info["time_now"], info["timestamp_now"]) == (name, time_now, 1704067200)

    def test_version_is_the_installed_package_version(self, monkeypatch):
        monkeypatch.setattr(importlib.metadata, "version", lambda name: "1.1.0.post13" if name == "xtreamcodeserver" else None)
        assert get_version() == "1.1.0.post13"

    def test_version_is_unknown_when_the_package_is_not_installed(self, monkeypatch):
        def not_installed(name):
            raise importlib.metadata.PackageNotFoundError(name)
        monkeypatch.setattr(importlib.metadata, "version", not_installed)
        assert get_version() == "unknown"
        
