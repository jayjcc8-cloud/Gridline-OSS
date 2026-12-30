"""Build Gridline Desktop on the clean Windows CI runner."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
CLI_ONLY = ("src/cli.py", "src/workbench.py", "src/skills")


def prepare_team_files(stage, dist):
    """Only transform the disposable installer tree, never an existing research workspace."""
    from src.modeling.hainan_focus import NAMES

    if stage.resolve() == ROOT or (stage / "src").resolve() != stage.resolve() / "src":
        raise ValueError("Expected an isolated installer staging directory")
    if any((stage / name).exists() for name in CLI_ONLY) or any((stage / "src").rglob("__main__.py")):
        raise ValueError("Desktop must not include CLI entry points or agent skills")
    if not (dist / "index.html").is_file():
        raise RuntimeError("Build web/dist from this checkout before packaging")
    shutil.copytree(dist, stage / "web/dist")
    if NAMES != tuple("样本户" + key for key in "ABCDEFGHI"):
        raise ValueError("Only example roles may enter a public package")
    aliases = {name: f"FOCUS_{index:02d}" for index, name in enumerate(NAMES, 1)}
    # Model keys also appear in report labels and explanations.
    for path in (stage / "src/modeling").rglob("*.py"):
        original = source = path.read_text(encoding="utf-8")
        for name, alias in aliases.items():
            source = source.replace(name, alias)
        if source != original:
            compile(source, path.name, "exec")
            path.write_text(source, encoding="utf-8")
    for path in stage.rglob("*"):
        if path.is_file():
            raw = path.read_bytes()
            if any(name.encode() in raw for name in aliases):
                raise ValueError(f"Private research label in {path.relative_to(stage)}")


def run(*args):
    subprocess.run(args, cwd=ROOT, check=True)


def build(temp):
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    stage = temp / "package"
    stage.mkdir()
    # Copy only indexed runtime files from HEAD. Do not package a venv or a working directory.
    run("git", "archive", "--format=zip", "-o", temp / "code.zip", revision, "src", "pyproject.toml", "uv.lock", "LICENSE",
        ":(exclude,glob)src/**/__main__.py", *(f":(exclude){name}" for name in CLI_ONLY))
    shutil.unpack_archive(temp / "code.zip", stage)
    prepare_team_files(stage, ROOT / "web/dist")
    (stage / "REVISION").write_text(revision, encoding="ascii")
    run("rustc", "-O", "-C", "target-feature=+crt-static", "-C", "strip=symbols",
        "deploy/windows/gridline.rs", "-o", stage / "Gridline.exe")

    run("uv", "python", "install", "--no-bin", "--no-registry", "--install-dir", temp / "cpython", "3.12")
    interpreter, = {p.resolve() for p in (temp / "cpython").glob("*/python.exe")}
    python = stage / "python"
    shutil.copytree(interpreter.parent, python, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    packages = python / "Lib/site-packages"
    run("uv", "export", "--locked", "--extra", "web", "--extra", "training", "--no-dev", "--no-emit-project", "--no-header",
        "--output-file", temp / "requirements.txt", "--quiet")
    run("uv", "pip", "install", "--python", python / "python.exe", "--target", packages, "--require-hashes",
        "--no-deps", "--only-binary", ":all:", "-r", temp / "requirements.txt")
    (packages / "gridline.pth").write_text("../../..\n", encoding="ascii")
    run(python / "python.exe", "-IB", "-c", "import src, psycopg, PIL, openpyxl, xlrd, tzdata, pydantic, fastapi, uvicorn, src.desktop, src.modeling.gd_local; from src.web import create_app; create_app()")

    PG = Path(os.environ["ProgramFiles"]) / "PostgreSQL/17"
    ISCC = Path(os.environ["ProgramFiles(x86)"]) / "Inno Setup 6/ISCC.exe"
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
        f"/O{temp.parent}", "deploy/windows/gridline.iss")


if __name__ == "__main__":
    if os.name != "nt" or os.environ.get("GITHUB_ACTIONS") != "true":
        raise SystemExit("Build only on a clean Windows CI runner")
    with tempfile.TemporaryDirectory(dir=os.environ["RUNNER_TEMP"]) as tmp:
        build(Path(tmp))
