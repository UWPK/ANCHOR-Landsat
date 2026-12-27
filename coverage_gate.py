"""Complete and verify the six-band annual raster on the actual AOI grid."""

import csv
import json
from datetime import date

import numpy as np
import rasterio as rio
from scipy.ndimage import distance_transform_edt

from seasonal_inputs import BANDS, cloud_sources, fetch_all, pixels, save_json, windows
from seasonal_qc import screen


def nearby_sources(tasks, assets, online, geometry, grid, mask, out):
    """Look outside requested years only when the entire series lacks fine observations."""
    center = next(iter(tasks.values()))
    start, end = center["target_start"], center["target_end"]
    folder = out / "background"
    folder.mkdir(exist_ok=True)
    for year in sorted(set(range(1984, date.today().year + 1)) - tasks.keys(),
                       key=lambda y: (min(abs(y - requested) for requested in tasks), y)):
        task = dict(search_start=str(year - int(start[:4] != end[:4])) + start[4:],
                    search_end=str(year) + end[4:])
        candidates = cloud_sources({year: task}, geometry, folder) if online else assets
        rows = []
        for item in candidates:
            if item["sensor"] == "MODIS" or not task["search_start"] <= item["day"] <= task["search_end"]:
                continue
            day = date.fromisoformat(item["day"])
            rows.append(dict(item, id=len(rows) + 1, year=year, day_offset=day.toordinal()))
        if rows:
            if online:
                from cloud_screen import screen_cloud
                rows = screen_cloud(rows, geometry, grid, mask, folder)
                if not rows:
                    continue
                fetch_all(rows, grid)
            screen(rows, grid, mask, folder)
            if any(row["qc_counts"][0] for row in rows):
                save_json(folder / "sources.json", [r["asset"] for r in rows])
                return rows
    return []


def complete(sr, qa, mask, grid, background):
    missing = mask & ~np.isfinite(sr).all(axis=2)
    filled = missing.copy()
    used = []
    for row in background:
        if not missing.any():
            break
        candidate = pixels(row, grid)
        use = missing & np.isfinite(candidate).all(axis=2)
        if use.any():
            sr[use] = candidate[use]
            qa[:, :, 0][use] = 4
            missing[use] = False
            used.append(dict(asset=row["asset"], pixels=int(use.sum())))
    donors = mask & ~missing
    if not donors.any():
        raise ValueError("历史与当期均无六带有效像元，需要覆盖研究区的参考影像")
    if missing.any():
        indices = distance_transform_edt(~donors, return_distances=False, return_indices=True)
        sr[missing] = sr[tuple(indices[:, missing])]
        qa[:, :, 0][missing] = 6
    qa[filled, 5:8] = (0, 10000, 0)
    qa[filled, 8:11] = 0
    return used


def verify(path, grid, mask):
    missing = np.zeros(len(BANDS), dtype=np.int64)
    incomplete = 0
    exterior = 0
    with rio.open(path) as ds:
        if (ds.crs != rio.crs.CRS.from_user_input(grid["crs"]) or ds.shape != mask.shape
                or ds.transform != grid["transform"] or ds.descriptions != BANDS):
            raise ValueError(f"{path.name} 波段或网格错误")
        for window in windows(grid):
            inside = mask[window.toslices()]
            data = ds.read(window=window, masked=True).filled(np.nan)
            invalid = ~np.isfinite(data[:, inside])
            missing += invalid.sum(axis=1)
            incomplete += int(invalid.any(axis=0).sum())
            exterior += int(np.isfinite(data[:, ~inside]).any(axis=0).sum())
    total = int(mask.sum())

    return dict(total=total, exterior=exterior, valid=total - incomplete, missing_pixels=incomplete,
                missing_by_band=dict(zip(BANDS, missing.tolist())), coverage=(total - incomplete) / total)

def accept(out, years, grid, mask):
    """One local acceptance pass after the final production or visual correction."""
    status = json.loads((out / "status.json").read_text("utf8"))
    annual = {}
    tmp = out / "验收结果.csv.part"
    with tmp.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["年份", "验收", "区内像元", "六带完整", "覆盖率", "区内缺失", "区外有值",
                         *[b + "缺失" for b in BANDS], "全实测", "混合", "当年估计",
                         "历史背景", "无值", "空间补全"])
        for year in years:
            result = verify(out / f"{year}_SR.tif", grid, mask)
            with rio.open(out / f"{year}_QA.tif") as ds:
                if (ds.crs != rio.crs.CRS.from_user_input(grid["crs"])
                        or ds.transform != grid["transform"] or ds.shape != mask.shape):
                    raise ValueError(f"{year} QA 网格错误")
                method = ds.read(1)[mask]
            counts = [int((method == i).sum()) for i in range(1, 7)]
            passed = (not result["missing_pixels"] and not result["exterior"]
                      and sum(counts) == result["total"] and counts[4] == 0)
            result.update(methods=counts, passed=passed)
            annual[year] = result
            label = "通过" if passed else "失败"
            writer.writerow([year, label, result["total"], result["valid"], f"{result['coverage']:.2%}",
                             result["missing_pixels"], result["exterior"],
                             *result["missing_by_band"].values(), *counts])
            print(f"{year} {label}  六带覆盖 {result['valid']}/{result['total']} "
                  f"({result['coverage']:.2%})，缺失 {result['missing_pixels']}，"
                  f"历史背景 {counts[3]}，空间补全 {counts[5]}")
    tmp.replace(out / "验收结果.csv")
    passed = all(r["passed"] for r in annual.values())
    status.update(complete=passed, stage="accepted" if passed else "failed",
                  coverage=min(r["coverage"] for r in annual.values()), annual=annual)
    save_json(out / "status.json", status)
    if not passed:
        raise ValueError("覆盖验收失败，见验收结果.csv")
    print(out / "验收结果.csv")
