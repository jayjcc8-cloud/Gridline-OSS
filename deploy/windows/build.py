"""Build a per-user offline installer on the clean Windows CI runner."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = Path(os.environ["RUNNER_TEMP"])
PG = Path(os.environ["ProgramFiles"]) / "PostgreSQL/17"
ISCC = Path(os.environ["ProgramFiles(x86)"]) / "Inno Setup 6/ISCC.exe"


def run(*args):
    subprocess.run(args, cwd=ROOT, check=True)


def build(temp):
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    stage = temp / "package"
    (stage / "bin").mkdir(parents=True)
    # Copy only indexed runtime files from HEAD. Do not package a venv or a working directory.
    run("git", "archive", "--format=zip", "-o", temp / "code.zip", revision, "src", "uv.lock", "pyproject.toml", "LICENSE")
    shutil.unpack_archive(temp / "code.zip", stage)
    (stage / "REVISION").write_text(revision, encoding="ascii")
    run("rustc", "-O", "-C", "target-feature=+crt-static", "-C", "strip=symbols",
        "deploy/windows/gridline.rs", "-o", stage / "bin/gridline.exe")

    run("uv", "python", "install", "--no-bin", "--no-registry", "--install-dir", temp / "cpython", "3.12")
    interpreter, = {p.resolve() for p in (temp / "cpython").glob("*/python.exe")}
    python = stage / "python"
    shutil.copytree(interpreter.parent, python, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    packages = python / "Lib/site-packages"
    run("uv", "export", "--locked", "--no-dev", "--no-emit-project", "--no-header",
        "--output-file", temp / "requirements.txt", "--quiet")
    run("uv", "pip", "install", "--python", python / "python.exe", "--target", packages, "--require-hashes",
        "--no-deps", "--only-binary", ":all:", "-r", temp / "requirements.txt")
    (packages / "gridline.pth").write_text("../../..\n", encoding="ascii")
    run(python / "python.exe", "-IB", "-c", "import src, psycopg, PIL, openpyxl, xlrd, tzdata, pydantic")

    pg = stage / "pgsql"
    (pg / "bin").mkdir(parents=True)
    for name in ("postgres", "pg_ctl", "initdb", "pg_dump", "pg_restore"):
        shutil.copy2(PG / f"bin/{name}.exe", pg / "bin")
    for dll in (PG / "bin").glob("*.dll"):
        shutil.copy2(dll, pg / "bin")
    for name in ("lib", "share"):
        shutil.copytree(PG / name, pg / name)
    for path in PG.iterdir():
        if path.is_file() and path.suffix.lower() in (".txt", ".rtf", ".md"):
            shutil.copy2(path, pg)
    for path in (PG / "doc").rglob("*icense*"):
        if path.is_file():
            dest = pg / path.relative_to(PG)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest)
    assert not any((stage / p).exists() for p in (".local", ".git", "private-data", "pgsql/data"))
    run(shutil.which("iscc") or ISCC, "/Qp", f"/DStage={stage}", f"/DVersion={revision[:12]}",
        f"/O{OUTPUT}", "deploy/windows/gridline.iss")


if __name__ == "__main__":
    if os.name != "nt" or os.environ.get("GITHUB_ACTIONS") != "true":
        raise SystemExit("Build only on a clean Windows CI runner")
    with tempfile.TemporaryDirectory(dir=OUTPUT) as tmp:
        build(Path(tmp))
