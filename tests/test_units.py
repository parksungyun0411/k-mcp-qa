"""매니페스트, 샌드박스 프로파일, 입력 합성, 스키마 검사, 보고서 생성."""

import argparse
import asyncio
import json
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

import pytest

from kmcpqa import external, report, repro, runner
from kmcpqa.attribution import from_text
from kmcpqa.defects import WITHOUT_KEY
from kmcpqa.external import mcp_audit_dir, run_mcp_audit
from kmcpqa.manifest import ServerSpec, load
from kmcpqa.report import load_results, render, server_root
from kmcpqa.sandbox import PLACEHOLDER, Workspace, node_prefix, sandbox_profile
from kmcpqa.specschema import check_json_schema, spec_errors
from kmcpqa.synth import valid_args, wrong_type_args

ROOT = Path(__file__).parent.parent


def test_manifest_loads_and_pins_full_shas():
    servers, skipped = load(ROOT / "servers.toml")
    assert len(servers) >= 8
    assert all(len(s.sha) == 40 for s in servers)
    assert all(s.install and s.command for s in servers)
    assert skipped and all(s.reason for s in skipped)
    npm_installs = [step for s in servers for step in s.install if step[:1] == ["npm"]]
    assert all("--ignore-scripts" in step for step in npm_installs)


def test_env_has_no_host_secrets_and_uses_placeholder(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "should-not-leak")
    spec = ServerSpec("x", "o/r", "0" * 40, "MIT", "node", "-", [["true"]], ["node"], ["SOME_KEY"])
    ws = Workspace(tmp_path, use_sandbox=False)
    env = ws.env(spec, "placeholder")
    assert env["SOME_KEY"] == PLACEHOLDER
    assert "GITHUB_TOKEN" not in env
    assert env["HOME"].startswith(str(tmp_path))
    assert "SOME_KEY" not in ws.env(spec, "none")


def test_sandbox_profile_denies_home_and_outside_writes(tmp_path):
    prof = sandbox_profile(tmp_path, Path("/Users/someone"), Path("/Users/someone/.local/share/uv/python"))
    assert '(deny file-read* (subpath "/Users/someone"))' in prof
    assert "(deny file-write*)" in prof
    ws = tmp_path.resolve()
    assert f'(allow file-write*\n  (subpath "{ws}")' in prof
    # SBPL 은 마지막에 맞는 규칙을 따르므로 거부가 허용보다 뒤에 있어야 한다
    assert prof.index(f'(subpath "{ws}/src/.git")') > prof.index("(allow file-write*")
    node = Path("/Users/someone/.nvm/versions/node/v20.20.2")
    prof2 = sandbox_profile(tmp_path, Path("/Users/someone"), Path("/Users/someone/.local/share/uv/python"),
                            (node,))
    assert f'(subpath "{node}")' in prof2


@pytest.fixture
def two_servers():
    """서버 a·b 와 _tools/ 가 있는 작업 루트. 시스템 임시 폴더는 쓰기가 허용되므로 그 밖(/private/tmp)에 만든다."""
    with tempfile.TemporaryDirectory(dir="/private/tmp") as root:
        ws = Workspace(Path(root), use_sandbox=True)
        a, b = (ServerSpec(i, "o/r", "0" * 40, "MIT", "node", "-", [["true"]], ["node"], []) for i in "ab")
        for d in (ws.src(a) / ".git/hooks", ws.src(b) / ".git", ws.root / "_tools", ws.logs(a), ws.dir(a) / "home"):
            d.mkdir(parents=True, exist_ok=True)
        for f in (ws.src(a) / ".git/config", ws.src(b) / ".git/config", ws.root / "_tools/conformance",
                  ws.logs(a) / "install.log"):
            f.write_text("orig")
        yield ws, a


def _sandboxed_sh(argv: list[str], script: str, cwd: Path) -> bool:
    return subprocess.run([*argv, "/bin/sh", "-c", script], cwd=cwd, capture_output=True).returncode == 0


@pytest.mark.skipif(sys.platform != "darwin", reason="sandbox-exec 는 macOS 에만 있다")
def test_sandbox_allows_writes_only_in_own_server_dir(two_servers):
    ws, a = two_servers
    argv = ws.wrap(a, [])
    before = {p: p.read_text() for p in ws.root.rglob("*") if p.is_file()}
    denied = ["echo x > b/new", "echo x >> b/src/.git/config", "echo x >> _tools/conformance", "echo x > _tools/new",
              "echo x > new", "ln b/src/.git/config a/link && echo x >> a/link",
              # 자기 폴더 안이라도 시험 코드가 샌드박스 밖에서 다시 여는 것
              "echo x >> a/src/.git/config", "echo x > a/src/.git/hooks/post-checkout", "mv a/src a/src2", "mv a c",
              "rm a/logs/install.log", "ln -s ../../b/src/.git/config a/logs/installed"]
    assert [s for s in denied if _sandboxed_sh(argv, s, ws.root)] == []
    assert {p: p.read_text() for p in ws.root.rglob("*") if p.is_file()} == before
    allowed = ["mkdir a/src/build && echo x > a/src/build/out.js", "echo x > a/home/f", "echo x > a/mcp-audit.json",
               "cat _tools/conformance"]
    assert [s for s in allowed if not _sandboxed_sh(argv, s, ws.root)] == []


@pytest.mark.skipif(sys.platform != "darwin", reason="sandbox-exec 는 macOS 에만 있다")
def test_server_cannot_widen_its_own_sandbox_profile(two_servers):
    """runner 는 wrap 결과 하나로 서버를 여러 번 띄운다. 앞 실행이 다음 실행의 프로파일을 바꿀 수 없어야 한다."""
    ws, a = two_servers
    argv = ws.wrap(a, [])
    _sandboxed_sh(argv, "for f in a/*.sb; do echo '(version 1)(allow default)' > $f; done", ws.root)
    assert not _sandboxed_sh(argv, "echo x > b/new", ws.root)


def _spec(**kw) -> ServerSpec:
    return ServerSpec("a", "o/r", "0" * 40, "MIT", "node", "-", kw.get("install", [["true"]]), ["node"], [])


@pytest.fixture
def install_only(monkeypatch):
    """받기와 공통 시험을 건너뛰고 설치만 하는 run_server."""
    async def fetch(self, spec):
        return spec.sha

    async def no_probe(*args):
        return {}

    monkeypatch.setattr(Workspace, "fetch", fetch)
    monkeypatch.setattr(runner, "start_check", no_probe)
    monkeypatch.setattr(runner, "full_probe", no_probe)


def test_install_record_follows_the_checked_out_commit(tmp_path, install_only):
    """servers.toml 의 커밋을 바꾸면 다시 설치하고, 그 설치가 실패하면 이전 커밋의 기록을 남기지 않는다."""
    ws, spec = Workspace(tmp_path / "work", use_sandbox=False), _spec()
    ws.src(spec).mkdir(parents=True)

    def install(**changes):
        return asyncio.run(runner.run_server(ws, replace(spec, **changes), tmp_path / "reports", None))["install"]

    assert install()["ok"] and ws.installed_marker(spec).read_text() == spec.sha
    changed = install(sha="1" * 40)
    assert changed["ok"] and "reused" not in changed
    assert ws.installed_marker(spec).read_text() == "1" * 40
    assert not install(sha="2" * 40, install=[["false"]])["ok"]
    assert not ws.installed_marker(spec).exists()


# 아래 테스트들은 서버가 자기 폴더에 폴더 밖을 가리키는 링크를 둔 경우다. 시험 코드는 샌드박스 밖에서 돌기 때문에
# 링크를 따라가면 서버가 못 읽고 못 쓰는 파일을 대신 읽고 쓰게 된다.
def test_install_marker_does_not_follow_server_symlink(tmp_path, install_only):
    outside = tmp_path / "outside.txt"
    outside.write_text("orig")
    ws = Workspace(tmp_path / "work", use_sandbox=False)
    spec = _spec(install=[["ln", "-s", str(outside), "../.installed"]])
    ws.src(spec).mkdir(parents=True)
    first = asyncio.run(runner.run_server(ws, spec, tmp_path / "reports", None))
    assert first["install"]["ok"] and "reused" not in first["install"]
    assert outside.read_text() == "orig"
    # 설치 표시는 남아 있어 두 번째 실행은 설치를 건너뛴다
    assert asyncio.run(runner.run_server(ws, spec, tmp_path / "reports", None))["install"]["reused"]


def _fake_mcp_audit(tmp_path: Path, write_report: str) -> tuple[Workspace, ServerSpec, Path]:
    """--json 뒤의 경로를 $json 으로 받아 write_report 를 실행하는 가짜 mcp-audit."""
    ws, spec, out = Workspace(tmp_path / "work", use_sandbox=False), _spec(), tmp_path / "out"
    exe = mcp_audit_dir(ws) / ".venv" / "bin" / "mcp-audit"
    for d in (ws.src(spec), exe.parent, out):
        d.mkdir(parents=True)
    exe.write_text(f'#!/bin/sh\nwhile [ "$1" != --json ]; do shift; done\njson="$2"\n{write_report}\n')
    exe.chmod(0o755)
    return ws, spec, out


def test_mcp_audit_report_is_copied(tmp_path):
    ws, spec, out = _fake_mcp_audit(tmp_path, """echo '{"tool": "mcp-audit"}' > "$json" """)
    assert asyncio.run(run_mcp_audit(ws, spec, [], out)) == {"returncode": 0, "report": {"tool": "mcp-audit"}}
    assert json.loads((out / "mcp-audit.json").read_text()) == {"tool": "mcp-audit"}


@pytest.mark.parametrize("target", ["secret.json", "missing.json"])
def test_mcp_audit_report_symlink_is_refused(tmp_path, target):
    (tmp_path / "secret.json").write_text('{"token": "FAKE"}')
    ws, spec, out = _fake_mcp_audit(tmp_path, f'ln -s "{tmp_path / target}" "$json"')
    with pytest.raises(PermissionError):
        asyncio.run(run_mcp_audit(ws, spec, [], out))
    assert not (out / "mcp-audit.json").exists()


def test_file_swapped_for_symlink_after_the_check_is_refused(tmp_path, monkeypatch):
    """서버가 남긴 프로세스가 경로 확인과 읽기 사이에 파일을 링크로 바꾸는 경우."""
    (tmp_path / "secret").write_text("FAKE")
    ws, spec = Workspace(tmp_path / "work", use_sandbox=False), _spec()
    ws.src(spec).mkdir(parents=True)
    report = ws.dir(spec) / "mcp-audit.json"
    report.write_text("{}")
    resolve = Path.resolve

    def resolve_then_swap(self, *args):
        real = resolve(self, *args)
        if self == report and not report.is_symlink():
            report.unlink()
            report.symlink_to(tmp_path / "secret")
        return real

    monkeypatch.setattr(Path, "resolve", resolve_then_swap)
    with pytest.raises(OSError):
        ws.read_text(spec, report)


@pytest.mark.parametrize("link", ["node_modules", "node_modules/@modelcontextprotocol/sdk/package.json"])
def test_sdk_version_symlink_is_refused(tmp_path, link):
    pkg = Path("node_modules/@modelcontextprotocol/sdk/package.json")
    outside, ws, spec = tmp_path / "outside", Workspace(tmp_path / "work", use_sandbox=False), _spec()
    for base in (outside, ws.src(spec)):
        (base / pkg).parent.mkdir(parents=True)
        (base / pkg).write_text('{"version": "1.2.3"}')
    assert runner.sdk_versions(ws, spec) == {"@modelcontextprotocol/sdk": "1.2.3"}
    (ws.src(spec) / link).rename(tmp_path / "old")
    (ws.src(spec) / link).symlink_to(outside / link)
    with pytest.raises(PermissionError):
        runner.sdk_versions(ws, spec)


@pytest.mark.parametrize("link", ["app.py", "lib", ".venv/lib/python3.12/site-packages/mcp"])
def test_attribution_does_not_search_through_symlinks(tmp_path, link):
    outside, root = tmp_path / "outside", tmp_path / "src"
    outside.mkdir()
    (outside / "app.py").write_text('raise ValueError("registration required")\n')
    (root / link).parent.mkdir(parents=True, exist_ok=True)
    (root / link).symlink_to(outside / "app.py" if link == "app.py" else outside)
    assert from_text("registration required", [], root)["where"] == []


def test_attribution_skips_subdir_replaced_by_symlink(tmp_path):
    spec = ServerSpec("a", "o/r", "0" * 40, "MIT", "python", "-", [["true"]], ["python"], [], subdir="sub")
    (tmp_path / "outside").mkdir()
    (tmp_path / "work/a/src/sub").mkdir(parents=True)
    assert server_root(tmp_path / "work", spec) == tmp_path / "work/a/src/sub"
    (tmp_path / "work/a/src/sub").rmdir()
    (tmp_path / "work/a/src/sub").symlink_to(tmp_path / "outside")
    assert server_root(tmp_path / "work", spec) is None


def test_wrap_limits_writes_to_the_server_dir(tmp_path):
    spec = ServerSpec("a", "o/r", "0" * 40, "MIT", "node", "-", [["true"]], ["node"], [])
    argv = Workspace(tmp_path, use_sandbox=True).wrap(spec, ["node", "x.js"])
    assert argv[:2] == ["sandbox-exec", "-p"] and argv[3:] == ["node", "x.js"]
    writable = argv[2].split("(allow file-write*")[1]
    assert f'(subpath "{tmp_path.resolve()}/a")' in writable
    assert f'(subpath "{tmp_path.resolve()}")' not in writable


def test_node_prefix_never_opens_home(tmp_path, monkeypatch):
    import kmcpqa.sandbox as sb
    monkeypatch.setattr(sb.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(sb.shutil, "which", lambda n: None)
    assert node_prefix() is None
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "node").touch()
    monkeypatch.setattr(sb.shutil, "which", lambda n: str(tmp_path / "bin" / "node"))
    assert node_prefix() is None
    nvm = tmp_path / ".nvm/versions/node/v20/bin"
    nvm.mkdir(parents=True)
    (nvm / "node").touch()
    monkeypatch.setattr(sb.shutil, "which", lambda n: str(nvm / "node"))
    assert node_prefix() == nvm.parent.resolve()


def test_synth_valid_and_wrong_type():
    schema = {"type": "object", "properties": {"corp_code": {"type": "string"},
                                               "n": {"type": "integer", "minimum": 3},
                                               "kind": {"type": "string", "enum": ["A", "B"]}},
              "required": ["corp_code", "n", "kind"]}
    assert valid_args(schema) == {"corp_code": "00126380", "n": 3, "kind": "A"}
    assert wrong_type_args(schema) == {"corp_code": 12345, "n": "not-a-number", "kind": 12345}
    assert valid_args({"type": "object", "properties": {"d": {"type": "string", "pattern": "^x$"}},
                       "required": ["d"]}) is None


def test_schema_checks():
    assert check_json_schema({"type": "object", "properties": {}, "required": ["a"]}) == [
        "required not in properties: ['a']"]
    assert check_json_schema({"type": "objekt"})[0].startswith("metaschema")
    assert check_json_schema({"$schema": "http://json-schema.org/draft-07/schema#", "type": "object"}) == []
    assert spec_errors("InitializeResult", {"protocolVersion": "2025-11-25"})  # capabilities 등 누락
    assert spec_errors("CallToolResult", {"content": [{"type": "text", "text": "x"}]}) == []


def test_render_writes_results_findings_and_drafts(tmp_path):
    record = {
        "id": "korea-stock-mcp", "repo": "jjlabsio/korea-stock-mcp", "sha_tested": "a" * 40,
        "started_at": "2026-10-03T00:00:00+00:00", "protocol_version_requested": "2025-11-25",
        "command": ["node", "dist/index.js"], "install_steps": [["npm", "ci"]], "sandbox": True,
        "install": {"ok": True}, "sdk": {"@modelcontextprotocol/sdk": "1.29.0"},
        "start_without_key": {"initialize": "result"},
        "probe": {"initialize": {"outcome": "result", "protocolVersion": "2025-11-25", "spec_violations": []},
                  "tools_list": {"count": 1, "spec_violations": []}, "ping": {"spec_violations": []},
                  "unknown_method": {"outcome": "error", "error_code": -32601, "alive_after": True},
                  "unknown_tool": {"outcome": "tool_error", "text_excerpt": "Tool x not found",
                                   "alive_after": True},
                  "idle_alive": True, "stdout_noise": {"count": 0}, "tools": []},
    }
    results = tmp_path / "results"
    results.mkdir()
    (results / "korea-stock-mcp.json").write_text(json.dumps(record))
    render({"run_at": "2026-10-03", "tools": {}}, {"korea-stock-mcp": record}, ROOT / "servers.toml",
           tmp_path / "work", tmp_path)
    md = (tmp_path / "RESULTS.md").read_text()
    assert "korea-stock-mcp" in md and "출처를 확인하지 못한 관찰" in md  # 소스 트리가 없으면 출처 미확인
    assert "P4" in (tmp_path / "findings" / "korea-stock-mcp.md").read_text()
    assert not (tmp_path / "upstream-drafts" / "korea-stock-mcp.md").exists()  # 서버 코드 관찰만 초안


def test_draft_has_install_repro_steps_and_variant_note(tmp_path, monkeypatch):
    sid = "data-go-nts-business-verification-mcp1"
    record = {"id": sid, "repo": "Koomook/data-go-mcp-servers", "sha_tested": "a" * 40,
              "started_at": "2026-10-03T00:00:00+00:00", "protocol_version_requested": "2025-11-25",
              "command": [".venv/bin/python", "-m", "x"], "install_steps": [["uv", "pip", "install", "mcp[cli]<2"]],
              "install": {"ok": True}, "probe": {"tools_list": {"count": 1}}}
    long_text = "x" * 300
    monkeypatch.setattr("kmcpqa.report.findings", lambda r, root: [
        {"code": "E1", "origin": "server", "where": ["a.py:1"], "tool": "t", "args": {}, "evidence": long_text}])
    render({}, {sid: record}, ROOT / "servers.toml", tmp_path / "work", tmp_path)
    draft = (tmp_path / "upstream-drafts" / f"{sid}.md").read_text()
    assert "- 설치: `uv pip install 'mcp[cli]<2'` (`src/nts-business-verification` 에서 실행)" in draft
    assert "- 키 변수: `API_KEY` (실제 키가 아닌 값)" in draft
    assert "- 이 프로젝트의 수정: mcp<2 고정." in draft
    assert f"`{'x' * 240}` (이하 생략)" in draft
    assert "1. 위 커밋을 받아 설치 명령을 실행합니다." in draft
    assert "uv run python -m kmcpqa.repro" in (tmp_path / "findings" / f"{sid}.md").read_text()


def test_one_server_failure_does_not_stop_the_others(tmp_path, monkeypatch):
    """시험 코드가 예외를 낸 서버는 오류로 적고 다음 서버로 넘어가되, 전체 실행은 실패로 끝난다."""
    async def run_server(ws, spec, reports, cfg, reinstall):
        if spec.id == "a":
            raise RuntimeError("bug")
        return {"id": spec.id, "repo": spec.repo, "install": {"ok": True}, "text": json.loads('"\\ud83d"')}

    specs = [_spec(), replace(_spec(), id="b")]
    monkeypatch.setattr(runner, "load", lambda path: (specs, []))
    monkeypatch.setattr(runner, "run_server", run_server)
    args = argparse.Namespace(manifest="x", only=None, reports=str(tmp_path), workdir=str(tmp_path / "work"),
                              call_timeout=1, max_tools=0, reinstall=False)
    with pytest.raises(SystemExit, match="a"):
        asyncio.run(runner._main(args))
    _, recs = load_results(tmp_path / "results")
    assert recs["a"]["error"] == "RuntimeError: bug" and recs["b"]["text"] == json.loads('"\\ud83d"')
    render({}, recs, ROOT / "servers.toml", tmp_path / "work", tmp_path)
    assert "| 시험 중단 |" in (tmp_path / "RESULTS.md").read_text()
    assert "RuntimeError: bug" in (tmp_path / "findings" / "a.md").read_text()


def _args(tmp_path: Path, **kw) -> argparse.Namespace:
    return argparse.Namespace(**{"manifest": "x", "only": None, "reports": str(tmp_path / "reports"),
                                 "workdir": str(tmp_path / "work"), "call_timeout": 1, "max_tools": 0,
                                 "reinstall": False} | kw)


def test_failed_checkout_ends_the_run_as_a_failure(tmp_path, monkeypatch):
    async def no_checkout(self, spec):
        return ""

    monkeypatch.setattr(Workspace, "fetch", no_checkout)
    monkeypatch.setattr(runner, "load", lambda path: ([_spec()], []))
    with pytest.raises(SystemExit, match="a"):
        asyncio.run(runner._main(_args(tmp_path)))
    assert load_results(tmp_path / "reports/results")[1]["a"]["error"] == "checkout sha mismatch"


def test_raw_logs_of_an_earlier_run_are_removed(tmp_path, install_only):
    """다시 시작한 횟수가 줄면 이전 실행의 session<n>/ 이 새 기록 옆에 남는다."""
    old = tmp_path / "reports/raw/a/probe/session3/wire.jsonl"
    old.parent.mkdir(parents=True)
    old.touch()
    ws = Workspace(tmp_path / "work", use_sandbox=False)
    ws.src(_spec()).mkdir(parents=True)
    asyncio.run(runner.run_server(ws, _spec(), tmp_path / "reports", None))
    assert not old.exists()


@pytest.mark.parametrize("module", [runner, external])
def test_unknown_server_name_is_an_error(tmp_path, monkeypatch, module):
    monkeypatch.setattr(module, "load", lambda path: ([_spec()], []))
    monkeypatch.setattr(external, "ensure_tools", None)
    with pytest.raises(SystemExit, match="korea-stock"):
        asyncio.run(module._main(_args(tmp_path, only=["korea-stock"])))


SERVER = [sys.executable, str(Path(__file__).parent / "fixtures" / "fixture_server.py"), "good"]
# -o 뒤의 폴더에 checks.json 을 쓰는 가짜 conformance
PASSING = """while [ "$1" != -o ]; do shift; done
mkdir -p "$2/new" && echo '[{"id": "x", "status": "SUCCESS"}]' > "$2/new/checks.json" """


@pytest.fixture
def run_external(tmp_path, monkeypatch):
    """가짜 conformance·mcp-audit 으로 external 을 돌린다. (종료 메시지, 서버별 결과) 를 돌려준다."""
    def run(conformance: str, specs: list[ServerSpec], audit: str = """echo '{"results": []}' > "$json" """) -> tuple:
        ws, _, _ = _fake_mcp_audit(tmp_path, audit)
        exe = external.conformance_dir(ws) / "node_modules" / ".bin" / "conformance"
        exe.parent.mkdir(parents=True)
        exe.write_text(f"#!/bin/sh\n{conformance}\n")
        exe.chmod(0o755)
        results = tmp_path / "reports/results"
        results.mkdir(parents=True)
        for spec in specs:
            ws.src(spec).mkdir(parents=True, exist_ok=True)
            old = {"conformance": {"ping": {"returncode": 0, "checks": [{"status": "SUCCESS"}]}}}
            (results / f"{spec.id}.json").write_text(json.dumps(
                {"id": spec.id, "probe": {"tools": [{"name": "t"}]}, "external": old}))
            stale = tmp_path / "reports/raw" / spec.id / "external/conformance/ping/old/checks.json"
            stale.parent.mkdir(parents=True)
            stale.write_text('[{"id": "x", "status": "SUCCESS"}]')
        monkeypatch.setattr(external, "load", lambda path: (specs, []))
        monkeypatch.setattr(external, "Workspace", lambda root: ws)
        message = None
        try:
            asyncio.run(external._main(_args(tmp_path)))
        except SystemExit as e:
            message = str(e)
        return message, load_results(results)[1]

    return run


def test_external_tools_run_and_are_recorded(run_external):
    message, recs = run_external(PASSING, [replace(_spec(), command=SERVER)])
    assert message is None
    assert report.conformance_cell(recs["a"]) == "server-initialize 통과<br>ping 통과<br>tools-list 통과"
    assert [len(v["checks"]) for v in recs["a"]["external"]["conformance"].values()] == [1, 1, 1]


def test_conformance_of_an_earlier_run_is_not_read_as_the_new_result(run_external):
    message, recs = run_external("exit 1", [replace(_spec(), command=SERVER)])
    assert "a" in message
    assert "통과" not in report.conformance_cell(recs["a"]) and "결과 없음" in report.conformance_cell(recs["a"])


def test_missing_mcp_audit_report_ends_as_a_failure(run_external):
    message, recs = run_external(PASSING, [replace(_spec(), command=SERVER)], audit="exit 1")
    assert "a" in message and report.audit_cell(recs["a"]) == "결과 없음"


def test_external_failure_of_one_server_does_not_stop_the_others(run_external):
    specs = [replace(_spec(), command=["/no/such/command"]), replace(_spec(), id="b", command=SERVER)]
    message, recs = run_external(PASSING, specs)
    assert "a" in message and "b" not in message
    assert report.conformance_cell(recs["a"]) == report.audit_cell(recs["a"]) == "시험 중단"
    assert "통과" in report.conformance_cell(recs["b"])


def test_conformance_that_exits_abnormally_is_not_a_pass():
    checks = [{"status": "SUCCESS"}]
    assert report.conformance_status({"returncode": 0, "checks": checks}) == "통과"
    assert report.conformance_status({"returncode": None, "checks": checks}) != "통과"
    assert report.conformance_status({"returncode": 1, "checks": checks}) != "통과"


def test_failed_tool_install_stops_before_any_server(tmp_path, monkeypatch):
    calls = []

    async def failing(argv, *args, **kw):
        calls.append(argv)
        return 128, "fatal: unable to access"

    monkeypatch.setattr(external, "_sh", failing)
    with pytest.raises(SystemExit, match="unable to access"):
        asyncio.run(external.ensure_tools(Workspace(tmp_path, use_sandbox=False)))
    assert len(calls) == 1


@pytest.mark.parametrize("records", [[], ["korea-stock-mcp"]], ids=["no-results", "no-sources"])
def test_report_is_not_overwritten_without_results_or_sources(tmp_path, monkeypatch, records):
    """서버 소스가 없으면 관찰의 출처를 가릴 수 없어, 출처가 모두 미확인인 보고서로 덮어쓰게 된다."""
    (tmp_path / "results").mkdir()
    for sid in records:
        (tmp_path / "results" / f"{sid}.json").write_text(json.dumps(
            {"id": sid, "repo": "o/r", "install": {"ok": False}}))
    (tmp_path / "RESULTS.md").write_text("이전 보고서")
    monkeypatch.setattr(sys, "argv", ["report", "--manifest", str(ROOT / "servers.toml"), "--reports", str(tmp_path),
                                      "--workdir", str(tmp_path / "work")])
    with pytest.raises(SystemExit) as e:
        report.main()
    assert e.value.code not in (0, None)
    assert (tmp_path / "RESULTS.md").read_text() == "이전 보고서"


def test_repro_refuses_a_server_that_is_not_installed(tmp_path, monkeypatch):
    """설치하지 않은 서버는 응답 없이 끝나 I2·P6 이 재현된 것처럼 보인다."""
    monkeypatch.setattr(repro, "load", lambda path: ([_spec()], []))
    with pytest.raises(SystemExit, match="make probe"):
        asyncio.run(repro.repro("a", "ping", {}, Path("x"), tmp_path, 1))


def test_draft_says_which_observation_was_made_without_the_key(tmp_path, monkeypatch):
    def draft(evidence):
        monkeypatch.setattr("kmcpqa.report.findings", lambda r, root: [
            {"code": "P1", "origin": "server", "where": [], "tool": None, "args": None, "evidence": evidence}])
        render({}, {"a": {"id": "a", "repo": "o/r"}}, ROOT / "servers.toml", tmp_path / "work", tmp_path)
        return (tmp_path / "upstream-drafts" / "a.md").read_text()

    assert "키 변수를 넣지 않고" in draft(f"{WITHOUT_KEY}1 lines, e.g. 'x'")
    assert "키 변수를 넣지 않고" not in draft("1 lines, e.g. 'x'")


def test_report_keeps_lone_surrogate_from_a_server(tmp_path, monkeypatch):
    text = json.loads('"\\ud83d"')
    monkeypatch.setattr("kmcpqa.report.findings", lambda r, root: [
        {"code": "E1", "origin": "server", "where": [], "tool": "t", "args": {"q": text}, "evidence": text}])
    render({}, {"a": {"id": "a", "repo": "o/r"}}, ROOT / "servers.toml", tmp_path / "work", tmp_path)
    assert "\\ud83d" in (tmp_path / "upstream-drafts" / "a.md").read_text()


def test_generated_reports_have_no_em_dash(tmp_path, monkeypatch):
    monkeypatch.setattr("kmcpqa.report.findings", lambda r, root: [
        {"code": "E1", "origin": o, "where": ["a.py:1"], "note": "메모", "tool": "t", "args": {}, "evidence": "x"}
        for o in ("server", "sdk", "unknown")])
    render({}, {"a": {"id": "a", "repo": "o/r"}}, ROOT / "servers.toml", tmp_path / "work", tmp_path)
    assert [p.name for p in tmp_path.rglob("*.md") if "—" in p.read_text()] == []


def test_redact_tree_replaces_home_path(tmp_path):
    from kmcpqa.report import redact_tree

    (tmp_path / "a.jsonl").write_text('{"line": "/Users/me/.local/x"}')
    (tmp_path / "b.png").write_bytes(b"/Users/me")
    assert redact_tree(tmp_path, "/Users/me") == 1
    assert (tmp_path / "a.jsonl").read_text() == '{"line": "~/.local/x"}'
