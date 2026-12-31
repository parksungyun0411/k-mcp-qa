"""직접 호출 일치 검사. 가짜 업스트림(SYNTHETIC)을 HTTP 로 띄우고 픽스처 MCP 서버와 직접 호출을 비교한다.
여기서 나오는 일치 여부는 테스트 단언이며 실측 결과가 아니다."""

import argparse
import asyncio
import json
import socket
import sys
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
import uvicorn

from kmcpqa import agreement
from kmcpqa.agreement import Case, compare, direct_record, run_case, scrub
from kmcpqa.direct.fake_upstream import build_fake_upstream, load_companies
from kmcpqa.manifest import ServerSpec
from kmcpqa.sandbox import Workspace
from kmcpqa.wire import Reply, WireSession

FIX = Path(__file__).parent / "fixtures"
CASE = Case(tool="status", args={"b_no": "0000000011"}, direct="nts_status",
            direct_args={"b_no": "0000000011"}, fields=["b_no", "b_stt_cd"])
KEYS = {"DATA_GO_KR_SERVICE_KEY": "SYNTHETIC", "OPENDART_API_KEY": "SYNTHETIC"}


@pytest.fixture
async def upstream():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    app = build_fake_upstream(load_companies(FIX / "synthetic_companies.json"))
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    await task


async def _run(mode: str, base: str) -> dict:
    session = WireSession([sys.executable, str(FIX / "fixture_server.py"), mode],
                          env={"FIXTURE_NTS_BASE": f"{base}/nts"})
    await session.start()
    await session.initialize()
    async with httpx.AsyncClient() as http:
        out = await run_case(session, CASE, http, KEYS, bases={"nts": f"{base}/nts"})
    await session.close()
    return out


async def test_agreeing_server(upstream):
    out = await _run("good", upstream)
    assert out["status"] == "compared" and out["agree"] is True
    assert out["fields"]["b_no"] == {"direct": "0000000011", "found_in_mcp": True}
    assert "0000000011" in out["text"]


async def test_disagreeing_server_is_detected(upstream):
    out = await _run("skew", upstream)
    assert out["status"] == "compared" and out["agree"] is False
    assert out["fields"]["b_no"]["found_in_mcp"] is False


async def test_direct_dart_call_and_unknown_call(upstream):
    async with httpx.AsyncClient() as http:
        dart = Case("t", {}, "dart_company", {"corp_code": "09000011"}, ["corp_name"])
        record = await direct_record(dart, http, KEYS, {"dart": f"{upstream}/dart"})
        assert (record["corp_name"], record["bzno"]) == ("가상테스트상사", "0000000011")
        with pytest.raises(ValueError, match="kma"):
            await direct_record(replace(dart, direct="kma"), http, KEYS, {})


async def test_direct_failure_is_not_counted_as_disagreement(upstream):
    session = WireSession([sys.executable, str(FIX / "fixture_server.py"), "good"],
                          env={"FIXTURE_NTS_BASE": f"{upstream}/nts"})
    await session.start()
    await session.initialize()
    async with httpx.AsyncClient() as http:
        out = await run_case(session, CASE, http, KEYS, bases={"nts": "http://127.0.0.1:9"})
    await session.close()
    assert out["status"] == "direct_failed"


@pytest.mark.parametrize("message", [
    {"result": ["x"]}, {"error": "boom"}, {"error": {"code": 1, "message": ["x"]}},
    {"result": {"content": 5, "isError": True}}, {"error": {}, "result": {"content": []}},
], ids=str)
async def test_reply_of_wrong_type_is_a_failed_call(upstream, message):
    """형이 다른 응답은 값이 다른 것(불일치)이 아니라 호출 실패로 센다."""
    class Session:
        async def request(self, *args):
            return Reply("error" if "error" in message else "result", message)

    async with httpx.AsyncClient() as http:
        out = await run_case(Session(), CASE, http, KEYS, bases={"nts": f"{upstream}/nts"})
    assert out["status"] == "mcp_failed"


async def _reply(upstream, kind: str, message: dict | None) -> dict:
    class Session:
        async def request(self, *args):
            return Reply(kind, message)

    async with httpx.AsyncClient() as http:
        return await run_case(Session(), CASE, http, KEYS, bases={"nts": f"{upstream}/nts"})


async def test_failed_call_keeps_what_the_server_said(upstream):
    out = await _reply(upstream, "timeout", None)
    assert (out["reply"], out["text"], out["error"]) == ("timeout", None, None)
    out = await _reply(upstream, "error", {"error": {"code": 1, "message": "x" * 400 + "\nat f"}})
    assert (out["text"], out["error"]) == (None, "x" * 300)
    out = await _reply(upstream, "result", {"result": {"isError": True, "content": [{"text": "y" * 400}]}})
    assert (out["text"], out["error"]) == ("y" * 300, None)


async def test_compared_reply_is_quoted_even_without_text(upstream):
    out = await _reply(upstream, "result", {"result": {"content": [], "structuredContent": {"bno": "0000000011"}}})
    assert out["text"] == '{"bno": "0000000011"}'
    out = await _reply(upstream, "result", {"result": {"content": [{"text": "z" * 3000}]}})
    assert out["text"] == "z" * 2000


def test_compare_uses_structured_content_and_text():
    record = {"b_no": "000-00-00011"}
    result = {"content": [], "structuredContent": {"bno": "0000000011"}}
    assert compare(Case("t", {}, "nts_status", {}, ["b_no"]), record, result)["agree"] is True
    assert compare(Case("t", {}, "nts_status", {}, ["b_no"]), record, None)["agree"] is False


def test_compare_does_not_find_values_in_missing_content():
    """structuredContent 가 없거나 직접 호출 값이 없는 것을 null·None 이라는 글자로 바꿔 비교하지 않는다."""
    case, text = Case("t", {}, "nts_status", {}, ["b_no", "b_stt"]), {"content": [{"text": "None"}]}
    out = compare(case, {"b_no": "null", "b_stt": None}, text)
    assert [f["found_in_mcp"] for f in out["fields"].values()] == [False, False]


@pytest.mark.parametrize("empty", ["", " ", "-", None])
def test_compare_does_not_count_empty_direct_value_as_found(empty):
    result = {"content": [{"type": "text", "text": "0000000011 계속사업자"}]}
    out = compare(Case("t", {}, "nts_status", {}, ["b_no", "b_stt"]), {"b_no": "0000000011", "b_stt": empty}, result)
    assert out["fields"]["b_no"]["found_in_mcp"] is True
    assert out["fields"]["b_stt"] == {"direct": empty, "found_in_mcp": False}
    assert out["agree"] is None  # 일치도 불일치도 아니다


def test_compare_reports_mismatch_even_if_another_direct_value_is_empty():
    result = {"content": [{"type": "text", "text": "9999999999"}]}
    out = compare(Case("t", {}, "nts_status", {}, ["b_no", "b_stt"]), {"b_no": "0000000011", "b_stt": ""}, result)
    assert out["agree"] is False


async def test_empty_direct_result_is_not_counted_as_disagreement(upstream, monkeypatch):
    async def empty(*_):
        return {}
    monkeypatch.setattr("kmcpqa.agreement.direct_record", empty)
    out = await _run("good", upstream)
    assert out["status"] == "direct_empty" and out["agree"] is None


def test_scrub_removes_key_values_from_error_text():
    text = "GET https://opendart.fss.or.kr/api/company.json?crtfc_key=SECRET123&corp_code=1 failed"
    assert scrub(text, {"OPENDART_API_KEY": "SECRET123", "DATA_GO_KR_SERVICE_KEY": ""}) == \
        "GET https://opendart.fss.or.kr/api/company.json?crtfc_key=<KEY>&corp_code=1 failed"


def test_scrub_removes_url_encoded_key():
    text = "GET https://apis.data.go.kr/x?serviceKey=ab%2Bcd%2Fef%3D%3D&LAWD_CD=1 failed"
    assert scrub(text, {"DATA_GO_KR_SERVICE_KEY": "ab+cd/ef==", "OPENDART_API_KEY": ""}) == \
        "GET https://apis.data.go.kr/x?serviceKey=<KEY>&LAWD_CD=1 failed"


@pytest.fixture
def run_main(tmp_path, monkeypatch):
    """서버와 기관 API 를 부르지 않고 _main 을 돌린다. (띄운 서버 수, _run.json 의 servers) 를 돌려준다."""
    case = {"tool": "status", "args": {}, "direct": "nts_status", "direct_args": {}, "fields": ["b_no"],
            "key_map": {"KEY": "DATA_GO_KR_SERVICE_KEY"}}
    spec = ServerSpec("a", "o/r", "a" * 40, "MIT", "python", "-", [["true"]], ["python"], [], subdir="sub",
                      agreement=[case])
    ws = Workspace(tmp_path / "work", use_sandbox=False)
    ws.cwd(spec).mkdir(parents=True)
    started = []

    class NoServer:
        def __init__(self, *args):
            started.append(args)

        async def start(self):
            pass

        initialize = close = start

    replies = iter([True, False, None, True, True])

    async def agree(*args):
        return {"agree": next(replies)}

    monkeypatch.setenv("DATA_GO_KR_SERVICE_KEY", "SYNTHETIC")
    monkeypatch.delenv("OPENDART_API_KEY", raising=False)
    monkeypatch.setattr(agreement, "load", lambda path: ([spec, replace(spec, id="no-cases", agreement=[])], []))
    monkeypatch.setattr(agreement, "WireSession", NoServer)
    monkeypatch.setattr(agreement, "run_case", agree)

    def state():
        meta = json.loads((tmp_path / "reports/agreement/_run.json").read_text())
        return len(started), meta["servers"]

    async def run():
        await agreement._main(argparse.Namespace(manifest="-", workdir=ws.root, reports=tmp_path / "reports"))
        return state()

    run.state = state

    return ws, spec, run


async def test_tested_commit_ignores_git_dir_planted_by_server(run_main):
    """서버는 자기 하위 폴더에 .git 을 만들 수 있다. 시험 커밋은 설치할 때 logs/ 에 적은 값으로 남긴다."""
    ws, spec, run = run_main
    planted = ws.cwd(spec) / ".git"
    for d in ("objects", "refs"):
        (planted / d).mkdir(parents=True)
    (planted / "HEAD").write_text("b" * 40 + "\n")
    ws.installed_marker(spec).write_text(spec.sha)
    started, servers = await run()
    assert started == 1 and servers["a"]["sha_tested"] == spec.sha


async def test_only_agreeing_cases_are_counted_as_agreement(run_main, capsys):
    ws, spec, run = run_main
    ws.installed_marker(spec).write_text(spec.sha)
    spec.agreement.extend(spec.agreement * 4)
    await run()
    assert "[a] 3/5 agree" in capsys.readouterr().out


async def test_nothing_runs_without_any_key(run_main, monkeypatch):
    ws, spec, run = run_main
    monkeypatch.delenv("DATA_GO_KR_SERVICE_KEY")
    with pytest.raises(SystemExit, match="측정하지 않습니다"):
        await run()
    assert not ws.root.with_name("reports").exists()


async def test_server_is_skipped_when_one_of_its_keys_is_missing(run_main, capsys):
    ws, spec, run = run_main
    ws.installed_marker(spec).write_text(spec.sha)
    spec.agreement.append(spec.agreement[0] | {"key_map": {"DART": "OPENDART_API_KEY"}})
    with pytest.raises(SystemExit, match="a"):
        await run()
    assert run.state() == (0, {})
    assert "missing ['DATA_GO_KR_SERVICE_KEY', 'OPENDART_API_KEY']" in capsys.readouterr().out


@pytest.mark.parametrize("installed", [None, "b" * 40], ids=["not-installed", "other-commit"])
async def test_server_without_matching_install_record_gets_no_key(run_main, installed):
    ws, spec, run = run_main
    if installed:
        ws.installed_marker(spec).write_text(installed)
    with pytest.raises(SystemExit, match="a"):  # 비교하지 못했으므로 성공으로 끝내지 않는다
        await run()
    assert run.state() == (0, {})


async def test_failure_of_one_server_is_reported_after_the_others(run_main, monkeypatch):
    ws, spec, run = run_main
    ws.installed_marker(spec).write_text(spec.sha)

    async def boom(*args):
        raise RuntimeError("bug")

    monkeypatch.setattr(agreement, "run_case", boom)
    with pytest.raises(SystemExit, match="a"):
        await run()
    assert run.state() == (1, {"a": {"error": "RuntimeError: bug"}})
