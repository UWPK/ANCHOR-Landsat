"""Products, optional masked display patches and conservative paired change flags."""

import csv
import json
from pathlib import Path

import numpy as np
import rasterio as rio
from PIL import Image, ImageDraw, ImageOps
from seasonal_inputs import write_tif, BANDS

METRICS = (*BANDS, "NDVI", "MNDWI")
QA = (
    "method",
    "support",
    "obs_days",
    "mean_lag",
    "span",
    "observed_x10000",
    "predicted_x10000",
    "missing_x10000",
    "component",
    "sources",
    "error_verified",
    "nearest_lag",
)


def metrics(a):
    def index(i, j):
        den = a[:, :, i] + a[:, :, j]
        return np.divide(
            a[:, :, i] - a[:, :, j], den, out=np.full_like(den, np.nan), where=abs(den) >= 0.0001
        )

    return np.dstack((a, index(3, 2), index(1, 4)))


def error_lookup(qa, table):
    sigma = np.full((*qa.shape[:2], 8), np.nan, "float32")
    for key, values in table.get("annual", {}).items():
        method, support, component = map(int, key.split("/"))
        use = (qa[:, :, 0] == method) & (qa[:, :, 1] == support) & (qa[:, :, 8] == component)
        sigma[use] = values
    return sigma


def compare(out, grid, year, previous, table):
    def load(y, kind):
        with rio.open(out / f"{y}_{kind}.tif") as src:
            return src.read().transpose(1, 2, 0)

    first = load(previous, "QA")
    last = load(year, "QA")
    change = metrics(load(year, "SR")) - metrics(load(previous, "SR"))
    valid = np.isfinite(change)
    flags = valid.astype("uint8")
    connected = (first[:, :, 8] > 0) & (first[:, :, 8] == last[:, :, 8])
    reasons = (~connected).astype("uint8")
    for qa in (first, last):
        reasons[qa[:, :, 0] > 3] |= 2
        reasons[qa[:, :, 7] != 0] |= 4
        reasons[qa[:, :, 10] != 1] |= 8
    eligible = reasons == 0
    limits = np.full(change.shape, np.nan, "float32")
    for key, threshold in table.get("pairs", {}).items():
        m1, s1, m2, s2, c = map(int, key.split("/"))
        use = (
            connected
            & (first[:, :, 0] == m1)
            & (first[:, :, 1] == s1)
            & (last[:, :, 0] == m2)
            & (last[:, :, 1] == s2)
            & (last[:, :, 8] == c)
        )
        limits[use] = threshold
    verified = valid & eligible[:, :, None] & np.isfinite(limits)
    codes = np.broadcast_to(reasons[:, :, None], valid.shape).copy()
    codes[~np.isfinite(limits)] |= 16
    codes[~valid] = 255
    flags[verified] = 2
    flags[verified & (change > limits)] = 3
    flags[verified & (change < -limits)] = 4
    stem = f"{previous}_{year}.tif"
    write_tif(out / ("变化_" + stem), grid, change, METRICS, np.nan)
    write_tif(out / ("可比性_" + stem), grid, flags, METRICS, 0)
    write_tif(out / ("限制原因_" + stem), grid, codes, METRICS, 255)
    return f"{previous} → {year}　六带差值 {valid[:,:,:6].all(2).sum()} 像元，可定量比较 {verified[:,:,:6].all(2).sum()} 像元。"


def display(out, grid, year, sr, qa, mask, patches, repairs=None):
    rgb = np.uint8(np.clip(np.nan_to_num(sr[:, :, [2, 1, 0]]) / 0.3, 0, 1) * 255)
    allowed = mask & (qa[:, :, 0] != 1) & (qa[:, :, 5] == 0)
    if repairs is not None:
        allowed |= mask & (repairs > 0) & (qa[:, :, 5] < 5000)
    write_tif(
        out / "review" / f"{year}_allowed.tif",
        grid,
        allowed[:, :, None].astype("uint8"),
        ("eligible",),
        None,
    )
    changed = np.zeros(mask.shape, "uint8")
    references = "[]"
    base = rgb.copy()
    if patches and (patches / f"{year}.tif").exists():
        with rio.open(patches / f"{year}.tif") as ds:
            if (
                ds.count != 4
                or set(ds.dtypes) != {"uint8"}
                or ds.shape != mask.shape
                or ds.crs != rio.crs.CRS.from_string(grid["crs"])
                or ds.transform != grid["transform"]
            ):
                raise ValueError(f"{year} 补绘文件须为同网格 RGBA Byte")
            references = ds.tags().get("references", "[]")
            rgba = ds.read().transpose(1, 2, 0)
        use = allowed & (rgba[:, :, 3] == 255)
        rgb[use] = rgba[use, :3]
        changed[use] = 1
    assert np.array_equal(base[~allowed], rgb[~allowed])
    write_tif(out / f"{year}_展示.tif", grid, rgb, ("R", "G", "B"), None)
    write_tif(out / f"{year}_补绘掩膜.tif", grid, changed[:, :, None], ("painted",), None, references=references)
    return int(changed.sum())


def overview(out, years):
    cols = min(len(years), 4)
    canvas = Image.new("RGB", (cols * 324, ((len(years) + cols - 1) // cols) * 340), "white")
    draw = ImageDraw.Draw(canvas)
    for i, year in enumerate(years):
        with rio.open(out / f"{year}_展示.tif") as ds:
            img = Image.fromarray(ds.read().transpose(1, 2, 0))
        img = ImageOps.contain(img, (312, 310), Image.Resampling.NEAREST if max(img.size) < 310 else Image.Resampling.LANCZOS)
        x, y = i % cols * 324, i // cols * 340
        draw.text((x + 8, y + 5), str(year), fill="black")
        canvas.paste(img, (x + (324 - img.width) // 2, y + 22 + (310 - img.height) // 2))
    canvas.save(out / "全序列总览.png")


def load_errors(path):
    if not path:
        return {}
    table = json.loads(Path(path).read_text("utf8"))
    if table.get("version") not in ("V1.1", "V1.0", "8.2") or not table.get("source"):
        raise ValueError("误差表需要 version=V1.1 和 source")
    for key in ("annual", "pairs"):
        for seq in table[key].values():
            a = np.asarray(seq, float)
            if a.shape != (8,) or not np.isfinite(a).all() or (a < 0).any():
                raise ValueError("各误差层应提供八个非负有限数")
    return table


def contact_sheets(folder, rows):
    for year in sorted({row["year"] for row in rows}):
        scenes = [r for r in rows if r["year"] == year and r["sensor"] != "MODIS"]
        if not scenes:
            continue
        cols = min(5, len(scenes))
        sheet = Image.new("RGB", (cols * 248, ((len(scenes) + cols - 1) // cols) * 268), "white")
        draw = ImageDraw.Draw(sheet)
        for i, row in enumerate(scenes):
            x, y = i % cols * 248, i // cols * 268
            source = folder / f'{row["id"]:04}_{row["day"]}.png'
            with Image.open(source) as tile:
                preview = ImageOps.contain(tile, (240, 240), Image.Resampling.NEAREST)
                sheet.paste(preview, (x + 124 - preview.width // 2, y + 143 - preview.height // 2))
            draw.text((x + 4, y + 4), f"#{row['id']}  {row['day']}  {row['sensor']}", fill="black")
        sheet.save(folder / f"{year}_review.png")

def area_summary(out, years, grid, mask, common):
    """Count projected area on each valid footprint and on the common SR footprint."""
    area = abs(grid["transform"].determinant) / 1e6
    with (out / "面积汇总.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["起年", "止年", "间隔年", "范围", "指标", "类别", "像元", "km2"])
        def emit(start, end, metric, label, use):
            for domain, region in (("本期", mask), ("全期SR交集", common)):
                count = int((region & use).sum())
                writer.writerow([start, end, end - start, domain, metric, label, count,
                                 round(count * area, 6)])

        previous = None
        for year in years:
            with rio.open(out / f"{year}_QA.tif") as src:
                method = src.read(1)
            for i, label in enumerate(("全实测", "混合", "当年估计", "历史背景", "无值", "空间补全"), 1):
                emit(year, year, "SR", label, method == i)
            with rio.open(out / f"{year}_补绘掩膜.tif") as src:
                emit(year, year, "RGB", "展示补绘", src.read(1) == 1)
            if previous is not None:
                with rio.open(out / f"可比性_{previous}_{year}.tif") as src:
                    for i, metric in enumerate(METRICS, 1):
                        flag = src.read(i)
                        for code, label in enumerate(("缺值", "未核实", "未检出明显变化", "增加", "减少")):
                            emit(previous, year, metric, label, flag == code)
            previous = year


def observed_pairs(out, by_year, grid, mask):
    """Audit direct differences on matched acquisitions, independent of annual modelling."""
    from seasonal_inputs import pixels

    years = sorted(by_year)
    lines = ["## 同传感器实测对照", "",
             "每行限于两景共同有效像元，统计后期减前期的逐像元差值中位数。"
             "窗外日期只作季节旁证。各行范围可能不同，详见[六带与指数明细](实测配对.csv)。", "",
             "|传感器|前期|后期|时段|共同像元|ΔNDVI|ΔMNDWI|",
             "|---|---|---|---|---:|---:|---:|"]
    with (out / "实测配对.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["前景号", "后景号", "传感器", "前日期", "后日期", "时段",
                         "共同像元", "覆盖率", *METRICS])
        for start, end in zip(years, years[1:]):
            for a in by_year[start]:
                if not a["qc_counts"][0]:
                    continue
                first = None
                for b in by_year[end]:
                    if a["sensor"] != b["sensor"] or a["sensor"] == "local":
                        continue
                    if not b["qc_counts"][0] or abs(a["day_offset"] - b["day_offset"]) > 3:
                        continue
                    if first is None:
                        first = metrics(pixels(a, grid))
                    delta = metrics(pixels(b, grid)) - first
                    valid = mask & np.isfinite(delta).all(2)
                    n = int(valid.sum())
                    if not n:
                        continue
                    med = np.median(delta[valid], axis=0)
                    period = "窗内" if max(abs(a["day_offset"]), abs(b["day_offset"])) <= 20 else "窗外旁证"
                    writer.writerow([a["id"], b["id"], a["sensor"], a["day"], b["day"],
                                     period, n, n / int(mask.sum()), *med])
                    lines.append(f"|{a['sensor']}|{a['day']}|{b['day']}|{period}|{n}|"
                                 f"{med[6]:+.3f}|{med[7]:+.3f}|")
    if len(lines) == 6:
        return ["同传感器实测无满足相对中心日相差 3 天以内的有效配对。"]
    return lines
