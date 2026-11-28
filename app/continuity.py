"""接续核查纯领域逻辑。

只消费“预先整理的接续证据”行（每个 UTC 小时一条），不接触数据库：

- 两端都必须是 `ok` 小时且所列险情号包含目标号，否则判 `endpoints_unconfirmed`；
- 区间内任一 `ok` 小时未列目标号 => `interrupted`，给出最早的证据小时，
  即使它前面还有待补证的小时；
- 否则若存在缺报/冲突/无日报的小时 => `pending`，给出最早待补证小时及原因；
- 所有小时都由正常结果确认该号 => `continuous`。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any

from . import core

ONE_HOUR = timedelta(hours=1)


def iter_hours(start: datetime, end: datetime) -> list[datetime]:
    """闭区间 [start, end] 内的每个 UTC 整点。"""
    hours: list[datetime] = []
    cur = start.astimezone(timezone.utc)
    last = end.astimezone(timezone.utc)
    while cur <= last:
        hours.append(cur)
        cur += ONE_HOUR
    return hours


def format_hour(at: datetime) -> str:
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:00Z")


def _compact_entries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    keys = (
        "at", "day", "hour", "status", "ok", "listed", "has_daily_report",
        "danger_numbers", "missing_teams", "conflict_numbers",
        "reason", "reason_text",
    )
    return [{k: e[k] for k in keys} for e in entries]


def _digest(entries: list[dict[str, Any]]) -> str:
    payload = [
        [
            e["at"], e["status"], e["danger_numbers"],
            e["missing_teams"], e["conflict_numbers"],
            e.get("evidence_version"),
        ]
        for e in entries
    ]
    raw = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _reason_for(entry: dict[str, Any]) -> str | None:
    if entry["status"] is None:
        return entry["_absent_reason"]
    if entry["status"] != "ok":
        return entry["status"]
    if not entry["listed"]:
        return "not_listed"
    return None


def _make_entry(
    at: datetime,
    number: str,
    row: dict[str, Any] | None,
    has_daily_report: bool,
) -> dict[str, Any]:
    day = at.date().isoformat()
    if row is None:
        # 当日有日报却没有该小时证据：视为证据缺失，同样不能确认该号。
        absent_reason = "no_evidence" if has_daily_report else "no_daily_report"
        entry: dict[str, Any] = {
            "at": format_hour(at),
            "day": day,
            "hour": at.hour,
            "status": None,
            "ok": False,
            "listed": False,
            "has_daily_report": has_daily_report,
            "danger_numbers": [],
            "missing_teams": [],
            "conflict_numbers": [],
            "evidence_version": None,
            "reason": absent_reason,
            "reason_text": core.REASON_TEXT.get(absent_reason, absent_reason),
            "confirmed": False,
            "_absent_reason": absent_reason,
        }
        return entry

    numbers = sorted({core.number_key(n) for n in row.get("danger_numbers", [])})
    status = row["status"]
    listed = status == "ok" and core.number_key(number) in numbers
    entry = {
        "at": format_hour(at),
        "day": day,
        "hour": at.hour,
        "status": status,
        "ok": status == "ok",
        "listed": listed,
        "has_daily_report": True,
        "danger_numbers": numbers,
        "missing_teams": list(row.get("missing_teams", [])),
        "conflict_numbers": list(row.get("conflict_numbers", [])),
        "evidence_version": row.get("obligation_version"),
        "reason": None,
        "reason_text": None,
        "confirmed": listed,
        "_absent_reason": None,
    }
    entry["reason"] = _reason_for(entry)
    entry["reason_text"] = (
        core.REASON_TEXT.get(entry["reason"], entry["reason"]) if entry["reason"] else None
    )
    return entry


def _endpoint_detail(endpoint: str, entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "endpoint": endpoint,
        "endpoints": [endpoint],
        "at": entry["at"],
        "day": entry["day"],
        "hour": entry["hour"],
        "confirmed": entry["listed"],
        "status": entry["status"],
        "listed": entry["listed"],
        "reason": entry["reason"],
        "reason_text": entry["reason_text"],
        "danger_numbers": entry["danger_numbers"],
        "missing_teams": entry["missing_teams"],
        "conflict_numbers": entry["conflict_numbers"],
    }


def _hour_detail(entry: dict[str, Any], reason: str) -> dict[str, Any]:
    return {
        "at": entry["at"],
        "day": entry["day"],
        "hour": entry["hour"],
        "reason": reason,
        "reason_text": core.REASON_TEXT.get(reason, reason),
        "status": entry["status"],
        "danger_numbers": entry["danger_numbers"],
        "missing_teams": entry["missing_teams"],
        "conflict_numbers": entry["conflict_numbers"],
    }


def build_continuity_result(
    section: str,
    danger_number: str,
    start: datetime,
    end: datetime,
    evidence: dict[tuple[str, int], dict[str, Any]],
    day_versions: dict[str, int],
) -> dict[str, Any]:
    """由同一已提交状态的证据行判定接续情况。"""
    number = core.number_key(danger_number)
    ats = iter_hours(start, end)
    entries = [
        _make_entry(
            at,
            number,
            evidence.get((at.date().isoformat(), at.hour)),
            at.date().isoformat() in day_versions,
        )
        for at in ats
    ]

    start_entry, end_entry = entries[0], entries[-1]

    # 1) 端点必须先确认：正常结果且列出该号。
    grouped: dict[str, dict[str, Any]] = {}
    for label, entry in (("start", start_entry), ("end", end_entry)):
        if entry["listed"]:
            continue
        detail = grouped.get(entry["at"])
        if detail is None:
            detail = _endpoint_detail(label, entry)
            grouped[entry["at"]] = detail
        elif label not in detail["endpoints"]:
            detail["endpoints"].append(label)
    unconfirmed = list(grouped.values())

    # 2) 端点确认后，区间内正常小时未列该号 => 曾中断（优先于“待补证”）。
    unlisted = [e for e in entries if e["ok"] and not e["listed"]]
    interruption = (
        _hour_detail(unlisted[0], "not_listed")
        if not unconfirmed and unlisted
        else None
    )

    # 3) 其余异常小时（缺报/冲突/无日报/证据缺失）=> 待补证。
    pending = [e for e in entries if not e["ok"]]
    first_pending = _hour_detail(pending[0], pending[0]["reason"]) if pending else None

    if unconfirmed:
        verdict = "endpoints_unconfirmed"
    elif interruption is not None:
        verdict = "interrupted"
    elif pending:
        verdict = "pending"
    else:
        verdict = "continuous"

    days: dict[str, dict[str, Any]] = {}
    for entry in entries:
        info = days.setdefault(
            entry["day"],
            {
                "day": entry["day"],
                "has_daily_report": entry["day"] in day_versions,
                "obligation_version": day_versions.get(entry["day"]),
                "hours_checked": 0,
            },
        )
        info["hours_checked"] += 1

    return {
        "section": section,
        "danger_number": number,
        "start": format_hour(start),
        "end": format_hour(end),
        "checked_start": format_hour(start),
        "checked_end": format_hour(end),
        "hours_checked": len(entries),
        "verdict": verdict,
        "verdict_text": core.VERDICT_TEXT.get(verdict, verdict),
        "continuous": verdict == "continuous",
        "interrupted": verdict == "interrupted",
        "endpoints_confirmed": not unconfirmed,
        "start_confirmed": start_entry["listed"],
        "end_confirmed": end_entry["listed"],
        "endpoints": {
            "start": _endpoint_detail("start", start_entry),
            "end": _endpoint_detail("end", end_entry),
        },
        "unconfirmed_endpoints": unconfirmed,
        "interruption": interruption,
        # 仅“待补证”判定时给出最早小时；中断判定优先，另有 pending_hours 供审计。
        "first_pending": first_pending if verdict == "pending" else None,
        "pending_hours": [_hour_detail(e, e["reason"]) for e in pending],
        "unlisted_hours": [_hour_detail(e, "not_listed") for e in unlisted],
        "hours": _compact_entries(entries),
        "evidence": {
            "source": "continuity_evidence",
            "isolation": "single_read_transaction",
            "days": list(days.values()),
            "digest": _digest(entries),
        },
    }
