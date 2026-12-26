"""Additional same-scene observations for radiometric ties; never enlarge the product grid."""


import numpy as np
import rasterio as rio

from seasonal_inputs import fetch_all, pixels, save_json, windows, write_tif
from seasonal_qc import screen
from seasonal_scale import LINKS, adjust, matched, required_links
from datetime import date
import json


def terrain(grid, folder):
    import ee

    path = folder / "terrain.tif"
    if not path.exists():
        dem = ee.Image("NASA/NASADEM_HGT/001").select("elevation")
        image = dem.addBands(ee.Terrain.slope(dem).rename("slope")).toFloat().unmask(-9999, False)
        data = np.empty((grid["height"], grid["width"], 2), "float32")
        for win in windows(grid):
            tr = grid["transform"] * rio.Affine.translation(win.col_off, win.row_off)
            request = dict(dimensions=dict(width=win.width, height=win.height),
                           crsCode=grid["crs"], affineTransform=dict(
                               scaleX=30, scaleY=-30, translateX=tr.c, translateY=tr.f,
                               shearX=0, shearY=0))
            values = ee.data.computePixels(dict(expression=image, fileFormat="NUMPY_NDARRAY",
                                                grid=request))
            data[win.toslices()] = np.stack([values["elevation"], values["slope"]], axis=2)
        write_tif(path, grid, data, ("elevation_m", "slope_deg"), -9999,
                  source="NASA/NASADEM_HGT/001")
    with rio.open(path) as src:
        return src.read(2, masked=True).filled(np.nan)


def archive(folder, grid, task, links, excluded):
    """Discover overlap dates independently of the output years. Cache metadata only."""
    from observation_cloud import connect
    import ee

    catalog = folder / "overlap.json"
    if not catalog.exists():
        sources = connect()
        tr = grid["transform"]
        left, top = tr * (0, 0)
        right, bottom = tr * (grid["width"], grid["height"])
        area = ee.Geometry.Rectangle([left, bottom, right, top], grid["crs"], False)
        start, end = task["season_start"][5:], task["season_end"][5:]
        sensors = set()
        for link in links:
            source, targets = LINKS[link]
            sensors.update((source, *targets))
        rows = []
        for sensor in sorted(sensors):
            collection = ee.ImageCollection(sources[sensor]).filterBounds(area)
            first = 1999 if sensor == "L5" or (sensor == "L7" and "L5" in sensors) else 2013
            last = 2012 if sensor == "L5" else 2025
            for year in range(first, last, 5):
                indexes = (collection.filterDate(f"{year}-01-01", f"{min(year+5, last)}-01-01")
                           .aggregate_array("system:index").getInfo())
                for index in sorted(indexes):
                    day = date.fromisoformat(index[-8:])
                    md = day.isoformat()[5:]
                    inside = start <= md <= end if start <= end else md >= start or md <= end
                    if inside and md != "02-29":
                        rows.append(dict(asset=sources[sensor] + "/" + index, sensor=sensor,
                                         day=day.isoformat(), year=day.year, day_offset=day.toordinal()))
        save_json(catalog, rows)
    candidates = [r for r in json.loads(catalog.read_text("utf8")) if r["asset"] not in excluded]
    chosen = {}
    for link in links:
        dates = matched(candidates, link)
        # Bound archive transfers per link while spanning the overlap period.
        for i in np.linspace(0, len(dates) - 1, min(len(dates), 12), dtype=int):
            for side in dates[i]:
                for row in side:
                    chosen[row["asset"]] = row
    return [dict(row, id=i, path=folder / (asset.split("/")[-1] + ".tif"))
            for i, (asset, row) in enumerate(sorted(chosen.items()), 1)]


def expanded_scale(rows, grid, mask, out, task, excluded):
    from observation_cloud import connect

    folder = out / "scale_context"
    folder.mkdir(exist_ok=True)
    dx = max(0, (512 - grid["width"] + 1) // 2)
    dy = max(0, (512 - grid["height"] + 1) // 2)
    extended = dict(grid, width=grid["width"] + 2 * dx, height=grid["height"] + 2 * dy,
                    transform=grid["transform"] * rio.Affine.translation(-dx, -dy))
    selected = archive(folder, extended, task, required_links(rows), excluded)
    audit = {}
    support = np.ones((extended["height"], extended["width"]), bool)
    terrain_used = False
    if selected:
        if not (folder / "terrain.tif").exists() or any(not r["path"].exists() for r in selected):
            connect()
        slope = terrain(extended, folder)
        if np.isfinite(slope).any():
            support &= np.isfinite(slope) & (slope < 10)
            terrain_used = True
        print("同季相隔至多一天的交叉校准原景", len(selected), flush=True)
        fetch_all(selected, extended)
        screen(selected, extended, np.ones_like(support), folder)
    layers = adjust(rows, extended, support, audit, calibration=selected)
    save_json(folder / "evidence.json", dict(grid=extended, terrain_used=terrain_used, links=audit))
    return layers, audit


def describe_context(audit):
    lines = []
    for name, result in audit.items():
        lines.append(f"- {name}　候选 {len(result['pairs'])} 对，共同有效 {result['usable_dates']} 对，"
                     f"配对像元累计 {result['common_pixels']}，预留检验像元 {result.get('holdout', 0)}，"
                     f"{result['status']}。")
    return lines
