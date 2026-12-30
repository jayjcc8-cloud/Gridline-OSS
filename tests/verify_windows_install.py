"""Exercise the installer as a new Windows user, including a second installation."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile


def main():
    import winreg
    from tests.test_hainan_sync import HainanArchiveFixture
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise SystemExit("Only run on a clean Windows CI worker")
    installer = Path(os.environ["RUNNER_TEMP"]) / "gridline-windows-x64.exe"
    print("Installer", installer.stat().st_size, hashlib.sha256(installer.read_bytes()).hexdigest())
    home = Path(os.environ["LOCALAPPDATA"]) / "Programs/gridline-community"
    assert not home.exists()
    revision = os.environ["GITHUB_SHA"][:12]
    with tempfile.TemporaryDirectory(prefix="Gridline test ") as temp:
        def install():
            print("Installing for the current user", flush=True)
            subprocess.run([installer, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART",
                            f"/LOG={temp}/install.log"], check=True, timeout=180)
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
                path = winreg.QueryValueEx(key, "Path")[0].lower().split(";")
                assert path.count(str(home / "bin").lower()) == 1

        def run(*args, code=0):
            print("Checking", args[0], flush=True)
            result = subprocess.run([home / "bin/gridline.exe", *args], cwd=temp, timeout=100,
                                    env=dict(os.environ, PATH=temp,
                                             PYTHONPATH=temp, PYTHONUTF8="0"), capture_output=True)
            if result.returncode != code:
                log = home / ".local/postgres/server.log"
                print("Native cluster", (log.parent / "PG_VERSION").is_file(), "log present", log.is_file())
                if log.is_file():
                    for line in log.read_text(errors="replace").splitlines()[-10:]:
                        if "FATAL:" in line or "ERROR:" in line:
                            print(line[:250])
                raise AssertionError((args, result.returncode, result.stdout[-350:], result.stderr.decode("utf-8", errors="replace")[-800:]))
            return result.stdout.decode("utf-8").strip()

        def report(*args, code=0):
            return json.loads(run(*args, code=code))

        install()
        assert run("--version") == "gridline CLI " + revision
        assert "gridline CLI" in run("--help")
        skill = (home / "src/skills/gridline/SKILL.md").read_text(encoding="utf-8")
        assert run("skill").splitlines() == skill.strip().splitlines()
        assert report("--read-only", "skill")["data"]["content"] == skill
        assert report("--read-only", "doctor", code=2)["data"]["database_version"] is None
        assert report("doctor", code=2)["database_version"] is None
        assert not (home / ".local").exists()
        try:
            first = report("init", "--market", "hainan")
            assert first["status"] == "ready" and first["database_engine"] == "native", first
            assert first["docker"] is False, first
            assert report("init") == first
            assert report("context", "--market", "guangdong", code=2)["errors"] == ["market_disabled"]
            assert report("monitor", "--market", "hainan", "--view", "user", "--user-code",
                          "测试 户", code=2)["status"] == "blocked"
            assert report("doctor")["database_version"] == first["database_version"]
            run("load", "--if-present")
            run("backup", "create", code=1)  # No verifiable settlement data yet.
            HainanArchiveFixture().write_archive(home)
            run("load")
            saved = report("context", "--market", "hainan", "--revisions", "monitor")["revisions"]
            assert len(saved) == 1
            identifier = run("backup", "create")
            assert len(identifier) == 64
            assert report("backup", "verify", identifier)["tables"] > 0
            assert report("stop")["status"] == "stopped"
            assert report("doctor", code=2)["status"] == "blocked"
            before = (home / ".local/db-password").read_bytes()
            install()
            assert report("context", "--market", "hainan", "--revisions", "monitor")["revisions"] == saved
            assert report("init") == first
            assert (home / ".local/db-password").read_bytes() == before
            assert report("backup", "verify", identifier)["tables"] > 0
            print("Windows native install, restart, market, backup, upgrade and PATH verified.")
        finally:
            if (home / ".local/postgres/postmaster.pid").exists():
                run("stop")


if __name__ == "__main__":
    main()
