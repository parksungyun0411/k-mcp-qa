"""서버가 규격에 맞지 않는 줄을 보내도 stdio 클라이언트가 계속 읽는지 본다."""

import asyncio
import json
import sys
import time

import pytest

from kmcpqa import wire
from kmcpqa.wire import WireError, WireSession

# 메서드가 bad 인 요청에는 argv[1] 을(요청 id 를 ID 자리에 넣어) 그대로 쓰고, 나머지 요청에는 빈 결과를 돌려준다.
SERVER = """
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    ok = json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {}})
    print(eval(sys.argv[1]).replace("ID", str(msg["id"])) if msg["method"] == "bad" else ok, flush=True)
"""


async def start(payload: str) -> WireSession:
    """payload 는 서버가 쓸 줄을 만드는 파이썬 식이다(긴 줄을 명령 인자로 넘기지 않으려고)."""
    session = WireSession([sys.executable, "-c", SERVER, payload])
    await session.start()
    return session


@pytest.mark.parametrize(("payload", "reason"), [
    ("""'{"jsonrpc": "2.0", "id": [ID], "result": {}}'""", "id: [1] is not of type"),
    ("""'{"jsonrpc": "2.0", "id": {"n": ID}, "result": {}}'""", "id: {'n': 1} is not of type"),
    ("""'{"jsonrpc": "2.0", "id": true, "result": {}}'""", "id: True is not of type"),  # True == 1
    ("""'{"jsonrpc": "2.0", "id": null, "result": {}}'""", "id: None is not of type"),
    ("""'{"jsonrpc": "2.0", "result": {}}'""", "'id' is a required property"),
    ("""'{"jsonrpc": "2.0", "method": 5}'""", "method: 5 is not of type"),
    ("""'{"jsonrpc": "2.0"}'""", "'method' is a required property"),
    ("""'{"jsonrpc": "2.0", "id": null, "method": "ping"}'""", "id: None is not of type"),
    ("""'{"jsonrpc": "2.0", "id": [ID], "error": {"code": 1, "message": "x"}}'""", "id: [1] is not of type"),
    ("""'{"jsonrpc": "2.0", "id": ID, "result": ' + '[' * 100000 + ']' * 100000 + '}'""", "중첩"),
])
async def test_malformed_message_is_recorded_and_reading_continues(payload, reason):
    session = await start(payload)
    assert (await session.request("bad", timeout_s=0.5)).kind == "timeout"
    assert (await session.request("ping", timeout_s=5)).kind == "result"
    await session.close()
    assert len(session.malformed) == 1 and reason in session.malformed[0]["reason"]
    assert session.malformed[0]["line"].startswith('{"jsonrpc": "2.0"')


async def test_result_of_wrong_type_is_left_to_the_caller():
    """result 의 형은 보낸 요청에 맞는 정의로 probe 가 검사한다."""
    session = await start("""'{"jsonrpc": "2.0", "id": ID, "result": 5}'""")
    reply = await session.request("bad", timeout_s=5)
    await session.close()
    assert (reply.kind, reply.result, session.malformed) == ("result", 5, [])


@pytest.mark.parametrize("line", [
    "5", '["2.0"]', '{"jsonrpc": "1.0", "id": ID, "result": {}}', '{"id": ID, "result": {}}'])
async def test_json_that_is_not_json_rpc_is_noise(line):
    session = await start(repr(line))
    assert (await session.request("bad", timeout_s=0.5)).kind == "timeout"
    assert (await session.request("ping", timeout_s=5)).kind == "result"
    await session.close()
    assert session.stdout_noise == [line.replace("ID", "1")] and session.malformed == []


async def test_line_of_exactly_the_limit_is_kept(monkeypatch):
    reply = '{"jsonrpc": "2.0", "id": 1, "result": {}}'
    monkeypatch.setattr(wire, "MAX_LINE", len(reply))
    monkeypatch.setattr(wire, "KEPT_OF_LONG_LINE", 4)
    stream = asyncio.StreamReader()
    stream.feed_data(f"{reply}\n{reply}x\nlast".encode())
    stream.feed_eof()
    assert [x async for x in wire._lines(stream)] == [
        (reply, len(reply)), (reply[:4], len(reply) + 1), ("last", 4)]
    session = await start("''")
    assert (await session.request("ping", timeout_s=5)).kind == "result"
    await session.close()


async def test_session_that_was_never_started():
    session = WireSession(["x"])
    assert (session.returncode, session.alive(), session.readable()) == (None, False, False)
    assert (await session.request("ping", timeout_s=1)).kind == "closed"
    await session.close()


async def test_exit_code_is_kept():
    session = WireSession([sys.executable, "-c", "raise SystemExit(3)"])
    await session.start()
    await session.close()
    assert (session.returncode, session.alive()) == (3, False)


async def test_reply_that_arrives_after_the_wait_ended_is_ignored():
    session = WireSession([sys.executable, "-c", "pass"])
    late = asyncio.get_running_loop().create_future()
    late.cancel()
    session._pending[1] = late
    session._receive('{"jsonrpc": "2.0", "id": 1, "result": {}}')
    session._pending[2] = late
    await session.start()
    await session.close()
    assert session._tasks[0].exception() is None


async def test_params_are_sent_only_when_given():
    session = await start("''")
    await session.request("a", timeout_s=5)
    await session.request("b", {"x": 1}, timeout_s=5)
    await session.notify("c")
    await session.notify("d", {"x": 1})
    await session.close()
    sent = [json.loads(row["line"]) for row in session.transcript if row["dir"] == "send"]
    assert [(m["method"], m.get("params", "없음")) for m in sent] == [
        ("a", "없음"), ("b", {"x": 1}), ("c", "없음"), ("d", {"x": 1})]


@pytest.mark.parametrize("answer, sent", [('"result": {}', 2), ('"error": {"code": 1, "message": "x"}', 1)])
async def test_initialized_is_sent_only_after_a_result(answer, sent):
    code = f"input(); print('{{\"jsonrpc\": \"2.0\", \"id\": 1, {answer}}}', flush=True); input()"
    session = WireSession([sys.executable, "-c", code])
    await session.start()
    reply = await session.initialize(timeout_s=5)
    await session.close()
    assert reply.error == ({"code": 1, "message": "x"} if sent == 1 else None)
    assert [row["dir"] for row in session.transcript].count("send") == sent


async def test_broken_json_is_noise_and_reading_continues():
    session = await start("""'{"jsonrpc": "2.0", "id": ID, "result":'""")
    assert (await session.request("bad", timeout_s=0.5)).kind == "timeout"
    assert (await session.request("ping", timeout_s=5)).kind == "result"
    await session.close()
    assert session.stdout_noise == ['{"jsonrpc": "2.0", "id": 1, "result":'] and session.malformed == []


async def test_error_of_wrong_type_still_answers_the_request():
    session = await start("""'{"jsonrpc": "2.0", "id": ID, "error": "boom"}'""")
    reply = await session.request("bad", timeout_s=5)
    await session.close()
    assert reply.kind == "error" and reply.error is None
    assert "error: 'boom' is not of type" in session.malformed[0]["reason"]


async def test_error_with_null_id_is_not_a_defect():
    """JSON-RPC 2.0 은 요청의 id 를 읽지 못했을 때 오류 응답의 id 를 null 로 두게 한다."""
    session = await start("""'{"jsonrpc": "2.0", "id": null, "error": {"code": -32700, "message": "x"}}'""")
    assert (await session.request("bad", timeout_s=0.5)).kind == "timeout"
    await session.close()
    assert session.malformed == [] and len(session.server_messages) == 1


@pytest.mark.parametrize("size", [5000, 300_000])  # 한 번에 읽는 양(64KiB)보다 짧은 줄과 긴 줄
async def test_oversized_line_is_cut_and_reading_continues(size, monkeypatch, tmp_path):
    monkeypatch.setattr(wire, "MAX_LINE", 4000)
    session = await start(f"'x' * {size}")
    assert (await session.request("bad", timeout_s=0.5)).kind == "timeout"
    assert (await session.request("ping", timeout_s=5)).kind == "result"
    await session.close()
    assert str(size) in session.malformed[0]["reason"] and len(session.malformed) == 1
    assert session.stdout_noise == []
    session.dump(tmp_path)
    row = json.loads((tmp_path / "wire.jsonl").read_text().splitlines()[1])
    assert row["bytes"] == size and row["line"] == "x" * len(row["line"]) and 0 < len(row["line"]) <= 4000


async def test_oversized_stderr_line_does_not_break_close(monkeypatch):
    monkeypatch.setattr(wire, "MAX_LINE", 4000)
    session = WireSession([sys.executable, "-c", "import sys; sys.stderr.write('e' * 300000 + '\\nlast\\n')"])
    await session.start()
    await session.close()
    assert len(session.stderr[0]) <= 4000 and session.stderr[1] == "last"


async def test_lines_are_split_across_reads_without_loss():
    """64KiB 경계에 걸친 줄과 빈 줄, 줄바꿈 없이 끝난 마지막 줄."""
    code = "import sys; sys.stdout.write('a' * 65535 + '\\n\\n' + 'b' * 70000 + '\\nend')"
    session = WireSession([sys.executable, "-c", code])
    await session.start()
    await session.close()
    assert [row["line"] for row in session.transcript] == ["a" * 65535, "", "b" * 70000, "end"]


async def test_reader_failure_ends_requests_at_once_and_close_is_safe(monkeypatch):
    """읽는 쪽이 예상 못 한 예외로 멈춘 경우. 서버가 종료한 것(closed)으로 기록하면 안 된다."""
    session = await start("'x'")

    def broken(line):
        raise KeyError("bug")

    monkeypatch.setattr(session, "_receive", broken)
    started = time.perf_counter()
    for _ in range(2):  # 기다리던 요청과 그 뒤에 보낸 요청
        with pytest.raises(WireError, match="bug"):
            await session.request("ping", timeout_s=30)
    await session.close()
    assert time.perf_counter() - started < 10


async def test_closed_stdout_ends_requests_at_once():
    code = "import os, sys, time; sys.stdin.readline(); os.close(1); time.sleep(60)"
    session = WireSession([sys.executable, "-c", code])
    await session.start()
    started = time.perf_counter()
    assert (await session.request("ping", timeout_s=30)).kind == "closed"
    assert session.alive()
    assert (await session.request("ping", timeout_s=30)).kind == "closed"
    assert time.perf_counter() - started < 10
    await session.close(grace_s=0.2)
    assert not session.alive()


async def test_server_that_never_reads_stdin_times_out():
    """파이프가 가득 차면 보내는 쪽이 멈춘다. 이때도 제한 시간이 지켜져야 한다."""
    session = WireSession([sys.executable, "-c", "import time; time.sleep(60)"])
    await session.start()
    started = time.perf_counter()
    assert (await session.request("ping", {"x": "y" * 2_000_000}, timeout_s=0.5)).kind == "timeout"
    assert time.perf_counter() - started < 10
    await session.close(grace_s=0.2)


async def test_lone_surrogate_survives_sending_and_dump(tmp_path):
    """이모지 중간에서 잘린 문자열은 짝 없는 서로게이트가 된다. 그대로는 UTF-8 로 쓸 수 없다."""
    session = await start("'x'")
    text = json.loads('"\\ud83d"')
    assert (await session.request("ping", {"name": text}, timeout_s=5)).kind == "result"
    await session.close()
    session.dump(tmp_path)
    sent = json.loads(json.loads((tmp_path / "wire.jsonl").read_text().splitlines()[0])["line"])
    assert sent["params"]["name"] == text
