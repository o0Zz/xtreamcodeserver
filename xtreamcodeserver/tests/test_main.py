import json
import os
import socket
import subprocess
import sys
import time
import urllib.request

import pytest

# As "python -m xtreamcodeserver", and as the "xtreamcodeserver" command installed by pyproject.toml
COMMANDS = {
    "module": ["-m", "xtreamcodeserver"],
    "script": ["-c", "from xtreamcodeserver.__main__ import main; main()"],
}


@pytest.mark.parametrize("command", COMMANDS.values(), ids=COMMANDS.keys())
def test_command_line_serves_a_folder(tmp_path, command):
    folder = tmp_path / "Movies"
    folder.mkdir()
    (folder / "MyMovie.mkv").write_bytes(b"content")
    (folder / "ignored.torrent").write_bytes(b"not a movie")

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    process = subprocess.Popen([sys.executable, *command, "-vod", str(folder), "-addr", "127.0.0.1", "-port", str(port)],
                               cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        url = f"http://127.0.0.1:{port}/player_api.php?username=test&password=test&action=get_vod_streams"
        deadline = time.monotonic() + 20
        while True:
            try:
                with urllib.request.urlopen(url, timeout=5) as response:
                    streams = json.load(response)
                break
            except OSError:
                assert process.poll() is None, "the server stopped"
                assert time.monotonic() < deadline, "the server does not answer"
                time.sleep(0.1)
        assert [stream["name"] for stream in streams] == ["MyMovie"]
    finally:
        process.kill()
        process.wait()
