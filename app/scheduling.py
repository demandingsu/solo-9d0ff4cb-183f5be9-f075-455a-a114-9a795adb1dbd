"""补排核心算法（纯函数，无 IO）。

补排要在多间教室、固定时段（场次时段不可移动）的前提下，把待换场的场次
重新安排到当时可用的教室，目标是**安排尽可能多的场次**，并列出排不上的。

判定规则（题目要求）：

* 同一教室中，时间区间**首尾相接可以**（一场结束分钟等于另一场开始分钟），
  只要区间内部不重叠即可；
* 每个待换场次只能进它允许的教室（登记场表后未停用的教室）。

规模很小：每轮最多 12 场、每轮场表最多 6 间教室，用带可行性剪枝的
记忆化 DFS 求最大基数分配；同分时按“场次下标优先、教室下标优先”的
固定顺序抉择，因此结果完全确定、可复现，不依赖随机种子。
"""

from __future__ import annotations

from typing import Sequence

# 一场待排比赛：(场次下标, 开始分钟, 结束分钟)
Job = tuple[int, int, int]
# 某间教室已占用的固定区间：(开始分钟, 结束分钟)
Busy = tuple[int, int]


def overlaps(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    """半开区间是否冲突。首尾相接（a_end == b_start）不算冲突。"""
    return a_start < b_end and b_start < a_end


def max_schedule(
    jobs: Sequence[Job],
    room_count: int,
    eligible: Sequence[Sequence[int]],
    static_busy: Sequence[Sequence[Busy]] = (),
) -> tuple[dict[int, int], list[int]]:
    """求能排入的最大场次集合及教室分配。

    :param jobs: 待排场次列表 ``(match_idx, start_minute, end_minute)``，
                 内部会按 (开始, 结束, 场次下标) 排序处理。
    :param room_count: 可用教室数（教室下标 0..room_count-1）。
    :param eligible: ``eligible[j]`` 给出第 j 个待排场次允许进入的教室下标列表
                     （按 ``jobs`` 传入顺序对齐）。
    :param static_busy: 每间教室已被“不动的场次”占用的区间，这些区间不参与
                        重排，但会挡住待排场次。
    :return: ``(分配表 match_idx -> room_idx, 排不上的 match_idx 列表)``。
             分配表大小即最大可排场次数；排不上的列表按场次下标升序。
    """
    if not jobs:
        return {}, []

    # 统一按开始时间排序，保证“占早不占晚”的剪枝与确定性
    order = sorted(range(len(jobs)), key=lambda j: (jobs[j][1], jobs[j][2], jobs[j][0]))
    ordered_jobs = [jobs[j] for j in order]
    ordered_eligible = [list(dict.fromkeys(eligible[j])) for j in order]
    busy_static: list[list[Busy]] = [
        sorted(static_busy[r]) if r < len(static_busy) else []
        for r in range(room_count)
    ]

    memo: dict[tuple, int] = {}

    def dfs(pos: int, busy_dyn: list[list[Busy]]) -> int:
        """返回从第 pos 个待排场次起最多还能排入多少场。"""
        if pos == len(ordered_jobs):
            return 0
        key = (pos, tuple(tuple(b) for b in busy_dyn))
        if key in memo:
            return memo[key]

        idx, start, end = ordered_jobs[pos]
        best = 0
        # 分支 1：本场排进某间允许且空闲的教室，教室下标小的优先（确定性）
        for r in ordered_eligible[pos]:
            if _conflicts(r, start, end, busy_dyn, busy_static):
                continue
            busy_dyn[r].append((start, end))
            busy_dyn[r].sort()
            rest = dfs(pos + 1, busy_dyn)
            busy_dyn[r].remove((start, end))
            best = max(best, 1 + rest)
            # 已达理论上界，不必再试其他教室
            if best == len(ordered_jobs) - pos:
                break

        # 分支 2：本场放弃；只有放弃后剩余场次仍可能更优时才走
        remaining = len(ordered_jobs) - pos - 1
        if remaining >= best:
            best = max(best, dfs(pos + 1, busy_dyn))

        memo[key] = best
        return best

    def _conflicts(
        room: int,
        start: int,
        end: int,
        busy_dyn: list[list[Busy]],
        busy_static: list[list[Busy]],
    ) -> bool:
        for s, e in (*busy_static[room], *busy_dyn[room]):
            if overlaps(start, end, s, e):
                return True
        return False

    # 先算最大数，再按同样的确定性顺序恢复一条最优分配
    busy_dyn: list[list[Busy]] = [[] for _ in range(room_count)]
    total = dfs(0, busy_dyn)

    assignment: dict[int, int] = {}
    busy_dyn = [[] for _ in range(room_count)]
    remaining_goal = total
    for pos in range(len(ordered_jobs)):
        idx, start, end = ordered_jobs[pos]
        for r in ordered_eligible[pos]:
            if _conflicts(r, start, end, busy_dyn, busy_static):
                continue
            busy_dyn[r].append((start, end))
            busy_dyn[r].sort()
            if 1 + dfs(pos + 1, busy_dyn) == remaining_goal:
                assignment[idx] = r
                remaining_goal -= 1
                break
            busy_dyn[r].remove((start, end))
        # 未排进任何教室表示最优解放弃本场，busy_dyn 保持不变继续下一场

    assert len(assignment) == total
    unscheduled = sorted(jobs[j][0] for j in order if jobs[j][0] not in assignment)
    return assignment, unscheduled
