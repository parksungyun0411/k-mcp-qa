"""판정 조건마다 걸리는 입력과 걸리지 않는 입력을 하나씩 둔다. 결과 JSON 과 서버 소스 트리는 합성이다."""

import pytest

from kmcpqa.defects import TAXONOMY, WITHOUT_KEY, cause_key, findings, group_causes

GOOD_REPLY = {"outcome": "error", "error_code": -32601, "error_message": "x", "responsive_after": True}


def record(tool: dict | None = None, *, start: dict | None = None, **probe) -> dict:
    base = {"initialize": {"outcome": "result", "spec_violations": []}, "tools_list": {}, "ping": {},
            "unknown_method": GOOD_REPLY, "unknown_tool": GOOD_REPLY, "idle_alive": True,
            "tools": [{"name": "t", "required": ["q"], "properties": ["q"], "probes": {}} | tool] if tool else []}
    return {"install": {"ok": True}, "start_without_key": start or {}, "probe": base | probe}


def call(label: str, outcome: str, text: str = "", **more) -> dict:
    """툴 하나를 label 입력으로 한 번 부른 결과."""
    field = "error_message" if outcome == "error" else "text_excerpt"
    return {"probes": {label: {"outcome": outcome, field: text, "args": {"q": "v"}, "responsive_after": True} | more}}


def codes(rec: dict, root=None) -> list[str]:
    return [f["code"] for f in findings(rec, root)]


DEAD = {"responsive_after": False}


@pytest.mark.parametrize("rec, expected", [
    (record(), []),
    ({}, []),
    ({"install": {"ok": True}}, []),
    ({"install": {"ok": True}, "probe": {"unknown_method": GOOD_REPLY}}, []),
    ({"install": {"ok": False, "steps": [{"argv": ["a"], "returncode": 0}, {"argv": ["b"], "returncode": 1}]}}, ["I1"]),
    (record(initialize={"outcome": "timeout"}), ["I2"]),
    (record(idle_alive=False), ["I3"]),
    (record(stdout_noise={"count": 1, "sample": ["x"]}), ["P1"]),
    (record(start={"stdout_noise": {"count": 1, "sample": ["x"]}}), ["P1"]),
    (record(malformed_messages={"count": 1, "sample": [{"reason": "r", "line": "l"}]}), ["P2"]),
    *[(record(**{where: {"outcome": "result", "spec_violations": ["v"]}}), ["P2"])
      for where in ("initialize", "tools_list", "ping")],
    # 알 수 없는 메서드: -32601 오류만 맞는 응답이다
    (record(unknown_method={}), []),
    (record(unknown_method=GOOD_REPLY | {"error_code": -32602}), ["P3"]),
    (record(unknown_method=GOOD_REPLY | {"outcome": "ok"}), ["P3"]),
    (record(unknown_method=GOOD_REPLY | DEAD), ["P6"]),
    (record(unknown_method=GOOD_REPLY | {"alive_after": False}), []),  # ping 응답이 프로세스 상태보다 우선한다
    (record(unknown_method={"outcome": "error", "error_code": -32601, "alive_after": False}), ["P6"]),
    # 시작 직후 스스로 종료하는 서버의 종료는 요청 탓으로 세지 않는다
    (record(idle_alive=False, unknown_method=GOOD_REPLY | DEAD, unknown_tool=GOOD_REPLY | DEAD), ["I3"]),
    (record(call("valid", "closed", **DEAD), idle_alive=False), ["I3"]),
    (record(unknown_tool={"outcome": "tool_error", "text_excerpt": "x"}), ["P4"]),
    (record(unknown_tool={"outcome": "ok", "text_excerpt": "x"}), ["P4"]),
    (record(unknown_tool=GOOD_REPLY | DEAD), ["P6"]),
    (record({"input_schema_problems": ["metaschema: x"]}), ["S1"]),
    (record({"input_schema_problems": ["required not in properties: ['a']"]}), ["S2"]),
    (record({"output_schema_problems": ["metaschema: x"]}), ["S1"]),
    (record({"output_schema_problems": ["required not in properties: ['a']"]}), ["S2"]),
    (record(call("valid", "timeout")), ["P5"]),
    (record(call("valid", "closed", **DEAD)), ["P6"]),
    (record(call("valid", "ok", spec_violations=["v"])), ["P2"]),
    (record(call("valid", "tool_error", spec_violations=["v"])), []),
    (record(call("valid", "ok", output_mismatch=["structuredContent missing"])), ["S3"]),
    (record(call("valid", "error", error_code=-32603)), ["E2"]),
    (record(call("valid", "error", error_code=-32602)), []),
    (record(call("valid", "tool_error", traceback=True)), ["H1"]),
    # 필수 인자를 뺀 입력과 타입이 다른 입력
    (record(call("missing_required", "ok")), ["R1"]),
    (record(call("wrong_type", "ok")), ["R2"]),
    (record(call("missing_required", "ok", error_marker="오류")), ["E3"]),
    (record(call("missing_required", "tool_error", error_marker="오류")), []),
    # 스키마를 만족하는 입력
    (record(call("valid", "ok", "값")), []),
    (record(call("valid", "ok", "등록되지 않은 인증키", auth_marker="인증키")), ["E1"]),
    (record(call("valid", "ok", "HTTP error 500", error_marker="error")), ["E1"]),
    (record(call("valid", "ok", "JSON 파싱 오류", error_marker="오류")), ["E3"]),
    (record(call("valid", "ok", "JSON 파싱 오류: 인증키", error_marker="오류", auth_marker="인증키")), ["E1"]),
    # E1 과 E3 의 경계. 커밋된 기록에 있는 응답이다
    (record(call("valid", "ok", '{"error": "validation_error", "message": "Invalid stat_kind. Expected one of: a, b"}',
                 error_marker="error")), ["E3"]),
    (record(call("valid", "ok", "ERROR: 3 validation errors for Schema", error_marker="ERROR")), ["E3"]),
    (record(call("valid", "ok", '{"error": "network_error"}', error_marker="error")), ["E1"]),
    (record(call("valid", "ok", "FileNotFoundError: 'test'", error_marker="Traceback", traceback=True)), ["H1", "E1"]),
    # E2 는 JSON-RPC 오류, E1 은 결과. 같은 문구라도 갈린다
    (record(call("valid", "error", "등록되지 않은 인증키", error_code=-32603, auth_marker="인증키")), ["E2"]),
    (record(call("wrong_type", "error", "등록되지 않은 인증키", error_code=-32603, auth_marker="인증키")), ["E2"]),
    (record(call("valid", "tool_error", "등록되지 않은 인증키", error_marker="오류", auth_marker="인증키")), []),
    (record(call("valid", "tool_error", "q 는 필수입니다")), ["R3"]),
    (record(call("valid", "tool_error", "q 는 필수입니다") | {"properties": []}), ["S4"]),
    (record(call("valid", "tool_error", "인증키는 필수입니다", auth_marker="인증키")), []),
    (record(call("valid", "tool_error", "서버 점검 중")), []),
    # 인자 조건 거부(R3·S4)와 다른 실패의 경계. 커밋된 기록에 있는 응답이다
    (record(call("valid", "tool_error", "task=full_research에는 query가 필요합니다.")), ["R3"]),
    (record(call("valid", "tool_error", "Input validation error: Invalid enum value. Expected 'A', received 'test'")),
     ["R3"]),
    (record(call("valid", "tool_error", "Input validation error: 지역 또는 업종 조회 조건이 필요합니다.")
            | {"properties": []}), ["S4"]),
    (record(call("valid", "tool_error", "도구를 찾을 수 없습니다: 20250131")), []),
    (record(call("valid", "tool_error", "법제처 서버 오류 (500)", error_marker="오류")), []),
    (record(call("valid", "tool_error", "로그인이 필요합니다.")), []),
    (record(call("valid", "error", "q 는 필수입니다")), []),
])
def test_each_rule_fires_only_on_its_own_condition(rec, expected):
    assert codes(rec) == expected


def test_every_code_has_a_case():
    cases = test_each_rule_fires_only_on_its_own_condition.pytestmark[0].args[1]
    assert {code for _, expected in cases for code in expected} == set(TAXONOMY)


def test_failed_install_quotes_the_failed_step():
    steps = [{"argv": ["git"], "returncode": 0}, {"argv": ["npm", "ci"], "returncode": 7}]
    assert findings({"install": {"ok": False, "steps": steps}})[0]["evidence"] == "step ['npm', 'ci'] exit 7"


def test_observation_made_without_the_key_says_so():
    noise = {"stdout_noise": {"count": 1, "sample": ["x"]}}
    with_key, without_key = findings(record(**noise))[0], findings(record(start=noise))[0]
    assert without_key["evidence"] == WITHOUT_KEY + with_key["evidence"]


def test_traceback_is_counted_once_per_tool():
    first, second = (call(label, "tool_error", traceback=True)["probes"] for label in ("wrong_type", "valid"))
    assert codes(record({"probes": first | second})) == ["H1"]


def test_exception_lines_are_quoted_from_stderr():
    def quoted(*stderr):
        (f,) = findings(record(unknown_method=GOOD_REPLY | DEAD | {"stderr_delta": list(stderr)}))
        return f["evidence"].split("stderr: ")[1]

    assert quoted("up", "RuntimeError: a", "KeyError: 'q'", "ValueError: b", "bye") == "KeyError: 'q' | ValueError: b"
    assert quoted("up", "listening", "bye") == "listening | bye"


def test_phrase_type_ignores_inputs_and_numbers_but_not_short_values():
    def key(evidence, **kw):
        return cause_key({"code": "E1", "origin": "server", "tool": "tool_a", "args": {"q": "abc", "s": "de"},
                          "evidence": evidence} | kw)

    assert key("valid: abc 를 찾지 못함 (code 12)") == key("wrong_type: xyz 를 찾지 못함 (code 7)", args={"q": "xyz"})
    assert key("tool_a 오류") == key("tool_b 오류", tool="tool_b")
    # 두 글자 값까지 지우면 다른 문구가 같은 유형이 된다
    assert key("model 오류") != key("mo<v>l 오류")
    assert key("가" * 160 + "나") == key("가" * 160 + "다") and key("가" * 159 + "나") != key("가" * 159 + "다")
    assert key("오류", code="E3") != key("오류") != key("오류", origin="sdk")
    a, b, other = ({"code": "E1", "origin": "server", "evidence": e, "tool": t, "where": [t]}
                   for e, t in (("오류 1", "x"), ("오류 2", "y"), ("실패", "x")))
    groups = group_causes([a, b, other])
    assert [(g["count"], g["tools"], g["where"]) for g in groups] == [(2, {"x", "y"}, ["x"]), (1, {"x"}, ["x"])]


@pytest.fixture
def tree(tmp_path):
    """서버 소스 한 벌과 설치된 SDK. 응답 문구가 어느 쪽에 있는지로 출처가 갈린다."""
    files = {
        "src/server.ts": 'server.setRequestHandler(CallToolRequestSchema, h);\nname: "t",\nthrow "server says no"\n',
        "pyproject.toml": 'dependencies = ["mcp>=1.0"]\n',
        "node_modules/@modelcontextprotocol/sdk/dist/esm/protocol.js":
            "code: ErrorCode.InternalError\nthrow 'sdk refused the input'\n",
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    return tmp_path


SDK = "node_modules/@modelcontextprotocol/sdk/dist/esm/protocol.js"


def origin(rec: dict, root) -> tuple:
    (f,) = findings(rec, root)
    return f["code"], f["origin"], f["where"]


def test_origin_is_unknown_without_the_sources(tree):
    rec = record(unknown_tool={"outcome": "ok", "text_excerpt": "server says no"})
    assert origin(rec, None) == ("P4", "unknown", [])
    assert origin(rec, tree) == ("P4", "server", ["src/server.ts:3"])


def test_exits_are_traced_by_the_stack_and_replies_by_their_text(tree):
    stack = [f"    at h (file://{tree}/{SDK}:2:7)", "Error: server says no"]
    for rec in (record(unknown_method=GOOD_REPLY | DEAD | {"stderr_delta": stack}),
                record(idle_alive=False, idle_exit={"returncode": 1, "stderr_tail": stack}),
                record(unknown_method={"outcome": "timeout", "stderr_delta": stack})):
        assert origin(rec, tree)[1:] == ("sdk", [f"{SDK}:2"])
    # 메시지가 있는 응답은 stderr 가 아니라 메시지로 가린다
    replied = GOOD_REPLY | {"error_code": -32602, "error_message": "server says no", "stderr_delta": stack}
    assert origin(record(unknown_method=replied), tree) == ("P3", "server", ["src/server.ts:3"])


def test_missing_initialize_points_at_the_dependency_and_the_stack(tree):
    init = {"outcome": "closed", "stderr_tail": [f"    at h (file://{tree}/{SDK}:2:7)"]}
    assert origin(record(initialize=init), tree) == ("I2", "server", ["pyproject.toml:1", f"{SDK}:2"])


def test_tool_replies_belong_to_the_server_even_without_a_location(tree):
    assert origin(record(call("valid", "ok", "어디에도 없는 문구", error_marker="x")), tree) == ("E1", "server", [])
    # 툴 핸들러가 만들지 않은 응답은 위치를 찾지 못하면 미확인으로 둔다
    lost = {"outcome": "tool_error", "text_excerpt": "어디에도 없는 문구"}
    assert origin(record(unknown_tool=lost), tree) == ("P4", "unknown", [])


def test_origin_is_looked_up_by_the_reply_not_by_the_quoted_evidence(tree):
    """근거에는 프로브 이름과 표시가 붙어 있어, 짧은 문구는 응답 원문으로 찾아야 소스 템플릿과 맞는다."""
    (tree / "src/server.ts").write_text('throw "bad key: no"\n')
    rec = record(call("valid", "ok", "bad key: no", auth_marker="key"))
    assert findings(rec)[0]["evidence"] != "bad key: no"
    assert origin(rec, tree) == ("E1", "server", ["src/server.ts:1"])


def test_empty_schema_points_at_the_declaration(tree):
    rec = record(call("valid", "tool_error", "sdk refused the input: required") | {"properties": []})
    assert origin(rec, tree) == ("S4", "server", ["src/server.ts:2", f"{SDK}:2"])


@pytest.mark.parametrize("missing", ["", "handler", "mapping"])
def test_internal_error_is_the_servers_only_with_its_own_handler(tree, missing):
    """저수준 핸들러가 던진 예외를 SDK 가 -32603 으로 바꾼 경우만 서버 코드로 센다."""
    if missing:
        path, word = {"handler": ("src/server.ts", "setRequestHandler"), "mapping": (SDK, "InternalError")}[missing]
        (tree / path).write_text((tree / path).read_text().replace(word, "x"))
    rec = record(call("valid", "error", "sdk refused the input", error_code=-32603))
    found = ("sdk", [f"{SDK}:2"]) if missing else ("server", [f"{SDK}:2", "src/server.ts:1", f"{SDK}:1"])
    assert origin(rec, tree)[1:] == found
