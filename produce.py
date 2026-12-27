"""ANCHOR Landsat V1.1 年度反射率生产。"""

import coverage_gate

import argparse
import handoff
import agent_review
import json
import warnings
from pathlib import Path

import numpy as np
import rasterio as rio
from rasterio.windows import Window

from seasonal_inputs import (
    coarse_reader,
    BANDS,
    plan,
    local_sources,
    cloud_sources,
    save_json,
    pixels,
    catalog,
    windows,
    write_tif,
    offset,
    modis_refs,
    replay_sources,
)
from seasonal_scale import adjust, node, transform, required_links
from seasonal_delivery import QA, METRICS, overview, display, compare, load_errors, error_lookup
from seasonal_rf import reconstruct
from scan_anchor import anchor_series
from seasonal_qc import screen


def year_list(text):
    years = set()
    for token in text.split(","):
        a, sep, b = token.partition(":")
        start, end = int(a), int(b if sep else a)
        if not 1984 <= start <= end <= 2100:
            raise argparse.ArgumentTypeError("年份须为 1984 至 2100 内递增区间")
        years.update(range(start, end + 1))
    return sorted(years)


def daily(rows, grid, win, scale, gaps=None):
    groups = {}
    for row in rows:
        day = row["day_offset"]
        if gaps is not None and row["sensor"] == "L7" and row["day"] >= "2003-05-31":
            arr, _, seen, _ = pixels(row, grid, win, stats=True)
            gaps[day] = gaps.get(day, False) | ~seen
        else:
            arr = pixels(row, grid, win)
        arr = transform(arr, scale[node(row)]["scenes"][str(row["id"])])
        if day in groups:
            use = ~np.isfinite(groups[day][:, :, 0])
            groups[day][use] = arr[use]
        else:
            groups[day] = arr
    days = np.array(sorted(groups), dtype=int)
    if not len(days):
        return days, np.empty((0, win.height, win.width, 6), "float32")
    return days, np.stack([groups[d] for d in days])


def support(days, valid, left, right):
    use = valid[(days >= left) & (days <= right)]
    inside = days[(days >= left) & (days <= right)]
    before = use[inside < 0].any(0)
    after = use[inside > 0].any(0)
    same = use[inside == 0].any(0)
    return np.select([same, before & after, before, after], [1, 2, 3, 4], default=5)


def quality(days, values, offsets, sr, obs, covered, component, source_id):
    valid = np.isfinite(values[:, :, :, 0])
    d = days[:, None, None]
    active = valid & (d >= offsets[0]) & (d <= offsets[-1])
    weights = active * np.maximum(0, 21 - abs(d))
    count = active.sum(0)
    mean = np.rint((weights * d).sum(0) / np.maximum(weights.sum(0), 1))
    first = np.min(np.where(active, d, 999), axis=0, initial=999)
    last = np.max(np.where(active, d, -999), axis=0, initial=-999)
    lag = np.min(np.where(valid, abs(d), 999), axis=0, initial=999)
    current = covered > 0
    method = np.select(
        [~np.isfinite(sr[:, :, 0]), obs >= 0.999999, obs > 0, current], [5, 1, 2, 3], default=4
    )
    qa = np.zeros((*obs.shape, len(QA)), dtype="int32")
    qa[:, :, 0] = method
    qa[:, :, 1] = support(days, valid, -400, 400)
    qa[:, :, 2] = count
    qa[:, :, 3] = np.where(count, mean, -9999)
    qa[:, :, 4] = np.where(count, last - first, -9999)
    qa[:, :, 5] = np.rint(obs * 10000)
    qa[:, :, 7] = np.rint((1 - covered) * 10000)
    qa[:, :, 6] = 10000 - qa[:, :, 5] - qa[:, :, 7]
    qa[:, :, 8] = component
    qa[:, :, 9] = source_id
    qa[:, :, 11] = np.where(lag == 999, -9999, lag)
    return qa


def produce(year, task, rows, others, coarse, grid, mask, scale, out, errors, patches, block, background):
    offsets = np.arange(offset(task["target_start"], task), offset(task["target_end"], task) + 1)
    layers = [scale[node(r)] for r in rows if r["qc_counts"][0]]
    comps = {v["component"] for v in layers}
    component = next(iter(comps)) if len(comps) == 1 and all(v["verified"] for v in layers) else 0
    annual = np.full((*mask.shape, 6), np.nan, "float32")
    qa = np.full((*mask.shape, len(QA)), -9999, "int32")
    repairs = np.zeros(mask.shape, dtype="int32")
    dates = {}
    counts = np.zeros((len(task["windows"]), 5), dtype=int)
    eligible = [r for r in rows if r["train_ok"]]
    usable = [r for r in rows if r["qc_counts"][0] and r["in_season"]]
    focus = min(usable, key=lambda r: abs(r["day_offset"]), default=None)
    original = np.zeros((*mask.shape, 3), dtype="uint8")
    repaired = np.zeros_like(original)
    read_coarse = coarse_reader(coarse, grid)
    for core in windows(grid, block):
        region = core.toslices()
        if not mask[region].any():
            continue
        pad = 16
        x, y = max(0, core.col_off - pad), max(0, core.row_off - pad)
        win = Window(
            x,
            y,
            min(grid["width"], core.col_off + core.width + pad) - x,
            min(grid["height"], core.row_off + core.height + pad) - y,
        )
        inner = Window(core.col_off - x, core.row_off - y, core.width, core.height).toslices()
        gaps = {}
        days, values = daily(rows, grid, win, scale, gaps)
        training = values
        if len(eligible) != len(rows):
            train_days, train_cube = daily(eligible, grid, win, scale)
            training = np.full_like(values, np.nan)
            training[np.searchsorted(days, train_days)] = train_cube
        all_valid = np.isfinite(values[:, :, :, 0])
        outside = (days < offset(task["season_start"], task)) | (days > offset(task["season_end"], task))
        if outside.any():
            if training is values:
                training = values.copy()
            values[outside] = np.nan
            gaps = {day: gap for day, gap in gaps.items() if day not in days[outside]}
        anchors = anchor_series(days, values, gaps) if gaps else values
        if focus:
            index = np.searchsorted(days, focus["day_offset"])
            original[region] = agent_review.rgb(values[index][inner])
            repaired[region] = agent_review.rgb(anchors[index][inner])
        for i, day in enumerate(days):
            if day not in gaps:
                continue
            inside = mask[region]
            missing = gaps[day][inner] & ~np.isfinite(values[i, :, :, 0][inner]) & inside
            fixed = missing & np.isfinite(anchors[i, :, :, 0][inner])
            if day in offsets:
                repairs[region] += fixed
            date = next(r["day"] for r in rows if r["day_offset"] == day)
            report = dates.setdefault(date, {"missing": 0, "anchored": 0})
            report["missing"] += int(missing.sum())
            report["anchored"] += int(fixed.sum())
        valid = np.isfinite(values[:, :, :, 0])
        for i, w in enumerate(task["windows"]):
            cls = support(days, all_valid, offset(w["start"], task), offset(w["end"], task))
            counts[i] += np.bincount(cls[inner][mask[region]], minlength=6)[1:]
        history = None
        target_seen = valid[np.isin(days, offsets)].any(0)
        bracket = valid[days < 0].any(0) & valid[days > 0].any(0)
        if (mask[region] & ~(target_seen | bracket)[inner]).any() and others:
            stack = []
            for group in others:
                if group:
                    old_days, old = daily(group, grid, win, scale)
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore", RuntimeWarning)
                        median = np.nanmedian(old, axis=0)
                        stack.append(median)
            if stack:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", RuntimeWarning)
                    history = np.nanmedian(np.stack(stack), axis=0)
        coarse_data = read_coarse(win)
        sr, obs, covered = reconstruct(
            days, values, offsets, coarse=coarse_data or None, history=history,
            anchors=anchors, training_values=training,
        )
        annual[region] = sr[inner]
        qa[region] = quality(days, values, offsets, sr, obs, covered, component, year)[
            inner
        ]
    annual[~mask] = np.nan
    qa[~mask] = -9999
    donors = [] if np.isfinite(annual[mask]).all(1).any() else background()
    used = coverage_gate.complete(annual, qa, mask, grid, donors)
    sigma = error_lookup(qa, errors)
    sigma[(qa[:, :, 0] >= 4) | ~mask] = np.nan
    qa[:, :, 10][mask] = np.isfinite(sigma).all(2)[mask]
    write_tif(
        out / f"{year}_SR.tif",
        grid,
        annual,
        BANDS,
        np.nan,
        center_date=task["center_date"],
        season=task["season_start"] + "/" + task["season_end"],
        support=task["search_start"] + "/" + task["search_end"],
        window=task["target_start"] + "/" + task["target_end"],
    )
    write_tif(out / f"{year}_QA.tif", grid, qa, QA, -9999)
    write_tif(out / f"{year}_SIGMA.tif", grid, sigma, METRICS, np.nan)
    repairs[~mask] = -9999
    write_tif(out / "review" / f"{year}_anchor.tif", grid, repairs[:, :, None],
              ("estimated_L7_days_in_window",), -9999)
    painted = display(out, grid, year, annual, qa, mask, patches, repairs)
    total = int(mask.sum())
    for kind in ("QA", "SIGMA", "展示", "补绘掩膜"):
        with rio.open(out / f"{year}_{kind}.tif") as ds:
            if ds.shape != mask.shape or ds.transform != grid["transform"]:
                raise ValueError("输出错位")
            ds.read(1, window=Window(0, 0, 1, 1))
    if np.any(annual[np.isfinite(annual)] < -1):
        raise ValueError("无效填充值进入输出，请检查输入量纲")
    stats = {
        "year": year,
        "L7_gap_days": dates,
        "training_candidates": [r["id"] for r in eligible if r["day_offset"] not in offsets],
        "window_observed_pixels": int((qa[:, :, 2] > 0).sum()),
        "window_anchor_pixels": int((repairs > 0).sum()),
        "total": total,
        "valid": int(np.isfinite(annual[mask]).all(1).sum()),
        "background_inputs": used,
        "painted": painted,
        "component": component,
        "window_counts": counts.tolist(),
        "methods": np.bincount(qa[:, :, 0][mask], minlength=7)[1:].tolist(),
        "sources": [r["id"] for r in rows + coarse],
        "history_sources": [r["id"] for group in others for r in group],
    }
    stats["visual_day"] = focus["day"] if focus else None
    stats["pages"] = agent_review.annual_pages(
        out, year, grid, mask, rows, stats["training_candidates"],
        stats["visual_day"], original, repaired, annual,
    )
    save_json(out / f"{year}_支撑.json", stats)
    return stats


def run(args):
    previous = args.out / "plan.json"
    if not previous.exists() and args.reuse:
        previous = args.reuse / "plan.json"
    tasks, geometry, grid, mask, files, calendar = plan(
        args.shp, args.years, args.season, args.support,
        offline=bool(args.local or args.reuse), previous=previous,
    )
    out = args.out.resolve()
    out.mkdir(exist_ok=True, parents=True)
    cache = out / "cache"
    review = out / "review"
    if args.local_native and not args.local:
        raise ValueError("--local-native 只用于原生 Landsat 本地反射率")
    if args.local and args.expand_scale:
        raise ValueError("周边在线平差需要 GEE 原景 ID")
    expand_scale = args.expand_scale or not (args.local or args.reuse)
    config = {
        "version": "V1.1",
        "expand_scale": bool(expand_scale),
        "local_native": args.local_native,
        "shp": str(args.shp.resolve()),
        "files": files,
        "tasks": tasks,
        "grid": grid,
        "local": str(args.local.resolve()) if args.local else None,
        "block": args.block,
        "reuse": str(args.reuse.resolve()) if args.reuse else None,
        "landsat_only": args.landsat_only,
    }
    if calendar:
        config["calendar"] = calendar
    state = out / "plan.json"
    if state.exists():
        prior = json.loads(state.read_text("utf8"))
        prior.setdefault("landsat_only", False)
        if prior != json.loads(json.dumps(config)):
            raise ValueError("任务参数已改变，请指定新的 --out")
    elif any(p.name != ".running" for p in out.iterdir()):
        raise ValueError("首次运行须指定空输出目录")
    save_json(state, config)
    cache.mkdir(exist_ok=True)
    review.mkdir(exist_ok=True)
    status = out / "status.json"
    save_json(status, {"complete": False})
    progress = out / "progress.json"
    save_json(progress, dict(step="catalog", years=args.years))
    errors = load_errors(args.errors)
    if args.reuse:
        assets = replay_sources(args.reuse, config, cache)
    else:
        assets = local_sources(args.local) if args.local else cloud_sources(tasks, geometry, cache)
    rows = []
    for year, task in tasks.items():
        for row in assets:
            if args.landsat_only and row["sensor"] == "MODIS":
                continue
            day = row["day"]
            if task["search_start"] <= day <= task["search_end"] and not day.endswith("02-29"):
                rows.append(dict(row, year=year, day_offset=offset(day, task),
                                 in_season=task["season_start"] <= day <= task["season_end"]))
    if not args.reuse and not args.local:
        from cloud_screen import screen_cloud

        save_json(progress, dict(step="cloud_qa", landsat_total=len(rows)))
        rows = screen_cloud(rows, geometry, grid, mask, review)
    if not args.reuse and not args.local and not args.landsat_only:
        save_json(progress, dict(step="modis", landsat_total=len(rows)))
        rows.extend(modis_refs(tasks, rows, grid, cache))
    print(f"清点 {len(rows)} 景，网格 {grid['width']} × {grid['height']}", flush=True)
    rows.sort(key=lambda r: (r["day"], r["sensor"], r["asset"]))
    save_json(progress, dict(step="download_qc", landsat_total=sum(r["sensor"] != "MODIS" for r in rows)))
    catalog(rows, grid, mask, review, not (args.local or args.reuse))
    from seasonal_delivery import contact_sheets, area_summary, observed_pairs

    contact_sheets(review, rows)
    excluded = set(args.exclude)
    if excluded - set(r["id"] for r in rows):
        raise ValueError("排除的景号不在 review/scenes.csv")
    selected = [r for r in rows if r["id"] not in excluded and r["sensor"] != "MODIS"]
    if not selected and any(r["sensor"] != "MODIS" for r in rows):
        raise ValueError("已排除全部细尺度影像")
    rejected = {}
    for scene, path in args.reject:
        key = int(scene)
        if key in rejected or not any(row["id"] == key for row in selected):
            raise ValueError(f"局部排除需对应唯一入选细尺度景号 {key}")
        rejected[key] = str(Path(path).resolve())
    for row in selected:
        row["reject"] = rejected.get(row["id"])
    if args.local_native and any(r["sensor"] not in ("L5", "L7", "L8", "L9") for r in selected):
        raise ValueError("--local-native 文件名必须标明 L5、L7、L8 或 L9")
    if args.local:
        for row in selected:
            row["coordinated"] = not args.local_native
    save_json(progress, dict(step="screen_calibrate"))
    screen(selected, grid, mask, review)
    from functools import lru_cache

    @lru_cache(maxsize=1)
    def background():
        return coverage_gate.nearby_sources(
            tasks, assets, not (args.local or args.reuse), geometry, grid, mask, out
        )

    from scale_context import expanded_scale, describe_context
    audit = {}
    if expand_scale and required_links(selected):
        print("核查当地重叠期原生 C2 L2 观测", flush=True)
        blocked = {r["asset"] for r in rows if r["id"] in excluded or r.get("reject")}
        scale, audit = expanded_scale(selected, grid, mask, out, next(iter(tasks.values())), blocked)
    else:
        calibration = list(selected)
        if args.local_native:
            from datetime import date
            task = next(iter(tasks.values()))
            start, end = task["season_start"][5:], task["season_end"][5:]
            present = {r["asset"] for r in rows}
            extra = []
            for i, item in enumerate(assets, len(rows) + 1):
                if item["asset"] in present or item["sensor"] not in ("L5", "L7", "L8", "L9"):
                    continue
                md = item["day"][5:]
                inside = start <= md <= end if start <= end else md >= start or md <= end
                if inside and md != "02-29":
                    d = date.fromisoformat(item["day"])
                    extra.append(dict(item, id=i, year=d.year, day_offset=d.toordinal()))
            if extra:
                folder = out / "scale_context"
                folder.mkdir(exist_ok=True)
                screen(extra, grid, mask, folder)
                calibration.extend(extra)
        scale = adjust(selected, grid, mask, audit, calibration)
    save_json(out / "sensor_links.json", audit)
    context_notes = describe_context(audit)
    save_json(out / "scale.json", scale)
    by_year = {y: [r for r in selected if r["year"] == y] for y in tasks}
    lines = [
        "# ANCHOR Landsat V1.1 年度交付记录",
        "",
        "[六带覆盖验收](验收结果.csv)",
        "",
        f"主网格 {grid['crs']}，30 m。排除景号 {sorted(excluded)}。",
        "逐景二次质控见 review/screening.csv。训练候选景号见年度支撑 JSON。",
        "来源见 review/scenes.csv。支撑统计依次为当天、双侧、仅前、仅后、全季无。",
        errors.get("source", "变化图按原始差值计算。分层误差表可启用显著性分级。"),
        "",
        "|年|窗口|有效率|全实测|混合|当年估计|背景|无值|空间补全|展示补绘|尺度分量|",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    from collections import Counter
    models = [item for layer in scale.values() for item in layer["scenes"].values()
              if item["status"] != "无有效观测"]
    counts = Counter(item["sensor_model"] for item in models)
    decisions = Counter(item["status"] for item in models)
    pages = {}
    evidence = []
    pairs = []
    previous = None
    for year, task in tasks.items():
        save_json(progress, dict(step="reconstruct", year=year))
        print("重建", year, flush=True)
        others = [
            [r for r in group if tasks[y]["target_start"] <= r["day"] <= tasks[y]["target_end"]]
            for y, group in by_year.items()
            if y != year
        ]
        coarse = [
            r
            for r in rows
            if r["sensor"] == "MODIS" and r["year"] == year and r["id"] not in excluded
        ]
        stats = produce(
            year,
            task,
            by_year[year],
            others,
            coarse,
            grid,
            mask,
            scale,
            out,
            errors,
            args.patches,
            args.block,
            background,
        )
        pages[year] = stats["pages"]
        evidence.append(
            f"- {year} 年窗口内至少一次细尺度实测 {stats['window_observed_pixels']}/{stats['total']}，"
            f"使用 L7 补估锚点 {stats['window_anchor_pixels']} 像元。两类可重叠。"
        )
        line = [
            year,
            task["target_start"] + " 至 " + task["target_end"],
            format(stats["valid"] / stats["total"], ".2%"),
            *stats["methods"],
            stats["painted"],
            stats["component"],
        ]
        lines.append("| " + " | ".join(map(str, line)) + " |")
        if previous is not None:
            pairs.append(compare(out, grid, year, previous, errors))
        previous = year
    overview(out, args.years)
    area_summary(out, args.years, grid, mask, mask)
    visual_run = agent_review.begin(out, pages)
    lines.extend(
        [
            "",
            f"全期共同有值 {int(mask.sum())} 像元。尺度分量 0 表示采用独立尺度。",
            "",
            *evidence,
            "",
            *pairs,
            "",
            "## 辐射校准",
            "",
            f"有效场景的实际转换 {dict(counts)}。处理结果 {dict(decisions)}。",
            "[逐景最终系数](scale.json) · [重叠期资料及独立检验](sensor_links.json)。仅应用通过独立检验的转换。",
            "",
            *context_notes,
            "",
            *(observed_pairs(out, by_year, grid, mask) if len(tasks) > 1 else []),
            "",
            "[Agent 图审结论](review/图审记录.md) · [面积汇总](面积汇总.csv) · [质控明细](review/screening.csv)。人工签收另记。",
        ]
    )
    (out / "交付记录.md").write_text("\n".join(lines) + "\n", "utf8")
    save_json(
        status,
        {
            "complete": False,
            "stage": "review",
            "keep_work": getattr(args, "keep_work", False),
            "visual_run": visual_run,
            "visual": {str(y): "pending" for y in pages},
            "rejected_masks": rejected,
            "years": args.years,
            "common_valid": int(mask.sum()),
            "excluded": sorted(excluded),
            "error_table": errors,
        },
    )
    return grid, mask


def main(agent=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shp", type=Path, required=True)
    parser.add_argument("--years", type=year_list, required=True, help="2000:2025 或 2012,2018")
    parser.add_argument("--support", nargs=2, metavar=("START", "END"), help="辅助期，须包含成图季")
    parser.add_argument("--season", nargs=2, metavar=("START", "END"), help="06-01 09-30")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--local-native", action="store_true", help="本地六带为未协调的原生 Landsat SR")
    parser.add_argument("--expand-scale", action="store_true", help="复用任务时在线补取周边实测及 DEM")
    parser.add_argument("--landsat-only", action="store_true", help="跳过 MODIS 辅助资料")
    parser.add_argument("--reject", nargs=2, action="append", default=[], metavar=("ID", "MASK"),
                        help="指定景号和同网格局部污染掩膜，可重复")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--reuse", type=Path, help="从相同范围和季节的已完成 GEE 任务复用原始场景")
    source.add_argument("--local", type=Path, help="本地已质控反射率目录，缺省用 GEE")
    parser.add_argument("--exclude", nargs="*", type=int, default=[], help="图审排除的景号")
    parser.add_argument("--patches", type=Path, help="按年份命名的已核准 RGBA 补绘目录")
    parser.add_argument("--errors", type=Path, help="分层误差表 JSON")
    parser.add_argument("--block", type=int, choices=[64, 128, 256, 512], default=128)
    if agent:
        agent.configure(parser)
    args = parser.parse_args()
    if agent:
        agent.validate(parser, args)
    args.out.mkdir(parents=True, exist_ok=True)
    lock = args.out / ".running"
    with lock.open("x") as guard:
        import os
        guard.write(f"worker:{os.getpid()}")
    try:
        existing = set(args.out.rglob("*")) if agent else set()
        grid, mask = run(args)
        if agent and args.review_api:
            agent.review(args, run)
        save_json(args.out / "progress.json", dict(step="verify_publish"))
        coverage_gate.accept(args.out.resolve(), args.years, grid, mask)
        if agent:
            handoff.publish(args.out, args.delivery, args.years, existing)
    finally:
        lock.unlink(missing_ok=True)
    if agent and args.review_api and not args.keep_work:
        status = json.loads((args.out / "status.json").read_text("utf8"))
        if all(decision == "pass" for decision in status["visual"].values()):
            handoff.clean(args.delivery)


if __name__ == "__main__":
    main()
