"""Build from a locked Windows venv and a freshly built frontend."""
import importlib.metadata as metadata
from pathlib import Path
import hashlib
import sys
from zipfile import ZipFile, ZIP_DEFLATED

root = Path(__file__).resolve().parents[1]
base = Path(sys.base_prefix)
site = Path(sys.prefix) / "Lib/site-packages"
target = Path(sys.argv[1])
target.parent.mkdir(parents=True, exist_ok=True)


def tree(directory, prefix, extensions=None):
    for item in directory.rglob("*"):
        if not item.is_file() or set(item.parts) & {"__pycache__", "site-packages", "evaluation", "ensurepip", "idlelib", "tkinter", "test"}:
            continue
        if extensions is None or item.suffix in extensions:
            archive.write(item, prefix / item.relative_to(directory))


with ZipFile(target, "x", ZIP_DEFLATED, compresslevel=2) as archive:
    for name in ["python.exe", "LICENSE.txt", *[p.name for p in base.glob("*.dll")]]:
        archive.write(base/name, "python/"+name)
    for name in ["Lib", "DLLs"]:
        tree(base/name, Path("python")/name)
    for line in (root/"requirements.lock").read_text(encoding="utf-8-sig").splitlines():
        name, version = line.split("==")
        dist = metadata.distribution(name)
        assert dist.version == version, name
        for file in dist.files:
            if ".." in file.parts or file.suffix == ".pyc" or file.name == "direct_url.json":
                continue
            archive.write(site/file, "python/Lib/site-packages/"+str(file))
    for name in ["education", "migrations"]:
        tree(root/name, Path(name), {".py", ".json"})
    tree(root/"licenses", Path("licenses"))
    archive.write(root/"LICENSE", "LICENSE")
    archive.write(root/"NOTICE", "NOTICE")
    tree(root/"frontend/dist", Path("frontend/dist"))
    for name in ["alembic.ini", "desktop.py", "desktop_settings.py", "WINDOWS.md", "requirements.lock"]:
        archive.write(root/name, name)
    archive.writestr("Start.cmd", '@echo off\r\ncd /d "%~dp0"\r\npython\\python.exe -I -B -X utf8 desktop.py %*\r\nif errorlevel 1 pause\r\n')
with ZipFile(target) as check:
    assert check.testzip() is None
digest = hashlib.sha256(target.read_bytes()).hexdigest()
target.with_suffix(".sha256").write_text(digest+"  "+target.name)
print(digest)
