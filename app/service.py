"""应用用例：应报表 / 报单的递增版号受理、增量重算与日报读取。"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from . import continuity, core, db, evidence
from .errors import NotFound, PayloadError, VersionConflict


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ------------------------------------------------------------------ helpers

def _loads(raw: str) -> Any:
    return json.loads(raw)


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _check_version(supplied: int | None, latest: int, label: str) -> int:
    if supplied is None:
        return latest + 1
    if supplied <= latest:
        raise VersionConflict(
            f"{label}版号必须严格递增：当前最新为 v{latest}，收到 v{supplied}",
            details={"latest_version": latest, "supplied_version": supplied},
        )
    return supplied


def get_latest_obligation(conn: sqlite3.Connection, section: str, day: str) -> sqlite3.Row | None:
    return conn.execute(
        """SELECT version, hours_json, created_at
             FROM obligation_versions
            WHERE section = ? AND day = ?
            ORDER BY version DESC LIMIT 1""",
        (section, day),
    ).fetchone()


def get_latest_report_row(
    conn: sqlite3.Connection, section: str, day: str, team: str
) -> sqlite3.Row | None:
    return conn.execute(
        """SELECT version, hours_json, created_at
             FROM report_versions
            WHERE section = ? AND day = ? AND team = ?
            ORDER BY version DESC LIMIT 1""",
        (section, day, team),
    ).fetchone()


def _latest_report_map(
    conn: sqlite3.Connection, section: str, day: str, team: str
) -> dict[str, Any] | None:
    row = get_latest_report_row(conn, section, day, team)
    return _loads(row["hours_json"]) if row is not None else None


def _latest_report_maps(
    conn: sqlite3.Connection, section: str, day: str, teams: list[str] | set[str]
) -> dict[str, dict[str, Any] | None]:
    return {team: _latest_report_map(conn, section, day, team) for team in teams}


# ------------------------------------------------------------------ recompute

def recompute_hours(
    conn: sqlite3.Connection,
    section: str,
    day: str,
    hours: list[int],
    obligation_hours: dict[str, list[str]],
    obligation_version: int,
) -> None:
    """在当前事务内重算并整体覆盖指定小时的物化结果（不沿用旧数）。"""
    if not hours:
        return
    all_teams: set[str] = set()
    for h in hours:
        all_teams.update(obligation_hours[str(h)])
    maps = _latest_report_maps(conn, section, day, all_teams)
    now = utc_now_iso()

    for h in hours:
        teams = obligation_hours[str(h)]
        result = core.compute_hour_result(h, teams, maps)
        conn.execute(
            """
            INSERT INTO hourly_result
                (section, day, hour, obligation_version, status,
                 danger_count, result_json, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(section, day, hour) DO UPDATE SET
                obligation_version = excluded.obligation_version,
                status             = excluded.status,
                danger_count       = excluded.danger_count,
                result_json        = excluded.result_json,
                updated_at         = excluded.updated_at
            """,
            (
                section, day, h, obligation_version, result["status"],
                result["danger_count"], _dumps(result), now,
            ),
        )
        # 接续证据与小时结果在同一事务内更新；内容没变的小时不动。
        evidence.sync_row(
            conn,
            section,
            day,
            h,
            evidence.payload_from_result(result),
            obligation_version,
            now,
        )


def _build_daily_report(
    conn: sqlite3.Connection,
    section: str,
    day: str,
    obligation_row: sqlite3.Row | None = None,
) -> dict[str, Any]:
    """只读取 obligation_versions 与物化 hourly_result，绝不碰 report_versions。"""
    if obligation_row is None:
        obligation_row = get_latest_obligation(conn, section, day)
    if obligation_row is None:
        raise NotFound(f"河段 {section} 在 {day}（UTC）尚无应报表")

    ob_version = obligation_row["version"]
    rows = conn.execute(
        """SELECT result_json FROM hourly_result
            WHERE section = ? AND day = ? ORDER BY hour ASC""",
        (section, day),
    ).fetchall()
    hours = [_loads(r["result_json"]) for r in rows]

    # 不变量：应报表受理时已在同一事务内物化全部 24 小时。
    by_hour = {h["hour"]: h for h in hours}
    hours = [by_hour[h] for h in range(24) if h in by_hour]

    summary = {
        "hours_total": 24,
        "hours_materialized": len(hours),
        "ok_hours": sum(1 for h in hours if h["status"] == "ok"),
        "zero_hours": sum(
            1 for h in hours if h["status"] == "ok" and (h["danger_count"] or 0) == 0
        ),
        "missing_hours": sum(1 for h in hours if "missing" in h["status"]),
        "conflict_hours": sum(1 for h in hours if "conflict" in h["status"]),
        "abnormal_hours": sum(1 for h in hours if h["status"] != "ok"),
        "total_danger_count": sum(h["danger_count"] or 0 for h in hours),
    }

    return {
        "section": section,
        "day": day,
        "date": day,
        "obligation_version": ob_version,
        "version": ob_version,
        "generated_at": utc_now_iso(),
        "hours": hours,
        "hours_by_hour": {str(h["hour"]): h for h in hours},
        "summary": summary,
    }


# ------------------------------------------------------------------ obligation use case

def submit_obligation(
    section: str,
    day: str,
    hours: dict[str, list[str]],
    supplied_version: int | None = None,
) -> dict[str, Any]:
    now = utc_now_iso()
    with db.write_transaction() as conn:
        row = get_latest_obligation(conn, section, day)
        latest_version = row["version"] if row is not None else 0
        version = _check_version(supplied_version, latest_version, "应报表")
        old_hours = _loads(row["hours_json"]) if row is not None else None

        changed = core.obligation_changed_hours(old_hours, hours)
        if old_hours is None:
            changes = [{"hour": h, "reason": "initial_obligation"} for h in changed]
        else:
            changes = [{"hour": h, "reason": "obligation_teams_changed"} for h in changed]

        conn.execute(
            """INSERT INTO obligation_versions (section, day, version, hours_json, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (section, day, version, _dumps(hours), now),
        )

        # 与应报表写入在同一事务：日报重算同时生效，失败整体回滚。
        recompute_hours(conn, section, day, changed, hours, version)
        daily_report = _build_daily_report(conn, section, day)

    return {
        "accepted": True,
        "section": section,
        "day": day,
        "version": version,
        "latest_version": version,
        "previous_version": latest_version or None,
        "recomputed_hours": changed,
        "changes": changes,
        "hours": hours,
        "daily_report": daily_report,
    }


def get_obligation(section: str, day: str) -> dict[str, Any]:
    with db.read_connection() as conn:
        row = get_latest_obligation(conn, section, day)
        if row is None:
            raise NotFound(f"河段 {section} 在 {day}（UTC）尚无应报表")
        return {
            "section": section,
            "day": day,
            "version": row["version"],
            "created_at": row["created_at"],
            "hours": _loads(row["hours_json"]),
        }


# ------------------------------------------------------------------ report use case

def submit_report(
    section: str,
    day: str,
    team: str,
    hours_map: dict[str, list[dict[str, str | None]]],
    supplied_version: int | None = None,
) -> dict[str, Any]:
    now = utc_now_iso()
    with db.write_transaction() as conn:
        row = get_latest_report_row(conn, section, day, team)
        latest_version = row["version"] if row is not None else 0
        version = _check_version(supplied_version, latest_version, f"队伍 {team} 报单")
        old_map = _loads(row["hours_json"]) if row is not None else None

        content_changed = core.report_changed_hours(old_map, hours_map)

        conn.execute(
            """INSERT INTO report_versions (section, day, team, version, hours_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (section, day, team, version, _dumps(hours_map), now),
        )

        # 只有该队当前负责、且实报内容确实变化的小时才重算。
        ob_row = get_latest_obligation(conn, section, day)
        recomputed: list[int] = []
        skipped_not_responsible: list[int] = []
        if ob_row is not None:
            ob_hours = _loads(ob_row["hours_json"])
            for h in content_changed:
                if team in ob_hours[str(h)]:
                    recomputed.append(h)
                else:
                    skipped_not_responsible.append(h)
            recompute_hours(
                conn, section, day, recomputed, ob_hours, ob_row["version"]
            )
            daily_report: dict[str, Any] | None = _build_daily_report(
                conn, section, day, ob_row
            )
        else:
            daily_report = None

    return {
        "accepted": True,
        "section": section,
        "day": day,
        "team": team,
        "version": version,
        "latest_version": version,
        "previous_version": latest_version or None,
        "content_changed_hours": content_changed,
        "recomputed_hours": recomputed,
        "skipped_not_responsible_hours": skipped_not_responsible,
        "reported_hours": sorted(int(k) for k in hours_map),
        "daily_report": daily_report,
    }


def get_team_report(
    section: str, day: str, team: str, all_versions: bool = False
) -> dict[str, Any]:
    with db.read_connection() as conn:
        if all_versions:
            rows = conn.execute(
                """SELECT version, hours_json, created_at FROM report_versions
                    WHERE section=? AND day=? AND team=? ORDER BY version DESC""",
                (section, day, team),
            ).fetchall()
            if not rows:
                raise NotFound(f"队伍 {team} 在 {section} / {day} 没有报单")
            return {
                "section": section,
                "day": day,
                "team": team,
                "versions": [
                    {
                        "version": r["version"],
                        "created_at": r["created_at"],
                        "hours": _loads(r["hours_json"]),
                    }
                    for r in rows
                ],
            }

        row = get_latest_report_row(conn, section, day, team)
        if row is None:
            raise NotFound(f"队伍 {team} 在 {section} / {day} 没有报单")
        return {
            "section": section,
            "day": day,
            "team": team,
            "version": row["version"],
            "created_at": row["created_at"],
            "hours": _loads(row["hours_json"]),
        }


# ------------------------------------------------------------------ daily report reads

def get_daily_report(section: str, day: str, hour: int | None = None) -> dict[str, Any]:
    with db.read_connection() as conn:
        report = _build_daily_report(conn, section, day)
    if hour is not None:
        matched = [h for h in report["hours"] if h["hour"] == hour]
        report["hours"] = matched
        report["hours_by_hour"] = {str(hour): matched[0]} if matched else {}
    return report


def get_hour_report(section: str, day: str, hour: int) -> dict[str, Any]:
    with db.read_connection() as conn:
        ob = get_latest_obligation(conn, section, day)
        if ob is None:
            raise NotFound(f"河段 {section} 在 {day}（UTC）尚无应报表")
        row = conn.execute(
            """SELECT result_json FROM hourly_result
                WHERE section=? AND day=? AND hour=?""",
            (section, day, hour),
        ).fetchone()
        if row is None:
            raise NotFound(f"{section} {day} {hour}时 的结果尚未生成")
        return _loads(row["result_json"])


# ------------------------------------------------------------------ continuity check

def _day_version_map(
    conn: sqlite3.Connection, section: str, days: list[str]
) -> dict[str, int]:
    if not days:
        return {}
    placeholders = ",".join("?" for _ in days)
    rows = conn.execute(
        f"""SELECT day, MAX(version) AS version
              FROM obligation_versions
             WHERE section = ? AND day IN ({placeholders})
             GROUP BY day""",
        [section, *days],
    ).fetchall()
    return {r["day"]: r["version"] for r in rows}


def _load_evidence(
    conn: sqlite3.Connection, section: str, days: list[str]
) -> dict[tuple[str, int], dict[str, Any]]:
    if not days:
        return {}
    placeholders = ",".join("?" for _ in days)
    rows = conn.execute(
        f"""SELECT day, hour, status, danger_numbers, missing_teams,
                   conflict_numbers, obligation_version
              FROM continuity_evidence
             WHERE section = ? AND day IN ({placeholders})""",
        [section, *days],
    ).fetchall()
    return {
        (r["day"], r["hour"]): {
            "status": r["status"],
            "danger_numbers": json.loads(r["danger_numbers"]),
            "missing_teams": json.loads(r["missing_teams"]),
            "conflict_numbers": json.loads(r["conflict_numbers"]),
            "obligation_version": r["obligation_version"],
        }
        for r in rows
    }


def check_continuity(
    section: str,
    danger_number: str,
    start: datetime,
    end: datetime,
) -> dict[str, Any]:
    """核查某险情号在两个 UTC 整点之间是否连续存在。

    只读预先整理的接续证据（不重扫报单），所有查询在同一个只读事务里完成，
    保证一次核查看到同一已提交状态。
    """
    if end < start:
        raise PayloadError(
            f"结束整点 {continuity.format_hour(end)} 早于开始整点 "
            f"{continuity.format_hour(start)}"
        )
    span_hours = int((end - start).total_seconds() // 3600) + 1
    if span_hours > core.MAX_CONTINUITY_HOURS:
        raise PayloadError(
            f"核查区间过长：{span_hours} 小时，最多 {core.MAX_CONTINUITY_HOURS} 小时"
        )

    days = sorted({at.date().isoformat() for at in continuity.iter_hours(start, end)})
    with db.read_transaction() as conn:
        rows = _load_evidence(conn, section, days)
        versions = _day_version_map(conn, section, days)

    return continuity.build_continuity_result(
        section, danger_number, start, end, rows, versions
    )
