# xtreamcodeserver

Python library that serves your media through an Xtream Codes compatible API, so IPTV players (TV, box, phone) can browse and
play them. Its only dependency is `requests`. Used by [XtreamHub](https://github.com/o0Zz/XtreamHub).

## Try it

    pip install git+https://github.com/o0Zz/xtreamcodeserver
    python -m xtreamcodeserver -vod /path/to/movies -serie /path/to/series

Serves the mkv, avi and mp4 files of these folders on port 8081, username `test`, password `test`. `-h` lists the options.

## Use it

```python
import time

from xtreamcodeserver import *
from xtreamcodeserver.providers.inmemory.credentials_provider import XTreamCodeCredentialsMemoryProvider
from xtreamcodeserver.providers.inmemory.entry_provider import XTreamCodeEntryMemoryProvider

#Create credentials test/test
credentials_provider = XTreamCodeCredentialsMemoryProvider()
credentials_provider.add_or_update_credentials(XTreamCodeCredentials("test", "test"))

#Add MyMovie.mkv to CategoryName
entry_provider = XTreamCodeEntryMemoryProvider()
category1 = XTreamCodeCategory(name="CategoryName", category_type=XTreamCodeType.VOD)
category1.add_entry(XTreamCodeVod(name="MyMovie", extension=".mkv", stream=XTreamCodeFileSystemStream("./MyMovie.mkv"), description="This is the description for MyMovie"))
entry_provider.add_category(category1)

#Start server
#The proxy registry backs the /proxy/ URLs of the HLS playlists: give the same one to every XTreamCodePlaylistProxyStream
proxy_registry = XTreamCodeProxyMemoryRegistry()
server_xtreamcode = XTreamCodeServer(entry_provider, None, credentials_provider, proxy_registry)
server_xtreamcode.setup("0.0.0.0", 8081, "http://127.0.0.1:8081")
server_xtreamcode.start()

print("Server started, it will stop automatically after 10s...")

time.sleep(10)
server_xtreamcode.stop()
```

- **Streams:** `XTreamCodeFileSystemStream`, `XTreamCodeHTTPStream` (relayed), `XTreamCodeHTTPRedirectStream`,
  `XTreamCodePlaylistProxyStream` (HLS, hides the upstream address) and `XTreamCodeMemoryStream`. Your own: `IXTreamCodeStream`.
- **Data:** the providers in memory (`providers/inmemory/`) suit most needs. Your own: `IXTreamCodeEntryProvider`,
  `IXTreamCodeEPGProvider`, `IXTreamCodeCredentialsProvider`.
- **Changes while it runs:** build new categories and publish them with `set_categories()`, the guide with `set_channels()`.
- `start()` raises `OSError` when the port cannot be used.

## URLs

| URL | Answers |
|---|---|
| `/player_api.php?username=..&password=..` | Account and server |
| `/player_api.php?..&action=<action>` | JSON, see the actions below |
| `/get.php?..` | m3u playlist. Optional: `filter=live`, `vod` or `serie`, `category_id=<id>` |
| `/xmltv.php?..` | TV guide |
| `/live/<username>/<password>/<id>.ts` or `.m3u8` | A channel |
| `/movie/<username>/<password>/<id>.mkv` | A movie |
| `/series/<username>/<password>/<id>.mkv` | An episode |

Actions: `get_live_categories`, `get_vod_categories`, `get_series_categories`, `get_live_streams`, `get_vod_streams`, `get_series`,
`get_vod_info` (`vod_id`), `get_series_info` (`series_id`), `get_short_epg` and `get_simple_data_table` (`stream_id`). Add your own with
`register_action()`. `u` and `p` are accepted for `username` and `password`.

Not provided: TMDb identifiers, technical information on the video and audio.

## Develop

    uv run --extra dev pytest xtreamcodeserver/tests

The version comes from git: a release is a tag, `git tag 1.2.3`.

[MIT License](LICENSE)
