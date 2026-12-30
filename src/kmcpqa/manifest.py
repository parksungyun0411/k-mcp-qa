"""servers.toml 읽기."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class ServerSpec:
    id: str
    repo: str
    sha: str
    license: str
    runtime: str
    upstream_api: str
    install: list[list[str]]
    command: list[str]
    key_env: list[str]
    subdir: str = ""
    variant_of: str = ""
    modification: str = ""
    agreement: list[dict] = field(default_factory=list)


@dataclass(frozen=True)
class Skipped:
    repo: str
    sha: str
    reason: str
    listed_as: str = ""


def select(servers: list[ServerSpec], only: list[str] | None) -> list[ServerSpec]:
    """--only 로 고른 서버. 목록에 없는 이름이면 아무것도 하지 않고 성공으로 끝나는 대신 멈춘다."""
    if unknown := set(only or []) - {s.id for s in servers}:
        raise SystemExit(f"매니페스트에 없는 서버: {', '.join(sorted(unknown))}")
    return [s for s in servers if not only or s.id in only]


def load(path: Path) -> tuple[list[ServerSpec], list[Skipped]]:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    servers = [ServerSpec(**s) for s in data.get("server", [])]
    skipped = [Skipped(**s) for s in data.get("skipped", [])]
    ids = [s.id for s in servers]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate server id in manifest")
    return servers, skipped
