"""排行榜定时推送：cron 表达式解析与任务配置解析。

不引入额外依赖，使用 5 字段 cron（分 时 日 月 星期）：

===== ================
字段   取值范围
===== ================
分钟   0-59
小时   0-23
日     1-31
月     1-12
星期   0-7（0 和 7 都表示周日）
===== ================

每个字段支持 ``*``、``a``、``a-b``、``a,b,c``、``*/n``、``a-b/n``、``a/n``。
其中 ``a/n`` 与 Vixie cron 一致：从 a 开始按步进走到字段上限。

日与星期同时被限定时按「同时满足」（AND）处理。
"""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable


class CronError(ValueError):
    """cron 表达式非法。"""


# (字段名, 最小值, 最大值)，顺序即 分 时 日 月 星期
_FIELDS: tuple[tuple[str, int, int], ...] = (
    ("分钟", 0, 59),
    ("小时", 0, 23),
    ("日", 1, 31),
    ("月", 1, 12),
    ("星期", 0, 7),
)

_DIGITS = re.compile(r"^\d+$")


def _parse_field(text: str, name: str, lo: int, hi: int) -> frozenset[int]:
    """把一个字段解析成允许值集合。"""
    if not text:
        raise CronError(f"{name}字段为空")

    values: set[int] = set()
    for raw in text.split(","):
        part = raw.strip()
        if not part:
            raise CronError(f"{name}字段含空项: {text}")

        step = 1
        has_step = "/" in part
        if has_step:
            part, _, step_text = part.partition("/")
            if not _DIGITS.match(step_text) or int(step_text) <= 0:
                raise CronError(f"{name}步进非法: {raw}")
            step = int(step_text)

        if part == "*":
            start, end = lo, hi
        elif "-" in part:
            start_text, _, end_text = part.partition("-")
            if not _DIGITS.match(start_text) or not _DIGITS.match(end_text):
                raise CronError(f"{name}范围非法: {raw}")
            start, end = int(start_text), int(end_text)
        elif _DIGITS.match(part):
            # 带步进的 a/n 表示从 a 开始走到上限；不带步进时是单值
            start = int(part)
            end = hi if has_step else start
        else:
            raise CronError(f"{name}取值非法: {raw}")

        if start > end:
            raise CronError(f"{name}范围起点大于终点: {raw}")
        if start < lo or end > hi:
            raise CronError(f"{name}超出范围 {lo}-{hi}: {raw}")
        values.update(range(start, end + 1, step))
    return frozenset(values)


def parse_cron(expr: str) -> tuple[frozenset[int], ...]:
    """解析 5 字段 cron；非法时抛 CronError。"""
    fields = str(expr or "").split()
    if len(fields) != 5:
        raise CronError(
            f"需要 5 个字段（分 时 日 月 星期），实际 {len(fields)} 个: {expr!r}"
        )
    parsed: list[frozenset[int]] = []
    for text, (name, lo, hi) in zip(fields, _FIELDS):
        values = _parse_field(text, name, lo, hi)
        if name == "星期":
            values = frozenset(v % 7 for v in values)  # 7 与 0 都是周日
        parsed.append(values)
    return tuple(parsed)


def validate_cron(expr: str) -> str | None:
    """表达式合法返回 None，非法返回错误说明。"""
    try:
        parse_cron(expr)
    except CronError as e:
        return str(e)
    return None


def cron_matches(expr: str, when: datetime) -> bool:
    """判断某个时刻是否命中 cron 表达式；表达式非法时抛 CronError。"""
    minute, hour, day, month, weekday = parse_cron(expr)
    # Python weekday(): 周一=0..周日=6；cron: 周日=0..周六=6
    cron_weekday = (when.weekday() + 1) % 7
    return (
        when.minute in minute
        and when.hour in hour
        and when.day in day
        and when.month in month
        and cron_weekday in weekday
    )


def _truthy(value: Any, default: bool = False) -> bool:
    """兼容配置里可能存在的字符串布尔值。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


def _is_session(value: Any) -> bool:
    """AstrBot 的 UMO 形如 platform:message_type:session_id。"""
    if not isinstance(value, str):
        return False
    parts = value.split(":", 2)
    return len(parts) == 3 and all(part.strip() for part in parts)


@dataclass(frozen=True)
class RankingTask:
    """一条排行榜定时任务。"""

    index: int
    mode: str
    cron: str
    count: int
    sessions: tuple[str, ...]
    enabled: bool

    @property
    def fingerprint(self) -> tuple:
        """用于同一分钟内去重；内容相同的任务只触发一次。"""
        return (self.mode, self.cron, self.count, self.sessions)


def parse_ranking_tasks(
    raw: Any,
    valid_modes: Iterable[str],
    max_count: int = 10,
) -> tuple[list[RankingTask], list[str]]:
    """把配置里的任务列表解析成 RankingTask 列表。

    Returns:
        (tasks, warnings)。非法条目会被跳过，并给出可直接打日志的说明。
    """
    warnings: list[str] = []
    if raw is None:
        return [], warnings
    if not isinstance(raw, list):
        return [], ["ranking_schedule_tasks 不是列表，已忽略"]

    modes = set(valid_modes)
    tasks: list[RankingTask] = []

    for index, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            warnings.append(f"任务 #{index} 不是对象，已跳过")
            continue

        mode = str(item.get("mode") or "").strip().lower()
        if mode not in modes:
            warnings.append(f"任务 #{index} 排行榜类型 {mode!r} 不合法，已跳过")
            continue

        expr = str(item.get("cron") or "").strip()
        error = validate_cron(expr)
        if error:
            warnings.append(f"任务 #{index} cron {expr!r} 非法：{error}，已跳过")
            continue

        try:
            count = int(item.get("count", 5))
        except (TypeError, ValueError):
            count = 5
        count = max(1, min(count, max_count))

        raw_sessions = item.get("sessions") or []
        if isinstance(raw_sessions, str):
            raw_sessions = [raw_sessions]
        if not isinstance(raw_sessions, (list, tuple)):
            warnings.append(f"任务 #{index} 目标会话不是列表，已跳过")
            continue

        sessions: list[str] = []
        for session in raw_sessions:
            if not _is_session(session):
                warnings.append(
                    f"任务 #{index} 目标会话 {session!r} 格式不合法"
                    "（应为 platform:message_type:session_id），已忽略"
                )
                continue
            value = session.strip()
            if value not in sessions:
                sessions.append(value)

        tasks.append(
            RankingTask(
                index=index,
                mode=mode,
                cron=expr,
                count=count,
                sessions=tuple(sessions),
                enabled=_truthy(item.get("enabled", True), True),
            )
        )

    return tasks, warnings
