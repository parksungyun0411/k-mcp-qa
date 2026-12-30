"""stdio JSON-RPC 클라이언트. SDK 를 거치지 않고 줄 단위로 직접 읽고 쓴다.

SDK 클라이언트는 잘못된 메시지를 걸러 내거나 예외로 바꾸기 때문에, 서버가 실제로 무엇을
stdout 에 썼는지 남기려고 직접 구현했다. 모든 송수신 줄은 transcript 에 시각과 함께 남는다.
규격에 맞지 않는 메시지는 malformed 에 사유와 함께 적고 다음 줄을 계속 읽는다.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kmcpqa.specschema import spec_errors

PROTOCOL_VERSION = "2025-11-25"
CLIENT_INFO = {"name": "k-mcp-qa", "version": "0.1.0"}
MAX_LINE = 2**24  # 바이트. 이보다 긴 줄은 해석하지 않고 앞부분만 남긴다
KEPT_OF_LONG_LINE = 2000


class WireError(RuntimeError):
    """stdout 을 읽는 태스크가 이 프로그램 쪽 예외로 멈췄다. 서버의 동작(closed·timeout)으로 세지 않는다."""


async def _lines(stream: asyncio.StreamReader) -> AsyncIterator[tuple[str, int]]:
    """(줄, 원래 바이트 수). StreamReader.readline 은 한도를 넘는 줄에서 예외를 내므로 직접 나눈다."""
    buf, size = bytearray(), 0

    def line() -> str:
        kept = buf if size <= MAX_LINE else buf[:KEPT_OF_LONG_LINE]
        return kept.decode("utf-8", errors="replace")

    while chunk := await stream.read(2**16):
        for i, part in enumerate(chunk.split(b"\n")):
            if i:  # 앞 조각에서 줄이 끝났다
                yield line(), size
                buf, size = bytearray(), 0
            buf += part[:MAX_LINE - len(buf)]
            size += len(part)
    if size:
        yield line(), size


@dataclass
class Reply:
    """요청 하나의 결과. kind: result | error | timeout | closed(프로세스 종료 또는 stdout 닫힘)"""

    kind: str
    message: dict | None = None
    elapsed_ms: float = 0.0

    @property
    def result(self) -> Any:
        return (self.message or {}).get("result")

    @property
    def error(self) -> dict | None:
        error = (self.message or {}).get("error")
        return error if isinstance(error, dict) else None


@dataclass
class WireSession:
    argv: list[str]
    cwd: Path | None = None
    env: dict[str, str] | None = None
    transcript: list[dict] = field(default_factory=list)
    stdout_noise: list[str] = field(default_factory=list)
    stderr: list[str] = field(default_factory=list)
    server_messages: list[dict] = field(default_factory=list)  # 요청에 대한 응답이 아닌 메시지
    malformed: list[dict] = field(default_factory=list)  # 규격에 맞지 않는 메시지: reason, line(앞부분)
    read_error: str | None = None

    def __post_init__(self) -> None:
        self._proc: asyncio.subprocess.Process | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._next_id = 1
        self._tasks: list[asyncio.Task] = []
        self._t0 = time.perf_counter()

    def _log(self, direction: str, line: str, **extra) -> None:
        self.transcript.append({"t": round(time.perf_counter() - self._t0, 4), "dir": direction,
                                "line": line} | extra)

    async def start(self) -> None:
        self._proc = await asyncio.create_subprocess_exec(
            *self.argv, cwd=self.cwd, env=self.env, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        self._tasks = [asyncio.create_task(self._read_stdout()),
                       asyncio.create_task(self._read_stderr())]

    @property
    def returncode(self) -> int | None:
        return self._proc.returncode if self._proc else None

    def alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    def readable(self) -> bool:
        """프로세스가 살아 있어도 stdout 이 닫혔으면 응답을 받을 수 없다."""
        return self.alive() and not self._tasks[0].done()

    async def _read_stdout(self) -> None:
        assert self._proc and self._proc.stdout
        try:
            async for line, size in _lines(self._proc.stdout):
                if size > MAX_LINE:
                    self._log("recv", line, bytes=size)
                    self._malformed(f"한 줄이 {size} 바이트(한도 {MAX_LINE})", line)
                    continue
                self._log("recv", line)
                try:
                    self._receive(line)
                except RecursionError:
                    self._malformed("중첩이 너무 깊어 해석하지 못함", line)
        except Exception as e:
            self.read_error = f"{type(e).__name__}: {e}"
        finally:  # 더 읽을 수 없으므로 기다리는 요청을 제한 시간까지 붙잡아 두지 않는다
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_result(None)

    def _malformed(self, reason: str, line: str) -> None:
        self.malformed.append({"reason": reason, "line": line[:300]})

    def _receive(self, line: str) -> None:
        try:
            msg = json.loads(line)
        except ValueError:
            self.stdout_noise.append(line)
            return
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            self.stdout_noise.append(line)
            return
        mid, fut = msg.get("id"), None
        if "result" in msg or "error" in msg:
            shape = "JSONRPCErrorResponse" if "error" in msg else "JSONRPCResultResponse"
            if not spec_errors("RequestId", mid):  # 배열은 딕셔너리 키가 못 되고, true 는 1 과 같다고 나온다
                fut = self._pending.pop(mid, None)
        else:
            shape = "JSONRPCRequest" if "id" in msg else "JSONRPCNotification"
        if fut is None:
            self.server_messages.append(msg)
        elif not fut.done():
            fut.set_result(msg)
        if fut is not None and shape == "JSONRPCResultResponse":
            return  # result 의 형은 보낸 요청에 맞는 정의로 probe 가 검사한다
        if shape == "JSONRPCErrorResponse" and mid is None:
            msg = {k: v for k, v in msg.items() if k != "id"}  # JSON-RPC 2.0: 요청의 id 를 모르면 null
        for reason in spec_errors(shape, msg, limit=1):
            self._malformed(reason, line)

    async def _read_stderr(self) -> None:
        assert self._proc and self._proc.stderr
        async for line, _ in _lines(self._proc.stderr):
            self.stderr.append(line)

    async def send_raw(self, line: str) -> None:
        assert self._proc and self._proc.stdin
        self._log("send", line)
        try:
            # 짝 없는 서로게이트는 \udXXX 로 쓴다. JSON 문자열 안에서는 같은 값이다.
            self._proc.stdin.write((line + "\n").encode(errors="backslashreplace"))
            await self._proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass

    async def request(self, method: str, params: dict | None = None, timeout_s: float = 30.0) -> Reply:
        mid = self._next_id
        self._next_id += 1
        msg: dict = {"jsonrpc": "2.0", "id": mid, "method": method}
        if params is not None:
            msg["params"] = params
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[mid] = fut
        started = time.perf_counter()
        try:
            async with asyncio.timeout(timeout_s):
                if self.readable():
                    await self.send_raw(json.dumps(msg, ensure_ascii=False))
                    reply = await fut
                else:
                    reply = None
        except TimeoutError:
            return Reply("timeout", elapsed_ms=round((time.perf_counter() - started) * 1000, 1))
        finally:
            self._pending.pop(mid, None)
        if self.read_error:
            raise WireError(f"stdout 읽기가 중단됨: {self.read_error}")
        elapsed = round((time.perf_counter() - started) * 1000, 1)
        if reply is None:
            return Reply("closed", elapsed_ms=elapsed)
        return Reply("error" if "error" in reply else "result", reply, elapsed)

    async def notify(self, method: str, params: dict | None = None) -> None:
        msg: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        await self.send_raw(json.dumps(msg, ensure_ascii=False))

    async def initialize(self, timeout_s: float = 30.0) -> Reply:
        reply = await self.request("initialize", {
            "protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": CLIENT_INFO,
        }, timeout_s)
        if reply.kind == "result":
            await self.notify("notifications/initialized")
        return reply

    async def close(self, grace_s: float = 3.0) -> None:
        if self._proc is None:
            return
        if self._proc.stdin and not self._proc.stdin.is_closing():
            self._proc.stdin.close()
        try:
            await asyncio.wait_for(self._proc.wait(), grace_s)
        except TimeoutError:
            self._proc.terminate()
            try:
                await asyncio.wait_for(self._proc.wait(), grace_s)
            except TimeoutError:
                self._proc.kill()
                await self._proc.wait()
        _, running = await asyncio.wait(self._tasks, timeout=2)
        for t in running:
            t.cancel()

    def dump(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / "wire.jsonl").open("w", encoding="utf-8", errors="backslashreplace") as f:
            for row in self.transcript:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        (directory / "stderr.log").write_text("\n".join(self.stderr) + "\n", encoding="utf-8")
