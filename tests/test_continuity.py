"""接续核查：端点确认、中断优先于待补证、跨日、更正反映、证据原子性。"""
from __future__ import annotations

import pytest

from app import db, evidence, service
from app.errors import PayloadError
from app.normalization import parse_utc_hour
from helpers import danger, obligation_map, zero_report

SEC = "reach-c"


def add_day(day: str, teams: dict[int, list[str]] | None = None, version: int = 1):
    special = {str(h): t for h, t in (teams or {}).items()}
    return service.submit_obligation(SEC, day, obligation_map(**special), version)


def add_report(day: str, team: str, hours: dict[int, list], version: int = 1):
    report = zero_report()
    for h, dangers in hours.items():
        report[str(h)] = dangers
    return service.submit_report(SEC, day, team, report, version)


def check(number: str, start: str, end: str, section: str = SEC) -> dict:
    return service.check_continuity(
        section, number, parse_utc_hour(start), parse_utc_hour(end)
    )


# ---------------------------------------------------------------- 连续 / 跨日

def test_continuous_across_midnight():
    add_day("2026-07-15")
    add_day("2026-07-16")
    add_report("2026-07-15", "team-1", {22: [danger("X-1", 2)], 23: [danger("X-1", 2)]})
    add_report("2026-07-16", "team-1", {0: [danger("X-1", 2)], 1: [danger("X-1", 2)]})

    res = check("X-1", "2026-07-15T22:00Z", "2026-07-16T01:00Z")
    assert res["verdict"] == "continuous"
    assert res["continuous"] is True
    assert res["interrupted"] is False
    assert res["hours_checked"] == 4
    assert res["start_confirmed"] and res["end_confirmed"]
    assert [d["day"] for d in res["evidence"]["days"]] == ["2026-07-15", "2026-07-16"]
    assert all(h["listed"] for h in res["hours"])


def test_single_hour_is_continuous_when_listed():
    add_day("2026-07-15")
    add_report("2026-07-15", "team-1", {8: [danger("X-8")]})
    res = check("X-8", "2026-07-15T08:00Z", "2026-07-15T08:00Z")
    assert res["verdict"] == "continuous"
    assert res["endpoints"]["start"]["endpoints"] == ["start"]
    assert res["endpoints"]["end"]["endpoints"] == ["end"]


# ---------------------------------------------------------------- 端点

def test_unconfirmed_start_missing_report_and_end_without_daily_report():
    add_day("2026-07-15")
    # 15 日 22 时 team-1 未交单 => missing
    res = check("X-1", "2026-07-15T22:00Z", "2026-07-16T02:00Z")
    assert res["verdict"] == "endpoints_unconfirmed"
    assert res["continuous"] is False
    by_at = {e["at"]: e for e in res["unconfirmed_endpoints"]}
    assert by_at["2026-07-15T22:00Z"]["endpoints"] == ["start"]
    assert by_at["2026-07-15T22:00Z"]["reason"] == "missing"
    assert by_at["2026-07-16T02:00Z"]["endpoints"] == ["end"]
    assert by_at["2026-07-16T02:00Z"]["reason"] == "no_daily_report"
    assert by_at["2026-07-16T02:00Z"]["reason_text"] == "无日报"
    assert res["first_pending"] is None


def test_both_endpoints_same_hour_grouped_once():
    add_day("2026-07-15")
    add_report("2026-07-15", "team-1", {8: []})
    res = check("X-8", "2026-07-15T08:00Z", "2026-07-15T08:00Z")
    assert res["verdict"] == "endpoints_unconfirmed"
    assert len(res["unconfirmed_endpoints"]) == 1
    detail = res["unconfirmed_endpoints"][0]
    assert detail["endpoints"] == ["start", "end"]
    assert detail["reason"] == "not_listed"


def test_conflict_endpoint_is_unconfirmed_with_numbers():
    add_day("2026-07-15", {8: ["team-1", "team-2"]})
    add_report("2026-07-15", "team-1", {8: [danger("X-8", 2)]})
    add_report("2026-07-15", "team-2", {8: [danger("X-8", 3)]})
    res = check("X-8", "2026-07-15T08:00Z", "2026-07-15T08:00Z")
    assert res["verdict"] == "endpoints_unconfirmed"
    detail = res["unconfirmed_endpoints"][0]
    assert detail["reason"] == "conflict"
    assert detail["conflict_numbers"] == ["X-8"]


# ---------------------------------------------------------------- 中断

def test_ok_hour_without_number_is_interruption_and_beats_pending():
    add_day("2026-07-15")
    # 22 时（起点）已报 X-1；23 时漏填（待补证）
    r15 = zero_report(**{"22": [danger("X-1")]})
    del r15["23"]
    service.submit_report(SEC, "2026-07-15", "team-1", r15, 1)
    add_day("2026-07-16")
    # 0 时正常列出 X-1；1 时正常但未列 X-1（中断）；2 时（终点）又列出
    add_report(
        "2026-07-16", "team-1",
        {0: [danger("X-1")], 1: [], 2: [danger("X-1")]},
    )

    res = check("X-1", "2026-07-15T22:00Z", "2026-07-16T02:00Z")
    assert res["verdict"] == "interrupted"
    assert res["interruption"]["at"] == "2026-07-16T01:00Z"
    assert res["interruption"]["reason"] == "not_listed"
    assert [p["at"] for p in res["pending_hours"]] == ["2026-07-15T23:00Z"]
    assert res["first_pending"] is None
    assert res["start_confirmed"] and res["end_confirmed"]


def test_interruption_reports_earliest_unlisted_hour():
    add_day("2026-07-15")
    add_report("2026-07-15", "team-1", {22: [danger("X-1")], 23: [danger("X-1")]})
    add_day("2026-07-16")
    # 0、1 时正常零报（未列 X-1），2 时又重新列出 X-1
    add_report(
        "2026-07-16", "team-1",
        {0: [], 1: [], 2: [danger("X-1")]},
    )
    res = check("X-1", "2026-07-15T22:00Z", "2026-07-16T02:00Z")
    assert res["verdict"] == "interrupted"
    assert res["interruption"]["at"] == "2026-07-16T00:00Z"
    assert len(res["unlisted_hours"]) == 2


# ---------------------------------------------------------------- 待补证

def test_pending_returns_earliest_missing_hour_with_reason():
    add_day("2026-07-15")
    add_report("2026-07-15", "team-1", {22: [danger("X-1")], 23: [danger("X-1")]})
    add_day("2026-07-16")
    report16 = zero_report(**{"0": [danger("X-1")], "2": [danger("X-1")]})
    del report16["1"]  # 1 时漏填
    service.submit_report(SEC, "2026-07-16", "team-1", report16, 1)

    res = check("X-1", "2026-07-15T22:00Z", "2026-07-16T02:00Z")
    assert res["verdict"] == "pending"
    assert res["first_pending"]["at"] == "2026-07-16T01:00Z"
    assert res["first_pending"]["reason"] == "missing"
    assert res["first_pending"]["reason_text"] == "缺报"
    assert res["interrupted"] is False


def test_pending_reason_no_daily_report():
    add_day("2026-07-15")
    add_report("2026-07-15", "team-1", {22: [danger("X-1")], 23: [danger("X-1")]})
    add_day("2026-07-16")
    add_report("2026-07-16", "team-1", {0: [danger("X-1")], 1: [danger("X-1")]})
    # 缺 17 日日报
    res = check("X-1", "2026-07-15T22:00Z", "2026-07-16T01:00Z")
    assert res["verdict"] == "continuous"
    res2 = check("X-1", "2026-07-15T22:00Z", "2026-07-17T01:00Z")
    # 17 日端点未确认 -> 端点问题优先
    assert res2["verdict"] == "endpoints_unconfirmed"
    assert res2["endpoints"]["end"]["reason"] == "no_daily_report"


def test_pending_reason_conflict_with_confirmed_endpoints():
    add_day(
        "2026-07-15",
        {6: ["team-1"], 7: ["team-1", "team-2"], 8: ["team-1"]},
    )
    add_report("2026-07-15", "team-1", {6: [danger("X-1")], 7: [danger("X-1", 2)], 8: [danger("X-1")]})
    add_report("2026-07-15", "team-2", {7: [danger("X-1", 3)]})
    res = check("X-1", "2026-07-15T06:00Z", "2026-07-15T08:00Z")
    assert res["verdict"] == "pending"
    assert res["start_confirmed"] and res["end_confirmed"]
    assert res["first_pending"]["at"] == "2026-07-15T07:00Z"
    assert res["first_pending"]["reason"] == "conflict"
    assert res["first_pending"]["reason_text"] == "冲突"


# ---------------------------------------------------------------- 更正

def test_correction_same_count_different_number_updates_both_checks():
    add_day("2026-07-15")
    add_report("2026-07-15", "team-1", {8: [danger("OLD", 2)]})
    assert check("OLD", "2026-07-15T08:00Z", "2026-07-15T08:00Z")["verdict"] == "continuous"
    assert (
        check("NEW", "2026-07-15T08:00Z", "2026-07-15T08:00Z")["verdict"]
        == "endpoints_unconfirmed"
    )

    # 险情数仍为 1，仅编号 OLD -> NEW
    resp = service.submit_report(
        SEC, "2026-07-15", "team-1", zero_report(**{"8": [danger("NEW", 2)]}), 2
    )
    assert resp["content_changed_hours"] == [8]

    old = check("OLD", "2026-07-15T08:00Z", "2026-07-15T08:00Z")
    new = check("NEW", "2026-07-15T08:00Z", "2026-07-15T08:00Z")
    assert old["verdict"] == "endpoints_unconfirmed"
    assert old["endpoints"]["start"]["reason"] == "not_listed"
    assert old["endpoints"]["start"]["danger_numbers"] == ["NEW"]
    assert new["verdict"] == "continuous"
    assert new["hours"][0]["danger_numbers"] == ["NEW"]


def test_evidence_only_rewritten_for_changed_hours():
    add_day("2026-07-15")
    add_report("2026-07-15", "team-1", {8: [danger("A", 2)]})

    def stamps() -> dict[int, str]:
        with db.read_connection() as conn:
            rows = conn.execute(
                """SELECT hour, updated_at FROM continuity_evidence
                    WHERE section=? AND day=?""",
                (SEC, "2026-07-15"),
            ).fetchall()
        return {r["hour"]: r["updated_at"] for r in rows}

    before = stamps()
    # 只改 8 时：9 时等其余小时证据行不应被重写
    service.submit_report(
        SEC, "2026-07-15", "team-1", zero_report(**{"8": [danger("B", 2)]}), 2
    )
    after = stamps()
    assert after[8] != before[8]
    assert {h: after[h] for h in after if h != 8} == {
        h: before[h] for h in before if h != 8
    }


def test_obligation_correction_updates_evidence_only_for_changed_hours():
    add_day("2026-07-15")
    add_report("2026-07-15", "team-1", {8: [danger("A", 2)]})
    with db.read_connection() as conn:
        before = conn.execute(
            "SELECT hour, updated_at FROM continuity_evidence WHERE section=? AND day=?",
            (SEC, "2026-07-15"),
        ).fetchall()
    before_map = {r["hour"]: r["updated_at"] for r in before}

    service.submit_obligation(
        SEC, "2026-07-15", obligation_map(**{"8": ["team-1", "team-2"]}), 2
    )
    with db.read_connection() as conn:
        after = conn.execute(
            "SELECT hour, updated_at FROM continuity_evidence WHERE section=? AND day=?",
            (SEC, "2026-07-15"),
        ).fetchall()
    after_map = {r["hour"]: r["updated_at"] for r in after}
    assert all(after_map[h] == before_map[h] for h in after_map if h != 8)


# ---------------------------------------------------------------- 只读证据 / 原子性

def test_check_reads_only_evidence_and_does_not_scan_reports(monkeypatch):
    add_day("2026-07-15")
    add_report("2026-07-15", "team-1", {8: [danger("A", 2)], 9: [danger("A", 2)]})

    orig_connect = db.connect
    statements: list[str] = []

    def spying_connect():
        conn = orig_connect()
        conn.set_trace_callback(lambda sql: statements.append(sql))
        return conn

    monkeypatch.setattr(db, "connect", spying_connect)
    res = check("A", "2026-07-15T08:00Z", "2026-07-15T09:00Z")
    assert res["verdict"] == "continuous"
    assert not [s for s in statements if "report_versions" in s]
    assert not [s for s in statements if "hourly_result" in s]
    assert any("continuity_evidence" in s for s in statements)


def test_failed_write_rolls_back_evidence_and_old_verdict_is_used(monkeypatch):
    add_day("2026-07-15")
    add_report("2026-07-15", "team-1", {8: [danger("OLD", 2)]})
    assert check("OLD", "2026-07-15T08:00Z", "2026-07-15T08:00Z")["verdict"] == "continuous"

    def boom(*a, **k):
        raise RuntimeError("simulated evidence write failure")

    monkeypatch.setattr(evidence, "sync_row", boom)
    with pytest.raises(RuntimeError):
        service.submit_report(
            SEC, "2026-07-15", "team-1", zero_report(**{"8": [danger("NEW", 2)]}), 2
        )
    monkeypatch.undo()

    # 报单、小时结果、证据一起回滚；核查仍按旧证据判定
    assert check("OLD", "2026-07-15T08:00Z", "2026-07-15T08:00Z")["verdict"] == "continuous"
    assert (
        check("NEW", "2026-07-15T08:00Z", "2026-07-15T08:00Z")["verdict"]
        == "endpoints_unconfirmed"
    )
    # 版号也回滚，可重新用 v2 提交
    assert service.submit_report(
        SEC, "2026-07-15", "team-1", zero_report(**{"8": [danger("NEW", 2)]}), 2
    )["version"] == 2


def test_backfill_reconstructs_evidence_for_existing_reports():
    add_day("2026-07-15")
    add_report("2026-07-15", "team-1", {8: [danger("A", 2)]})
    # 模拟旧库：删掉证据，保留已有日报
    with db.write_transaction() as conn:
        conn.execute(
            "DELETE FROM continuity_evidence WHERE section=? AND day=?",
            (SEC, "2026-07-15"),
        )
        inserted = evidence.backfill(conn)
    assert inserted == 24
    assert check("A", "2026-07-15T08:00Z", "2026-07-15T08:00Z")["verdict"] == "continuous"


def test_single_check_sees_one_committed_state(monkeypatch):
    """一次核查 = 同一已提交状态：读事务开始后提交的更正不参与本次判定。"""
    add_day("2026-07-15")
    add_report("2026-07-15", "team-1", {8: [danger("OLD", 2)]})

    original_version_map = service._day_version_map
    fired = {"done": False}

    def write_then_load(conn, section, days):
        if not fired["done"]:
            fired["done"] = True
            # 在核查的读事务进行中，用另一条连接提交更正 OLD -> NEW
            service.submit_report(
                SEC, "2026-07-15", "team-1",
                zero_report(**{"8": [danger("NEW", 2)]}), 2,
            )
        return original_version_map(conn, section, days)

    monkeypatch.setattr(service, "_day_version_map", write_then_load)

    res = check("OLD", "2026-07-15T08:00Z", "2026-07-15T08:00Z")
    assert fired["done"] is True
    # 快照仍是更正前：OLD 连续、版本仍是 1
    assert res["verdict"] == "continuous"
    assert res["hours"][0]["danger_numbers"] == ["OLD"]
    assert res["evidence"]["days"][0]["obligation_version"] == 1
    # 事务结束后再查，看到新状态
    assert (
        check("OLD", "2026-07-15T08:00Z", "2026-07-15T08:00Z")["verdict"]
        == "endpoints_unconfirmed"
    )


def test_startup_backfill_makes_existing_daily_reports_checkable():
    """旧库已有日报但无证据：应用启动时补齐，之后即可核查。"""
    from app.main import create_app

    add_day("2026-07-20")
    add_report("2026-07-20", "team-1", {5: [danger("B", 2)]})
    with db.write_transaction() as conn:
        conn.execute(
            "DELETE FROM continuity_evidence WHERE section=? AND day=?",
            (SEC, "2026-07-20"),
        )

    create_app(db.get_db_path())
    assert check("B", "2026-07-20T05:00Z", "2026-07-20T05:00Z")["verdict"] == "continuous"


# ---------------------------------------------------------------- 输入校验

def test_reversed_interval_is_422():
    with pytest.raises(PayloadError) as ei:
        check("A", "2026-07-15T10:00Z", "2026-07-15T09:00Z")
    assert ei.value.status_code == 422


def test_overlong_interval_is_422():
    with pytest.raises(PayloadError):
        check("A", "2026-01-01T00:00Z", "2026-03-01T00:00Z")


def test_timezone_offsets_are_converted_to_utc():
    add_day("2026-07-15")
    add_report("2026-07-15", "team-1", {0: [danger("A")], 1: [danger("A")]})
    # 08:00+08:00 == 00:00Z
    res = service.check_continuity(
        SEC, "A",
        parse_utc_hour("2026-07-15T08:00+08:00"),
        parse_utc_hour("2026-07-15T09:00+08:00"),
    )
    assert res["start"] == "2026-07-15T00:00Z"
    assert res["end"] == "2026-07-15T01:00Z"
    assert res["verdict"] == "continuous"


def test_http_route_and_body_form(client):
    client.put(
        "/api/sections/http-c/days/2026-07-15/obligation",
        json={"default_teams": ["t1"]},
    )
    client.put(
        "/api/sections/http-c/days/2026-07-15/reports/t1",
        json={"empty_hours": "all", "hours": {"8": [{"number": "H-1", "level": 2}]}},
    )
    r = client.get(
        "/api/sections/http-c/continuity",
        params={
            "danger_number": "H-1",
            "start": "2026-07-15T08:00Z",
            "end": "2026-07-15T08:00Z",
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["verdict"] == "continuous"

    r = client.post(
        "/api/continuity",
        json={
            "section": "http-c",
            "险情号": "H-1",
            "start": "2026-07-15T08:00Z",
            "end": "2026-07-15T08:00Z",
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["verdict"] == "continuous"

    r = client.get(
        "/api/continuity/check",
        params={"section": "http-c", "number": "H-1", "start": "2026-07-15T08:00Z",
                "end": "2026-07-15T08:00Z"},
    )
    assert r.status_code == 200 and r.json()["danger_number"] == "H-1"


def test_http_validation_errors(client):
    client.put("/api/sections/bad-c/days/2026-07-15/obligation", json={"default_teams": ["t"]})
    r = client.get("/api/sections/bad-c/continuity", params={"start": "2026-07-15T08:00Z",
                                                            "end": "2026-07-15T09:00Z"})
    assert r.status_code == 422
    r = client.get(
        "/api/sections/bad-c/continuity",
        params={"danger_number": "X", "start": "2026-07-15T08:00Z"},
    )
    assert r.status_code == 422
    r = client.get(
        "/api/sections/bad-c/continuity",
        params={"danger_number": "X", "start": "2026-07-15T08:30Z",
                "end": "2026-07-15T09:00Z"},
    )
    assert r.status_code == 422
