"""Validate a build against the checkout and exercise the installed CLI in isolation."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from email.parser import BytesParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills/smsync/SKILL.md"
PACKAGE = ROOT / "src/smsync"
# Examples shared by the human guides and the agent instructions.
EXAMPLES = (
    "skill install",
    "import mcp --dry-run",
    "status --json",
    "hub disconnect --dry-run",
    "hub cancel --dry-run",
)


def require(condition: bool, message: str) -> None:
    if not condition:
        raise SystemExit(message)


def check_docs(version: str) -> None:
    plugin = json.loads((ROOT / ".claude-plugin/plugin.json").read_text())
    require(plugin["version"] == version, f"plugin version must be {version}")
    changelog = (ROOT / "CHANGELOG.md").read_text()
    require(f"## {version} - " in changelog, f"missing release notes for {version}")
    for path in (ROOT / "README.md", ROOT / "README.zh-CN.md", SKILL):
        text = path.read_text()
        for example in (*("smsync " + e for e in EXAMPLES), "--prefer-tools"):
            require(example in text, f"{path.name} is missing {example!r}")


def check_archives(dist: Path, version: str) -> Path:
    name = f"smsync-{version}"
    wheel = dist / f"{name}-py3-none-any.whl"
    source = dist / f"{name}.tar.gz"
    for ext, wanted in (("*.whl", wheel), ("*.tar.gz", source)):
        require(list(dist.glob(ext)) == [wanted], f"expected only {wanted.name} matching {ext} in {dist}")
    with zipfile.ZipFile(wheel) as z, tarfile.open(source) as s:
        metadata = BytesParser().parsebytes(z.read(f"{name}.dist-info/METADATA"))
        require(metadata["Version"] == version, "wheel version mismatch")
        require(
            metadata.get_payload(decode=True).strip() == (ROOT / "README.md").read_bytes().strip(),
            "wheel description differs from README.md",
        )
        require(z.read("smsync/data/SKILL.md") == SKILL.read_bytes(), "wheel contains a stale Skill")
        modules = list(PACKAGE.rglob("*.py"))
        for path in modules:
            require(z.read(str(path.relative_to(ROOT / "src"))) == path.read_bytes(), f"wheel differs at {path}")
        for path in [
            *modules,
            SKILL,
            ROOT / ".claude-plugin/plugin.json",
            ROOT / "pyproject.toml",
            *(ROOT / "docs").rglob("*.md"),
            *ROOT.glob("README*.md"),
            ROOT / "CHANGELOG.md",
        ]:
            member = s.extractfile(f"{name}/{path.relative_to(ROOT)}")
            require(member is not None and member.read() == path.read_bytes(), f"sdist differs at {path}")
    return wheel


def check_install(wheel: Path, version: str) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        env = {
            "PATH": os.environ["PATH"],
            "HOME": tmp,
            "SMSYNC_CONFIG_DIR": str(home / "config"),
            "SMSYNC_DATA_DIR": str(home / "data"),
        }
        python = home / "venv/bin/python"
        subprocess.run(
            ["uv", "venv", "--offline", "--no-cache", "--python", sys.executable, "venv"], check=True, cwd=home, env=env
        )
        subprocess.run(
            ["uv", "pip", "install", "--python", python, "--offline", "--no-cache", wheel],
            check=True,
            cwd=home,
            env=env,
        )

        def cli(args: str) -> str:
            return subprocess.check_output([python.with_name("smsync"), *args.split()], text=True, cwd=home, env=env)

        require(cli("--version").strip() == f"smsync {version}", "installed CLI version mismatch")
        for sub in ("connect", "disconnect"):
            require("--prefer-tools" in cli(f"hub {sub} --help"), f"hub {sub} is missing --prefer-tools")
        cli("init")
        for example in EXAMPLES:
            if example.startswith("hub disconnect"):
                require("--dry-run" in cli("hub disconnect --help"), "hub disconnect is missing --dry-run")
            else:
                cli(example)
        require(
            (home / ".agents/skills/smsync/SKILL.md").read_bytes() == SKILL.read_bytes(),
            "skill install did not reproduce the bundled Skill",
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dist", type=Path)
    parser.add_argument("--tag")
    args = parser.parse_args()
    version = re.search(r'^__version__ = "([^"]+)"', (PACKAGE / "__init__.py").read_text(), re.M)[1]
    if args.tag:
        require(args.tag == f"v{version}", f"tag {args.tag} differs from v{version}")
    check_docs(version)
    wheel = check_archives(args.dist.resolve(), version)
    check_install(wheel, version)
    print(f"Verified SMsync {version} CLI, plugin, docs, Skill, wheel and sdist")


if __name__ == "__main__":
    main()
