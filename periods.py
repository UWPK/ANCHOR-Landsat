"""所有月日先在同一闰年日历上比较，再按输出年份展开。"""

from calendar import monthrange
from datetime import date, timedelta

import numpy as np


# 北半球和南半球分别按整月设限。高纬、高海拔还要叠加无雪期。
LIMITS = {
    "tropical": (None, None),
    "stable_urban": (None, None),
    "warm": (("04-01", "11-30"), ("10-01", "05-31")),
    "temperate": (("05-01", "10-31"), ("11-01", "04-30")),
    "arid": (("05-01", "10-31"), ("11-01", "04-30")),
    "cold": (("05-01", "10-31"), ("11-01", "04-30")),
}
CALENDAR = [(date(2000, 1, 1) + timedelta(days=i)).strftime("%m-%d") for i in range(366)]


def pair(value, name):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError(f"{name} 须提供起止两项")
    return value


def dated_period(value, name):
    start, end = pair(value, name)
    for text in (start, end):
        try:
            parsed = date.fromisoformat(text)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"{name} 应使用有效的 YYYY-MM-DD 日期") from exc
        if parsed.isoformat() != text:
            raise ValueError(f"{name} 应使用 YYYY-MM-DD")
    if start > end:
        raise ValueError(f"{name} 的结束日早于起始日")
    return start, end


def output_years(cfg):
    years = cfg.get("output_years")
    if "years" in cfg:
        first, last = pair(cfg.get("years"), "years")
        if not all(type(y) is int and 1 <= y <= 9999 for y in (first, last)):
            raise ValueError("years 须为有效的起止年份")
        if first > last:
            raise ValueError("years 的结束年早于起始年")
        if years is None:
            years = list(range(first, last + 1))
    if not isinstance(years, list) or not years or not all(
        type(y) is int and 1 <= y <= 9999 for y in years
    ) or len(set(years)) != len(years):
        raise ValueError("输出年份须为非空、无重复的有效年份")
    if "years" in cfg and (min(years) < first or max(years) > last):
        raise ValueError("output_years 超出 years 指定的起止年份")
    return sorted(years)


def month_days(value, name):
    start, end = pair(value, name)
    if start not in CALENDAR or end not in CALENDAR:
        raise ValueError(f"{name} 应使用有效的 MM-DD 月日")
    return start, end


def mask(period):
    start, end = period
    days = np.array(CALENDAR)
    if start <= end:
        return (days >= start) & (days <= end)
    return (days >= start) | (days <= end)


def intervals(days):
    """在环形日历上合并首尾连续的片段，保留跨年方向。"""
    if days.all():
        return [("01-01", "12-31")]
    starts = np.flatnonzero(days & ~np.roll(days, 1))
    ends = np.flatnonzero(days & ~np.roll(days, -1))
    if len(starts) and ends[0] < starts[0]:
        ends = np.roll(ends, -1)
    return [(CALENDAR[i], CALENDAR[j]) for i, j in zip(starts, ends)]


def seasonal_support(settings, history):
    records = settings.get("season_records")
    if not isinstance(records, list) or len(records) < 2:
        raise ValueError("自动定窗需要至少两个不同年份的 season_records")
    if not isinstance(settings.get("season_source"), str) or not settings["season_source"].strip():
        raise ValueError("请登记多年季节资料来源 season_source")
    years = set()
    joint = np.zeros(366, dtype=int)
    snow = np.zeros(366, dtype=int)
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("season_records 须按年登记")
        year = record.get("year")
        if type(year) is not int or not int(history[0][:4]) <= year <= int(history[1][:4]):
            raise ValueError("季节资料年份须在历史支持期内")
        if year in years:
            raise ValueError(f"季节资料年份重复 {year}")
        years.add(year)
        active, clear, local = [mask(month_days(record.get(key), key))
                                for key in ("phenology", "snow_free", "local_season")]
        snow += clear
        joint += active & clear & local
    # 每年一票。恰好各半的日期缺少多数支持。
    return 2 * joint > len(years), 2 * snow > len(years)


# 统计窗口不代表实测值可直接替代中心日的时间容差。
INITIAL_RADIUS_DAYS = 20


def season_center(period):
    """用固定平年模板决定中心月日，跨年按时序展开，偶数天取后一天。"""
    first, last = period
    crosses = first > last
    if first == "02-29":
        first = "03-01"
    if last == "02-29":
        last = "02-28"
    left = date.fromisoformat(f"2001-{first}")
    right = date.fromisoformat(f"{2001 + int(crosses)}-{last}")
    if right < left:
        raise ValueError("生长季必须包含至少一个每年都存在的日期")
    center = left + timedelta(days=((right - left).days + 1) // 2)
    return center.strftime("%m-%d")


def choose_periods(settings, south, history):
    climates = settings.get("climate")
    if isinstance(climates, str):
        climates = [climates]
    if not isinstance(climates, list) or not climates or any(
        not isinstance(c, str) or c not in LIMITS for c in climates
    ):
        raise ValueError(f"climate 须取自 {', '.join(LIMITS)}")
    basis = settings.get("stable_urban_basis")
    if "stable_urban" in climates and not (isinstance(basis, str) and basis.strip()):
        raise ValueError("稳定建成区需要登记 stable_urban_basis 验证依据")
    allowed = np.ones(366, dtype=bool)
    for climate in climates:
        limit = LIMITS[climate][int(south)]
        if limit:
            allowed &= mask(limit)
    if "snow_free" in settings:
        allowed &= mask(month_days(settings["snow_free"], "snow_free"))

    auto = "target_period" not in settings
    needs_snow = "cold" in climates and "snow_free" not in settings
    if auto or needs_snow:
        joint, typical_clear = seasonal_support(settings, history)
        if needs_snow:
            allowed &= typical_clear
    if auto:
        candidates = intervals(allowed & joint)
        if not candidates:
            raise ValueError("多年物候、无雪期、当地季节与地理上限无共同支持时段")
        longest = max(mask(p).sum() for p in candidates)
        winners = [p for p in candidates if mask(p).sum() == longest]
        if len(winners) != 1:
            raise ValueError("存在多个等长代表时段，请明确指定 target_period")
        target = winners[0]
    else:
        target = month_days(settings["target_period"], "target_period")

    # 缺省以生长季为检索边界。只有显式登记的检索期允许向季外追加。
    if "search_period" in settings:
        allowed &= mask(month_days(settings["search_period"], "search_period"))
    else:
        allowed &= mask(target)
    if allowed.all():
        window = month_days(settings.get("search_period", target), "search_period")
    else:
        windows = [p for p in intervals(allowed) if np.all(~mask(target) | mask(p))]
        if len(windows) != 1:
            raise ValueError("生长季超出地理或授权检索上限，请复核任务表")
        window = windows[0]
    return {"climate": climates, "hemisphere": "south" if south else "north",
            "target_period": list(target), "search_period": list(window),
            "center_month_day": season_center(target),
            "selection": "multi_year_majority" if auto else "user"}


def centered_bounds(center, first, last, radius_days):
    radius = timedelta(days=radius_days)
    return center - min(radius, center - first), center + min(radius, last - center)


def _adjacent_month(center, direction):
    """相邻月同日，目标月较短时取该月最后一天。"""
    year, month_index = divmod(center.year * 12 + center.month - 1 + direction, 12)
    if year < date.min.year:
        return date.min
    if year > date.max.year:
        return date.max
    month = month_index + 1
    return date(year, month, min(center.day, monthrange(2001, month)[1]))


def expansion_windows(task):
    """计划与观测共用的累计窗口。相同闭区间只统计一次，保留各档名称。"""
    center = date.fromisoformat(task["center_date"])
    first = date.fromisoformat(task["season_start"])
    last = date.fromisoformat(task["season_end"])
    stages = [
        (f"±{INITIAL_RADIUS_DAYS} 天", date.fromisoformat(task["target_start"]),
         date.fromisoformat(task["target_end"])),
        ("±1 个月", max(first, _adjacent_month(center, -1)), min(last, _adjacent_month(center, 1))),
        ("完整生长季", first, last),
    ]
    if (task["search_start"], task["search_end"]) != (task["season_start"], task["season_end"]):
        stages.append(("授权全期", date.fromisoformat(task["search_start"]),
                       date.fromisoformat(task["search_end"])))

    windows = []
    for label, start, end in stages:
        if windows and (windows[-1]["start"], windows[-1]["end"]) == (start.isoformat(), end.isoformat()):
            windows[-1]["stages"].append(label)
            continue
        windows.append({"stages": [label], "start": start.isoformat(), "end": end.isoformat(),
                        "before": (center - start).days, "after": (end - center).days})
    return windows


def annual_dates(year, zone, label):
    first, last = zone["target_period"]
    lower, upper = zone["search_period"]
    crosses = first > last
    if label not in (None, "start", "end") or (crosses and label is None):
        raise ValueError("year_label 只允许 start 或 end，跨年目标必须明确指定")
    start_year = year - int(crosses and label == "end")
    window_year = start_year - int(first < lower)

    def actual(y, md, *, end=False):
        if md == "02-29" and monthrange(y, 2)[1] == 28:
            md = "02-28" if end else "03-01"
        try:
            return date.fromisoformat(f"{y:04d}-{md}")
        except ValueError as exc:
            raise ValueError(f"{y} 年没有 {md}，请复核整条序列的边界") from exc

    season_start = actual(start_year, first)
    season_end = actual(start_year + int(crosses), last, end=True)
    left = actual(window_year, lower)
    right = actual(window_year + int(lower > upper), upper, end=True)
    center_md = zone.get("center_month_day") or season_center(zone["target_period"])
    center = actual(start_year + int(crosses and center_md < first), center_md)
    if not left <= season_start <= center <= season_end <= right:
        raise ValueError(f"{year} 年中心日、生长季或检索范围相互冲突")
    # The production timeline omits Feb 29. Keep the same endpoints in leap years.
    start, end = centered_bounds(center, season_start, season_end, INITIAL_RADIUS_DAYS)
    for y in range(start.year, end.year + 1):
        if monthrange(y, 2)[1] == 29:
            leap = date(y, 2, 29)
            if start <= leap < center:
                start = max(season_start, start - timedelta(days=1))
            if center < leap <= end:
                end = min(season_end, end + timedelta(days=1))
    def elapsed(first, last):
        return (last - first).days - sum(
            monthrange(y, 2)[1] == 29 and first <= date(y, 2, 29) <= last
            for y in range(first.year, last.year + 1)
        )

    return {"season_start": season_start.isoformat(), "season_end": season_end.isoformat(),
            "center_date": center.isoformat(), "center_ordinal": elapsed(start, center) + 1,
            "target_start": start.isoformat(), "target_end": end.isoformat(),
            "target_days": elapsed(start, end) + 1,
            "search_start": left.isoformat(), "search_end": right.isoformat()}
