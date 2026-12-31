"""공개한 숫자와 문장이 커밋된 결과·스키마·코드와 맞는지. 서버를 다시 돌리지 않고 커밋된 파일만 읽는다."""

import ast
import json
import re
from collections import Counter
from pathlib import Path

import pytest

from kmcpqa import defects, report
from kmcpqa.specschema import SPEC_PATH

ROOT = Path(__file__).parent.parent
REPORTS = ROOT / "reports"
_META, RECORDS = report.load_results(REPORTS / "results")
LABEL = {label: origin for origin, label in report.ORIGIN_LABEL.items()}

# 유형: (관찰된 실행 수, 문구 유형 수, 발생 수). 결과를 다시 만들면 README 의 숫자와 함께 고친다.
SERVER_COUNTS = {
    "I2": (1, 1, 1), "I3": (1, 1, 1), "P1": (1, 1, 1), "P4": (2, 2, 2), "S4": (1, 3, 3), "R3": (3, 7, 7),
    "E1": (5, 14, 121), "E2": (1, 1, 44), "E3": (3, 14, 178), "H1": (1, 1, 87),
}
SDK_COUNTS = {"P3": (4, 4, 4), "P4": (7, 7, 7), "P6": (1, 1, 1)}


def _phrase(f: dict) -> tuple[str, str]:
    code, _, text = defects.cause_key(f).split("|", 2)
    return code, text


def published_origins(sid: str) -> dict:
    """reports/findings/<sid>.md 에 적힌 문구 유형별 출처와 소스 위치. 가리려면 서버 소스가 있어야 해서 옮겨 쓴다."""
    observed, known = defects.findings(RECORDS[sid]), {}
    for section in re.split(r"^## ", (REPORTS / f"findings/{sid}.md").read_text(encoding="utf-8"), flags=re.M)[1:]:
        for item in section.split("\n### ")[1:]:
            where, _, note = re.search(r"^- 소스 위치: (.*)$", item, re.M)[1].partition(" · ")
            evidence = ast.literal_eval(re.search(r"^- 응답: (.*)$", item, re.M)[1])
            found = {"origin": LABEL[section.splitlines()[0]], "where": re.findall(r"`([^`]*)`", where),
                     "note": note or None}
            phrases = {_phrase(f) for f in observed if f["code"] == item.split(" · ")[0] and f["evidence"] == evidence}
            assert phrases, (sid, item)
            known |= dict.fromkeys(phrases, found)
    return known


def observations(rec: dict, root: Path | None = None) -> list[dict]:
    known = published_origins(rec["id"])
    return [f | known[_phrase(f)] for f in defects.findings(rec)]


def count(origin: str) -> dict:
    runs, types, occurrences = Counter(), Counter(), Counter()
    for rec in RECORDS.values():
        groups = [g for g in defects.group_causes(observations(rec)) if g["origin"] == origin]
        runs.update({g["code"] for g in groups})
        types.update(g["code"] for g in groups)
        for g in groups:
            occurrences[g["code"]] += g["count"]
    return {code: (runs[code], types[code], occurrences[code]) for code in runs}


def test_published_counts_match_the_committed_results():
    assert count("server") == SERVER_COUNTS
    assert count("sdk") == SDK_COUNTS
    assert count("unknown") == {}


def test_readme_table_has_the_published_counts():
    rows = re.findall(r"^\| (\w\d) \| .* \| (\d+) \| (\d+)/(\d+) \|$", (ROOT / "README.md").read_text(encoding="utf-8"),
                      re.M)
    assert {code: tuple(map(int, numbers)) for code, *numbers in rows} == SERVER_COUNTS


def test_readme_states_how_many_probes_were_sent_and_not_counted():
    """세 가지 입력을 다 받지 못한 툴과, 세지 않은 응답의 수."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    tools = [(sid, t) for sid, rec in RECORDS.items() for t in (rec.get("probe") or {}).get("tools") or []]
    sent = Counter(label for _, t in tools for label, c in t["probes"].items() if c["outcome"] != "unsynthesizable")
    assert (f"툴 {len(tools)}개에 필수 인자 누락 {sent['missing_required']}번, 타입 오류 {sent['wrong_type']}번, "
            f"스키마를 만족하는 입력 {sent['valid']}번을 보냈습니다") in readme
    not_sent = Counter(sid for sid, t in tools if t["probes"]["valid"]["outcome"] == "unsynthesizable")
    assert not_sent == {"data4library-mcp": 7, "korea-stock-mcp": 2}
    returned = sum(t["probes"]["valid"]["outcome"] == "ok" for _, t in tools)
    counted = sum(f["code"] == "E1" or f["evidence"].startswith("valid(합성 입력)")
                  for rec in RECORDS.values() for f in defects.findings(rec))
    assert f"`isError` 없이 돌아온 응답 {returned}건 가운데 세지 않은 것은 {returned - counted}건입니다" in readme


def test_committed_reports_are_what_the_code_writes_now(tmp_path, monkeypatch):
    dates = dict(re.findall(r"^\| \[([\w-]+)\]\(.*?\| `\w{10}` \((\d{4}-\d\d-\d\d)\)",
                            (REPORTS / "RESULTS.md").read_text(encoding="utf-8"), re.M))
    monkeypatch.setattr(report, "findings", observations)
    monkeypatch.setattr(report, "commit_date", lambda workdir, sid, sha: dates[sid])
    report.render(_META, RECORDS, ROOT / "servers.toml", tmp_path / "no-sources", tmp_path)
    written = {p.relative_to(tmp_path): p.read_text(encoding="utf-8") for p in tmp_path.rglob("*") if p.is_file()}
    committed = [REPORTS / "RESULTS.md", REPORTS / "summary.json", *REPORTS.glob("findings/*"),
                 *REPORTS.glob("upstream-drafts/*")]
    assert written == {p.relative_to(REPORTS): p.read_text(encoding="utf-8") for p in committed}


@pytest.mark.parametrize("quote, keyword", [(defects.SCHEMA_TOOL_ERROR_QUOTE, "SHOULD"),
                                            (defects.SCHEMA_UNKNOWN_TOOL_QUOTE, "should")])
def test_schema_quotes_are_verbatim(quote, keyword):
    """근거로 든 문장과 권고 수준(대문자 SHOULD, 소문자 should)이 저장소에 둔 스키마와 같다."""
    schema = json.loads(SPEC_PATH.read_text(encoding="utf-8"))
    description = schema["$defs"]["CallToolResult"]["properties"]["isError"]["description"]
    assert quote in " ".join(description.split())
    assert re.findall(r"\b(?:must|should|may)\b", quote, re.I) == [keyword]


@pytest.mark.parametrize("code, level", [("E1", "SHOULD"), ("E2", "SHOULD"), ("E3", "SHOULD"), ("P4", "should")])
def test_reports_state_the_level_of_the_schema_sentence(code, level):
    assert re.search(rf"\b{level}\b", report.basis_line(code))
