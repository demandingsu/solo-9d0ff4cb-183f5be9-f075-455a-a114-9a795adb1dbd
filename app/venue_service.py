"""场表 / 换场业务逻辑。

规则落点：

* 每轮只能登记一次场表：最多 6 间教室（含备用），每场填写初始教室与当天
  起止分钟；同一教室时间重叠的场次拒绝登记，首尾相接允许。
* 登记停用后，该教室的场次**立即**标为待换场（``needs_reassign=1``），
  教室标记为 inactive，已登记的停用持续生效。
* 补排只处理待换场场次，固定时段照用，在“补排入账当时”可用（未停用）的
  教室中安排尽可能多的场次，并列出没排上的。
* 补排与停用撞在一起时按入账先后办理：所有写事务由 ``db.transaction`` 的
  进程内写锁串行，补排拿到的是此前停用已提交后的教室可用性。
* 补排写入失败（事务异常）整体回滚，沿用补排前的场表；此前已入账的停用
  不受影响（各自独立事务）。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable

from . import scheduling
from .db import get_conn, transaction
from .schemas import ScheduleCreate

# 测试注入点：提交前回调（用于制造补排写入失败），生产路径为 None
BeforeCommit = Callable[[sqlite3.Connection], None] | None


class ServiceError(Exception):
    """业务校验失败（映射为 HTTP 4xx）。"""

    def __init__(self, status_code: int, message: str):
        self.status_code = status_code
        super().__init__(message)


def _load_round(conn: sqlite3.Connection, round_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM rounds WHERE id = ?", (round_id,)).fetchone()
    if row is None:
        raise ServiceError(404, f"round {round_id} not found")
    return row


def _require_schedule(conn: sqlite3.Connection, round_id: int) -> None:
    _load_round(conn, round_id)
    has = conn.execute(
        "SELECT 1 FROM venues WHERE round_id = ? LIMIT 1", (round_id,)
    ).fetchone()
    if not has:
        raise ServiceError(404, f"round {round_id} has no registered venue schedule")


# ---------------------------------------------------------------- 场表登记

def register_schedule(round_id: int, payload: ScheduleCreate) -> dict:
    with transaction() as conn:
        _load_round(conn, round_id)
        if conn.execute(
            "SELECT 1 FROM venues WHERE round_id = ? LIMIT 1", (round_id,)
        ).fetchone():
            raise ServiceError(
                409, f"round {round_id} already has a registered venue schedule"
            )

        match_rows = conn.execute(
            "SELECT id, idx FROM matches WHERE round_id = ? ORDER BY idx", (round_id,)
        ).fetchall()
        match_count = len(match_rows)
        match_ids = {r["idx"]: r["id"] for r in match_rows}
        venue_count = len(payload.venues)

        # 1) 每场都要登记且不重复；教室下标都在已登记教室范围内
        assigned_match: list[int] = []
        for a in payload.assignments:
            if a.match_idx not in match_ids:
                raise ServiceError(422, f"unknown match_idx {a.match_idx}")
            if a.venue_idx >= venue_count:
                raise ServiceError(
                    422, f"venue_idx {a.venue_idx} not present in venues list"
                )
            assigned_match.append(a.match_idx)
        if len(set(assigned_match)) != len(assigned_match):
            raise ServiceError(422, "each match must be assigned exactly once")
        if sorted(assigned_match) != list(range(match_count)):
            raise ServiceError(
                422, "assignments must cover every match of the round exactly once"
            )

        # 2) 同一教室时间重叠拒绝；首尾相接允许（半开区间判定）
        per_room: dict[int, list[tuple[int, int, int]]] = {}
        for a in payload.assignments:
            per_room.setdefault(a.venue_idx, []).append(
                (a.match_idx, a.start_minute, a.end_minute)
            )
        for room_idx, slots in per_room.items():
            slots.sort(key=lambda x: x[1])
            for (m1, s1, e1), (m2, s2, e2) in zip(slots, slots[1:]):
                if scheduling.overlaps(s1, e1, s2, e2):
                    raise ServiceError(
                        422,
                        f"matches {m1} and {m2} overlap in venue {room_idx}; "
                        "back-to-back is allowed but overlapping slots are not",
                    )

        # 3) 落库
        venue_pk: dict[int, int] = {}
        for v in payload.venues:
            cur = conn.execute(
                "INSERT INTO venues(round_id, idx, name, is_backup, active) "
                "VALUES (?, ?, ?, ?, 1)",
                (round_id, v.idx, v.name, 1 if v.is_backup else 0),
            )
            venue_pk[v.idx] = cur.lastrowid
        for a in payload.assignments:
            conn.execute(
                "UPDATE matches SET venue_id = ?, start_minute = ?, end_minute = ?, "
                "needs_reassign = 0 WHERE id = ?",
                (venue_pk[a.venue_idx], a.start_minute, a.end_minute,
                 match_ids[a.match_idx]),
            )
        conn.execute(
            "INSERT INTO event_log(round_id, kind, detail) VALUES (?, ?, ?)",
            (round_id, "venue_schedule_registered",
             json.dumps({"venues": venue_count, "matches": match_count})),
        )
    return get_schedule(round_id)


# ---------------------------------------------------------------- 教室停用

def deactivate_venue(round_id: int, venue_idx: int) -> dict:
    with transaction() as conn:
        _require_schedule(conn, round_id)
        venue = conn.execute(
            "SELECT * FROM venues WHERE round_id = ? AND idx = ?",
            (round_id, venue_idx),
        ).fetchone()
        if venue is None:
            raise ServiceError(404, f"venue {venue_idx} not found in round {round_id}")

        already_inactive = venue["active"] == 0
        conn.execute(
            "UPDATE venues SET active = 0, "
            "deactivated_at = COALESCE(deactivated_at, datetime('now')) WHERE id = ?",
            (venue["id"],),
        )
        # 立即：该教室的场次全部标为待换场（重复停用幂等，标记保持不变）
        affected = conn.execute(
            "UPDATE matches SET needs_reassign = 1 "
            "WHERE round_id = ? AND venue_id = ?",
            (round_id, venue["id"]),
        ).rowcount
        if not already_inactive:
            conn.execute(
                "INSERT INTO event_log(round_id, kind, detail) VALUES (?, ?, ?)",
                (round_id, "venue_deactivated",
                 json.dumps({"venue_idx": venue_idx, "matches_flagged": affected})),
            )
    return get_schedule(round_id)


# ---------------------------------------------------------------- 补排

def reassign(round_id: int, before_commit: BeforeCommit = None) -> dict:
    """对待换场场次补排；写入失败整体回滚，场表沿用补排前状态。"""
    with transaction() as conn:
        _require_schedule(conn, round_id)

        pending_rows = conn.execute(
            """
            SELECT m.idx AS match_idx, m.id AS match_id, m.start_minute, m.end_minute,
                   v.idx AS venue_idx
            FROM matches m JOIN venues v ON v.id = m.venue_id
            WHERE m.round_id = ? AND m.needs_reassign = 1
            ORDER BY m.idx
            """,
            (round_id,),
        ).fetchall()

        available = conn.execute(
            "SELECT id, idx FROM venues WHERE round_id = ? AND active = 1 ORDER BY idx",
            (round_id,),
        ).fetchall()
        available_idx = [r["idx"] for r in available]
        available_pk_by_idx = {r["idx"]: r["id"] for r in available}

        if not pending_rows:
            # 无待换场：原样返回，不写任何场表数据
            return {
                "round_id": round_id,
                "moved": {},
                "unscheduled": [],
                "available_venue_indices": available_idx,
                "nothing_to_do": True,
            }

        # 待排场次（时段照用）；算法内部按“可用教室列表位置”编号，
        # 每间可用教室被“不动的场次”占用的固定区间
        jobs = [(r["match_idx"], r["start_minute"], r["end_minute"]) for r in pending_rows]
        eligible = [list(range(len(available_idx))) for _ in pending_rows]
        static_busy: list[list[tuple[int, int]]] = [[] for _ in available_idx]
        fixed = conn.execute(
            """
            SELECT v.idx AS venue_idx, m.start_minute, m.end_minute
            FROM matches m JOIN venues v ON v.id = m.venue_id
            WHERE m.round_id = ? AND m.needs_reassign = 0
            ORDER BY m.idx
            """,
            (round_id,),
        ).fetchall()
        pos_by_idx = {idx: pos for pos, idx in enumerate(available_idx)}
        for r in fixed:
            static_busy[pos_by_idx[r["venue_idx"]]].append(
                (r["start_minute"], r["end_minute"])
            )

        assignment, unscheduled = scheduling.max_schedule(
            jobs,
            room_count=len(available_idx),
            eligible=eligible,
            static_busy=static_busy,
        )
        # 算法返回的是“可用教室列表位置”，换算回教室下标
        moved = {match_idx: available_idx[room_pos] for match_idx, room_pos in assignment.items()}

        for r in pending_rows:
            if r["match_idx"] in moved:
                conn.execute(
                    "UPDATE matches SET venue_id = ?, needs_reassign = 0 WHERE id = ?",
                    (available_pk_by_idx[moved[r["match_idx"]]], r["match_id"]),
                )
            # 排不上的保持 needs_reassign = 1，教室与时段不动

        conn.execute(
            "INSERT INTO event_log(round_id, kind, detail) VALUES (?, ?, ?)",
            (round_id, "reassignment",
             json.dumps({
                 "pending": len(pending_rows),
                 "moved": moved,
                 "unscheduled": unscheduled,
                 "available_venues": available_idx,
             }, sort_keys=True)),
        )

        # 测试注入点：在提交前制造失败，验证整笔回滚
        if before_commit is not None:
            before_commit(conn)

    return {
        "round_id": round_id,
        "moved": {str(k): v for k, v in sorted(moved.items())},
        "unscheduled": unscheduled,
        "available_venue_indices": available_idx,
        "nothing_to_do": False,
    }


# ---------------------------------------------------------------- 查询

def get_schedule(round_id: int) -> dict:
    with get_conn() as conn:
        _require_schedule(conn, round_id)
        venues = [
            {
                "idx": r["idx"],
                "name": r["name"],
                "is_backup": bool(r["is_backup"]),
                "active": bool(r["active"]),
                "deactivated_at": r["deactivated_at"],
            }
            for r in conn.execute(
                "SELECT * FROM venues WHERE round_id = ? ORDER BY idx", (round_id,)
            )
        ]
        name_by_pk = {
            r["id"]: r["name"]
            for r in conn.execute("SELECT id, name FROM venues WHERE round_id = ?",
                                  (round_id,))
        }
        idx_by_pk = {
            r["id"]: r["idx"]
            for r in conn.execute("SELECT id, idx FROM venues WHERE round_id = ?",
                                  (round_id,))
        }
        assignments = []
        for m in conn.execute(
            """
            SELECT m.* FROM matches m
            WHERE m.round_id = ? AND m.venue_id IS NOT NULL ORDER BY m.idx
            """,
            (round_id,),
        ):
            assignments.append({
                "match_idx": m["idx"],
                "label": m["label"],
                "venue_idx": idx_by_pk.get(m["venue_id"]),
                "venue_name": name_by_pk.get(m["venue_id"]),
                "start_minute": m["start_minute"],
                "end_minute": m["end_minute"],
                "needs_reassign": bool(m["needs_reassign"]),
            })
        return {"round_id": round_id, "venues": venues, "assignments": assignments}


def pending_reassign(round_id: int) -> list[dict]:
    with get_conn() as conn:
        _require_schedule(conn, round_id)
        rows = conn.execute(
            """
            SELECT m.idx, m.label, m.start_minute, m.end_minute,
                   v.idx AS venue_idx, v.name AS venue_name
            FROM matches m JOIN venues v ON v.id = m.venue_id
            WHERE m.round_id = ? AND m.needs_reassign = 1
            ORDER BY m.idx
            """,
            (round_id,),
        ).fetchall()
        return [
            {
                "match_idx": r["idx"],
                "label": r["label"],
                "venue_idx": r["venue_idx"],
                "venue_name": r["venue_name"],
                "start_minute": r["start_minute"],
                "end_minute": r["end_minute"],
            }
            for r in rows
        ]
