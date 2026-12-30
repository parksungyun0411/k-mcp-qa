"""결과 JSON → 보고서.

    python -m kmcpqa.report

만드는 파일
- reports/RESULTS.md               서버별 요약, 출처별 관찰(서버 코드 / SDK 기본 동작 / 미확인), 실행 환경
- reports/findings/<id>.md         문구 유형별 관찰, 소스 위치, 재현 명령
- reports/upstream-drafts/<id>.md  서버 코드에서 나온 관찰만 담은 이슈 초안. 올리지 않는다(사용자 검토용)
"""

from __future__ import annotations

import argparse
import json
import shlex
import subprocess
from collections import Counter
from pathlib import Path

from kmcpqa.defects import (
    BASIS,
    JSONRPC_QUOTE,
    JSONRPC_URL,
    SCHEMA_TOOL_ERROR_QUOTE,
    SCHEMA_UNKNOWN_TOOL_QUOTE,
    SCHEMA_URL,
    SPEC_TOOLS_ERRORS_QUOTE,
    SPEC_TOOLS_ERRORS_URL,
    TAXONOMY,
    WITHOUT_KEY,
    findings,
    group_causes,
)
from kmcpqa.manifest import ServerSpec, load
from kmcpqa.sandbox import is_inside
from kmcpqa.specschema import SPEC_SOURCE

# 이슈 초안에 붙이는 규격 설명. 근거 키별로 하나
SPEC_NOTE = {
    "tool_error": f"MCP 2025-11-25 스키마({SCHEMA_URL})의 `CallToolResult.isError` 설명은 툴에서 난 오류를 "
                  "`isError` 를 true 로 한 결과 안에 알리도록 권고합니다(SHOULD). Tools › Error Handling "
                  f"({SPEC_TOOLS_ERRORS_URL}) 도 API 실패와 입력 검증 오류를 이 방식의 예로 듭니다. "
                  "필수(MUST)가 아니라 권고라서 의도된 동작일 수 있습니다.",
    "unknown_tool": f"MCP 2025-11-25 스키마({SCHEMA_URL})의 `CallToolResult.isError` 설명은 툴을 찾지 못한 오류를 "
                    "MCP 오류 응답으로 알려야 한다고 적습니다(소문자 should). Tools › Error Handling "
                    f"({SPEC_TOOLS_ERRORS_URL}) 도 알 수 없는 툴을 Protocol Errors 의 예로 듭니다. 필수(MUST)로 적힌 "
                    "요구는 아니라서 의도된 동작일 수 있습니다.",
}
ORIGIN_LABEL = {"server": "서버 코드", "sdk": "SDK 기본 동작(확인)", "unknown": "출처 미확인"}


def load_results(results_dir: Path) -> tuple[dict, dict[str, dict]]:
    meta = json.loads((results_dir / "_run.json").read_text()) if (results_dir / "_run.json").exists() else {}
    recs = {}
    for f in sorted(results_dir.glob("*.json")):
        if f.name.startswith("_"):
            continue
        r = json.loads(f.read_text(encoding="utf-8"))
        recs[r["id"]] = r
    return meta, recs


def commit_date(workdir: Path, server_id: str, sha: str) -> str:
    src = workdir / server_id / "src"
    if not (src / ".git").exists():
        return ""
    out = subprocess.run(["git", "-C", str(src), "log", "-1", "--format=%cs", sha], capture_output=True,
                         text=True)
    return out.stdout.strip()


def server_root(workdir: Path, spec: ServerSpec | None) -> Path | None:
    if spec is None:
        return None
    root = workdir / spec.id / "src"
    root = root / spec.subdir if spec.subdir else root
    return root if root.exists() and is_inside(root, workdir / spec.id) else None


def sdk_label(rec: dict) -> str:
    return ", ".join(f"{k} {v}" for k, v in (rec.get("sdk") or {}).items()) or "-"


def conformance_status(v: dict) -> str:
    if v.get("measurable") is False:
        return "측정 불가(서버 프로세스 종료)"
    statuses = [c["status"] for c in v.get("checks", [])]
    if not statuses:
        return "결과 없음"
    if not all(s == "SUCCESS" for s in statuses):
        return "실패"
    return "통과" if v.get("returncode") == 0 else f"도구 비정상 종료(코드 {v.get('returncode')})"


def conformance_cell(rec: dict) -> str:
    ext = rec.get("external") or {}
    conf = ext.get("conformance") or {}
    if not conf:
        return "시험 중단" if ext.get("error") else "-"
    return "<br>".join(f"{scenario} {conformance_status(v)}" for scenario, v in conf.items())


def audit_cell(rec: dict) -> str:
    ext = rec.get("external") or {}
    rep = (ext.get("mcp_audit") or {}).get("report")
    if not rep:
        return "시험 중단" if ext.get("error") else "결과 없음" if ext.get("mcp_audit") else "-"
    c = Counter(r.get("status") for r in rep.get("results", []))
    return f"pass {c.get('pass', 0)} / fail {c.get('fail', 0)} / skip {c.get('skip', 0)}"


def install_cell(rec: dict) -> str:
    if rec.get("error"):
        return "시험 중단"
    return "성공" if (rec.get("install") or {}).get("ok") else "실패"


def start_cell(rec: dict) -> str:
    s = rec.get("start_without_key") or {}
    if not s:
        return "-"
    return "시작함" if s.get("initialize") == "result" else f"종료(코드 {s.get('returncode')})"


def repro_cmd(server_id: str, f: dict) -> str:
    if f["code"] == "P3" or (f["code"] == "P6" and f["tool"] is None):
        return f"uv run python -m kmcpqa.repro {server_id} kmcpqa/unknown_method '{{}}'"
    if f["code"] in ("I2", "I3"):
        return f"uv run python -m kmcpqa.runner --only {server_id}"
    if f["tool"] and f["args"] is not None:
        params = json.dumps({"name": f["tool"], "arguments": f["args"]}, ensure_ascii=False)
        return f"uv run python -m kmcpqa.repro {server_id} tools/call {shlex.quote(params)}"
    return f"uv run python -m kmcpqa.runner --only {server_id}"


def where_text(g: dict) -> str:
    w = ", ".join(f"`{x}`" for x in (g.get("where") or [])) or "소스 위치 미확인"
    return w + (f" · {g['note']}" if g.get("note") else "")


def tool_count(rec: dict) -> int:
    return ((rec.get("probe") or {}).get("tools_list") or {}).get("count") or 0


def basis_line(code: str) -> str:
    key = TAXONOMY[code][2]
    return "근거: " + ", ".join(f"[{what}]({url})" for what, url in BASIS[key]) if key else ""


def render(meta: dict, recs: dict[str, dict], manifest_path: Path, workdir: Path, out: Path) -> dict:
    servers, skipped = load(manifest_path)
    specs = {s.id: s for s in servers}
    all_f = {sid: findings(r, server_root(workdir, specs.get(sid))) for sid, r in recs.items()}
    causes = {sid: group_causes(fs) for sid, fs in all_f.items()}

    tools = meta.get("tools", {})
    any_ext = next((r["external"] for r in recs.values() if r.get("external")), {})
    lines = [
        "# 결과", "",
        f"실행: {meta.get('run_at', '')} (UTC) · 요청한 프로토콜 버전 {meta.get('protocol_version_requested')} · "
        f"node {tools.get('node')} · npm {tools.get('npm')} · {tools.get('uv')} · {tools.get('os')}", "",
        f"스펙 스키마: `{SPEC_SOURCE}`  ",
        f"공식 conformance: `@modelcontextprotocol/conformance@{any_ext.get('conformance_version', '-')}` "
        "(server-initialize, ping, tools-list)  ",
        f"mcp-audit: `Alpha-W0lf/mcp-audit@{any_ext.get('mcp_audit_sha', '-')}` (SCHEMA001, RUNTIME001, HYGIENE001)",
        "",
        "모든 서버는 실제 키 없이 실행했다. 키 변수에는 자리 표시자 문자열을 넣었다. "
        "따라서 기관 API 를 실제로 부르는 호출은 인증 오류를 받는 것이 정상이며, "
        "아래 표는 그 상황에서의 동작이다.", "",
        "관찰은 출처별로 나눈다. **서버 코드**: 응답 문구·스택이 서버 저장소 소스에서 확인되었거나 툴 핸들러가 "
        "만든 응답. **SDK 기본 동작(확인)**: 응답 문구·스택이 설치된 MCP SDK 소스에서만 확인됨. 서버에 대한 "
        "관찰이 아니다. **출처 미확인**: 어느 쪽에서도 위치를 찾지 못함.", "",
        "## 서버별 요약", "",
        "| 서버 | 커밋 (날짜) | 라이선스 | MCP SDK | 설치 | 키 없이 시작 | initialize (협상 버전) | 툴 수 "
        "| 공식 conformance | mcp-audit |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for sid, r in recs.items():
        spec = specs.get(sid)
        init = (r.get("probe") or {}).get("initialize") or {}
        init_cell = f"응답 ({init.get('protocolVersion')})" if init.get("outcome") == "result" \
            else (init.get("outcome") or "-")
        name = f"[{sid}](findings/{sid}.md)"
        if spec and spec.modification:
            name += f"<br>(변형: {spec.modification})"
        lines.append(
            f"| {name} | `{r.get('sha_tested', '')[:10]}` ({commit_date(workdir, sid, r.get('sha_tested', ''))}) "
            f"| {spec.license if spec else ''} | {sdk_label(r)} "
            f"| {install_cell(r)} | {start_cell(r)} | {init_cell} "
            f"| {tool_count(r) or '-'} | {conformance_cell(r)} | {audit_cell(r)} |")
    lines += ["", "`측정 불가(서버 프로세스 종료)`: 시나리오 도중 서버 프로세스가 이미 종료되어, 응답을 "
              "k-mcp-qa 중계기가 대신 만든 경우다(중계기 오류 코드 -32099). 서버의 conformance 실패로 세지 않는다."]

    server_codes = [c for c in TAXONOMY if any(g["code"] == c and g["origin"] == "server"
                                               for gs in causes.values() for g in gs)]
    lines += ["", "## 서버 코드에서 나온 관찰", "",
              "칸의 값은 `문구 유형 수/발생 수`. 같은 코드·같은 출처·같은 문구(입력 값·숫자 제거)를 한 문구 유형으로 "
              "묶었다. 근본 원인 수가 아니며, 같은 소스 줄에서 나온 응답도 입력 종류나 응답 모양에 따라 여러 유형으로 "
              "나뉠 수 있다. 발생 수는 툴 수에 비례해 늘어나므로 서버 사이 비교에는 문구 유형 수나 "
              "툴당 발생 수를 본다.",
              "",
              "| 서버 | 툴 수 | 문구 유형 수 | 발생 수 | 툴당 발생 | " + " | ".join(server_codes) + " |",
              "|---|---:|---:|---:|---:|" + "---|" * len(server_codes)]
    summary: dict[str, dict] = {}
    for sid, gs in causes.items():
        sg = [g for g in gs if g["origin"] == "server"]
        n_tools = tool_count(recs[sid])
        occ = sum(g["count"] for g in sg)
        per_tool = f"{occ / n_tools:.2f}" if n_tools else "-"
        cells = []
        for code in server_codes:
            cg = [g for g in sg if g["code"] == code]
            cells.append(f"{len(cg)}/{sum(g['count'] for g in cg)}" if cg else "")
        lines.append(f"| {sid} | {n_tools or '-'} | {len(sg)} | {occ} | {per_tool} | " + " | ".join(cells) + " |")
        summary[sid] = {"tools": n_tools, "server_phrase_types": len(sg), "server_occurrences": occ,
                        "server_codes": sorted({g["code"] for g in sg}),
                        "sdk_codes": sorted({g["code"] for g in gs if g["origin"] == "sdk"}),
                        "unknown_codes": sorted({g["code"] for g in gs if g["origin"] == "unknown"})}

    lines += ["", "## SDK 기본 동작으로 확인된 관찰 (서버에 대한 관찰이 아님)", "",
              "| 서버 | 코드 | SDK | SDK 소스 위치 | 응답 |", "|---|---|---|---|---|"]
    for sid, gs in causes.items():
        for g in gs:
            if g["origin"] == "sdk":
                lines.append(f"| {sid} | {g['code']} | {sdk_label(recs[sid])} | {where_text(g)} "
                             f"| {g['example']['evidence'][:120]!r} |")
    unknown = [(sid, g) for sid, gs in causes.items() for g in gs if g["origin"] == "unknown"]
    if unknown:
        lines += ["", "## 출처를 확인하지 못한 관찰", "", "| 서버 | 코드 | 발생 수 | 응답 |", "|---|---|---:|---|"]
        lines += [f"| {sid} | {g['code']} | {g['count']} | {g['example']['evidence'][:120]!r} |"
                  for sid, g in unknown]

    lines += ["", "## 관찰 유형", "", "| 코드 | 분류 | 내용 | 근거 |", "|---|---|---|---|"]
    for c, (cat, desc, key) in TAXONOMY.items():
        basis = "<br>".join(f"{what}: {url}" for what, url in BASIS[key]) if key else "-"
        lines.append(f"| {c} | {cat} | {desc} | {basis} |")
    lines += ["", "근거가 `-` 인 항목은 이 보고서에 규격 문장을 옮겨 적지 않은 것이다. "
              "규격에 관련 요구가 없다는 뜻이 아니다.", "", "## 근거 문장 (원문 그대로)", "",
              f"MCP 2025-11-25 스키마, `CallToolResult.isError` 설명: {SCHEMA_URL}", "",
              f"> {SCHEMA_TOOL_ERROR_QUOTE}", "", f"> {SCHEMA_UNKNOWN_TOOL_QUOTE}", "",
              f"MCP 2025-11-25, Tools › Error Handling: {SPEC_TOOLS_ERRORS_URL}", "",
              *[f"> {ln}" for ln in SPEC_TOOLS_ERRORS_QUOTE.splitlines()], "",
              "E1·E2·E3 은 스키마의 SHOULD(권고)와 다른 동작이고, P4 는 소문자 should 로 적힌 문장과 다른 동작이다. "
              "Tools › Error Handling 에서 옮긴 분류에는 규범 키워드가 없다. 위 문장들은 MUST(필수)가 아니어서 "
              "스펙 위반으로 세지 않고 관찰로 적었다.", "",
              f"JSON-RPC 2.0, Error object: {JSONRPC_URL}", "", f"> {JSONRPC_QUOTE}", ""]
    lines += ["## 시험하지 않은 서버", "", "| 저장소 | 커밋 | 이유 |", "|---|---|---|"]
    lines += [f"| {s.repo} | `{s.sha[:10]}` | {s.reason} |" for s in skipped]
    out.mkdir(parents=True, exist_ok=True)
    (out / "RESULTS.md").write_text("\n".join(lines) + "\n", encoding="utf-8", errors="backslashreplace")
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")

    fdir, ddir = out / "findings", out / "upstream-drafts"
    fdir.mkdir(exist_ok=True)
    ddir.mkdir(exist_ok=True)
    for old in ddir.glob("*.md"):
        old.unlink()
    for sid, gs in causes.items():
        r = recs[sid]
        body = [f"# {sid}", "",
                f"- 저장소: https://github.com/{r['repo']} @ `{r.get('sha_tested')}`",
                f"- 실행 시각: {r.get('started_at')} (UTC), 샌드박스: {r.get('sandbox')}",
                f"- 설치: {' && '.join(shlex.join(s) for s in r.get('install_steps', []))}",
                f"- 실행 명령: `{' '.join(r.get('command', []))}`, MCP SDK: {sdk_label(r)}",
                f"- 툴 수: {tool_count(r)}, 원본 로그: `reports/raw/{sid}/`", ""]
        if not gs:
            body.append(f"시험을 끝내지 못했다: {r['error']}" if r.get("error") else "관찰된 항목이 없다.")
        for origin in ("server", "sdk", "unknown"):
            og = [g for g in gs if g["origin"] == origin]
            if not og:
                continue
            body += [f"## {ORIGIN_LABEL[origin]}", ""]
            for g in sorted(og, key=lambda g: (list(TAXONOMY).index(g["code"]), -g["count"])):
                ex = g["example"]
                args = json.dumps(ex["args"], ensure_ascii=False) if ex["args"] is not None else "-"
                tools_ = ", ".join(sorted(g["tools"])[:8]) + (" 외" if len(g["tools"]) > 8 else "")
                body += [f"### {g['code']} · {TAXONOMY[g['code']][1]} · 발생 {g['count']}건",
                         "", f"- 툴: {tools_ or '-'}", f"- 소스 위치: {where_text(g)}",
                         f"- 예시 입력: `{args}`", f"- 응답: {ex['evidence']!r}",
                         f"- 재현: `{repro_cmd(sid, ex)}`"]
                if basis_line(g["code"]):
                    body.append(f"- {basis_line(g['code'])}")
                body.append("")
        (fdir / f"{sid}.md").write_text("\n".join(body) + "\n", encoding="utf-8", errors="backslashreplace")

        sg = [g for g in gs if g["origin"] == "server"]
        if not sg:
            continue
        spec = specs.get(sid)
        draft = ["<!-- k-mcp-qa 이슈 초안. 자동 생성. 제출하지 않았음. 올리기 전 내용을 직접 재현·검토할 것. -->",
                 f"# [재현 보고] {sid}: 공통 시험에서 관찰한 동작", "",
                 "한국 공공데이터 MCP 서버 여러 개에 같은 시험을 돌려 보다가 아래 동작을 관찰해 공유드립니다. "
                 "실제 API 키 없이(자리 표시자 값) 실행한 결과입니다. SDK 기본 동작으로 확인된 항목은 뺐습니다.", "",
                 "## 환경", "", f"- 커밋: `{r.get('sha_tested')}`",
                 f"- 설치: `{' && '.join(shlex.join(s) for s in r.get('install_steps', []))}`"
                 + (f" (`{spec.subdir}` 에서 실행)" if spec and spec.subdir else ""),
                 f"- 실행 명령: `{' '.join(r.get('command', []))}`",
                 f"- 키 변수: {', '.join(f'`{k}`' for k in spec.key_env) if spec else '-'} (실제 키가 아닌 값)",
                 f"- MCP SDK: {sdk_label(r)}, 클라이언트 요청 프로토콜 버전 {r.get('protocol_version_requested')}",
                 f"- 날짜: {r.get('started_at', '')[:10]}"]
        if spec and spec.modification:
            draft.append(f"- 이 프로젝트의 수정: {spec.modification}. 원 저장소의 설치 절차가 아니라 위 설치 명령으로 "
                         "설치한 결과입니다.")
        draft += ["", "## 관찰", ""]
        for g in sorted(sg, key=lambda g: list(TAXONOMY).index(g["code"])):
            ex = g["example"]
            args = json.dumps(ex["args"], ensure_ascii=False) if ex["args"] is not None else "-"
            draft += [f"### {TAXONOMY[g['code']][1]} (발생 {g['count']}건)", "",
                      f"- 예시: 툴 `{ex['tool'] or '-'}`, 입력 `{args}`",
                      f"- 응답: `{ex['evidence'][:240]}`" + (" (이하 생략)" if len(ex["evidence"]) > 240 else ""),
                      f"- 소스 위치: {where_text(g)}"]
            if note := SPEC_NOTE.get(TAXONOMY[g["code"]][2]):
                draft.append(f"- 참고: {note}")
            draft.append("")
        draft += ["## 재현", "",
                  "1. 위 커밋을 받아 설치 명령을 실행합니다.",
                  "2. 키 변수에 실제 키가 아닌 값을 넣고 실행 명령으로 서버를 stdio 로 띄웁니다."
                  + (f" 응답이 `{WITHOUT_KEY.strip()}` 으로 시작하는 관찰은 키 변수를 넣지 않고 띄웁니다."
                     if any(g["example"]["evidence"].startswith(WITHOUT_KEY) for g in sg) else ""),
                  "3. `initialize` 를 보낸 뒤 관찰마다 적은 툴과 입력으로 `tools/call` 을 보냅니다. "
                  "툴이 `-` 인 관찰은 툴 호출 전, 서버 시작이나 initialize 단계에서 나타납니다.", "",
                  "요청·응답 원문 로그(JSON-RPC 송수신 기록)는 필요하시면 첨부하겠습니다.", ""]
        (ddir / f"{sid}.md").write_text("\n".join(draft), encoding="utf-8", errors="backslashreplace")
    return summary


def redact_tree(root: Path, home: str) -> int:
    """보고서 파일에 남은 이 머신의 홈 경로를 ~ 로 바꾼다(서버 traceback·실행 명령에 섞여 들어온다)."""
    changed = 0
    for f in root.rglob("*"):
        if not f.is_file() or f.suffix not in (".json", ".jsonl", ".log", ".md", ".txt"):
            continue
        text = f.read_text(encoding="utf-8", errors="replace")
        if home in text:
            f.write_text(text.replace(home, "~"), encoding="utf-8")
            changed += 1
    return changed


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--manifest", default="servers.toml")
    p.add_argument("--reports", default="reports")
    p.add_argument("--workdir", default="/tmp/kmcp-work")
    a = p.parse_args()
    redact_tree(Path(a.reports), str(Path.home()))
    meta, recs = load_results(Path(a.reports) / "results")
    if not recs:
        raise SystemExit(f"{a.reports}/results/ 에 결과가 없습니다. make probe 를 먼저 실행하세요.")
    specs = {s.id: s for s in load(Path(a.manifest))[0]}
    if lost := [sid for sid, r in recs.items() if findings(r) and not server_root(Path(a.workdir), specs.get(sid))]:
        raise SystemExit(f"{a.workdir} 에 서버 소스가 없어 관찰의 출처를 가릴 수 없습니다(보고서를 덮어쓰지 않음): "
                         f"{', '.join(lost)}")
    render(meta, recs, Path(a.manifest), Path(a.workdir), Path(a.reports))
    print(f"→ {a.reports}/RESULTS.md ({len(recs)} servers)")


if __name__ == "__main__":
    main()
