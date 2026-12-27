"""Screen Landsat at the production projection before requesting pixel blocks."""

import csv
import json
from pathlib import Path
from threading import Lock

import numpy as np
import ee

from optical_ee import scene_masks
from seasonal_inputs import download_jobs, save_json, windows

# Six UInt16 channels plus three bytes stay below the 48 MB request limit.
TILE = 1280


# Split remaps within one expression and bound the serialized request size.
REMAP_BATCH = 4096
REQUEST_LIMIT = 32 * REMAP_BATCH


def read_block(image, grid, win):
    tr = grid["transform"]
    request = dict(
        dimensions=dict(width=win.width, height=win.height), crsCode=grid["crs"],
        affineTransform=dict(scaleX=tr.a, scaleY=tr.e, shearX=0, shearY=0,
                             translateX=tr.c + win.col_off * tr.a,
                             translateY=tr.f + win.row_off * tr.e),
    )
    return ee.data.computePixels(dict(expression=image, fileFormat="NUMPY_NDARRAY", grid=request))


def align_region(region, grid, mask, folder):
    """Compare pixel membership once, including equal-count swaps and holes."""
    transform = list(grid["transform"])[:6]
    projection = ee.Projection(grid["crs"], transform)
    coords = ee.Image.pixelCoordinates(projection).floor().toInt64()
    x, y = coords.select("x"), coords.select("y")
    width, height = grid["width"], grid["height"]
    inside = ee.Image.constant(1).byte().reproject(projection).clip(region)
    inside = inside.unmask(0, False).rename("roi").reproject(projection)
    blocks = {}
    ids, replacements = [], []
    fallback = set()
    changed = set()
    added = removed = 0
    for index, win in enumerate(windows(grid, TILE)):
        local = mask[win.toslices()]
        expected = int(local.sum())
        if not expected:
            continue
        blocks[index] = (win, local, expected)
        remote = read_block(inside, grid, win)["roi"].astype(bool)
        rows, cols = np.nonzero(remote != local)
        values = local[rows, cols]
        added += int(values.sum())
        removed += int(values.size - values.sum())
        if len(ids) + values.size > REQUEST_LIMIT:
            fallback.add(index)
            continue
        if values.size:
            changed.add(index)
        ids.extend(((rows + win.row_off) * width + cols + win.col_off).tolist())
        replacements.extend(values.astype(int).tolist())

    if ids:
        serial = y.toInt64().multiply(width).add(x)
        for start in range(0, len(ids), REMAP_BATCH):
            stop = start + REMAP_BATCH
            edits = serial.remap(ids[start:stop], replacements[start:stop], -1)
            inside = inside.where(edits.gte(0), edits)
        inside = inside.byte().reproject(projection)
        for index in sorted(changed):
            win, local, _ = blocks[index]
            if not np.array_equal(read_block(inside, grid, win)["roi"], local):
                fallback.add(index)
    columns = (width + TILE - 1) // TILE
    tile = y.divide(TILE).floor().multiply(columns).add(x.divide(TILE).floor()).int()
    inside = inside.And(x.gte(0)).And(y.gte(0)).And(x.lt(width)).And(y.lt(height))
    tr = grid["transform"]
    bounds = ee.Geometry.Rectangle([tr.c, tr.f + height * tr.e, tr.c + width * tr.a, tr.f],
                                   grid["crs"], False)
    save_json(folder / "boundary.json", dict(local_pixels=int(mask.sum()), added=added,
              removed=removed, corrected=len(ids), batches=(len(ids) + REMAP_BATCH - 1) // REMAP_BATCH,
              qa_tiles=sorted(fallback)))
    return inside.reproject(projection), tile, bounds, blocks, fallback


def summary(row, aligned, grid):
    inside, tile, bounds, blocks, fallback = aligned
    masks = scene_masks(ee.Image(row["asset"]), row["sensor"])
    keys = ("observed", "cloud", "valid")
    qa = ee.Image.cat([masks[key].unmask(0, False) for key in keys])
    image = qa.addBands(ee.Image.constant(1)).addBands(tile).updateMask(inside)
    result = image.reduceRegion(
        reducer=ee.Reducer.sum().unweighted().repeat(4).group(4, "tile"),
        geometry=bounds, crs=grid["crs"], crsTransform=list(grid["transform"])[:6],
        maxPixels=max(1000000, grid["width"] * grid["height"] * 2), tileScale=2
    ).getInfo()
    counts = {int(g["tile"]): list(map(int, g["sum"])) for g in (result.get("groups") or [])}
    checked = []
    tiles = []
    totals = np.zeros(4, dtype=np.int64)
    for index, (win, local, expected) in blocks.items():
        count = counts.get(index)
        if index in fallback or count is None or count[3] != expected:
            # Keep the local denominator authoritative without downloading six SR bands.
            pixels = read_block(qa, grid, win)
            count = [int(pixels[key][local].sum()) for key in keys] + [expected]
            checked.append(index)
        seen, cloudy, valid, total = count
        if not 0 <= valid <= seen <= total or not 0 <= cloudy <= seen:
            raise ValueError("云端 QA 汇总异常")
        if seen:
            tiles.append(index)
        totals += count
    seen, cloudy, valid, total = totals.tolist()
    return dict(asset=row["asset"], observed=seen, cloud=cloudy, valid=valid,
                total=total, tiles=tiles, qa_tiles=checked)


def screen_cloud(rows, geometry, grid, mask, folder):
    from rasterio.warp import transform_geom

    cache = folder / "cloud"
    cache.mkdir(exist_ok=True)
    total = int(mask.sum())

    def cache_path(row):
        return cache / (Path(row["asset"]).name + ".json")

    pending = []
    for row in rows:
        path = cache_path(row)
        if path.exists():
            stats = json.loads(path.read_text("utf8"))
            if stats["asset"] != row["asset"]:
                raise ValueError("云端清单与当前资产不匹配")
            if stats.get("total") == total and "qa_tiles" in stats:
                row["cloud_stats"] = stats
                continue
        pending.append(row)

    checked = len(rows) - len(pending)
    lock = Lock()

    def report():
        if folder.name == "review":
            save_json(folder.parent / "progress.json", dict(
                step="cloud_qa", landsat_total=len(rows), cloud_checked=checked
            ))

    report()
    if pending:
        region = ee.Geometry(transform_geom("EPSG:4326", grid["crs"], geometry), grid["crs"], False)
        aligned = align_region(region, grid, mask, folder)

        def query(row):
            nonlocal checked
            stats = summary(row, aligned, grid)
            save_json(cache_path(row), stats)
            row["cloud_stats"] = stats
            with lock:
                checked += 1
                report()

        download_jobs(query, pending, cap=3)
    kept = []
    with (folder / "cloud_inventory.csv").open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.writer(stream)
        writer.writerow(["asset", "date", "scene_cloud_pct", "observed_km2", "observed_fraction",
                         "roi_cloud_pct", "valid_fraction", "action", "qa_tiles_checked"])
        for row in rows:
            stats = row["cloud_stats"]
            seen = stats["observed"]
            action = "keep" if stats["valid"] else "skip"
            writer.writerow([row["asset"], row["day"], row["cloud"], seen * 0.0009,
                             seen / stats["total"], 100 * stats["cloud"] / seen if seen else None,
                             stats["valid"] / stats["total"], action, len(stats["qa_tiles"])])
            if action != "skip":
                kept.append(row)
    return kept


def render_previews(rows, grid, folder):
    """One preview request per eight scenes; cached full-resolution data is the fallback."""
    import numpy as np
    from PIL import Image
    from optical_ee import landsat

    h, w = grid["height"], grid["width"]
    if max(h, w) <= 512:
        return
    ratio = 240 / max(h, w)
    height, width = max(1, round(h * ratio)), max(1, round(w * ratio))
    tr = grid["transform"]
    request = dict(dimensions=dict(width=width, height=height), crsCode=grid["crs"],
                   affineTransform=dict(scaleX=tr.a * w / width, scaleY=tr.e * h / height,
                                        translateX=tr.c, translateY=tr.f, shearX=0, shearY=0))
    pending = []
    for row in rows:
        if "cloud_stats" in row:
            path = folder / "cloud" / (Path(row["asset"]).name + ".png")
            row["preview"] = path
            if not path.exists():
                pending.append(row)

    def render(batch):
        images = []
        for i, row in enumerate(batch):
            image = ee.Image(row["asset"])
            valid = scene_masks(image, row["sensor"])["valid"]
            sr = landsat(image, row["sensor"])[1].select([2, 1, 0])
            images.append(sr.updateMask(valid).unmask(0, False).multiply(850).clamp(0, 255)
                          .toByte().rename([f"p{i}_{channel}" for channel in "rgb"]))
        try:
            result = ee.data.computePixels(dict(expression=ee.Image.cat(images),
                                                fileFormat="NUMPY_NDARRAY", grid=request))
        except ee.EEException:
            return
        for i, row in enumerate(batch):
            data = np.stack([result[f"p{i}_{channel}"] for channel in "rgb"], axis=-1)
            tmp = row["preview"].with_suffix(".part.png")
            Image.fromarray(data).save(tmp)
            tmp.replace(row["preview"])

    download_jobs(render, [pending[i:i + 8] for i in range(0, len(pending), 8)], cap=2)
