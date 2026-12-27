"""Calendar, common grid and reusable scene cache for the seasonal product."""

import csv
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import partial
from time import sleep
import json
import re
import shutil
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import rasterio as rio
from rasterio.features import geometry_mask
from rasterio.transform import from_origin
from rasterio.warp import transform_geom, transform_bounds, Resampling
from rasterio.vrt import WarpedVRT
from rasterio.windows import Window
from shapely.geometry import mapping

from periods import annual_dates, month_days, expansion_windows
from zones import read_zones, shp_path

BANDS = ("Blue", "Green", "Red", "NIR", "SWIR1", "SWIR2")


def plan(shp, years, season, support=None, *, offline=False, previous=None):
    path = shp_path(str(shp), Path.cwd())
    info, _, _, geoms, _ = read_zones(dict(shp=str(path), site=path.stem))
    geom = geoms[0]
    lon, lat = geom.representative_point().coords[0]
    calendar = None
    if not season:
        if previous and previous.is_file():
            saved = json.loads(previous.read_text("utf8"))
            if saved["files"] == json.loads(json.dumps(info["files"])) and saved["shp"] == str(path.resolve()):
                calendar = saved.get("calendar")
                old = next(iter(saved["tasks"].values()))
                season = [old["season_start"][5:], old["season_end"][5:]]
                support = support or [old["search_start"][5:], old["search_end"][5:]]
        if not calendar and not season and not offline:
            from climate_calendar import calendar_for

            calendar = calendar_for(mapping(geom), lat)
        if calendar:
            season = calendar["target"]
            support = support or calendar["search"]
        elif not season:
            season = ["06-01", "09-30"] if lat >= 0 else ["12-01", "03-31"]
    period = list(month_days(season, "season"))
    search = list(month_days(support or period, "support"))
    if "02-29" in period + search:
        raise ValueError("季节端点请使用平年有效月日")
    if search == ["01-01", "12-31"] and period[0] > period[1]:
        start = date.fromisoformat("2001-" + period[0])
        search = [period[0], (start - timedelta(days=1)).strftime("%m-%d")]
    zone = dict(target_period=period, search_period=search)
    tasks = {}
    for year in years:
        task = annual_dates(year, zone, "end")
        task["windows"] = expansion_windows(task)
        tasks[year] = task
    first = next(iter(tasks.values()))
    print("统一日历", calendar["climate"] if calendar else "指定或离线",
          "中心日", first["center_date"][5:], "成图季", *period, "辅助期", *search, flush=True)
    crs = "EPSG:" + str((32600 if lat >= 0 else 32700) + min(60, int((lon + 180) // 6) + 1))
    if lat > 84 or lat < -80:
        crs = "EPSG:3413" if lat > 0 else "EPSG:3031"
    geometry = mapping(geom)
    west, south, east, north = transform_bounds("EPSG:4326", crs, *geom.bounds)
    left = np.floor((west + 15) / 30) * 30 - 15
    top = np.ceil((north + 15) / 30) * 30 - 15
    grid = dict(
        crs=crs,
        transform=from_origin(left, top, 30, 30),
        width=int(np.ceil((east - left) / 30)),
        height=int(np.ceil((top - south) / 30)),
    )
    mask = geometry_mask(
        [transform_geom("EPSG:4326", crs, geometry)],
        (grid["height"], grid["width"]),
        grid["transform"],
        invert=True,
    )
    if not mask.any():
        raise ValueError("研究区未覆盖任何 30 m 像元中心")
    return tasks, geometry, grid, mask, info["files"], calendar


def offset(day, task):
    center = date.fromisoformat(task["center_date"])

    def serial(t):
        return t.year * 365 + date(2001, t.month, t.day).timetuple().tm_yday

    return serial(date.fromisoformat(day)) - serial(center)


def windows(grid, size=512):
    for row in range(0, grid["height"], size):
        for col in range(0, grid["width"], size):
            yield Window(col, row, min(size, grid["width"] - col), min(size, grid["height"] - row))


def write_tif(path, grid, values, descriptions, nodata, **tags):
    tmp = path.with_suffix(".part.tif")
    with rio.open(
        tmp,
        "w",
        driver="GTiff",
        **grid,
        count=len(descriptions),
        dtype=values.dtype,
        nodata=nodata,
        compress="deflate",
        tiled=True,
        bigtiff="IF_SAFER",
    ) as ds:
        ds.write(values.transpose(2, 0, 1))
        ds.descriptions = tuple(descriptions)
        ds.update_tags(**tags)
    tmp.replace(path)


def local_sources(folder):
    result = []
    for f in sorted(folder.glob("*.tif")):
        match = re.fullmatch(r"(MODIS_)?(\d{4}-\d\d-\d\d)(?:_(.+))?", f.stem)
        if not match:
            continue
        day = date.fromisoformat(match[2]).isoformat()
        with rio.open(f) as ds:
            if not ds.crs or ds.count != 6 or not all(t.startswith("float") for t in ds.dtypes):
                raise ValueError(f"{f} 必须是带坐标的六带 Float 反射率")
        result.append(
            dict(
                day=day,
                sensor="MODIS" if match[1] else match[3] or "local",
                asset=str(f.resolve()),
                path=str(f.resolve()),
                cloud=None,
            )
        )
    if not any(r["sensor"] != "MODIS" for r in result):
        raise ValueError("缺少 YYYY-MM-DD[_传感器].tif 六带反射率")
    return result


def cloud_sources(tasks, geometry, cache):
    import ee
    from observation_cloud import connect

    sources = connect()
    region = ee.Geometry(geometry)
    result = []
    for year, task in tasks.items():
        path = cache / f"catalog_{year}.json"
        if not path.exists():
            rows = []
            end = date.fromisoformat(task["search_end"]) + timedelta(days=1)
            for sensor in ("L5", "L7", "L8", "L9"):
                collection = (
                    ee.ImageCollection(sources[sensor])
                    .filterBounds(region)
                    .filterDate(task["search_start"], end.isoformat())
                )
                pairs = collection.reduceColumns(
                    ee.Reducer.toList(2), ["system:index", "CLOUD_COVER"]
                ).getInfo()["list"]
                for index, cloud in sorted(pairs):
                    day = date(int(index[-8:-4]), int(index[-4:-2]), int(index[-2:]))
                    rows.append(
                        dict(
                            day=day.isoformat(),
                            sensor=sensor,
                            cloud=cloud,
                            asset=sources[sensor] + "/" + index,
                            path=str(cache / (index + ".tif")),
                        )
                    )
            save_json(path, rows)
        result.extend(json.loads(path.read_text("utf8")))
    return result


def save_json(path, obj):
    tmp = path.with_suffix(".part")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False), "utf8")
    tmp.replace(path)


def download_jobs(function, jobs, cap=8):
    """One bounded pool, then one serial retry for transient transport failures."""
    import ee
    from requests.exceptions import ConnectionError, Timeout

    workers = min(cap, max(1, int(os.getenv("ANCHOR_WORKERS", "6"))))
    pending = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        tasks = {pool.submit(function, job): job for job in jobs}
        for future in as_completed(tasks):
            try:
                future.result()
            except (Timeout, ConnectionError):
                pending.append(tasks[future])
            except ee.EEException as error:
                if not re.search(r"429|50[0234]|timed? ?out|deadline|rate limit|temporarily", str(error), re.I):
                    raise
                pending.append(tasks[future])
    if pending:
        print(f"低并发续传 {len(pending)} 个任务")
        sleep(2)
        for job in pending:
            function(job)


def fetch_all(rows, grid):
    unique = {Path(row["path"]): row for row in rows if row["sensor"] != "MODIS"}
    download_jobs(partial(fetch, grid=grid), [r for path, r in unique.items() if not path.exists()], cap=3)


def decode_landsat(arr):
    dn = np.stack([arr[b] for b in BANDS])
    values = np.empty((9, *dn.shape[1:]), dtype="float32")
    values[:6] = dn * 0.0000275 - 0.2
    values[:6, (dn == 0).any(axis=0)] = -9999
    for index, key in enumerate(("observed", "cloud", "shadow"), 6):
        values[index] = arr[key]
    return values


def fetch(row, grid):
    import ee
    from optical_ee import landsat, scene_masks

    path = Path(row["path"])
    if path.exists():
        return
    im = ee.Image(row["asset"])
    qa = scene_masks(im, row["sensor"])
    sr = landsat(im, row["sensor"])[0].rename(list(BANDS)).updateMask(qa["valid"])
    image = (
        sr.unmask(0, False).toUint16()
        .addBands(qa["observed"].unmask(0, False))
        .addBands(qa["cloud"].unmask(0, False))
        .addBands(qa["shadow"].unmask(0, False))
    )
    tmp = path.with_suffix(".part.tif")
    with rio.open(
        tmp,
        "w",
        driver="GTiff",
        **grid,
        count=9,
        dtype="float32",
        nodata=-9999,
        tiled=True,
        compress="deflate",
    ) as dst:
        from cloud_screen import TILE

        tiles = row.get("cloud_stats", {}).get("tiles")
        if tiles is not None:
            tiles = set(tiles)
        for index, win in enumerate(windows(grid, TILE)):
            if tiles is not None and index not in tiles:
                continue
            tr = dst.window_transform(win)
            request = dict(
                dimensions=dict(width=win.width, height=win.height),
                crsCode=grid["crs"],
                affineTransform=dict(
                    scaleX=30, scaleY=-30, translateX=tr.c, translateY=tr.f, shearX=0, shearY=0
                ),
            )
            arr = ee.data.computePixels(
                dict(expression=image, fileFormat="NUMPY_NDARRAY", grid=request)
            )
            dst.write(decode_landsat(arr), window=win)
    tmp.replace(path)


def pixels(row, grid, window=None, stats=False, screening=False):
    with rio.open(row["path"]) as ds:
        if (
            ds.crs == grid["crs"]
            and ds.transform == grid["transform"]
            and ds.shape == (grid["height"], grid["width"])
        ):
            a = ds.read(window=window, masked=True, out_dtype="float32").filled(np.nan)
        else:
            with WarpedVRT(
                ds, **grid, dtype="float32", nodata=np.nan, resampling=Resampling.nearest
            ) as vrt:
                a = vrt.read(window=window, masked=True).filled(np.nan)
        if ds.nodata is not None and np.isfinite(ds.nodata):
            a[a == ds.nodata] = np.nan
    sr = a[:6].transpose(1, 2, 0)
    valid = np.isfinite(sr).all(2) & (sr >= -0.2).all(2) & (sr <= 1.61).all(2)
    if len(a) > 6:
        valid &= a[6] > 0
    seen = a[6] > 0 if len(a) > 6 else valid.copy()
    if row.get("qc_path"):
        with rio.open(row["qc_path"]) as src:
            valid &= src.read(1, window=window) == 0
    sr[~valid] = np.nan
    if screening:
        obscured = np.zeros_like(valid)
        if len(a) >= 8:
            obscured |= a[7] > 0
        if len(a) >= 9:
            obscured |= a[8] > 0
        return sr, obscured
    if stats:
        return sr, valid, seen, (a[7] > 0 if len(a) >= 8 else None)
    return sr


def coarse_reader(rows, grid):
    """Cache one year's aligned native-size MODIS arrays, with a bounded RAM budget."""
    import psutil

    budget = min(384 * 1024**2, psutil.virtual_memory().available // 12)
    data = {}
    for row in rows:
        with rio.open(row["path"]) as ds:
            size = ds.width * ds.height * ds.count * 4
            if (size > budget or ds.crs != grid["crs"] or ds.count != 6
                    or ds.shape != ((grid["height"] + 15) // 16, (grid["width"] + 15) // 16)
                    or ds.transform != grid["transform"] * rio.Affine.scale(16)):
                continue
            values = ds.read(masked=True, out_dtype="float32").filled(np.nan).transpose(1, 2, 0)
            valid = np.isfinite(values).all(2) & (values >= -0.2).all(2) & (values <= 1.61).all(2)
            values[~valid] = np.nan
            data[row["day_offset"]] = values
            budget -= size

    def block(win):
        y = np.arange(win.row_off, win.row_off + win.height) // 16
        x = np.arange(win.col_off, win.col_off + win.width) // 16
        index = np.ix_(y, x)
        return {row["day_offset"]: data[row["day_offset"]][index]
                if row["day_offset"] in data else pixels(row, grid, win) for row in rows}

    return block


def preview(row, grid, mask):
    """Read only a display-sized array. Never expand a MODIS scene to 30 m here."""
    from PIL import Image

    h, w = mask.shape
    ratio = min(1, 240 / max(h, w))
    height, width = max(1, round(h * ratio)), max(1, round(w * ratio))
    shape = (height, width)
    ys = ((np.arange(height) + 0.5) * h / height).astype(int)
    xs = ((np.arange(width) + 0.5) * w / width).astype(int)
    inside = mask[np.ix_(ys, xs)]
    if row.get("preview") and row["preview"].is_file() and not row.get("qc_path"):
        with Image.open(row["preview"]) as image:
            view = np.array(image)
        view[~inside] = 0
        return Image.fromarray(view)
    with rio.open(row["path"]) as ds:
        with WarpedVRT(ds, **grid, dtype="float32", nodata=np.nan,
                       resampling=Resampling.nearest) as vrt:
            data = vrt.read([3, 2, 1], out_shape=(3, *shape), masked=True).filled(np.nan)
    if row.get("qc_path"):
        with rio.open(row["qc_path"]) as qc:
            inside &= qc.read(1, out_shape=shape) == 0
    data[:, ~inside] = 0
    return Image.fromarray(np.uint8(np.clip(np.nan_to_num(data.transpose(1, 2, 0)) / 0.3, 0, 1) * 255))


def scene_counts(row, grid, mask, weights):
    if "cloud_stats" in row:
        stats = row["cloud_stats"]
        return stats["observed"], stats["valid"], stats["cloud"]
    if row["sensor"] == "MODIS":
        with rio.open(row["path"]) as ds:
            if (ds.crs == grid["crs"] and ds.shape == weights.shape
                    and ds.transform == grid["transform"] * rio.Affine.scale(16)):
                values = ds.read(masked=True, out_dtype="float32").filled(np.nan)
                valid = np.isfinite(values).all(0) & (values >= -0.2).all(0) & (values <= 1.61).all(0)
                count = int(weights[valid].sum())
                return count, count, None
    seen_total = valid_total = cloud_total = 0
    has_cloud = False
    for win in windows(grid):
        inside = mask[win.toslices()]
        if not inside.any():
            continue
        _, valid, seen, cloud = pixels(row, grid, win, stats=True)
        seen_total += int((seen & inside).sum())
        valid_total += int((valid & inside).sum())
        if cloud is not None:
            has_cloud = True
            cloud_total += int((cloud & seen & inside).sum())
    return seen_total, valid_total, cloud_total if has_cloud else None


def catalog(rows, grid, mask, folder, online):
    if online:
        from cloud_screen import render_previews
        render_previews(rows, grid, folder)
        fetch_all(rows, grid)
    total = int(mask.sum())
    weights = np.add.reduceat(mask, np.arange(0, mask.shape[0], 16), axis=0)
    weights = np.add.reduceat(weights, np.arange(0, mask.shape[1], 16), axis=1)

    def describe(item):
        index, row = item
        row["id"] = index
        seen, valid, clouds = scene_counts(row, grid, mask, weights)
        cloud_pct = 100 * clouds / seen if seen and clouds is not None else None
        preview(row, grid, mask).save(folder / f'{index:04}_{row["day"]}.png')
        return [index, row["day"], row["sensor"], row["asset"], seen * 0.0009,
                seen / total, row["cloud"], cloud_pct, valid / total]

    tmp = folder / "scenes.part"
    with tmp.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.writer(stream)
        writer.writerow(["id", "day", "sensor", "asset", "observed_km2", "observed_fraction",
                         "scene_cloud_pct", "roi_cloud_pct", "valid_fraction"])
        with ThreadPoolExecutor(max_workers=3) as pool:
            for record in pool.map(describe, enumerate(rows, 1)):
                writer.writerow(record)
                if record[0] % 10 == 0:
                    stream.flush()
    tmp.replace(folder / "scenes.csv")


def modis_refs(tasks, rows, grid, cache):
    """Read Terra's actual daily observations at coarse resolution, in bounded stacks."""
    import ee

    coarse = dict(
        grid,
        width=(grid["width"] + 15) // 16,
        height=(grid["height"] + 15) // 16,
        transform=grid["transform"] * rio.Affine.scale(16),
    )
    tr = coarse["transform"]
    result = []
    names = ["sur_refl_b0" + str(i) for i in (3, 4, 1, 2, 6, 7)]
    capacity = max(1, min(16, 1200000 // (coarse["width"] * coarse["height"])))
    for year, task in tasks.items():
        if year < 2000:
            continue
        manifest = cache / f"modis_{year}.json"
        if not manifest.exists():
            dates = (
                ee.ImageCollection("MODIS/061/MOD09GA")
                .filterDate(
                    task["search_start"],
                    (date.fromisoformat(task["search_end"]) + timedelta(days=1)).isoformat(),
                )
                .aggregate_array("system:index")
                .getInfo()
            )
            save_json(manifest, dates)
        needed = {r["day"] for r in rows if r["year"] == year}
        missing = []
        for idx in json.loads(manifest.read_text("utf8")):
            day = idx.replace("_", "-")
            if day.endswith("02-29") or (day not in needed and abs(offset(day, task)) > 20):
                continue
            path = cache / f"MODIS_{day}.tif"
            asset = "MODIS/061/MOD09GA/" + idx
            if not path.is_file():
                missing.append((path, asset))
            result.append(
                dict(
                    year=year,
                    day=day,
                    sensor="MODIS",
                    day_offset=offset(day, task),
                    asset=asset,
                    path=str(path),
                    cloud=None,
                )
            )
        def download_batch(batch):
            layers = []
            for i, (_, asset) in enumerate(batch):
                im = ee.Image(asset)
                state = im.select("state_1km")
                ok = (
                    state.bitwiseAnd(7 + 768 + 1024 + 4096)
                    .eq(0)
                    .And(im.select("QC_500m").bitwiseAnd(3).lte(1))
                )
                src = im.select(names)
                ok = ok.And(src.reduce(ee.Reducer.min()).gte(-100)).And(
                    src.reduce(ee.Reducer.max()).lte(10000)
                )
                layers.append(
                    src.updateMask(ok).unmask(-9999, False).toInt16().rename([f"d{i}_{b}" for b in BANDS])
                )
            req = dict(
                dimensions=dict(width=coarse["width"], height=coarse["height"]),
                crsCode=grid["crs"],
                affineTransform=dict(
                    scaleX=480, scaleY=-480, translateX=tr.c, translateY=tr.f, shearX=0, shearY=0
                ),
            )
            arr = ee.data.computePixels(
                dict(expression=ee.Image.cat(*layers), fileFormat="NUMPY_NDARRAY", grid=req)
            )
            for i, (path, _) in enumerate(batch):
                a = np.stack([arr[f"d{i}_{b}"] for b in BANDS], axis=2).astype("float32")
                a[a == -9999] = np.nan
                write_tif(path, coarse, a * 0.0001, BANDS, np.nan)
        batches = [missing[pos:pos + capacity] for pos in range(0, len(missing), capacity)]
        download_jobs(download_batch, batches, cap=3)
    return result


def replay_sources(previous, config, cache):
    """Copy only catalogued, grid-matched raw GEE inputs into a new run."""
    prior = json.loads((previous / "plan.json").read_text("utf8"))
    state = json.loads((previous / "status.json").read_text("utf8"))
    expected = json.loads(json.dumps(config))
    if prior.get("local") or not state.get("complete") or previous.resolve() == cache.parent:
        raise ValueError("须从已完成的另一份 GEE 任务复用")
    for key in ("grid", "tasks", "landsat_only", "shp"):
        if prior.get(key) != expected[key]:
            raise ValueError(f"复用任务的 {key} 不一致")
    rows = []
    with (previous / "review/scenes.csv").open(encoding="utf-8-sig") as stream:
        for item in csv.DictReader(stream):
            modis = item["sensor"] == "MODIS"
            stem = "MODIS_" + item["day"] if modis else Path(item["asset"]).name
            src = previous / "cache" / (stem + ".tif")
            dst = cache / src.name
            with rio.open(src) as ds:
                if ds.count != (6 if modis else 9):
                    raise ValueError(f"{src.name} 缺少所需波段，请重新在线生产")
            if not dst.exists():
                tmp = dst.with_suffix(".part.tif")
                shutil.copyfile(src, tmp)
                tmp.replace(dst)
            rows.append(dict(day=item["day"], sensor=item["sensor"], asset=item["asset"],
                             path=str(dst), cloud=item["scene_cloud_pct"] or None))
    return rows
