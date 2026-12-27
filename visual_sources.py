"""Crop-only visual context. Basemaps never authorize reflectance or patch pixels."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from functools import lru_cache
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory

import ee
import numpy as np
from PIL import Image
import rasterio as rio
from rasterio.transform import array_bounds, from_origin
from rasterio.warp import transform_bounds, reproject, Resampling
import requests

from observation_cloud import connect

CATALOG = "https://s3-us-west-2.amazonaws.com/config.maptiles.arcgis.com/waybackconfig.json"


def bounds(grid, crs):
    extent = array_bounds(grid["height"], grid["width"], grid["transform"])
    return transform_bounds(grid["crs"], crs, *extent)


def project(rgb, source_crs, transform, grid):
    result = np.zeros((4, grid["height"], grid["width"]), "uint8")
    reproject(rgb, result, src_crs=source_crs, src_transform=transform,
              dst_crs=grid["crs"], dst_transform=grid["transform"],
              src_alpha=4, dst_alpha=4, resampling=Resampling.bilinear)
    return result.transpose(1, 2, 0)


def sentinel(grid, center):
    connect()
    area = ee.Geometry.Rectangle(list(bounds(grid, "EPSG:4326")), geodesic=False)
    def query(dataset):
        collection = (ee.ImageCollection(dataset).filterBounds(area)
                  .filterDate((center - timedelta(days=20)).isoformat(),
                              (center + timedelta(days=21)).isoformat()))
        return collection.aggregate_array("system:index").getInfo()
    dataset = "COPERNICUS/S2_SR_HARMONIZED"
    ids = query(dataset)
    if not ids:
        dataset = "COPERNICUS/S2_HARMONIZED"
        ids = query(dataset)
    if not ids:
        raise ValueError("窗口无 Sentinel-2")
    def rank(key):
        day = datetime.strptime(key[:8], "%Y%m%d").date()
        return abs((day - center).days)

    def clear(key):
        image = ee.Image(dataset + "/" + key)
        if dataset.endswith("SR_HARMONIZED"):
            scl = image.select("SCL")
            valid = scl.gte(4).And(scl.lte(6))
        else:
            valid = image.select("QA60").bitwiseAnd(3072).eq(0)
        return image.select(["B4", "B3", "B2"]).updateMask(valid)

    keys = sorted(ids, key=rank, reverse=True)
    mosaic = ee.ImageCollection.fromImages([clear(k) for k in keys]).mosaic().unmask(0, False)
    tr = grid["transform"]
    request = dict(dimensions=dict(width=grid["width"], height=grid["height"]),
                   crsCode=str(grid["crs"]), affineTransform=dict(
                       scaleX=tr.a, scaleY=tr.e, shearX=0, shearY=0, translateX=tr.c, translateY=tr.f))
    arr = ee.data.computePixels(dict(expression=mosaic, fileFormat="NUMPY_NDARRAY", grid=request))
    bands = np.stack([arr[b] for b in ("B4", "B3", "B2")], axis=-1)
    rgba = np.dstack([np.clip(bands / 3000 * 255, 0, 255), (bands > 0).all(2) * 255])
    return rgba.astype("uint8"), dict(dataset=dataset, assets=keys, window_days=20)


def get(url, **params):
    response = requests.get(url, params=params, headers={"Referer": "https://livingatlas.arcgis.com/wayback/"},
                            timeout=(6, 15))
    response.raise_for_status()
    return response


@lru_cache(maxsize=1)
def releases():
    return get(CATALOG).json()


def wayback(grid, center):
    options = []
    for key, item in releases().items():
        match = re.search(r"\d{4}-\d{2}-\d{2}", item["itemTitle"])
        if match:
            day = date.fromisoformat(match[0])
            options.append((abs((day - center).days), day, key))
    _, day, key = min(options)
    item = releases()[key]
    left, bottom, right, top = bounds(grid, "EPSG:3857")
    origin = 20037508.342789244
    span = 2 * origin / 2**15
    x0, x1 = math.floor((left + origin) / span), math.ceil((right + origin) / span)
    y0, y1 = math.floor((origin - top) / span), math.ceil((origin - bottom) / span)
    if (x1 - x0) * (y1 - y0) > 100:
        raise ValueError("Wayback 区域超过 100 瓦片，请缩小缺陷框")
    data = np.zeros((4, (y1-y0)*256, (x1-x0)*256), "uint8")
    missing = []
    for y in range(y0, y1):
        for x in range(x0, x1):
            url = item["itemURL"].format(level=15, row=y, col=x)
            try:
                with Image.open(io.BytesIO(get(url).content)) as tile:
                    if tile.size != (256, 256):
                        raise ValueError("瓦片尺寸错误")
                    i, j = (y-y0)*256, (x-x0)*256
                    data[:, i:i+256, j:j+256] = np.asarray(tile.convert("RGBA")).transpose(2, 0, 1)
            except requests.HTTPError as exc:
                if exc.response.status_code != 404:
                    raise
                missing.append([x, y])
    info = dict(release=key, published=day.isoformat(), zoom=15, missing=missing,
                attribution="Esri World Imagery Wayback", capture_sample=None)
    try:
        url = item["metadataLayerUrl"].rstrip("/")
        layers = get(url, f="json").json()["layers"]
        layer = next(layer["id"] for layer in layers if "4.8m" in layer["name"])
        sample = get(f"{url}/{layer}/query", f="json", geometryType="esriGeometryPoint",
                     geometry=f"{(left+right)/2},{(bottom+top)/2}", inSR=3857,
                     outFields="*", returnGeometry="false", where="1=1").json()
        attrs = sample["features"][0]["attributes"]
        info["capture_sample"] = attrs.get("SRC_DATE2")
        info["provider"] = attrs.get("SRC_DESC")
    except (OSError, ValueError, IndexError, KeyError, StopIteration):
        pass
    transform = from_origin(x0*span-origin, origin-y0*span, span/256, span/256)
    return project(data, "EPSG:3857", transform, grid), info

def google(grid, center):
    exe = os.getenv("ANCHOR_GE_EXE") or shutil.which("GEHistoricalImagery")
    if not exe:
        root = Path(__file__).resolve().parent
        relative = "runtime/GE/gdal/GEHistoricalImagery.exe"
        exe = str(root / relative if (root / relative).is_file() else root.parent / "V1.0" / relative)
    west, south, east, north = bounds(grid, "EPSG:4326")
    common = [f"--lower-left={south},{west}", f"--upper-right={north},{east}", "--zoom=15", "--parallel=3"]
    with TemporaryDirectory(prefix="anchor-ge-") as tmp:
        def call(action, name, *extra):
            target = Path(tmp) / name
            result = subprocess.run([exe, action, *common, *extra, f"--output={target}"],
                                    env=dict(os.environ, GEHistoricalImagery_Cache=tmp),
                                    capture_output=True, timeout=120, check=True)
            if not target.is_file():
                raise ValueError("历史影像客户端无输出")
            return target, (result.stdout + result.stderr).decode("utf8", "replace")[-1000:]

        path, _ = call("availability", "dates.geojson", "-q")
        dates = [feature["properties"] for feature in json.loads(path.read_text("utf-8-sig"))["features"]
                 if int(feature["properties"]["zoom_level"]) == 15]
        chosen = min(dates, key=lambda p: (abs((date.fromisoformat(p["image_date"])-center).days),
                                           not p["iscomplete"]))
        path, log = call("download", "local.tif", "--date=" + chosen["image_date"].replace("-", "/"),
                         "--exact-date", "--co=COMPRESS=LZW", "--co=PHOTOMETRIC=RGB")
        if "Saving Image: Done" not in log or "missing tile" in log.lower():
            raise ValueError("历史影像保存不完整")
        with rio.open(path) as ds:
            data = np.stack([*ds.read([1, 2, 3]), ds.dataset_mask()])
            return project(data, ds.crs, ds.transform, grid), dict(
                day=chosen["image_date"], provider=chosen.get("provider"), zoom=15,
                index_complete=chosen["iscomplete"], download_log=log)


def collect(folder, grid, center, permitted, refs, covered):
    sources = {"Wayback": wayback, "GoogleEarth": google}
    if center.year >= 2017:
        sources["S2"] = sentinel
    issues = {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        tasks = {name: pool.submit(fn, grid, center) for name, fn in sources.items()}
        for sensor, future in tasks.items():
            try:
                rgba, metadata = future.result()
                visible = rgba[:, :, 3] == 255
                if not visible.any():
                    raise ValueError("空覆盖")
                if sensor == "S2":
                    covered |= visible[permitted]
                name = f"ref_{sensor}.png"
                Image.fromarray(rgba).save(folder / name)
                refs.append(dict(sensor=sensor, file=name, valid_pixels=int(visible[permitted].sum()),
                                 **metadata))
            except (OSError, ValueError, KeyError, subprocess.SubprocessError, ee.EEException,
                    rio.errors.RasterioError) as exc:
                issues[sensor] = type(exc).__name__
                print(sensor, "局部参考不可用", issues[sensor])
    return issues
