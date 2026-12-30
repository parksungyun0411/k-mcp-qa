"""공통 시험을 픽스처 서버(SYNTHETIC)에 실제로 돌려 관찰 유형 분류를 확인한다."""

import json
import sys
from collections import Counter
from pathlib import Path

import httpx
import pytest

from kmcpqa.bridge import StdioBridge
from kmcpqa.defects import TAXONOMY, WITHOUT_KEY, findings
from kmcpqa.probe import ProbeConfig, classify_call, full_probe, start_check
from kmcpqa.wire import Reply, WireError, WireSession

ROOT = Path(__file__).parent.parent
FIXTURE = Path(__file__).parent / "fixtures" / "fixture_server.py"
CFG = ProbeConfig(start_timeout_s=10, call_timeout_s=1.5, pause_s=0.05, idle_s=0.5)


def argv(mode: str) -> list[str]:
    return [sys.executable, str(FIXTURE), mode]


async def probe(mode: str, tmp_path: Path) -> dict:
    res = await full_probe(argv(mode), None, {"FIXTURE_NTS_BASE": "http://127.0.0.1:9"}, CFG, tmp_path)
    return {"install": {"ok": True}, "probe": res}


async def test_good_server_has_no_observations(tmp_path):
    record = await probe("good", tmp_path)
    p = record["probe"]
    assert p["initialize"]["spec_violations"] == []
    assert p["tools_list"]["count"] == 2
    assert p["unknown_method"]["error_code"] == -32601
    lookup = next(t for t in p["tools"] if t["name"] == "lookup")
    assert lookup["probes"]["missing_required"]["outcome"] == "tool_error"
    assert lookup["probes"]["valid"]["outcome"] == "ok"
    assert lookup["probes"]["valid"]["output_mismatch"] == []
    assert [f["code"] for f in findings(record)] == []


async def test_bad_server_observations_are_classified(tmp_path):
    record = await probe("bad", tmp_path)
    codes = Counter(f["code"] for f in findings(record))
    assert codes["P1"] == 1  # stdout 로그 줄
    assert codes["P3"] == 1 and codes["P6"] >= 1  # 알 수 없는 메서드에 응답 없이 종료
    assert codes["P4"] == 1  # 알 수 없는 툴을 isError 로
    assert codes["S2"] == 1  # required 에 없는 속성
    assert codes["P5"] >= 1  # hang
    assert codes["E3"] >= 1  # 입력 오류를 isError 없이
    assert codes["E1"] >= 1  # 인증 오류 문구를 isError 없이
    assert codes["E2"] >= 1  # -32603
    assert record["probe"]["restarts"] >= 1
    assert (tmp_path / "wire.jsonl").exists()
    lookup = next(t for t in record["probe"]["tools"] if t["name"] == "lookup")
    assert lookup["probes"]["valid"]["auth_marker"] == "SERVICE_KEY_IS_NOT_REGISTERED"


async def test_start_check_reports_exit(tmp_path):
    out = await start_check([sys.executable, "-c", "import sys; sys.exit(3)"], None, {}, CFG, tmp_path)
    assert out["initialize"] == "closed" and out["returncode"] == 3


@pytest.mark.parametrize(("text", "marker"), [
    ("서울특별시 구로구 오류동", None), ("구로구 오류1동 주민센터", None), ("인천광역시 서구 오류왕길동", None),
    ("경주시 감포읍 오류리", None), ("알 수 없는 오류가 발생했습니다.", "오류"), ("오류 동안 재시도", "오류"),
    ("서버 오류동작", "오류"), ("구로구 오류동 조회 중 오류", "오류"),
])
def test_place_name_with_error_word_is_not_an_error_marker(text, marker):
    reply = Reply("result", {"result": {"content": [{"type": "text", "text": text}]}})
    assert classify_call(reply)["error_marker"] == marker


# 시작하면서 로그를 stdout 에 쓰는 서버. 키 변수를 확인해 안내 문구를 찍는 경우가 많다.
NOISY = "print('Warning: API_KEY is not set', flush=True)\n"


async def test_noise_without_a_key_is_an_observation(tmp_path):
    """키를 넣으면 나오지 않는 줄이라, 키 없이 시작한 기록에서 뽑지 않으면 관찰에서 빠진다."""
    started = await start_check([sys.executable, "-c", NOISY + SCRIPTED, json.dumps(REPLIES)], None, {}, CFG, tmp_path)
    record = {"start_without_key": started} | await scripted(tmp_path, {})
    p1 = [f for f in findings(record) if f["code"] == "P1"]
    assert [f["evidence"] for f in p1] == [f"{WITHOUT_KEY}1 lines, e.g. 'Warning: API_KEY is not set'"]


async def test_malformed_message_without_a_key_is_an_observation(tmp_path):
    replies = REPLIES | {"extra": '{"jsonrpc": "2.0", "id": [1], "result": {}}'}
    started = await start_check([sys.executable, "-c", SCRIPTED, json.dumps(replies)], None, {}, CFG, tmp_path)
    p2 = [f for f in findings({"start_without_key": started}) if f["code"] == "P2"]
    assert len(p2) == 1 and p2[0]["evidence"].startswith(WITHOUT_KEY)


@pytest.mark.parametrize(("then", "codes"), [
    ("sys.stdin.read()", {"I2", "P1"}),  # initialize 에 답하지 않는다
    ("""sys.stdin.readline(); print('{"jsonrpc": "2.0", "id": 1, "result": {}}', flush=True)""", {"I3", "P1"}),
])
async def test_noise_is_counted_even_if_the_first_session_ends_early(tmp_path, then, codes):
    """두 번째 프로세스부터는 조용한 서버. 첫 프로세스의 줄은 첫 기록에만 있다."""
    marker = tmp_path / "started"
    script = f"""import json, os, sys
if not os.path.exists({str(marker)!r}):
    open({str(marker)!r}, "w").close()
    print("starting", flush=True)
    {then}
    sys.exit(1)
""" + SCRIPTED
    cfg = ProbeConfig(start_timeout_s=1, call_timeout_s=5, pause_s=0.05, idle_s=0.5)
    res = await full_probe([sys.executable, "-c", script, json.dumps(REPLIES)], None, {}, cfg, tmp_path / "out")
    assert res["stdout_noise"] == {"count": 1, "sample": ["starting"]}
    assert codes <= {f["code"] for f in findings({"install": {"ok": True}, "probe": res})}


@pytest.mark.parametrize("path", sorted((ROOT / "reports/results").glob("[!_]*.json")), ids=lambda p: p.stem)
def test_committed_results_count_the_noise_in_the_committed_logs(path):
    """reports/results/ 의 stdout 잡음 수가 reports/raw/ 의 송수신 기록과 같다."""
    record = json.loads(path.read_text())
    for name, res in (("nokey", record.get("start_without_key")), ("probe", record.get("probe"))):
        if not res:  # 설치에 실패해 시작하지 않은 서버
            continue
        noise, malformed = [], []
        for log in (ROOT / "reports/raw" / path.stem / name).rglob("wire.jsonl"):
            session = WireSession([])
            for row in map(json.loads, log.read_text().splitlines()):
                if row["dir"] == "recv":
                    session._receive(row["line"])
            noise += session.stdout_noise
            malformed += session.malformed
        assert res["stdout_noise"] == {"count": len(noise), "sample": noise[:5]}
        assert res["malformed_messages"] == {"count": len(malformed), "sample": malformed[:5]}


def test_every_code_is_documented():
    assert all(len(v) == 3 and v[0] and v[1] for v in TAXONOMY.values())


async def test_unresponsive_server_is_attributed_to_the_request_that_wedged_it(tmp_path):
    cfg = ProbeConfig(start_timeout_s=10, call_timeout_s=1.0, pause_s=0.05, idle_s=0.2, health_timeout_s=0.5)
    res = await full_probe(argv("wedge"), None, {}, cfg, tmp_path)
    record = {"install": {"ok": True}, "probe": res}
    assert res["unknown_method"]["outcome"] == "timeout"
    assert res["unknown_method"]["responsive_after"] is False
    assert any("ValidationError" in x for x in res["unknown_method"]["stderr_delta"])
    # 다음 요청은 새 프로세스에서 처리되어, 알 수 없는 툴 요청에는 정상 JSON-RPC 오류가 온다
    assert res["unknown_tool"]["outcome"] == "error" and res["unknown_tool"]["responsive_after"] is True
    p6 = [f for f in findings(record) if f["code"] == "P6"]
    assert len(p6) == 1 and p6[0]["tool"] is None and "unknown_method" in p6[0]["evidence"]


async def test_bridge_reports_dead_server_separately():
    session = WireSession(argv("bad"))
    await session.start()
    bridge = StdioBridge(session, timeout_s=2)
    transport = httpx.ASGITransport(app=bridge.app())
    async with httpx.AsyncClient(transport=transport, base_url="http://bridge") as client:
        first = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "nope"})
        second = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "ping"})
    await session.close()
    assert first.json()["error"]["data"]["bridge"] == "server_exited"
    assert second.json()["error"]["data"]["bridge"] == "server_not_running"
    assert [e["kind"] for e in bridge.events] == ["server_exited", "server_not_running"]


async def test_bridge_reports_no_response_while_running():
    session = WireSession(argv("wedge"))
    await session.start()
    bridge = StdioBridge(session, timeout_s=0.5)
    transport = httpx.ASGITransport(app=bridge.app())
    async with httpx.AsyncClient(transport=transport, base_url="http://bridge") as client:
        r = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "nope"})
    await session.close()
    assert r.json()["error"]["data"]["bridge"] == "no_response"


async def test_bridge_skips_a_line_it_cannot_parse():
    code = """import sys
sys.stdin.readline()
print('{"jsonrpc": "2.0", "id": 1, "result": ' + '[' * 100000 + ']' * 100000 + '}', flush=True)
sys.stdin.read()"""
    session = WireSession([sys.executable, "-c", code])
    await session.start()
    raw = await StdioBridge(session, timeout_s=1).forward({"jsonrpc": "2.0", "id": 1, "method": "ping"})
    await session.close()
    assert json.loads(raw)["error"]["data"]["bridge"] == "no_response"


async def test_bridge_passes_server_lines_through_unchanged():
    session = WireSession(argv("good"))
    await session.start()
    bridge = StdioBridge(session, timeout_s=5)
    transport = httpx.ASGITransport(app=bridge.app())
    async with httpx.AsyncClient(transport=transport, base_url="http://bridge") as client:
        r = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 7, "method": "initialize",
                                            "params": {"protocolVersion": "2025-11-25",
                                                       "capabilities": {},
                                                       "clientInfo": {"name": "t", "version": "0"}}})
        n = await client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        g = await client.get("/mcp")
    await session.close()
    raw = [row["line"] for row in session.transcript if row["dir"] == "recv"][0]
    assert r.status_code == 200 and r.text == raw
    assert n.status_code == 202 and g.status_code == 405


@pytest.mark.parametrize("mode", ["good", "bad"])
async def test_transcript_records_both_directions(mode, tmp_path):
    await probe(mode, tmp_path)
    lines = (tmp_path / "wire.jsonl").read_text().splitlines()
    assert any('"dir": "send"' in x for x in lines) and any('"dir": "recv"' in x for x in lines)


# 메서드별 응답 내용을 argv[1] 의 JSON 으로 받는다. "extra" 는 initialize 응답 앞에 그대로 쓰는 줄이다.
SCRIPTED = """
import json, sys
replies = json.loads(sys.argv[1])
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    if msg["method"] == "initialize" and "extra" in replies:
        print(replies["extra"])
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"]} | replies.get(msg["method"], {"result": {}})), flush=True)
"""
OK_TOOL = {"name": "ok_tool", "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}},
                                              "required": ["q"]}}
REPLIES = {
    "initialize": {"result": {"protocolVersion": "2025-11-25", "capabilities": {},
                              "serverInfo": {"name": "x", "version": "0"}}},
    "tools/list": {"result": {"tools": [OK_TOOL]}},
    "tools/call": {"result": {"content": [{"type": "text", "text": "not found"}], "isError": True}},
    "kmcpqa/unknown_method": {"error": {"code": -32601, "message": "Method not found"}},
}


async def scripted(tmp_path: Path, replies: dict, script: str = SCRIPTED) -> dict:
    cfg = ProbeConfig(start_timeout_s=10, call_timeout_s=5, pause_s=0.05, idle_s=0)
    res = await full_probe([sys.executable, "-c", script, json.dumps(REPLIES | replies)], None, {}, cfg, tmp_path)
    return {"install": {"ok": True}, "probe": res}


@pytest.mark.parametrize("replies", [
    {"initialize": {"result": ["x"]}}, {"initialize": {"result": None}},
    {"tools/list": {"result": ["x"]}}, {"tools/list": {"result": {"tools": "abc"}}},
    {"tools/list": {"result": {"tools": 5}}},
    {"tools/list": {"result": {"tools": ["x", None, {"inputSchema": {}}, OK_TOOL | {"name": ["y"]}]}}},
    {"tools/call": {"result": ["x"]}}, {"tools/call": {"result": {"content": 5}}},
    {"tools/call": {"result": {"content": [{"type": "text", "text": 5}]}}},
    {"tools/call": {"error": "boom"}}, {"tools/call": {"error": {"code": "x", "message": ["y"]}}},
    {"kmcpqa/unknown_method": {"error": ["x"]}},
    {"extra": '{"jsonrpc": "2.0", "id": [1], "result": {}}'},
], ids=str)
async def test_fields_of_wrong_type_are_recorded_and_the_probe_finishes(tmp_path, replies):
    codes = {f["code"] for f in findings(await scripted(tmp_path, {}))}
    assert codes == {"P4"}  # 바꾸지 않은 응답에서는 P2 가 나오지 않는다
    record = await scripted(tmp_path, replies)
    assert "tools" in record["probe"]
    assert "P2" in {f["code"] for f in findings(record)}


@pytest.mark.parametrize("schema", [
    {"required": True}, {"required": [["q"]]}, {"properties": ["q"], "required": ["q"]},
    {"$schema": ["x"]}, {"$schema": 5},
    {"properties": {"q": {"type": "integer", "minimum": "x"}}, "required": ["q"]},
    {"properties": {"q": {"type": "array", "items": {}, "minItems": "x"}}, "required": ["q"]},
    {"properties": {"q": {"enum": 5}}, "required": ["q"]}, {"properties": {"q": {"type": [["string"]]}}},
], ids=str)
async def test_broken_input_schema_does_not_stop_the_other_tools(tmp_path, schema):
    tools = [{"name": "broken", "inputSchema": {"type": "object"} | schema}, OK_TOOL]
    record = await scripted(tmp_path, {"tools/list": {"result": {"tools": tools}}})
    broken, ok = record["probe"]["tools"]
    assert broken["input_schema_problems"][0].startswith("metaschema")
    assert set(ok["probes"]) == {"missing_required", "wrong_type", "valid"}
    assert ("S1", "broken") in {(f["code"], f["tool"]) for f in findings(record)}


async def test_malformed_message_is_recorded_when_initialize_gets_no_answer(tmp_path):
    """initialize 응답의 id 가 배열이면 응답 없음(I2)으로만 남기지 않고 까닭을 함께 적는다."""
    code = "import sys; sys.stdin.readline(); print('{\"jsonrpc\": \"2.0\", \"id\": [1], \"result\": {}}', flush=True)"
    res = await full_probe([sys.executable, "-c", code + "; sys.stdin.read()"], None, {},
                           ProbeConfig(start_timeout_s=1), tmp_path)
    fs = findings({"install": {"ok": True}, "probe": res})
    assert {f["code"] for f in fs} == {"I2", "P2"}
    assert "id: [1] is not of type" in next(f["evidence"] for f in fs if f["code"] == "P2")


@pytest.mark.parametrize("answers_first", [True, False])
async def test_server_that_closes_stdout_is_restarted(tmp_path, answers_first):
    """stdout 을 닫고 프로세스만 남은 서버. 닫게 만든 요청에 기록하고, 다음 요청은 새 프로세스로 보낸다."""
    close = """    if msg["method"] == "kmcpqa/unknown_method":
        import os, time
        os.close(1)
        time.sleep(60)
"""
    head, answer = SCRIPTED.split("    print(json.dumps(")
    answer = "    print(json.dumps(" + answer
    record = await scripted(tmp_path, {}, head + (answer + close if answers_first else close + answer))
    um, ut = record["probe"]["unknown_method"], record["probe"]["unknown_tool"]
    assert um["outcome"] == ("error" if answers_first else "closed")
    assert um["alive_after"] is True and um["responsive_after"] is False
    assert ut["outcome"] == "tool_error" and record["probe"]["restarts"] == 1
    assert [f["tool"] for f in findings(record) if f["code"] == "P6"] == [None]


async def test_probe_failure_leaves_no_server_process(tmp_path, monkeypatch):
    """시험 코드가 예외로 끝나도 서버를 닫고 그때까지의 송수신 기록을 남긴다."""
    opened = []
    start = WireSession.start

    async def spy(self):
        opened.append(self)
        await start(self)

    def broken(self, line):
        if len(self.transcript) > 4:
            raise KeyError("bug")
        receive(self, line)

    receive = WireSession._receive
    monkeypatch.setattr(WireSession, "start", spy)
    monkeypatch.setattr(WireSession, "_receive", broken)
    with pytest.raises(WireError):
        await scripted(tmp_path, {})
    assert len(opened) == 1 and not opened[0].alive()
    assert "initialize" in (tmp_path / "wire.jsonl").read_text()
