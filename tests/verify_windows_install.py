"""Exercise the actual Windows GUI launcher against an isolated, offline user profile."""

from contextlib import contextmanager
import hashlib
import inspect
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

from src.runtime import Runtime


def main():
    import winreg
    from tests.test_hainan_sync import HainanArchiveFixture
    from tests.test_desktop import sample
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise SystemExit("Only run on a clean Windows CI worker")
    installer = Path(os.environ["RUNNER_TEMP"]) / "Gridline-Desktop-x64.exe"
    print("Installer", installer.stat().st_size, hashlib.sha256(installer.read_bytes()).hexdigest(), flush=True)
    home = Path(os.environ["LOCALAPPDATA"]) / "Programs/Gridline Desktop OSS"
    assert not home.exists()
    port = Runtime.for_root(home).db_port + 20000
    origin = f"http://127.0.0.1:{port}"
    context = "/api/operations/context?market=hainan&revisions=monitor"

    def user_path():
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            return winreg.QueryValueEx(key, "Path")[0]

    original = user_path()

    def request(path, body=None, expected=200):
        connection = HTTPConnection("127.0.0.1", port, timeout=100)
        try:
            if body is None:
                connection.request("GET", path)
            else:
                connection.request("POST", path, json.dumps(body),
                                   {"Content-Type": "application/json", "Origin": origin})
            response = connection.getresponse()
            raw = response.read()
            assert response.status == expected, (path, response.status, raw[:200])
            if path.endswith(".js"):
                assert response.headers.get_content_type() in ("application/javascript", "text/javascript")
            return json.loads(raw) if path.startswith("/api/") else raw
        finally:
            connection.close()

    with tempfile.TemporaryDirectory(prefix="Gridline user ") as temp:
        env = dict(os.environ, PATH=temp, PYTHONPATH=temp, PYTHONUTF8="0")

        def install():
            print("Installing for the current user", flush=True)
            subprocess.run([installer, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART",
                            f"/LOG={temp}/install.log"], check=True, timeout=180)
            assert user_path() == original
            assert (home / "REVISION").read_text().strip() == os.environ["GITHUB_SHA"]
            for file in ("Gridline.exe", "src/desktop.py", "web/dist/index.html",
                         "src/modeling/gd_local.py", "src/modeling/gd_thermal.py"):
                assert (home / file).is_file(), file
            assert not any((home / "src").rglob("__main__.py"))
            for file in ("bin/gridline.exe", "src/skills", "src/cli.py", "src/workbench.py",
                         "web/node_modules", ".local/forecast-schedule", ".local/models"):
                assert not (home / file).exists(), file

        def recovery(statement, code=0):
            # Check the underlying recovery functions without shipping a command interface.
            result = subprocess.run([home / "python/python.exe", "-IB", "-c",
                                     "from src.recovery import ROOT, create, restore, local_connection; "
                                     "dsn=local_connection(); " + statement],
                                    env=env, cwd=temp, capture_output=True, timeout=90)
            assert result.returncode == code, result.stderr[-480:]
            return result.stdout.decode().strip()

        @contextmanager
        def launched():
            with subprocess.Popen([home / "Gridline.exe"], env=env, cwd=temp) as process:
                try:
                    deadline = time.monotonic() + 60
                    while True:
                        try:
                            assert request("/api/desktop")["app"] == "Gridline"
                            break
                        except ConnectionRefusedError:
                            if process.poll() is not None or time.monotonic() >= deadline:
                                raise
                            time.sleep(0.25)
                    yield
                finally:
                    if process.poll() is None:
                        try:
                            request("/api/desktop/exit", {})
                            assert process.wait(40) == 0
                        finally:
                            if process.poll() is None:
                                subprocess.run([Path(os.environ["SystemRoot"]) / "System32/taskkill.exe",
                                                "/PID", str(process.pid), "/T", "/F"], check=True, timeout=15)
            assert not (home / ".local/postgres/postmaster.pid").exists()

        install()
        assert not (home / "private-data").exists() and not (home / ".local").exists()
        with launched():
            page = request("/")
            assert b'data-desktop="setup"' in page
            script = re.search(rb'src="(/assets/[^"]+\.js)"', page)[1].decode()
            assert request(script)
            request("/api/desktop/start", {"market": "invalid"}, expected=422)
            assert request("/api/desktop/start", {"market": "hainan"})["ready"]
            assert b'data-desktop="ready"' in request("/")
            assert [m["code"] for m in request("/api/markets") if m["workbench"]] == ["hainan"]
            assert not request(context)["revisions"]
            request("/api/monitor/load?market=guangdong", {}, expected=422)
            recovery("create(ROOT,dsn)", code=1)
            HainanArchiveFixture().write_archive(home)
            request("/api/monitor/load?market=hainan", {})
            saved = request(context)["revisions"]
            assert len(saved) == 1
            identifier = recovery("print(create(ROOT,dsn))")
            assert re.fullmatch("[a-f0-9]{64}", identifier)
            verify = f"assert restore(ROOT,dsn,'{identifier}')['tables'] > 0"
            recovery(verify)
            print("Installed GUI, market selection, archive import and backup verified.", flush=True)

        program = ("from datetime import date\nfrom src.modeling import gd_local\n" +
                   inspect.getsource(sample) +
                   "\nbank, end = sample()\npaired, thermal = gd_local.fit(bank, end)\n"
                   "assert set(thermal) == {5, 6, 7} and paired.record['pairs'] > 0")
        subprocess.run([home / "python/python.exe", "-IB", "-c", program],
                       env=env, cwd=temp, timeout=90, check=True)
        print("Installed offline training kernels verified on synthetic data.", flush=True)
        before = (home / ".local/db-password").read_bytes()
        install()
        with launched():
            assert b'data-desktop="ready"' in request("/")
            assert request(context)["revisions"] == saved
            assert (home / ".local/db-password").read_bytes() == before
            recovery(verify)
        print("Windows GUI restart, upgrade, database and unchanged PATH verified.", flush=True)


if __name__ == "__main__":
    main()
