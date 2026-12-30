"""기존 도구 재사용: 공식 conformance 와 mcp-audit 을 같은 격리 환경에서 돌린다.

- modelcontextprotocol/conformance (npm @modelcontextprotocol/conformance): HTTP URL 만 받으므로
  bridge.StdioBridge 로 stdio 서버를 중계한다. 서버 쪽 시나리오 중 특정 참조 서버의 툴을 전제하지 않는
  server-initialize, ping, tools-list 만 돌린다.
- Alpha-W0lf/mcp-audit: stdio 명령을 직접 받는다. SCHEMA001·RUNTIME001·HYGIENE001 을 돌리고,
  읽기 전용 조회 툴임을 코드로 확인한 서버에만 --allow-tool 로 런타임 프로브를 허용한다.

    python -m kmcpqa.external --only korea-stock-mcp
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shlex
import shutil
import socket
import traceback
from pathlib import Path

import uvicorn

from kmcpqa.bridge import StdioBridge
from kmcpqa.manifest import ServerSpec, load, select
from kmcpqa.sandbox import Workspace
from kmcpqa.wire import WireError, WireSession

CONFORMANCE_VERSION = "0.1.16"
CONFORMANCE_SCENARIOS = ["server-initialize", "ping", "tools-list"]
MCP_AUDIT_REPO = "https://github.com/Alpha-W0lf/mcp-audit"
MCP_AUDIT_SHA = "b14487ff9af2ea539fa946755949173459c2cbb9"
MCP_AUDIT_CHECKS = ["SCHEMA001", "RUNTIME001", "HYGIENE001"]


# 폴더 이름에 버전을 넣어, 위의 고정 버전을 바꿨을 때 전에 설치한 것을 새 버전으로 적지 않게 한다.
def mcp_audit_dir(ws: Workspace) -> Path:
    return ws.root / "_tools" / f"mcp-audit-{MCP_AUDIT_SHA[:10]}"


def conformance_dir(ws: Workspace) -> Path:
    return ws.root / "_tools" / f"conformance-{CONFORMANCE_VERSION}"


async def _sh(argv: list[str], cwd: Path | None = None, env: dict | None = None,
              timeout_s: float = 600) -> tuple[int | None, str]:
    proc = await asyncio.create_subprocess_exec(*argv, cwd=cwd, env=env, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout_s)
    except TimeoutError:
        proc.kill()
        out, _ = await proc.communicate()
        return None, out.decode(errors="replace")
    return proc.returncode, out.decode(errors="replace")


async def _install(argv: list[str], cwd: Path | None = None) -> None:
    rc, log = await _sh(argv, cwd)
    if rc != 0:
        raise SystemExit(f"외부 도구 설치 실패: {shlex.join(argv)} (종료 코드 {rc})\n{log[-2000:]}")


async def ensure_tools(ws: Workspace) -> None:
    audit = mcp_audit_dir(ws)
    if not (audit / ".venv" / "bin" / "mcp-audit").exists():
        audit.parent.mkdir(parents=True, exist_ok=True)
        if not audit.exists():
            await _install(["git", "clone", "-q", MCP_AUDIT_REPO, str(audit)])
        await _install(["git", "-C", str(audit), "checkout", "-q", "--detach", MCP_AUDIT_SHA])
        await _install(["uv", "venv", "-q", "-p", "3.12", ".venv"], cwd=audit)
        await _install(["uv", "pip", "install", "-q", "-p", ".venv", "-e", "."], cwd=audit)
    conf = conformance_dir(ws)
    if not (conf / "node_modules" / ".bin" / "conformance").exists():
        conf.mkdir(parents=True, exist_ok=True)
        await _install(["npm", "init", "-y"], cwd=conf)
        await _install(["npm", "install", "--ignore-scripts", "--no-audit", "--no-fund",
                        f"@modelcontextprotocol/conformance@{CONFORMANCE_VERSION}"], cwd=conf)


async def run_mcp_audit(ws: Workspace, spec: ServerSpec, tool_names: list[str], out: Path) -> dict:
    """mcp-audit 은 서버에 환경 변수를 넘기지 않으므로(SDK 기본 환경만 전달) env -i 로 직접 감싼다."""
    env = ws.env(spec, "placeholder")
    server = ["/usr/bin/env", "-i", *[f"{k}={v}" for k, v in env.items()], *spec.command]
    inside = ws.dir(spec) / "mcp-audit.json"  # 샌드박스는 작업 디렉터리 안에만 쓸 수 있다
    inside.unlink(missing_ok=True)
    argv = [str(mcp_audit_dir(ws) / ".venv" / "bin" / "mcp-audit"), "run",
            "--server", shlex.join(server), "--json", str(inside),
            "--startup-timeout", "30", "--call-timeout", "20"]
    for c in MCP_AUDIT_CHECKS:
        argv += ["--only", c]
    for t in tool_names:
        argv += ["--allow-tool", t]
    rc, log = await _sh(ws.wrap(spec, argv), cwd=ws.cwd(spec), env=env, timeout_s=1800)
    (out / "mcp-audit.log").write_text(log, encoding="utf-8")
    report = None
    if inside.is_symlink() or inside.exists():
        text = ws.read_text(spec, inside)
        (out / "mcp-audit.json").write_text(text, encoding="utf-8")
        report = json.loads(text)
    return {"returncode": rc, "report": report}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def run_conformance(ws: Workspace, spec: ServerSpec, out: Path) -> dict:
    session = WireSession(ws.wrap(spec, spec.command), ws.cwd(spec), ws.env(spec, "placeholder"))
    await session.start()
    port = _free_port()
    bridge = StdioBridge(session)
    server = uvicorn.Server(uvicorn.Config(bridge.app(), host="127.0.0.1", port=port, log_level="warning"))
    serve = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)
    results = {}
    conf_bin = str(conformance_dir(ws) / "node_modules" / ".bin" / "conformance")
    try:
        for scenario in CONFORMANCE_SCENARIOS:
            sdir = out / "conformance" / scenario
            sdir.mkdir(parents=True, exist_ok=True)
            seen = len(bridge.events)
            rc, log = await _sh([conf_bin, "server", "--url", f"http://127.0.0.1:{port}/mcp",
                                 "--scenario", scenario, "--spec-version", "2025-11-25",
                                 "-o", str(sdir)], env=ws.env(spec, "none"), timeout_s=300)
            (sdir / "stdout.log").write_text(log, encoding="utf-8")
            checks = []
            for f in sdir.rglob("checks.json"):
                checks += json.loads(f.read_text())
            events = bridge.events[seen:]
            if session.read_error:
                raise WireError(session.read_error)
            # 중계기가 서버 대신 만든 응답이 있으면 이 시나리오는 서버를 잰 것이 아니다
            measurable = not any(e["kind"] in ("server_not_running", "server_exited") for e in events)
            results[scenario] = {"returncode": rc, "measurable": measurable, "bridge_events": events,
                                 "checks": [
                {"id": c.get("id"), "status": c.get("status"), "description": c.get("description"),
                 "errorMessage": c.get("errorMessage")} for c in checks]}
    finally:
        server.should_exit = True
        await serve
        await session.close()
        session.dump(out / "conformance")
    return results


async def _main(args: argparse.Namespace) -> None:
    servers = select(load(Path(args.manifest))[0], args.only)
    ws = Workspace(Path(args.workdir))
    await ensure_tools(ws)
    reports = Path(args.reports)
    failed = []
    for spec in servers:
        result_path = reports / "results" / f"{spec.id}.json"
        record = json.loads(result_path.read_text(encoding="utf-8")) if result_path.exists() else {}
        if not record or record.get("error"):
            print(f"[{spec.id}] no finished probe result; run kmcpqa.runner first")
            failed.append(spec.id)
            continue
        tool_names = [t["name"] for t in (record.get("probe") or {}).get("tools") or []]
        if not tool_names:
            print(f"[{spec.id}] no tools listed; skip external tools")
            continue
        out = reports / "raw" / spec.id / "external"
        # conformance 는 실행마다 새 하위 폴더에 쓴다. 이전 실행의 checks.json 을 새 결과로 읽지 않게 비운다.
        shutil.rmtree(out, ignore_errors=True)
        out.mkdir(parents=True)
        ext: dict = {"conformance_version": CONFORMANCE_VERSION, "mcp_audit_sha": MCP_AUDIT_SHA}
        try:
            print(f"[{spec.id}] conformance", flush=True)
            ext["conformance"] = await run_conformance(ws, spec, out)
            print(f"[{spec.id}] mcp-audit", flush=True)
            ext["mcp_audit"] = await run_mcp_audit(ws, spec, tool_names, out)
        except Exception as e:  # 한 서버에서 난 예외로 나머지 서버까지 멈추지 않는다
            traceback.print_exc()
            ext["error"] = f"{type(e).__name__}: {e}"
        # 도구가 판정을 남기지 못한 것도 실패로 센다. 서버를 불합격으로 판정한 것은 결과다.
        if "error" in ext or not ext["mcp_audit"]["report"] or not all(
                v["checks"] for v in ext["conformance"].values()):
            failed.append(spec.id)
        record["external"] = ext
        result_path.write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8",
                               errors="backslashreplace")
    if failed:
        raise SystemExit(f"외부 도구의 결과를 얻지 못한 서버: {', '.join(failed)}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--manifest", default="servers.toml")
    p.add_argument("--reports", default="reports")
    p.add_argument("--workdir", default="/tmp/kmcp-work")
    p.add_argument("--only", nargs="*")
    asyncio.run(_main(p.parse_args()))


if __name__ == "__main__":
    main()
