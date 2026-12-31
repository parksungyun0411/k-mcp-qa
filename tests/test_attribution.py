"""출처 가리기(서버 코드 / SDK 기본 동작)와 분류 규칙. 합성 소스 트리를 만들어 확인한다."""

from pathlib import Path

import pytest

from kmcpqa.attribution import (
    dynamic_values,
    find,
    from_stderr,
    from_text,
    literal_fragments,
    template_pattern,
)
from kmcpqa.defects import findings, group_causes


def make_tree(root: Path) -> Path:
    (root / "src").mkdir(parents=True)
    (root / "src" / "registry.ts").write_text(
        "// Unknown tool: comment lines are ignored\n"
        "return { content: [{ type: 'text', text: `Unknown tool: ${name}` }], isError: true }\n")
    (root / "src" / "client.ts").write_text("throw new Error(`DART ${path} → 비-ZIP 응답 (${n}B)`);\n")
    sdk = root / "node_modules" / "@modelcontextprotocol" / "sdk" / "dist" / "esm" / "server"
    sdk.mkdir(parents=True)
    (sdk / "mcp.js").write_text("x\nthrow new McpError(ErrorCode.InvalidParams, `Tool ${request.params.name} "
                                "not found`);\n")
    py = root / ".venv" / "lib" / "python3.12" / "site-packages" / "mcp" / "shared"
    py.mkdir(parents=True)
    (py / "session.py").write_text("code=INVALID_PARAMS,\nmessage=\"Invalid request parameters\",\n")
    return root


def test_server_code_wins_and_comments_are_skipped(tmp_path):
    root = make_tree(tmp_path)
    a = from_text("Unknown tool: kmcpqa_no_such_tool", ["kmcpqa_no_such_tool"], root)
    assert a["origin"] == "server" and a["where"] == ["src/registry.ts:2"]


def test_sdk_template_is_found(tmp_path):
    root = make_tree(tmp_path)
    a = from_text("MCP error -32602: Tool kmcpqa_no_such_tool not found", ["kmcpqa_no_such_tool"], root)
    assert a["origin"] == "sdk"
    assert a["where"] == ["node_modules/@modelcontextprotocol/sdk/dist/esm/server/mcp.js:2"]
    b = from_text("Invalid request parameters", [], root)
    assert b["origin"] == "sdk" and b["where"][0].endswith("mcp/shared/session.py:2")


def test_message_fragment_with_dynamic_parts(tmp_path):
    root = make_tree(tmp_path)
    a = from_text("DART corpCode.xml → 비-ZIP 응답 (150B): <?xml", [], root)
    assert a["origin"] == "server" and a["where"] == ["src/client.ts:1"]


def test_unknown_when_not_found(tmp_path):
    root = make_tree(tmp_path)
    a = from_text("completely different words here", [], root)
    assert (a["origin"], a["where"]) == ("unknown", []) and "completely" in a["pattern"]


def test_stderr_frames_in_sdk(tmp_path):
    root = make_tree(tmp_path)
    lines = [f'  File "{root}/.venv/lib/python3.12/site-packages/mcp/shared/session.py", line 307, '
             "in _receive_loop", "pydantic_core.ValidationError: 1 validation error"]
    a = from_stderr(lines, root)
    assert a["origin"] == "sdk" and a["where"] == [".venv/lib/python3.12/site-packages/mcp/shared/session.py:307"]
    js = [f"    at DartClient.getZip (file://{root}/build/lib/dart-client.js:49:15)"]
    assert from_stderr(js, root)["origin"] == "server"


def test_only_source_files_are_searched_and_locations_are_capped(tmp_path):
    root = make_tree(tmp_path)
    (root / "README.md").write_text("registration required\n")
    assert from_text("registration required", [], root)["origin"] == "unknown"
    (root / "src" / "many.py").write_text("raise ValueError('registration required')\n" * 5)
    assert from_text("registration required", [], root)["where"] == [f"src/many.py:{n}" for n in (1, 2, 3)]
    assert find(root, "registration required") == ["src/many.py:1", "src/many.py:2"]
    assert find(root, "INVALID_PARAMS") == []
    assert find(root, "INVALID_PARAMS", "sdk") == [".venv/lib/python3.12/site-packages/mcp/shared/session.py:1"]


def test_missing_or_odd_source_trees_give_unknown(tmp_path):
    assert from_text("registration required", [], tmp_path / "none")["origin"] == "unknown"
    (tmp_path / ".venv/lib/python3.12/site-packages").mkdir(parents=True)
    (tmp_path / ".venv/lib/python3.12/site-packages/mcp").write_text("폴더가 아닌 파일")
    assert from_text("registration required", [], tmp_path)["origin"] == "unknown"
    assert from_text("", [], tmp_path) == {"origin": "unknown", "where": [], "pattern": None}


def test_short_literals_are_not_searched():
    """짧은 문구는 관계없는 줄과 우연히 맞는다."""
    assert template_pattern("", []) is None and template_pattern("  \n", []) is None
    assert template_pattern("seven77", ["77"]) is None and template_pattern("sevenab", []) is None
    assert template_pattern("eightabc", ["", "zz"]).fullmatch("eightabc")
    assert literal_fragments("ninechars", []) == [] and literal_fragments("tencharsab", []) == ["tencharsab"]
    assert literal_fragments("다섯글자임", []) == [] and literal_fragments("여섯글자이다", []) == ["여섯글자이다"]
    assert literal_fragments("", []) == []


def test_fragments_come_from_the_error_fields_without_input_values():
    text = '{"error": "first message here", "message": {"ko": "둘째 문구입니다", "n": 3}, "data": "not an error field"}'
    assert set(literal_fragments(text, [])) >= {"first message here", "둘째 문구입니다"}
    assert not any("field" in f for f in literal_fragments(text, []))
    assert literal_fragments('["not an object"]', []) == []
    assert literal_fragments("company Samsung-Electronics missing", ["", "Samsung-Electronics"]) == []


def test_fragments_are_tried_from_the_longest_and_only_once():
    assert literal_fragments("alpha bravo delta gamma omega", []) == [
        "alpha bravo delta gamma", "bravo delta gamma omega",
        "alpha bravo delta", "bravo delta gamma", "delta gamma omega",
        "alpha bravo", "bravo delta", "delta gamma", "gamma omega"]
    assert literal_fragments("registration <x> registration", [""]) == ["registration"]
    assert len(literal_fragments(" ".join(f"word{c}" for c in "abcdefghij"), [])) == 15


def test_input_values_are_strings_and_numbers_only():
    args = {"q": "abc", "n": 3, "x": 1.5, "flag": True, "items": ["a"], "none": None}
    assert dynamic_values(args, ["tool"]) == ["tool", "abc", "3", "1.5"]
    assert dynamic_values(["abc"], [7]) == ["7"]


def _frames(root: Path, *paths: str) -> list[str]:
    return [f'  File "{p if p.startswith("/") else root / p}", line {n}, in f' for n, p in enumerate(paths, 1)]


def test_stack_locations_are_the_innermost_server_and_sdk_frames(tmp_path):
    root, site = make_tree(tmp_path), ".venv/lib/python3.12/site-packages"
    # 서버도 SDK 도 아닌 프레임(표준 라이브러리, 다른 의존성, 폴더 밖)은 출처를 정하지 않는다
    other = _frames(root, "/usr/lib/python3.12/asyncio.py", f"{site}/anyio/a.py", "node_modules/zod/z.js")
    assert from_stderr(other, root) == {"origin": "unknown", "where": [], "frames": 3}
    assert from_stderr(["bye"], root) == {"origin": "unknown", "where": [], "frames": 0}
    a = from_stderr(_frames(root, "a.py", "b.py", f"{site}/mcp/s.py", "c.py", "/usr/lib/x.py"), root)
    assert (a["origin"], a["where"]) == ("server", ["c.py:4", f"{site}/mcp/s.py:3", "b.py:2"])
    b = from_stderr(_frames(root, "a.py", f"{site}/fastmcp/s.py"), root)
    assert (b["origin"], b["where"]) == ("sdk", [f"{site}/fastmcp/s.py:2", "a.py:1"])
    assert from_stderr(_frames(root, "a.py") * 2, root)["where"] == ["a.py:1"]
    outside = "/opt/site-packages/mcp/s.py"
    assert from_stderr(_frames(root, outside), root)["where"] == [f"{outside}:1"]


@pytest.mark.parametrize("in_stack, given", [("/private/tmp/s", "/tmp/s"), ("/tmp/s", "/private/tmp/s")])
def test_macos_private_prefix_does_not_hide_the_server(in_stack, given):
    a = from_stderr([f'File "{in_stack}/a.py", line 1'], Path(given))
    assert (a["origin"], a["where"]) == ("server", ["a.py:1"])


def _record(tools: list[dict], **probe) -> dict:
    base = {"initialize": {"outcome": "result", "spec_violations": []}, "tools_list": {"count": len(tools)},
            "unknown_method": {"outcome": "error", "error_code": -32601, "responsive_after": True},
            "unknown_tool": {"outcome": "error", "error_code": -32602, "responsive_after": True},
            "idle_alive": True, "tools": tools}
    return {"install": {"ok": True}, "probe": base | probe}


def test_empty_properties_runtime_requirement_is_s4_not_r3():
    tool = {"name": "get_indicator", "required": [], "properties": [],
            "probes": {"valid": {"outcome": "tool_error", "text_excerpt": "Required at indicatorId",
                                 "args": {}, "responsive_after": True}}}
    codes = [f["code"] for f in findings(_record([tool]))]
    assert codes == ["S4"]


def test_parse_error_on_synthesized_input_is_e3_not_e1():
    tool = {"name": "batch", "required": ["items"], "properties": ["items"],
            "probes": {"valid": {"outcome": "ok", "text_excerpt": '{"error": "JSON 파싱 오류"}',
                                 "error_marker": "오류", "auth_marker": None, "args": {"items": "test"},
                                 "responsive_after": True}}}
    assert [f["code"] for f in findings(_record([tool]))] == ["E3"]


def test_same_message_on_many_tools_is_one_cause():
    msg = "DART corpCode.xml → 비-ZIP 응답 (150B)"
    tools = [{"name": f"t{i}", "required": ["q"], "properties": ["q"],
              "probes": {"missing_required": {"outcome": "error", "error_code": -32603, "error_message": msg,
                                              "args": {}, "responsive_after": True},
                         "valid": {"outcome": "error", "error_code": -32603, "error_message": msg,
                                   "args": {"q": f"x{i}"}, "responsive_after": True}}} for i in range(22)]
    fs = findings(_record(tools))
    assert len(fs) == 44
    groups = group_causes(fs)
    assert len(groups) == 1 and groups[0]["count"] == 44
