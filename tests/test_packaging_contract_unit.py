# SPDX-License-Identifier: MIT

"""The MCP server stays an optional part of one package."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
PROJECT = PYPROJECT["project"]


def names(requirements: list[str]) -> list[str]:
    return [re.split(r"[^A-Za-z0-9_-]", item, maxsplit=1)[0] for item in requirements]


def test_the_base_installation_does_not_need_the_mcp_sdk() -> None:
    assert names(PROJECT["dependencies"]) == [
        "requests",
        "certifi",
        "urllib3",
        "colorlog",
        "PySocks",
        "websocket-client",
        "cloudscraper",
        "curl-cffi",
    ]


def test_the_extra_and_the_development_environment_use_one_sdk_range() -> None:
    assert PROJECT["optional-dependencies"] == {"mcp": ["mcp>=2.2.0,<3"]}
    development = PYPROJECT["dependency-groups"]["dev"]
    assert PROJECT["optional-dependencies"]["mcp"][0] in development


def test_one_distribution_provides_both_commands() -> None:
    assert PROJECT["scripts"] == {
        "chat_downloader": "chat_downloader.cli:main",
        "chat_downloader_mcp": "chat_downloader_mcp:main",
    }
    # The launcher lies outside the package, so it needs an entry of its own.
    assert PYPROJECT["tool"]["setuptools"]["py-modules"] == ["chat_downloader_mcp"]
    assert "chat_downloader_mcp" in PYPROJECT["tool"]["coverage"]["run"]["source"]
