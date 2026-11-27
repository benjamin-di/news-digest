"""Smoke a fresh wheel environment outside the repository, without private source."""

import os
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from pathlib import Path

root = Path(__file__).resolve().parent.parent
version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
wheel = root / f"dist/news_digest-{version}-py3-none-any.whl"
# Hatch adds the safe VCS ignore file to an sdist even with explicit includes.
allowed = {
    "src",
    "scripts",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "tests",
    "examples",
    "docs",
    "README.md",
    "ARCHITECTURE.md",
    "LICENSE",
    "Makefile",
    "pyproject.toml",
    "uv.lock",
    "Dockerfile",
    "compose.yaml",
    ".dockerignore",
    ".gitignore",
    "CHANGELOG.md",
    "PKG-INFO",
}
with tarfile.open(root / f"dist/news_digest-{version}.tar.gz") as source:
    for member in source.getnames():
        parts = Path(member).parts
        assert len(parts) > 1 and parts[1] in allowed, member
with zipfile.ZipFile(wheel) as package:
    assert all(
        name.startswith(("news_digest/", f"news_digest-{version}.dist-info/"))
        for name in package.namelist()
    )
with tempfile.TemporaryDirectory(prefix="news-digest-installed-") as temporary:
    directory = Path(temporary)
    env = {k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "VIRTUAL_ENV"}}

    def run(*arguments):
        subprocess.run(arguments, check=True, cwd=directory, env=env)

    run("uv", "venv", str(directory / "venv"), "--python", sys.executable)
    python = directory / "venv/bin/python"
    run("uv", "pip", "install", "--python", str(python), str(wheel))
    run(
        str(python),
        "-I",
        "-c",
        "import news_digest; import importlib.util; "
        "assert all(importlib.util.find_spec(m) is None for m in "
        "('patchright','playwright','signin_window','earnings_watch'))",
    )
    command = str(directory / "venv/bin/news-digest")
    run(command, "--help")
    run(
        command,
        "replay",
        "--capture",
        str(root / "examples/replay.json"),
        "--out",
        str(directory / "output"),
    )
    assert (directory / "output/replay.html").is_file()
    assert (directory / "output/replay.md").is_file()
print("Fresh standalone wheel and offline CLI replay passed.")
