"""공통 시험을 픽스처 서버(SYNTHETIC)에 실제로 돌려 관찰 유형 분류를 확인한다."""

import json
import sys
from collections import Counter
from pathlib import Path

import httpx
import pytest

from kmcpqa.bridge import StdioBridge
from kmcpqa.defects import TAXONOMY, WITHOUT_KEY, findings
from kmcpqa.probe import ProbeConfig, _full_probe, classify_call, full_probe, start_check, text_of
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
    # 오류라는 말 없이 실패를 알린 응답. 결과가 비었다는 말과 찾지 못했다는 말은 정상 응답일 수 있어 세지 않는다
    ("result_1 : there is no corp_list file.", "there is no corp_list file"), ("there is no result", None),
    ('{"total":0,"items":[]}', None), ('"test"에 해당하는 도구를 찾지 못했습니다.', None),
])
def test_error_marker_is_taken_only_from_failure_wording(text, marker):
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


class FakeSession:
    """줄을 받으면 정해 둔 줄을 돌려주는 서버. 답을 다 주면 exits 에 따라 끝난다."""

    def __init__(self, *replies, exits=False):
        self.replies, self.exits = replies, exits
        self.transcript = [{"dir": "recv", "line": '{"jsonrpc":"2.0","id":1,"result":{"old":true}}'}]
        self.returncode = None

    def alive(self):
        return self.returncode is None

    async def send_raw(self, line):
        self.transcript.append({"dir": "send", "line": line})
        self.transcript += [{"dir": "recv", "line": reply} for reply in self.replies]
        if self.exits:
            self.returncode = 3


async def http(bridge, body, method="POST"):
    transport = httpx.ASGITransport(app=bridge.app())
    async with httpx.AsyncClient(transport=transport, base_url="http://bridge") as client:
        return await client.request(method, "/mcp", content=body)


PING = '{"jsonrpc": "2.0", "id": 1, "method": "ping"}'


async def test_bridge_returns_only_the_answer_to_this_request():
    answer = '{"jsonrpc":"2.0", "id":1,  "error":{"code":-32601,"message":"없음"}}'
    session = FakeSession(
        "[]", '{"jsonrpc":"2.0","method":"notifications/message"}',
        '{"jsonrpc":"2.0","id":2,"result":{}}',
        '{"jsonrpc":"2.0","id":1,"method":"roots/list"}',  # 서버가 같은 번호로 보낸 요청
        answer, '{"jsonrpc":"2.0","id":1,"result":{}}')
    bridge = StdioBridge(session, timeout_s=1)
    got = await http(bridge, PING)
    assert (got.status_code, got.text, bridge.events) == (200, answer, [])
    assert got.headers["content-type"] == "application/json"


async def test_bridge_does_not_take_a_result_line_the_client_sent():
    """기록에는 보낸 줄도 남는다. 그 줄에 result 가 있어도 서버의 답이 아니다."""
    bridge = StdioBridge(FakeSession(), timeout_s=0.05)
    await http(bridge, '{"jsonrpc": "2.0", "id": 1, "method": "ping", "result": {}}')
    assert [e["kind"] for e in bridge.events] == ["no_response"]


async def test_bridge_reports_a_server_that_exits_during_the_request():
    bridge = StdioBridge(FakeSession(exits=True), timeout_s=5)
    got = (await http(bridge, PING)).json()
    assert got["error"]["data"] == {"bridge": "server_exited"} and "exit 3" in got["error"]["message"]
    assert bridge.events == [{"id": 1, "kind": "server_exited", "returncode": 3}]


@pytest.mark.parametrize("body", [
    '{"jsonrpc": "2.0", "method": "notifications/initialized"}',
    '{"jsonrpc": "2.0", "id": 1, "result": {}}',  # 서버가 보낸 요청에 클라이언트가 답한 것
])
async def test_bridge_passes_messages_without_an_answer(body):
    session = FakeSession()
    got = await http(StdioBridge(session, timeout_s=1), body)
    assert (got.status_code, got.text) == (202, "")
    assert [row["line"] for row in session.transcript if row["dir"] == "send"] == [body]


@pytest.mark.parametrize(("method", "body", "status", "code"), [
    ("GET", "", 405, None), ("DELETE", "", 405, None),
    ("POST", "{", 400, -32700), ("POST", f"[{PING}]", 400, -32600),
])
async def test_bridge_refuses_what_it_does_not_support(method, body, status, code):
    session = FakeSession()
    got = await http(StdioBridge(session), body, method)
    assert got.status_code == status and len(session.transcript) == 1
    assert (got.json()["error"]["code"] if got.text else None) == code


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


def ok(result) -> Reply:
    return Reply("result", {"jsonrpc": "2.0", "id": 1, "result": result})


TEXT = {"content": [{"type": "text", "text": "확인"}]}
ERROR = Reply("error", {"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "없음"}})
INIT = {"protocolVersion": "2025-11-25", "capabilities": {}, "serverInfo": {"name": "a", "version": "1"}}
SEARCH = {"name": "search", "annotations": {"readOnlyHint": True},
          "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}, "a": {"type": "integer"}},
                          "required": ["q"]},
          "outputSchema": {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}}
LIST = {"name": "list", "inputSchema": {"type": "object", "properties": {}}}


class ScriptedSession:
    """답을 정해 둔 서버. replies 는 메서드나 툴 이름마다 답(여럿이면 차례로, 마지막 것을 되풀이)."""

    def __init__(self, replies=None, *, init=None, dies_after=(), closes_after=()):
        self.replies = {"tools/list": ok({"tools": [SEARCH, LIST]}), "ping": ok({}), "kmcpqa/unknown_method": ERROR,
                        "kmcpqa_no_such_tool": ERROR, "search": ok(TEXT), "list": ok(TEXT)} | (replies or {})
        self.init, self.dies_after, self.closes_after = init or ok(INIT), dies_after, closes_after
        self.sent, self.dumped, self.stderr, self.returncode, self.open = [], [], [], None, True

    def alive(self):
        return self.returncode is None

    def readable(self):
        return self.alive() and self.open

    def _after(self, what):
        self.stderr.append(f"after {what}")
        if what in self.dies_after:
            self.returncode = 1
        if what in self.closes_after:
            self.open = False

    async def initialize(self, timeout_s):
        self._after("initialize")
        return self.init

    async def request(self, method, params, timeout_s):
        assert self.alive()
        what = params["name"] if method == "tools/call" else method
        self.sent.append((what, params["arguments"] if method == "tools/call" else params))
        self._after(what)
        reply = self.replies[what]
        if isinstance(reply, list):
            reply = reply.pop(0) if len(reply) > 1 else reply[0]
        return reply

    async def close(self):
        self.returncode = -15 if self.returncode is None else self.returncode

    def dump(self, path):
        assert not self.alive()  # 닫은 뒤에 적어야 마지막 줄까지 남는다
        self.dumped.append(path.name)


async def run_scripted(*sessions, **cfg):
    waiting = iter(sessions)

    async def open_session():
        return next(waiting)

    res = await _full_probe(open_session, ProbeConfig(idle_s=0, pause_s=0, **cfg), Path("d"))
    assert next(waiting, None) is None  # 띄우기로 한 만큼만 띄운다
    return res


async def test_every_page_and_tool_is_probed_with_its_own_inputs():
    pages = [ok({"tools": [SEARCH, {"title": "이름 없음"}, {"name": 3}, "x"], "nextCursor": "2"}),
             ok({"tools": [LIST]})]
    s = ScriptedSession({"tools/list": pages})
    res = await run_scripted(s)
    assert s.sent[:2] == [("tools/list", {}), ("tools/list", {"cursor": "2"})]
    assert (res["tools_list"]["count"], res["tools_list"]["pages"], res["restarts"]) == (2, 2, 0)
    assert res["tools_list"]["spec_violations"] and res["idle_alive"] and "idle_exit" not in res
    assert res["initialize"]["serverInfo"] == INIT["serverInfo"] and res["initialize"]["spec_violations"] == []
    assert (res["ping"], res["unknown_method"]["error_code"]) == ({"outcome": "result", "spec_violations": []}, -32601)
    search, listed = res["tools"]
    assert (search["required"], search["properties"]) == (["q"], ["a", "q"])
    assert search["annotations"] == SEARCH["annotations"]
    assert (listed["required"], listed["properties"], listed["annotations"]) == ([], [], None)
    assert list(search["probes"]) == ["missing_required", "wrong_type", "valid"] and list(listed["probes"]) == ["valid"]
    assert [args for what, args in s.sent if what == "search"] == [c["args"] for c in search["probes"].values()]
    assert search["probes"]["missing_required"]["args"] == {} and not isinstance(
        search["probes"]["wrong_type"]["args"]["q"], str)
    assert search["output_schema"] and search["output_schema_problems"] == []
    assert not listed["output_schema"] and "output_schema_problems" not in listed
    assert search["probes"]["valid"]["stderr_delta"] == ["after search"]
    assert s.dumped == ["d"]


@pytest.mark.parametrize(("result", "mismatch"), [
    (TEXT, ["structuredContent missing"]),
    (TEXT | {"structuredContent": {"n": 1}}, []),
    (TEXT | {"structuredContent": {}}, 1),
    (TEXT | {"isError": True}, None),
    ("x", None),
])
async def test_output_schema_is_checked_on_a_successful_valid_call(result, mismatch):
    res = await run_scripted(ScriptedSession({"search": ok(result), "list": ok(TEXT)}))
    search, listed = res["tools"]
    got = search["probes"]["valid"].get("output_mismatch")
    assert (len(got) if isinstance(mismatch, int) else got) == mismatch
    assert "output_mismatch" not in search["probes"]["missing_required"]
    assert "output_mismatch" not in listed["probes"]["valid"]


async def test_probe_stops_when_initialize_fails():
    s = ScriptedSession(init=Reply("timeout"))
    res = await run_scripted(s)
    assert res == {"restarts": 0, "initialize": {
        "outcome": "timeout", "elapsed_ms": 0.0, "stderr_tail": ["after initialize"], "returncode": -15}}
    assert s.sent == [] and s.dumped == ["d"]


async def test_probe_records_an_initialize_result_that_is_not_an_object():
    res = await run_scripted(ScriptedSession(init=ok([])))
    assert res["initialize"]["spec_violations"] and res["initialize"]["serverInfo"] is None


async def test_server_that_exits_while_idle_is_started_again():
    first, second = ScriptedSession(dies_after=["initialize"]), ScriptedSession()
    res = await run_scripted(first, second)
    assert not res["idle_alive"] and res["restarts"] == 1
    assert res["idle_exit"] == {"returncode": 1, "stderr_tail": ["after initialize"]}
    assert first.sent == [] and first.dumped == ["session_idle"] and len(res["tools"]) == 2


@pytest.mark.parametrize(("reply", "expected"), [
    (ERROR, (0, 1, ["error"])),
    (ok({"tools": [], "nextCursor": "again"}), (0, 51, [])),  # 끝나지 않는 쪽 넘김
])
async def test_tools_list_that_never_finishes(reply, expected):
    res = await run_scripted(ScriptedSession({"tools/list": reply}))
    listed = res["tools_list"]
    assert (listed["count"], listed["pages"], listed["spec_violations"]) == expected and res["tools"] == []


@pytest.mark.parametrize("listed", [[], {"tools": "x"}])
async def test_tools_list_of_the_wrong_shape(listed):
    res = await run_scripted(ScriptedSession({"tools/list": ok(listed)}))
    assert res["tools_list"]["spec_violations"] and res["tools"] == []


async def test_silence_with_a_working_ping_does_not_restart_the_server():
    s = ScriptedSession({"kmcpqa/unknown_method": Reply("timeout")})
    res = await run_scripted(s)
    um = res["unknown_method"]
    assert um["outcome"] == "timeout" and um["alive_after"] and um["responsive_after"] and "restarted" not in um
    assert um["error_code"] is None and res["ping"]["spec_violations"] == []
    assert [what for what, _ in s.sent][:4] == ["tools/list", "ping", "kmcpqa/unknown_method", "ping"]


@pytest.mark.parametrize("broken", [
    {"dies_after": ["kmcpqa/unknown_method"], "replies": {"kmcpqa/unknown_method": Reply("closed")}},
    {"closes_after": ["kmcpqa/unknown_method"]},
    {"replies": {"kmcpqa/unknown_method": Reply("timeout"), "ping": [ok({}), Reply("timeout")]}},
])
async def test_server_that_stops_answering_is_replaced_before_the_next_request(broken):
    first, second = ScriptedSession(**broken), ScriptedSession()
    res = await run_scripted(first, second)
    um = res["unknown_method"]
    assert um["restarted"] and not um["responsive_after"] and res["restarts"] == 1
    assert um["alive_after"] == ("dies_after" not in broken)
    assert first.dumped == ["session0"] and second.sent[0][0] == "kmcpqa_no_such_tool"
    assert "restarted" not in res["unknown_tool"]


async def test_unreadable_server_is_replaced_before_the_request():
    first, second = ScriptedSession(closes_after=["ping"]), ScriptedSession()
    res = await run_scripted(first, second)
    assert res["restarts"] == 1 and "restarted" not in res["unknown_method"]
    assert second.sent[0][0] == "kmcpqa/unknown_method"


@pytest.mark.parametrize(("reply", "wrong"), [
    (Reply("timeout"), False), (Reply("result", {"jsonrpc": "1.0", "id": 1, "result": {}}), True),
])
async def test_ping_answer_is_checked_against_the_schema(reply, wrong):
    res = await run_scripted(ScriptedSession({"ping": reply}))
    assert (res["ping"]["outcome"], bool(res["ping"]["spec_violations"])) == (reply.kind, wrong)


@pytest.mark.parametrize(("schema", "dialect", "valid"), [
    ("x", None, None),
    ({"$schema": "http://json-schema.org/draft-07/schema#", "type": "object", "required": ["q"],
      "properties": {"q": {"type": "integer", "minimum": "x"}}}, "http://json-schema.org/draft-07/schema#",
     {"outcome": "unsynthesizable"}),
])
async def test_tool_whose_schema_gives_no_valid_input(schema, dialect, valid):
    tools = ok({"tools": [{"name": "search", "inputSchema": schema}]})
    (tool,) = (await run_scripted(ScriptedSession({"tools/list": tools})))["tools"]
    assert tool["input_dialect"] == dialect and tool["input_schema_problems"]
    assert tool["probes"].get("valid") == valid and bool(tool["probes"]) == (valid is not None)


async def test_max_tools_limits_the_tools():
    res = await run_scripted(ScriptedSession(), max_tools=1)
    assert res["tools_list"]["count"] == 2 and [t["name"] for t in res["tools"]] == ["search"]


def test_classify_call_keeps_the_evidence():
    out = classify_call(ok({"content": [
        {"type": "text", "text": "Traceback (most recent call last)"}, "x", {"type": "text", "text": 3},
        {"type": "text", "text": "끝"}], "structuredContent": {}}))
    assert out["text_excerpt"] == "Traceback (most recent call last)\n끝"
    assert out["traceback"] and out["has_structured"] and out["spec_violations"]
    assert (out["outcome"], out["auth_marker"]) == ("ok", None)
    plain = classify_call(ok(TEXT))
    assert (plain["traceback"], plain["has_structured"], plain["error_marker"], plain["spec_violations"]) == (
        False, False, None, [])
    assert classify_call(ok(TEXT | {"isError": True}))["outcome"] == "tool_error"
    odd = classify_call(ok("structuredContent"))
    assert (odd["outcome"], odd["has_structured"], odd["text_excerpt"]) == ("ok", False, "")
    error = classify_call(ERROR)
    assert (error["error_code"], error["error_message"], error["auth_marker"]) == (-32601, "없음", None)
    unauthorized = Reply("error", {"error": {"code": 1, "message": "401 Unauthorized"}})
    assert classify_call(unauthorized)["auth_marker"]
    assert set(classify_call(Reply("timeout"))) == {"outcome", "elapsed_ms"}
    assert text_of(None) == text_of({"content": "x"}) == ""
