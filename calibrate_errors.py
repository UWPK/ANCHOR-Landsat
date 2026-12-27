"""Build a candidate V1.1 error table from independent same-window reference SR."""

import argparse
import json
from collections import defaultdict
from pathlib import Path

import numpy as np
import rasterio as rio

from seasonal_delivery import METRICS, metrics
from seasonal_inputs import save_json


def residual(out, year, ref):
    with rio.open(out / f"{year}_QA.tif") as qa:
        method, support, missing, component = qa.read([1, 2, 8, 9])
    with rio.open(out / f"{year}_SR.tif") as product, rio.open(ref) as truth:
        if (product.crs != truth.crs or product.transform != truth.transform
                or product.shape != truth.shape or truth.count != 6
                or any(not t.startswith("float") for t in truth.dtypes)):
            raise ValueError(f"{year} 参考应为同网格六带浮点反射率")
        if truth.tags().get("window", product.tags()["window"]) != product.tags()["window"]:
            raise ValueError(f"{year} 参考窗口不一致")
        observed = truth.read(masked=True).filled(np.nan).transpose(1, 2, 0)
        estimate = product.read().transpose(1, 2, 0)
        if np.array_equal(observed, estimate, equal_nan=True):
            raise ValueError(f"{year} 参考与产品完全相同，无法独立校准")
    error = metrics(estimate) - metrics(observed)
    keep = (component > 0) & (method <= 3) & (missing == 0) & np.isfinite(error).all(2)
    return error, method, support, component, keep


def collect(groups, error, strata, keep):
    keys = np.stack([field[keep] for field in strata], axis=1)
    values = error[keep].astype("float64")
    for key in np.unique(keys, axis=0):
        groups["/".join(map(str, key))].append(values[(keys == key).all(1)])


def summarize(groups, paired):
    values, audit = {}, {}
    for key, parts in groups.items():
        data = np.concatenate(parts)
        if len(data) < 2:
            continue
        sigma = data.std(axis=0, ddof=1)
        limit = np.percentile(abs(data), 95, axis=0)
        values[key] = (limit if paired else sigma).tolist()
        audit[key] = dict(n=len(data), bias=data.mean(0).tolist(), mae=abs(data).mean(0).tolist(),
                          sigma=sigma.tolist(), absolute_p95=limit.tolist())
    return values, audit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="已完成的独立校准任务")
    parser.add_argument("--reference", nargs=2, action="append", required=True,
                        metavar=("YEAR", "INDEPENDENT_SR"))
    parser.add_argument("--source", required=True, help="参考来源、独立性及适用条件")
    parser.add_argument("--save", type=Path, required=True)
    args = parser.parse_args()
    status = json.loads((args.out / "status.json").read_text("utf8"))
    refs = {int(year): Path(path).resolve() for year, path in args.reference}
    if not status["complete"] or set(refs) - set(status["years"]) or not args.source.strip():
        parser.error("请核对任务状态、参考年份和来源")
    if len(refs) != len(args.reference) or len(set(refs.values())) != len(refs):
        parser.error("每年提供独立且唯一的参考文件")
    if args.save.exists() or args.save.suffix.lower() != ".json":
        parser.error("请提供新的 JSON 路径")
    annual, pairs = defaultdict(list), defaultdict(list)
    prior = None
    for year in sorted(refs):
        current = residual(args.out, year, refs[year])
        err, method, direction, component, valid = current
        collect(annual, err, [method, direction, component], valid)
        if prior is not None:
            old, m0, d0, c0, ok = prior
            collect(pairs, err - old, [m0, d0, method, direction, component],
                    valid & ok & (component == c0))
        prior = current
    table = dict(version="V1.1", source=args.source, metrics=METRICS, audit={},
                 references={str(y): str(p) for y, p in refs.items()})
    for name, groups in (("annual", annual), ("pairs", pairs)):
        table[name], table["audit"][name] = summarize(groups, name == "pairs")
    if not table["annual"]:
        parser.error("缺少共同有效且尺度已连接的独立样本")
    save_json(args.save, table)
    print(args.save)


if __name__ == "__main__":
    main()
