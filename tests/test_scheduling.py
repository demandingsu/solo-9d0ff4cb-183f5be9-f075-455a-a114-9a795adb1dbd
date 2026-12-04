"""补排算法测试：最大基数对拍暴力枚举，边界区间与确定性。"""

from __future__ import annotations

import itertools
import random

from app.scheduling import max_schedule, overlaps


def brute_force_max(
    jobs: list[tuple[int, int, int]],
    room_count: int,
    eligible: list[list[int]],
    static_busy: list[list[tuple[int, int]]] | None = None,
) -> tuple[int, dict[int, int]]:
    """枚举每个场次的教室选择（含不排），求最大可行分配。"""
    static_busy = static_busy or [[] for _ in range(room_count)]
    best_n = -1
    best_assign: dict[int, int] = {}
    choices = [[None, *r] for r in eligible]
    for combo in itertools.product(*choices):
        room_busy: list[list[tuple[int, int]]] = [
            list(static_busy[r]) for r in range(room_count)
        ]
        assign: dict[int, int] = {}
        ok = True
        for j, room in enumerate(combo):
            if room is None:
                continue
            idx, start, end = jobs[j]
            if any(overlaps(start, end, s, e) for s, e in room_busy[room]):
                ok = False
                break
            room_busy[room].append((start, end))
            assign[idx] = room
        if ok and len(assign) > best_n:
            best_n = len(assign)
            best_assign = dict(assign)
    return best_n, best_assign


def make_random_instance(rng: random.Random):
    room_count = rng.randint(1, 4)
    n = rng.randint(0, 7)
    jobs: list[tuple[int, int, int]] = []
    for i in range(n):
        start = rng.randint(0, 10) * 10
        length = rng.choice([20, 30, 40])
        jobs.append((i, start, start + length))
    eligible = []
    for _ in range(n):
        k = rng.randint(1, room_count)
        eligible.append(sorted(rng.sample(range(room_count), k)))
    static_busy = [[] for _ in range(room_count)]
    for r in range(room_count):
        for _ in range(rng.randint(0, 1)):
            s = rng.randint(0, 8) * 10
            static_busy[r].append((s, s + rng.choice([20, 30])))
    return jobs, room_count, eligible, static_busy


def test_matches_brute_force_on_random_instances():
    rng = random.Random(20261204)
    for _ in range(300):
        jobs, room_count, eligible, static_busy = make_random_instance(rng)
        assignment, unscheduled = max_schedule(jobs, room_count, eligible, static_busy)
        # 解本身必须可行
        seen: dict[int, list[tuple[int, int]]] = {r: list(static_busy[r]) for r in range(room_count)}
        for j, room in assignment.items():
            start, end = next((s, e) for idx, s, e in jobs if idx == j)
            assert room in eligible[next(k for k, (idx, _, _) in enumerate(jobs) if idx == j)]
            assert not any(overlaps(start, end, s, e) for s, e in seen[room])
            seen[room].append((start, end))
        # 最大数与暴力枚举一致
        best_n, _ = brute_force_max(jobs, room_count, eligible, static_busy)
        assert len(assignment) == best_n
        assert sorted(unscheduled) == sorted(
            idx for idx, _, _ in jobs if idx not in assignment
        )


def test_back_to_back_is_allowed_in_same_room():
    # 同一教室两场首尾相接（480-540, 540-600），都应排进同一间
    jobs = [(0, 480, 540), (1, 540, 600)]
    assignment, unscheduled = max_schedule(jobs, 1, [[0], [0]])
    assert assignment == {0: 0, 1: 0}
    assert unscheduled == []
    assert overlaps(480, 540, 540, 600) is False


def test_overlapping_jobs_sharing_one_room_leave_one_unscheduled():
    # 两间重叠场次、一间教室：只能排一间，另一场进入未排上列表
    jobs = [(0, 480, 560), (1, 500, 600)]
    assignment, unscheduled = max_schedule(jobs, 1, [[0], [0]])
    assert len(assignment) == 1
    assert unscheduled == [1]  # 同分优先场次下标小的 0


def test_not_enough_rooms_reports_unscheduled():
    # 三场两两重叠、两间教室 → 最多排两场，排不上的列出
    jobs = [(0, 480, 600), (1, 490, 610), (2, 500, 620)]
    assignment, unscheduled = max_schedule(jobs, 2, [[0, 1], [0, 1], [0, 1]])
    assert len(assignment) == 2
    assert unscheduled == [2]


def test_eligibility_restricts_rooms():
    # 两场不重叠，但场次 1 只允许教室 0；静态占用挡住教室 0 的该时段 → 场次 1 排不上
    jobs = [(0, 480, 540), (1, 540, 600)]
    static_busy = [[(540, 600)], []]
    assignment, unscheduled = max_schedule(jobs, 2, [[0, 1], [0]], static_busy)
    assert 0 in assignment
    assert unscheduled == [1]


def test_static_busy_blocks_but_adjacent_fits():
    # 静态区间 [540,600)：首尾相接的 [480,540) 可排，重叠的 [550,580) 不可排
    jobs = [(0, 480, 540), (1, 550, 580)]
    static_busy = [[(540, 600)], []]
    assignment, unscheduled = max_schedule(jobs, 2, [[0, 1], [0]], static_busy)
    assert assignment[0] == 0
    assert unscheduled == [1]


def test_deterministic_result_across_calls():
    rng = random.Random(99)
    jobs, room_count, eligible, static_busy = make_random_instance(rng)
    first = max_schedule(jobs, room_count, eligible, static_busy)
    for _ in range(5):
        assert max_schedule(jobs, room_count, eligible, static_busy) == first


def test_empty_jobs():
    assert max_schedule([], 3, []) == ({}, [])
