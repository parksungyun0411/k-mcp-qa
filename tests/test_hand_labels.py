"""커밋된 원시 기록의 툴 응답 539건을 읽고 따로 만든 표로 나눠, 분류기(probe.py, defects.py)의 결과와 맞춰 본다.

표는 응답을 묶음별로 읽고 툴 이름으로 적은 것이다. 판별식의 문구를 쓰지 않아, 판별식이 놓치거나 잘못 센 응답이 드러난다.
"""

import json
from collections import defaultdict
from pathlib import Path

import pytest

from kmcpqa import defects, report
from kmcpqa.probe import classify_call
from kmcpqa.wire import Reply

REPORTS = Path(__file__).parent.parent / "reports"
RECORDS = report.load_results(REPORTS / "results")[1]
TOOLS = {sid: {t["name"]: t["probes"] for t in (rec.get("probe") or {}).get("tools") or []}
         for sid, rec in RECORDS.items()}

# 툴 호출 밖의 관찰: 키 없이 시작, initialize, 알 수 없는 메서드·툴
RUN_LEVEL = {
    "assembly-api-mcp": ["P4"], "dart-mcp-server": ["P3", "P4", "P6"], "data-go-nts-business-verification": ["I2"],
    "data-go-nts-business-verification-mcp1": ["P1", "P3", "P4"], "data4library-mcp": ["P4"], "korea-stats-mcp": ["P4"],
    "korea-stock-mcp": ["P4"], "korean-dart-mcp": ["I3"], "korean-law-mcp": ["P4"],
    "mcp-korea-tourism-api": ["P3", "P4"], "real-estate-mcp": ["P3", "P4"],
}
# 스키마를 만족하는 입력으로 부른 툴. dart-mcp-server 와 korean-dart-mcp 는 응답이 한 가지라 아래 by_hand 에 적었다.
VALID = {
    "data-go-nts-business-verification-mcp1": {
        "E1": "validate_business check_business_status",
        "E3": "batch_validate_businesses"},
    "data4library-mcp": {
        "E1": "search_libraries search_books search_popular_books get_book_detail search_libraries_by_book "
              "get_reading_quantity get_monthly_keywords get_mania_recommendations get_reader_recommendations "
              "get_book_keywords get_book_usage_analysis search_popular_books_by_library get_library_info"},
    "korea-stats-mcp": {
        "E1": "search_statistics get_statistics_data compare_statistics analyze_time_series get_table_info "
              "quick_stats quick_trend",
        "R3": "get_statistics_list search_indicators",
        "S4": "get_indicator search_businesses get_microdata_info"},
    "korea-stock-mcp": {"R3": "get_corp_code"},
    "korean-law-mcp": {"R3": "get_law_text ordinance_radar legal_research legal_analysis"},
    "real-estate-mcp": {
        "E1": "get_apartment_rent get_officetel_rent get_villa_rent get_single_house_rent get_apt_subscription_info "
              "get_apartment_trades get_officetel_trades get_villa_trades get_single_house_trades get_commercial_trade",
        "E3": "get_apt_subscription_results"},
}
# 정상 결과로 읽은 응답. 여기에도 VALID 에도 없으면 표가 빠진 것이다.
NORMAL = {
    "data4library-mcp": "search_library_codes search_nearby_libraries get_detailed_region_codes get_region_codes "
                        "get_subject_codes search_detailed_kdc_codes search_detailed_region_codes",
    "korea-stats-mcp": "get_recommended_statistics search_microdata",
    "korea-stock-mcp": "get_today_date",
    "korean-law-mcp": "search_law get_annexes discover_tools search_decisions",
    "real-estate-mcp": "calculate_loan_payment calculate_compound_growth calculate_monthly_cashflow get_region_code "
                       "get_current_year_month",
}
# 목록이 비어 돌아왔다. 정말 없는 것인지 실패를 숨긴 것인지 기록으로는 가릴 수 없어 세지 않는다.
EMPTY = {"assembly-api-mcp": "assembly_member assembly_bill assembly_session assembly_org discover_apis query_assembly"}


def by_hand(sid: str) -> list[tuple]:
    codes = [(code, "") for code in RUN_LEVEL[sid]]
    for tool, probes in TOOLS[sid].items():
        if sid == "dart-mcp-server":
            codes += [("E1", tool)]  # 87개는 traceback, 2개는 "there is no corp_list file."
            codes += [("H1", tool)] * (tool not in ("get_corpcode", "get_corp_candidates"))
            codes += [("E3", tool)] * (len(probes) - 1)  # 누락·타입 오류 입력은 모두 "invalid Tool inputs"
        elif sid == "korean-dart-mcp":
            codes += [("E2", tool)] * len(probes)
        else:
            codes += [(code, tool) for code, tools in VALID.get(sid, {}).items() if tool in tools.split()]
    return sorted(codes)


def replies(sid: str):
    """원시 기록의 tools/call 요청과 답: (툴 이름, 입력, 답)"""
    for log in sorted((REPORTS / "raw" / sid / "probe").rglob("wire.jsonl")):
        asked = {}
        for line in log.read_text(encoding="utf-8").splitlines():
            message = json.loads(json.loads(line)["line"])
            if message.get("method") == "tools/call":
                asked[message["id"]] = message["params"]
            elif "method" not in message and message.get("id") in asked:
                params = asked.pop(message["id"])
                yield params["name"], params["arguments"], message
        assert not asked, (sid, asked)


@pytest.mark.parametrize("sid", sorted(RECORDS))
def test_classifier_agrees_with_the_hand_table(sid):
    run_level = {"I2", "I3", "P1", "P3", "P4", "P6"}
    assert sorted((f["code"], "" if f["code"] in run_level else f["tool"])
                  for f in defects.findings(RECORDS[sid])) == by_hand(sid)


def test_every_result_without_is_error_is_in_the_hand_table():
    unread, empty = [], 0
    for sid, tools in TOOLS.items():
        table = " ".join([*VALID.get(sid, {}).values(), NORMAL.get(sid, ""), EMPTY.get(sid, "")]).split()
        returned = [t for t, probes in tools.items() if probes["valid"]["outcome"] == "ok"]
        unread += [(sid, t) for t in returned if sid != "dart-mcp-server" and t not in table]
        empty += sum(t in EMPTY.get(sid, "").split() for t in returned)
    assert (unread, empty) == ([], 6)


def test_committed_results_are_what_the_raw_replies_classify_to():
    """서버를 다시 돌리지 않고 원시 기록을 지금 판별식에 다시 넣어도 커밋된 결과와 같다."""
    total, changed = 0, defaultdict(list)
    for sid, tools in TOOLS.items():
        left = {tool: list(probes.values()) for tool, probes in tools.items()}
        for tool, args, message in replies(sid):
            if tool not in left:  # 없는 툴을 부른 시험
                continue
            total += 1
            recorded = next(c for c in left[tool] if c.get("args") == args)
            left[tool].remove(recorded)
            now = classify_call(Reply("result" if "result" in message else "error", message))
            changed[sid] += [(tool, k, recorded.get(k), v) for k, v in now.items()
                             if k != "elapsed_ms" and recorded.get(k) != v]
    assert (total, {sid: diff for sid, diff in changed.items() if diff}) == (539, {})
