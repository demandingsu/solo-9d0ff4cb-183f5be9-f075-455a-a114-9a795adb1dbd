"""场表换场端到端演示：对运行中的服务走完整流程，并实测两个关键场景。

用法（先启动服务）：
    python scripts/demo_venue.py
可选环境变量 BASE_URL 指向其他地址。

场景 A（教室不够）：3 场同时段、停用两间教室，补排只能安排部分场次并列出没排上的。
场景 B（补排撞上停用）：补排与另一间教室停用并发，按入账先后办理，两种顺序均自洽。
"""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request

BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:8000")


def call(method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        BASE_URL + path,
        data=data,
        headers={"Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def build_round(rid_name: str, n: int) -> int:
    status, body = call("POST", "/rounds", {
        "name": rid_name,
        "topics": [f"辩题{i}" for i in range(n)],
        "teams": [{"name": f"队{i}", "forbidden": []} for i in range(2 * n)],
        "matches": [
            {"label": f"第{i+1}场", "team_a": 2 * i, "team_b": 2 * i + 1}
            for i in range(n)
        ],
    })
    assert status == 201, body
    return body["id"]


def main() -> None:
    print("=" * 64)
    print("场景 A：登记场表 → 停用 → 补排（含“教室不够”实测）")
    print("=" * 64)
    rid = build_round("场馆杯A", 3)
    # 3 间教室（第 3 间是备用）；3 场全部 480-600 同时段，各占一间
    schedule = {
        "venues": [
            {"idx": 0, "name": "主教101", "is_backup": False},
            {"idx": 1, "name": "主教102", "is_backup": False},
            {"idx": 2, "name": "备用A", "is_backup": True},
        ],
        "assignments": [
            {"match_idx": i, "venue_idx": i, "start_minute": 480, "end_minute": 600}
            for i in range(3)
        ],
    }
    status, body = call("POST", f"/rounds/{rid}/venue-schedule", schedule)
    assert status == 201, body
    print(f"1) 场表登记成功：{len(body['venues'])} 间教室（含备用），"
          f"{len(body['assignments'])} 场，时段 480-600 分钟")

    # 登记校验：同教室重叠应被拒（2 场、2 间教室，刻意塞进同一间且时间重叠）
    bad = {
        "venues": schedule["venues"][:2],
        "assignments": [
            {"match_idx": 0, "venue_idx": 0, "start_minute": 480, "end_minute": 560},
            {"match_idx": 1, "venue_idx": 0, "start_minute": 500, "end_minute": 600},
        ],
    }
    status, body = call("POST", f"/rounds/{build_round('冲突轮', 2)}/venue-schedule", bad)
    print(f"2) 同教室时间重叠登记 -> {status}（{body['detail'][:60]}...）")
    assert status == 422 and "overlap" in body["detail"]

    print("3) 停用主教101（教室0）：该教室场次立即待换场")
    status, body = call("POST", f"/rounds/{rid}/venues/deactivate", {"venue_idx": 0})
    pending = [a["match_idx"] for a in body["assignments"] if a["needs_reassign"]]
    print(f"   -> 待换场场次 {pending}，教室0 active="
          f"{next(v for v in body['venues'] if v['idx'] == 0)['active']}")
    assert pending == [0]

    print("4) 再停用备用A（教室2）：场次2 也立即待换场，可用教室仅剩 102")
    call("POST", f"/rounds/{rid}/venues/deactivate", {"venue_idx": 2})
    status, body = call("POST", f"/rounds/{rid}/reassign")
    print(f"   -> 补排结果：moved={body['moved']}，没排上 unscheduled={body['unscheduled']}")
    print(f"      补排入账时可用教室 {body['available_venue_indices']}（教室1 同时段被第2场占）")
    assert body["unscheduled"] == [0, 2] and body["moved"] == {}
    _, pending_body = call("GET", f"/rounds/{rid}/reassign/pending")
    print(f"   -> 待换场查询：{[p['match_idx'] for p in pending_body]}（原教室/时段保留）")

    print()
    print("=" * 64)
    print("场景 B：补排撞上停用（真实 HTTP 并发，按入账先后办理）")
    print("=" * 64)
    rid2 = build_round("场馆杯B", 2)
    schedule2 = {
        "venues": [
            {"idx": 0, "name": "主教201", "is_backup": False},
            {"idx": 1, "name": "主教202", "is_backup": False},
            {"idx": 2, "name": "备用B", "is_backup": True},
        ],
        "assignments": [
            {"match_idx": 0, "venue_idx": 0, "start_minute": 480, "end_minute": 600},
            {"match_idx": 1, "venue_idx": 1, "start_minute": 480, "end_minute": 600},
        ],
    }
    call("POST", f"/rounds/{rid2}/venue-schedule", schedule2)
    call("POST", f"/rounds/{rid2}/venues/deactivate", {"venue_idx": 0})
    print("前置：停用教室0 -> 场次0 待换场；并发发起 [补排] 与 [停用备用B(教室2)]")

    barrier = threading.Barrier(2)
    results: dict[str, dict] = {}

    def do_reassign():
        barrier.wait()
        results["reassign"] = call("POST", f"/rounds/{rid2}/reassign")

    def do_deactivate():
        barrier.wait()
        results["deactivate"] = call(
            "POST", f"/rounds/{rid2}/venues/deactivate", {"venue_idx": 2}
        )

    t1 = threading.Thread(target=do_reassign)
    t2 = threading.Thread(target=do_deactivate)
    t1.start(); t2.start(); t1.join(); t2.join()

    rs, rb = results["reassign"]
    ds, _ = results["deactivate"]
    events = [
        e["kind"] for e in call("GET", f"/rounds/{rid2}/events")[1]
        if e["kind"] in ("reassignment", "venue_deactivated")
    ][-2:]
    print(f"入账顺序：{events}（HTTP 状态 补排={rs}，停用={ds}）")
    print(f"补排可见可用教室：{rb['available_venue_indices']}，moved={rb['moved']}，"
          f"unscheduled={rb['unscheduled']}")
    if events[0] == "reassignment":
        print("=> 补排先入账：教室2 当时可用，场次0 补入 2；随后停用2，场次0 再次待换场")
        assert rb["moved"] == {"0": 2}
    else:
        print("=> 停用先入账：补排时只剩教室1，且同时段被场次1 占用 -> 场次0 排不上")
        assert rb["unscheduled"] == [0]
    _, final_pending = call("GET", f"/rounds/{rid2}/reassign/pending")
    print(f"最终待换场：{[p['match_idx'] for p in final_pending]}")

    print()
    print("=" * 64)
    print("场景 C：正常补排成功 + 入账流水")
    print("=" * 64)
    rid3 = build_round("场馆杯C", 3)
    schedule3 = {
        "venues": schedule2["venues"],
        "assignments": [
            {"match_idx": 0, "venue_idx": 0, "start_minute": 480, "end_minute": 540},
            {"match_idx": 1, "venue_idx": 1, "start_minute": 490, "end_minute": 550},
            {"match_idx": 2, "venue_idx": 0, "start_minute": 600, "end_minute": 660},
        ],
    }
    call("POST", f"/rounds/{rid3}/venue-schedule", schedule3)
    call("POST", f"/rounds/{rid3}/venues/deactivate", {"venue_idx": 0})
    status, body = call("POST", f"/rounds/{rid3}/reassign")
    print(f"停用教室0 后补排：moved={body['moved']}（时段保持不变，可用教室 {body['available_venue_indices']}）")
    _, cur = call("GET", f"/rounds/{rid3}/venue-schedule")
    assert all(not a["needs_reassign"] for a in cur["assignments"])
    print("全部场次 needs_reassign=false；事件流水：")
    for e in call("GET", f"/rounds/{rid3}/events")[1]:
        print(f"  #{e['seq']} {e['kind']} {e['detail']}")
    print("\n全部演示通过。")


if __name__ == "__main__":
    main()
