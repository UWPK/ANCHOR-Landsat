"""从一份本地 SHP 选取面要素，按 WGS84 保存分区几何。"""

from collections import defaultdict
from math import isfinite
from pathlib import Path

import fiona
import numpy as np
from pyproj import CRS, Transformer
from shapely import STRtree, intersects_xy, prepare, union_all
from shapely.geometry import box, shape
from shapely.ops import transform

WGS84 = CRS.from_epsg(4326)
GEOD = WGS84.get_geod()


def shp_path(value, base):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("请提供一份本地面文件的 .shp 路径")
    path = (Path(base) / value).resolve()
    if path.suffix.lower() != ".shp" or not path.is_file():
        raise ValueError(f"需要存在的本地 .shp 文件，收到 {path}")
    return path


def source_files(path):
    """只记录影响读取的同名文件，用于识别常规替换和编辑。"""
    records = {}
    for suffix in (".shp", ".shx", ".dbf", ".prj", ".cpg"):
        part = path.with_suffix(suffix)
        if not part.is_file():
            part = path.with_suffix(suffix.upper())
        if not part.is_file():
            if suffix == ".cpg":
                continue
            raise ValueError(f"{path.name} 缺少同名 {suffix} 文件")
        stat = part.stat()
        records[suffix] = [stat.st_size, stat.st_mtime_ns]
    return records


def layer_info(layer):
    if layer.driver != "ESRI Shapefile" or not layer.schema["geometry"].endswith("Polygon"):
        raise ValueError("SHP 须为面图层")
    if not layer.crs_wkt:
        raise ValueError("无法读取 SHP 坐标系，请核对同名 .prj")
    if not len(layer):
        raise ValueError("SHP 中没有要素")
    return {"crs": CRS(layer.crs_wkt).to_string(), "count": len(layer),
            "bounds": list(layer.bounds), "fields": dict(layer.schema["properties"])}


def inspect_shp(path, encoding=None):
    """只向 Agent 展示有限条属性，保留字段的真实拼写和原始值。"""
    source_files(path)
    with fiona.open(path, encoding=encoding) as layer:
        info = layer_info(layer)
        info["sample"] = [dict(feature.properties) for feature in layer.filter(5)]
    return info


def polygon(geom, name):
    if (geom.geom_type not in ("Polygon", "MultiPolygon") or geom.is_empty
            or not geom.is_valid or not all(map(isfinite, geom.bounds))):
        raise ValueError(f"{name} 需要有效的非空面或多面，请检查边界")
    return geom


def attribute(value, field):
    if value is None:
        return ""
    if isinstance(value, float):
        if not isfinite(value):
            raise ValueError(f"字段 {field} 的数值无效")
        if value.is_integer():
            value = int(value)
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        raise ValueError(f"字段 {field} 的值须为文本或数值，请核对属性编码")
    return str(value).strip()


def select_groups(layer, cfg):
    fields = layer.schema["properties"]
    group = cfg.get("zone_field")
    if group is not None and (not isinstance(group, str) or group not in fields):
        raise ValueError(f"分区字段 {group} 不在 SHP 属性表中")
    filters = cfg.get("select", {})
    if not isinstance(filters, dict):
        raise ValueError("select 须按字段登记允许值列表")
    expected = {}
    for key, values in filters.items():
        if key not in fields or not isinstance(values, list) or not values:
            raise ValueError(f"请核对筛选字段 {key} 及其允许值列表")
        expected[key] = {attribute(value, key) for value in values}
        if "" in expected[key]:
            raise ValueError(f"筛选字段 {key} 含空值")
    missing = {key: values.copy() for key, values in expected.items()}
    groups = defaultdict(list)
    for feature in layer:
        props = feature.properties
        selected = {key: attribute(props[key], key) for key in expected}
        if any(value not in expected[key] for key, value in selected.items()):
            continue
        for key, value in selected.items():
            missing[key].discard(value)
        name = attribute(props[group], group) if group else cfg["site"]
        if not name:
            raise ValueError(f"要素 {feature.id} 的分区字段 {group} 为空")
        if not feature.geometry:
            raise ValueError(f"选中的要素 {feature.id} 没有几何")
        groups[name].append(polygon(shape(feature.geometry), f"要素 {feature.id}"))
    for key, values in missing.items():
        if values:
            raise ValueError(f"筛选结果缺少 {key} 的指定值 {sorted(values)}")
    if not groups:
        raise ValueError("没有可用的面要素")
    return groups


def read_zones(cfg):
    path = Path(cfg["shp"])
    files = source_files(path)
    if "encoding" in cfg and not isinstance(cfg["encoding"], str):
        raise ValueError("encoding 须为属性表编码名称")
    with fiona.open(path, encoding=cfg.get("encoding")) as layer:
        info = layer_info(layer)
        source = CRS(layer.crs_wkt)
        groups = select_groups(layer, cfg)
    if files != source_files(path):
        raise ValueError("读取期间 SHP 文件发生变化，请重新生成计划")
    info.update(path=str(path), files=files, selected=sum(map(len, groups.values())))
    geographic = Transformer.from_crs(source, WGS84, always_xy=True)
    zones, geometries = [], []
    for code, name in enumerate(sorted(groups), 1):
        parts = groups.pop(name)
        geom = polygon(union_all(parts), name)
        if source != WGS84:
            geom = polygon(transform(geographic.transform, geom), name)
        bounds = geom.bounds
        west, south, east, north = bounds
        if not (-180 <= west <= east <= 180 and -90 <= south <= north <= 90):
            raise ValueError(f"分区 {name} 经纬度超出范围，请核对 SHP 坐标系")
        zones.append({"code": code, "id": name, "features": len(parts), "bounds_wgs84": list(bounds)})
        geometries.append(geom)
    if max(g.bounds[2] for g in geometries) - min(g.bounds[0] for g in geometries) >= 180:
        raise ValueError("经度跨度达到 180°，请先核查跨日期变更线的边界")
    tree = STRtree(geometries)
    neighbors = []
    for i, geom in enumerate(geometries):
        for j in sorted(tree.query(geom, predicate="intersects")):
            if j <= i:
                continue
            border = geom.intersection(geometries[j])
            a, b = zones[i], zones[j]
            if border.area > 0:
                raise ValueError(f"分区 {a['id']} 和 {b['id']} 存在面积重叠")
            if border.length > 0:
                neighbors.append(({"zone_a": a["code"], "zone_b": b["code"],
                                   "length_m": GEOD.geometry_length(border)}, border))
    return info, WGS84, zones, geometries, neighbors


def zone_block(grid, geometries, row, col, height, width, stride=1, *, tree=None):
    """按裁剪结果的北向上仿射变换分配像元中心。共边归较小编号，区外为 0。"""
    dx, _, left, _, negative_dy, top = grid["transform"]
    dy = -negative_dy
    x = left + (col + np.arange(width) * stride + 0.5) * dx
    y = top - (row + np.arange(height) * stride + 0.5) * dy
    codes = np.zeros((height, width), dtype=np.int32)
    if not x.size or not y.size:
        return codes
    indices = range(len(geometries)) if tree is None else sorted(tree.query(box(x[0], y[-1], x[-1], y[0])))
    for i in indices:
        geom = geometries[i]
        west, south, east, north = geom.bounds
        if west > x[-1] or east < x[0] or north < y[-1] or south > y[0]:
            continue
        prepare(geom)
        inside = intersects_xy(geom, x, y[:, None])
        codes[inside & (codes == 0)] = i + 1
    return codes
