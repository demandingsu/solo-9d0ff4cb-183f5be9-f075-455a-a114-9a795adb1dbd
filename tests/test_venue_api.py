"""场表/换场 API 测试：登记校验、停用待换场、补排最大化、入账顺序、回滚与重启。"""

from __future__ import annotations

import importlib
import threading

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = str(tmp_path / "test.db")
    monkeypatch.setenv("DEBATE_DB_PATH", db_path)
    from app import db, main, service, venue_service

    importlib.reload(db)
    importlib.reload(service)
    importlib.reload(venue_service)
    importlib.reload(main)
    db.init_db(db_path)
    with TestClient(main.app) as c:
        yield c


def make_round(n_matches: int = 4) -> dict:
    # n_matches 场，2*n_matches 支队（同队不重复对阵自己即可）
    teams = [{"name": f"队{i}", "forbidden": []} for i in range(2 * n_matches)]
    matches = [
        {"label": f"第{i+1}场", "team_a": 2 * i, "team_b": 2 * i + 1}
        for i in range(n_matches)
    ]
    return {
        "name": "场馆杯",
        "topics": [f"辩题{i}" for i in range(n_matches)],
        "teams": teams,
        "matches": matches,
    }


def make_schedule(slots: list[tuple[int, int]], venues: list[dict] | None = None,
                  room_of: list[int] | None = None) -> dict:
    """slots: 每场 (start,end)；room_of: 每场所在教室下标，默认全 0。"""
    if venues is None:
        venues = [
            {"idx": 0, "name": "主教101", "is_backup": False},
            {"idx": 1, "name": "主教102", "is_backup": False},
            {"idx": 2, "name": "备用教室A", "is_backup": True},
        ]
    if room_of is None:
        room_of = [0] * len(slots)
    return {
        "venues": venues,
        "assignments": [
            {
                "match_idx": i,
                "venue_idx": room_of[i],
                "start_minute": s,
                "end_minute": e,
            }
            for i, (s, e) in enumerate(slots)
        ],
    }


def create_round_with_schedule(client, slots, room_of=None, venues=None):
    rid = client.post("/rounds", json=make_round(len(slots))).json()["id"]
    payload = make_schedule(slots, venues=venues, room_of=room_of)
    r = client.post(f"/rounds/{rid}/venue-schedule", json=payload)
    assert r.status_code == 201, r.text
    return rid


# ---------------------------------------------------------------- 登记校验

def test_register_schedule_and_query(client):
    rid = create_round_with_schedule(
        client, [(480, 540), (540, 600)], room_of=[0, 0]
    )
    body = client.get(f"/rounds/{rid}/venue-schedule").json()
    assert len(body["venues"]) == 3
    assert body["venues"][2]["is_backup"] is True and body["venues"][2]["active"] is True
    assert [a["match_idx"] for a in body["assignments"]] == [0, 1]
    assert all(a["needs_reassign"] is False for a in body["assignments"])
    # 首尾相接允许：同教室两场都登记成功
    assert {a["venue_name"] for a in body["assignments"]} == {"主教101"}


def test_register_rejects_overlapping_same_room(client):
    rid = client.post("/rounds", json=make_round(2)).json()["id"]
    payload = make_schedule([(480, 560), (500, 600)], room_of=[0, 0])
    r = client.post(f"/rounds/{rid}/venue-schedule", json=payload)
    assert r.status_code == 422
    assert "overlap" in r.json()["detail"]
    # 登记失败：查不到场表
    assert client.get(f"/rounds/{rid}/venue-schedule").status_code == 404


def test_register_back_to_back_but_overlap_across_rooms_ok(client):
    # 不同教室允许时间重叠
    rid = create_round_with_schedule(
        client, [(480, 560), (500, 600)], room_of=[0, 1]
    )
    body = client.get(f"/rounds/{rid}/venue-schedule").json()
    assert {a["venue_idx"] for a in body["assignments"]} == {0, 1}


def test_register_twice_conflicts(client):
    rid = create_round_with_schedule(client, [(480, 540)])
    r = client.post(
        f"/rounds/{rid}/venue-schedule", json=make_schedule([(480, 540)])
    )
    assert r.status_code == 409


def test_register_validation_errors(client):
    rid = client.post("/rounds", json=make_round(2)).json()["id"]
    # 超过 6 间教室
    too_many = make_schedule(
        [(480, 540)],
        venues=[{"idx": i, "name": f"V{i}"} for i in range(7)],
    )
    assert client.post(f"/rounds/{rid}/venue-schedule", json=too_many).status_code == 422
    # 教室下标不连续
    gaps = make_schedule(
        [(480, 540)],
        venues=[{"idx": 0, "name": "V0"}, {"idx": 2, "name": "V2"}],
    )
    assert client.post(f"/rounds/{rid}/venue-schedule", json=gaps).status_code == 422
    # 起止分钟倒置 / 超出当天范围
    bad_time = make_schedule([(600, 600)])
    assert client.post(f"/rounds/{rid}/venue-schedule", json=bad_time).status_code == 422
    bad_range = make_schedule([(1400, 1441)])
    assert client.post(f"/rounds/{rid}/venue-schedule", json=bad_range).status_code == 422
    # 未覆盖全部场次
    missing = make_schedule([(480, 540)])  # 轮次有 2 场，只排 1 场
    assert client.post(f"/rounds/{rid}/venue-schedule", json=missing).status_code == 422
    # 引用不存在的教室下标
    unknown_room = make_schedule([(480, 540), (540, 600)], room_of=[0, 5])
    assert client.post(f"/rounds/{rid}/venue-schedule", json=unknown_room).status_code == 422


# ---------------------------------------------------------------- 停用

def test_deactivate_marks_matches_pending_immediately(client):
    rid = create_round_with_schedule(
        client, [(480, 540), (500, 560), (600, 660)], room_of=[0, 1, 0]
    )
    r = client.post(f"/rounds/{rid}/venues/deactivate", json={"venue_idx": 0})
    assert r.status_code == 200, r.text
    body = r.json()
    venue0 = next(v for v in body["venues"] if v["idx"] == 0)
    assert venue0["active"] is False and venue0["deactivated_at"] is not None
    flagged = sorted(a["match_idx"] for a in body["assignments"] if a["needs_reassign"])
    assert flagged == [0, 2]  # 教室 0 的两场立即待换场；教室 1 的场次不动
    pending = client.get(f"/rounds/{rid}/reassign/pending").json()
    assert [p["match_idx"] for p in pending] == [0, 2]


def test_deactivate_unknown_venue_404_and_idempotent(client):
    rid = create_round_with_schedule(client, [(480, 540)])
    assert client.post(
        f"/rounds/{rid}/venues/deactivate", json={"venue_idx": 5}
    ).status_code == 404
    r1 = client.post(f"/rounds/{rid}/venues/deactivate", json={"venue_idx": 0})
    first_ts = r1.json()["venues"][0]["deactivated_at"]
    r2 = client.post(f"/rounds/{rid}/venues/deactivate", json={"venue_idx": 0})
    assert r2.status_code == 200
    assert r2.json()["venues"][0]["deactivated_at"] == first_ts  # 重复停用不刷时间


# ---------------------------------------------------------------- 补排

def test_reassign_moves_to_available_rooms_and_keeps_time(client):
    rid = create_round_with_schedule(
        client, [(480, 540), (500, 560), (600, 660)], room_of=[0, 1, 0]
    )
    client.post(f"/rounds/{rid}/venues/deactivate", json={"venue_idx": 0})
    r = client.post(f"/rounds/{rid}/reassign")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["nothing_to_do"] is False
    assert body["available_venue_indices"] == [1, 2]  # 教室 0 已停用
    # 两场待换场：场次0与教室1的场次1重叠 → 只能去备用2；场次2与谁都不撞 → 可排
    assert body["moved"] == {"0": 2, "2": 2} or set(body["moved"]) == {"0", "2"}
    schedule = client.get(f"/rounds/{rid}/venue-schedule").json()
    by_idx = {a["match_idx"]: a for a in schedule["assignments"]}
    assert by_idx[0]["needs_reassign"] is False
    assert by_idx[2]["needs_reassign"] is False
    # 时段照用
    assert (by_idx[0]["start_minute"], by_idx[0]["end_minute"]) == (480, 540)
    assert client.get(f"/rounds/{rid}/reassign/pending").json() == []


def test_reassign_not_enough_rooms_lists_unscheduled(client):
    """实测场景一：教室不够——3 场同时段，停用两间后 2 场待换场但只剩 1 间可用。"""
    rid = create_round_with_schedule(
        client, [(480, 600), (480, 600), (480, 600)], room_of=[0, 1, 2]
    )
    client.post(f"/rounds/{rid}/venues/deactivate", json={"venue_idx": 0})
    client.post(f"/rounds/{rid}/venues/deactivate", json={"venue_idx": 2})
    # 待换场：场次0（原0）、场次2（原2）；可用教室仅 1，且同时段被场次1 占
    body = client.post(f"/rounds/{rid}/reassign").json()
    assert body["available_venue_indices"] == [1]
    assert body["moved"] == {}                  # 教室1 同时段被不动的场次1 占
    assert body["unscheduled"] == [0, 2]        # 没排上的列出，按下标升序
    # 没排上的仍是待换场，且保留原教室/时段不动
    pending = client.get(f"/rounds/{rid}/reassign/pending").json()
    assert [p["match_idx"] for p in pending] == [0, 2]
    by_room = {p["match_idx"]: p["venue_idx"] for p in pending}
    assert by_room == {0: 0, 2: 2}
    assert all((p["start_minute"], p["end_minute"]) == (480, 600) for p in pending)
    # 再放开一个教室的等价做法（用备用教室承接）：登记的场表含备用2 但它已停用，
    # 这里直接验证再次补排结果幂等——资源不变，排不上的还是那两场
    again = client.post(f"/rounds/{rid}/reassign").json()
    assert again["unscheduled"] == [0, 2]

    # 另一条“教室不够但能排一部分”的路径：停用后待换 2 场、2 间可用，
    # 其中一间同时段空闲 → 能排 1 场，另 1 场列出
    rid2 = create_round_with_schedule(
        client, [(480, 600), (620, 700), (480, 600)], room_of=[0, 1, 2]
    )
    client.post(f"/rounds/{rid2}/venues/deactivate", json={"venue_idx": 0})
    client.post(f"/rounds/{rid2}/venues/deactivate", json={"venue_idx": 2})
    body2 = client.post(f"/rounds/{rid2}/reassign").json()
    assert body2["available_venue_indices"] == [1]
    assert len(body2["moved"]) == 1             # 教室1 在 480-600 空闲，可承接一场
    assert body2["unscheduled"] == [2]
    schedule = client.get(f"/rounds/{rid2}/venue-schedule").json()
    still_pending = [a["match_idx"] for a in schedule["assignments"]
                     if a["needs_reassign"]]
    assert still_pending == [2]


def test_reassign_respects_fixed_matches_in_available_rooms(client):
    # 三间教室：停用教室0 后，可用 1、2；教室2 同时段被一场不动的场次占着，
    # 教室1 同时段也被占 → 待换场无处可去
    rid = create_round_with_schedule(
        client, [(480, 600), (480, 600), (480, 600)], room_of=[0, 1, 2]
    )
    client.post(f"/rounds/{rid}/venues/deactivate", json={"venue_idx": 0})
    body = client.post(f"/rounds/{rid}/reassign").json()
    assert body["unscheduled"] == [0]  # 两间可用教室同时段都被不动的场次占
    assert body["moved"] == {}


def test_reassign_with_no_pending_is_noop(client):
    rid = create_round_with_schedule(client, [(480, 540)])
    body = client.post(f"/rounds/{rid}/reassign").json()
    assert body["nothing_to_do"] is True and body["moved"] == {}
    events = client.get(f"/rounds/{rid}/events").json()
    assert not any(e["kind"] == "reassignment" for e in events)


def test_reassign_failure_rolls_back_while_deactivation_stands(client):
    """补排写入失败：沿用补排前场表；此前已登记的停用继续生效。"""
    from app import venue_service

    rid = create_round_with_schedule(
        client, [(480, 600), (480, 600)], room_of=[0, 1]
    )
    client.post(f"/rounds/{rid}/venues/deactivate", json={"venue_idx": 0})

    def boom(_conn):
        raise RuntimeError("simulated write failure")

    with pytest.raises(RuntimeError):
        venue_service.reassign(rid, before_commit=boom)

    # 场表沿用补排前：待换场标记仍在，教室仍指向停用的 0
    schedule = client.get(f"/rounds/{rid}/venue-schedule").json()
    m0 = next(a for a in schedule["assignments"] if a["match_idx"] == 0)
    assert m0["needs_reassign"] is True and m0["venue_idx"] == 0
    assert next(v for v in schedule["venues"] if v["idx"] == 0)["active"] is False
    pending = client.get(f"/rounds/{rid}/reassign/pending").json()
    assert [p["match_idx"] for p in pending] == [0]
    # 停用事件已留痕，失败的补排不留事件
    kinds = [e["kind"] for e in client.get(f"/rounds/{rid}/events").json()]
    assert "venue_deactivated" in kinds and "reassignment" not in kinds
    # 失败后正常补排仍可成功（可用 1、2，教室1 同时段被场次1 占用 → 落到备用2）
    ok = client.post(f"/rounds/{rid}/reassign").json()
    assert ok["moved"] == {"0": 2}


def test_reassign_and_deactivate_concurrent_apply_in_arrival_order(client):
    """实测场景二：补排撞上停用，按入账先后办理；两种顺序都自洽。"""
    # 两场同时段：场次0 在教室0，场次1 在教室1；备用教室2 空闲
    rid = create_round_with_schedule(
        client, [(480, 600), (480, 600)], room_of=[0, 1]
    )
    # 先停用教室 0 → 场次 0 待换场
    client.post(f"/rounds/{rid}/venues/deactivate", json={"venue_idx": 0})
    barrier = threading.Barrier(2)
    outcomes: dict[str, dict] = {}

    def do_reassign():
        barrier.wait()
        c = TestClient(client.app)
        r = c.post(f"/rounds/{rid}/reassign")
        outcomes["reassign_status"] = r.status_code
        outcomes["reassign"] = r.json()

    def do_deactivate():
        barrier.wait()
        c = TestClient(client.app)
        r = c.post(f"/rounds/{rid}/venues/deactivate", json={"venue_idx": 2})
        outcomes["deactivate_status"] = r.status_code

    t1 = threading.Thread(target=do_reassign)
    t2 = threading.Thread(target=do_deactivate)
    t1.start(); t2.start(); t1.join(); t2.join()

    events = [
        e["kind"] for e in client.get(f"/rounds/{rid}/events").json()
        if e["kind"] in ("reassignment", "venue_deactivated")
    ]
    # 只比较本次并发产生的两个事件（barrier 之后各一个），跳过前置停用
    concurrent_events = events[-2:]
    assert concurrent_events[0] != concurrent_events[1]
    assert outcomes["reassign_status"] == 200
    assert outcomes["deactivate_status"] == 200

    schedule = client.get(f"/rounds/{rid}/venue-schedule").json()
    inactive = {v["idx"] for v in schedule["venues"] if not v["active"]}
    assert inactive == {0, 2}  # 两间停用最终都生效

    if concurrent_events.index("reassignment") < concurrent_events.index(
        "venue_deactivated"
    ):
        # 补排先入账：当时教室2 还可用，场次0 可以补到 2
        assert outcomes["reassign"]["available_venue_indices"] == [1, 2]
        assert outcomes["reassign"]["moved"] == {"0": 2}
        # 随后停用 2：已排进去的场次0 立即又变待换场
        m0 = next(a for a in schedule["assignments"] if a["match_idx"] == 0)
        assert m0["venue_idx"] == 2 and m0["needs_reassign"] is True
    else:
        # 停用先入账：补排时只剩教室1，而教室1 同时段被场次1 占用 → 排不上
        assert outcomes["reassign"]["available_venue_indices"] == [1]
        assert outcomes["reassign"]["moved"] == {}
        assert outcomes["reassign"]["unscheduled"] == [0]
        m0 = next(a for a in schedule["assignments"] if a["match_idx"] == 0)
        assert m0["needs_reassign"] is True

    # 无论顺序，待换场查询与事件流一致，且全程无 5xx
    pending = client.get(f"/rounds/{rid}/reassign/pending").json()
    assert [p["match_idx"] for p in pending] == [0]


def test_state_survives_restart(client, tmp_path, monkeypatch):
    """重启后仍可查当前教室安排和待换场场次。"""
    rid = create_round_with_schedule(
        client, [(480, 600), (480, 600)], room_of=[0, 1]
    )
    client.post(f"/rounds/{rid}/venues/deactivate", json={"venue_idx": 0})

    # 模拟进程重启：重新加载模块、重新 init_db（同一 SQLite 文件）
    import importlib
    from app import db, main, service, venue_service

    importlib.reload(db)
    importlib.reload(service)
    importlib.reload(venue_service)
    importlib.reload(main)
    db.init_db()

    with TestClient(main.app) as c2:
        schedule = c2.get(f"/rounds/{rid}/venue-schedule").json()
        assert next(v for v in schedule["venues"] if v["idx"] == 0)["active"] is False
        m0 = next(a for a in schedule["assignments"] if a["match_idx"] == 0)
        assert m0["needs_reassign"] is True and m0["venue_idx"] == 0
        pending = c2.get(f"/rounds/{rid}/reassign/pending").json()
        assert [p["match_idx"] for p in pending] == [0]
        # 重启后补排照样工作（教室1 同时段被占，落到备用教室2）
        body = c2.post(f"/rounds/{rid}/reassign").json()
        assert body["moved"] == {"0": 2}


def test_schedule_404_without_registration(client):
    rid = client.post("/rounds", json=make_round(1)).json()["id"]
    assert client.get(f"/rounds/{rid}/venue-schedule").status_code == 404
    assert client.get(f"/rounds/{rid}/reassign/pending").status_code == 404
    assert client.post(f"/rounds/{rid}/reassign").status_code == 404
    assert client.post(
        f"/rounds/{rid}/venues/deactivate", json={"venue_idx": 0}
    ).status_code == 404
