"""接续证据的构造、比较与落库。

证据是“已提交小时结果”的紧凑快照：
- 正常小时保存所列险情号（用于判断某号在该小时是否被确认）；
- 异常小时只保存状态、缺报队伍与冲突号（用于说明“待补证”的原因）。

证据行与 `hourly_result` 在同一个写事务里更新；内容没变的小时不重写。
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from . import core


def payload_from_result(result: dict[str, Any]) -> dict[str, Any]:
    """把小时结果压成证据内容（与 result_json 的冗余字段解耦）。"""
    status = result["status"]
    numbers = (
        sorted({core.number_key(d["number"]) for d in result.get("dangers", [])})
        if status == "ok"
        else []
    )
    return {
        "status": status,
        "danger_numbers": numbers,
        "missing_teams": list(result.get("missing_teams") or []),
        "conflict_numbers": sorted(result.get("conflict_numbers") or []),
    }


def row_from_payload(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "status": row["status"],
        "danger_numbers": json.loads(row["danger_numbers"]),
        "missing_teams": json.loads(row["missing_teams"]),
        "conflict_numbers": json.loads(row["conflict_numbers"]),
    }


def is_same(existing: dict[str, Any] | None, new: dict[str, Any]) -> bool:
    return existing == new


def _loads_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return row_from_payload(row)


def sync_row(
    conn: sqlite3.Connection,
    section: str,
    day: str,
    hour: int,
    payload: dict[str, Any],
    obligation_version: int,
    now: str,
) -> bool:
    """仅当证据内容有变时写入；返回是否真的写了。"""
    existing = _loads_row(
        conn.execute(
            """SELECT status, danger_numbers, missing_teams, conflict_numbers
                 FROM continuity_evidence
                WHERE section = ? AND day = ? AND hour = ?""",
            (section, day, hour),
        ).fetchone()
    )
    if is_same(existing, payload):
        return False
    conn.execute(
        """
        INSERT INTO continuity_evidence
            (section, day, hour, status, danger_numbers, missing_teams,
             conflict_numbers, obligation_version, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(section, day, hour) DO UPDATE SET
            status             = excluded.status,
            danger_numbers     = excluded.danger_numbers,
            missing_teams      = excluded.missing_teams,
            conflict_numbers   = excluded.conflict_numbers,
            obligation_version = excluded.obligation_version,
            updated_at         = excluded.updated_at
        """,
        (
            section, day, hour, payload["status"],
            json.dumps(payload["danger_numbers"], ensure_ascii=False),
            json.dumps(payload["missing_teams"], ensure_ascii=False),
            json.dumps(payload["conflict_numbers"], ensure_ascii=False),
            obligation_version, now,
        ),
    )
    return True


def backfill(conn: sqlite3.Connection) -> int:
    """为已有日报补齐缺失的证据行（升级旧库 / 启动迁移用）。

    只补没有证据的 (河段, 日, 小时)，绝不覆盖写路径已维护的证据。
    """
    rows = conn.execute(
        """SELECT h.section, h.day, h.hour, h.obligation_version,
                  h.result_json, h.updated_at
             FROM hourly_result h
            WHERE NOT EXISTS (
                  SELECT 1 FROM continuity_evidence e
                   WHERE e.section = h.section
                     AND e.day = h.day
                     AND e.hour = h.hour
            )"""
    ).fetchall()
    inserted = 0
    for row in rows:
        result = json.loads(row["result_json"])
        payload = payload_from_result(result)
        conn.execute(
            """INSERT INTO continuity_evidence
                   (section, day, hour, status, danger_numbers, missing_teams,
                    conflict_numbers, obligation_version, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(section, day, hour) DO NOTHING""",
            (
                row["section"], row["day"], row["hour"], payload["status"],
                json.dumps(payload["danger_numbers"], ensure_ascii=False),
                json.dumps(payload["missing_teams"], ensure_ascii=False),
                json.dumps(payload["conflict_numbers"], ensure_ascii=False),
                row["obligation_version"], row["updated_at"],
            ),
        )
        inserted += 1
    return inserted
