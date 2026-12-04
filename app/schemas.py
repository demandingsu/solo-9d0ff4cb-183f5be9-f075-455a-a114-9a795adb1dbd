"""请求与响应模型。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

MAX_MATCHES = 12
MAX_TOPICS = 12
MAX_VENUES = 6
MIN_MINUTE = 0
MAX_MINUTE = 24 * 60  # 当天分钟：0..1440


class TeamIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    # 该队初始禁题（辩题下标，0 起）
    forbidden: list[int] = Field(default_factory=list)

    @field_validator("forbidden")
    @classmethod
    def _unique(cls, v: list[int]) -> list[int]:
        if len(set(v)) != len(v):
            raise ValueError("forbidden topic indices must be unique")
        return v


class MatchIn(BaseModel):
    label: str = Field(min_length=1, max_length=100)
    # 两队在 teams 列表中的下标（0 起）
    team_a: int = Field(ge=0)
    team_b: int = Field(ge=0)


class RoundCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    topics: list[str] = Field(min_length=1, max_length=MAX_TOPICS)
    teams: list[TeamIn] = Field(min_length=1, max_length=2 * MAX_MATCHES)
    matches: list[MatchIn] = Field(min_length=1, max_length=MAX_MATCHES)
    # 测试用途：固定抽签随机种子（生产可不传）
    seed: int | None = None

    @field_validator("topics")
    @classmethod
    def _topics_nonempty(cls, v: list[str]) -> list[str]:
        if any(not t.strip() for t in v):
            raise ValueError("topic titles must not be blank")
        return v

    @field_validator("matches")
    @classmethod
    def _distinct_teams(cls, v: list[MatchIn]) -> list[MatchIn]:
        for m in v:
            if m.team_a == m.team_b:
                raise ValueError("a match cannot have the same team on both sides")
        return v


class ForbidIn(BaseModel):
    # 队下标（建轮时 teams 列表中的下标，0 起）
    team_idx: int = Field(ge=0)
    topic_idx: int = Field(ge=0)


class DrawIn(BaseModel):
    match_idx: int = Field(ge=0)
    seed: int | None = None


class MatchOut(BaseModel):
    idx: int
    label: str
    team_a: str
    team_b: str
    status: Literal["pending", "revealed"]
    drawn_topic_idx: int | None
    drawn_topic_title: str | None


class RoundOut(BaseModel):
    id: int
    name: str
    topics: list[str]
    teams: list[str]
    matches: list[MatchOut]


class DrawResult(BaseModel):
    round_id: int
    match_idx: int
    label: str
    team_a: str
    team_b: str
    topic_idx: int
    topic_title: str
    reused: bool
    # 本次各候选辩题的权重（=固定该题后的剩余完备匹配数），便于核验等概率性
    candidate_weights: dict[str, int]


class ForbidResult(BaseModel):
    round_id: int
    team_idx: int
    team_name: str
    forbidden_topic_indices: list[int]
    rejected: Literal[False] = False


class ForbidRejected(BaseModel):
    rejected: Literal[True] = True
    reason: str
    # 退回补报：禁题集合维持原样
    current_forbidden_topic_indices: list[int]


class EventOut(BaseModel):
    seq: int
    round_id: int | None
    kind: str
    detail: str
    created_at: str


# ============================================================ 场表 / 换场

class VenueIn(BaseModel):
    # 教室下标（0 起），与 assignments 中的 venue_idx 对齐
    idx: int = Field(ge=0, lt=MAX_VENUES)
    name: str = Field(min_length=1, max_length=100)
    # 是否备用教室
    is_backup: bool = False


class VenueAssignmentIn(BaseModel):
    # 场次下标（建轮时 matches 列表下标，0 起）
    match_idx: int = Field(ge=0)
    venue_idx: int = Field(ge=0, lt=MAX_VENUES)
    # 当天起止分钟：[start_minute, end_minute)，首尾相接允许
    start_minute: int = Field(ge=MIN_MINUTE, le=MAX_MINUTE)
    end_minute: int = Field(ge=MIN_MINUTE, le=MAX_MINUTE)

    @field_validator("end_minute")
    @classmethod
    def _positive_length(cls, v: int, info) -> int:
        start = info.data.get("start_minute")
        if start is not None and v <= start:
            raise ValueError("end_minute must be greater than start_minute")
        return v


class ScheduleCreate(BaseModel):
    """每轮登记一次的场表：教室清单（含备用，最多 6 间）+ 每场初始安排。"""

    venues: list[VenueIn] = Field(min_length=1, max_length=MAX_VENUES)
    assignments: list[VenueAssignmentIn] = Field(min_length=1, max_length=MAX_MATCHES)

    @field_validator("venues")
    @classmethod
    def _unique_venue_idx(cls, v: list[VenueIn]) -> list[VenueIn]:
        idxs = [x.idx for x in v]
        if len(set(idxs)) != len(idxs):
            raise ValueError("venue indices must be unique")
        if sorted(idxs) != list(range(len(idxs))):
            raise ValueError("venue indices must be contiguous starting from 0")
        return v


class DeactivateIn(BaseModel):
    venue_idx: int = Field(ge=0, lt=MAX_VENUES)


class VenueOut(BaseModel):
    idx: int
    name: str
    is_backup: bool
    active: bool
    deactivated_at: str | None = None


class MatchVenueOut(BaseModel):
    match_idx: int
    label: str
    venue_idx: int | None
    venue_name: str | None
    start_minute: int
    end_minute: int
    needs_reassign: bool


class ScheduleOut(BaseModel):
    round_id: int
    venues: list[VenueOut]
    assignments: list[MatchVenueOut]


class ReassignOut(BaseModel):
    round_id: int
    # 本次成功换场的场次 match_idx -> 新教室 idx
    moved: dict[str, int]
    # 补排后仍待换场、没排上的场次（按场次下标升序）
    unscheduled: list[int]
    # 补排入账时可用的教室下标（停用的教室不可用）
    available_venue_indices: list[int]
    # 本次没有待换场场次时为 True，场表原样不动
    nothing_to_do: bool = False
