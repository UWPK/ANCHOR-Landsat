"""Local, held-out validation of Landsat sensor links on native surface reflectance."""

from collections import defaultdict
from datetime import date

import numpy as np
from scipy.special import gammaincc
from threadpoolctl import threadpool_limits

from seasonal_delivery import METRICS, metrics
from seasonal_inputs import pixels


def node(row):
    return f"{row['year']}_{row['sensor']}"


def transform(sr, record):
    return sr * np.asarray(record["gain"], "float32") + np.asarray(record["bias"], "float32")


def no_change(x, y):
    """Canty & Nielsen (2008): weighted canonical variates and chi-square survival."""
    data = np.column_stack((x, y)).astype("float64")
    weight = np.ones(len(data))
    previous = np.zeros(6)
    for step in range(100):
        if weight.sum() <= 12:
            raise np.linalg.LinAlgError("insufficient effective samples")
        centered = data - np.average(data, axis=0, weights=weight)
        cov = centered.T @ (centered * weight[:, None]) / weight.sum()
        left = np.linalg.cholesky(cov[:6, :6])
        right = np.linalg.cholesky(cov[6:, 6:])
        whitened = np.linalg.solve(left, cov[:6, 6:])
        u, rho, vt = np.linalg.svd(np.linalg.solve(right, whitened.T).T)
        a = np.linalg.solve(left.T, u)
        b = np.linalg.solve(right.T, vt.T)
        mad = centered[:, :6] @ a - centered[:, 6:] @ b
        variance = np.maximum(2 * (1 - rho), np.finfo(float).eps)
        weight = gammaincc(3, (mad ** 2 / variance).sum(1) / 2)
        if step and np.max(abs(previous - rho)) < 0.001:
            return weight, step + 1
        previous = rho
    raise np.linalg.LinAlgError("IR-MAD did not converge")


def bare(a):
    return ((a > 0).all(1)
            & (a[:, 3] - a[:, 2] < 0.12 * (a[:, 3] + a[:, 2]))
            & (a[:, 1] - a[:, 4] < -0.15 * (a[:, 1] + a[:, 4])))


LINKS = {"L5_L7": ("L5", ("L7",)), "L7_OLI": ("L7", ("L8", "L9"))}


def matched(rows, link):
    """Pair each acquisition date once, prioritizing exact dates then adjacent days."""
    source, targets = LINKS[link]
    left, right = defaultdict(list), defaultdict(list)
    for row in rows:
        day = date.fromisoformat(row["day"]).toordinal()
        if row["sensor"] == source:
            left[day].append(row)
        elif row["sensor"] in targets:
            right[day].append(row)
    dates = []
    used = set()
    for lag in (0, -1, 1):
        for d in sorted(left):
            if d + lag in right and d not in used and d + lag not in used:
                dates.append((d, d + lag))
                used.update((d, d + lag))
    return [(left[d], right[e]) for d, e in sorted(dates)]


def overlap_samples(pairs, grid, support, report):
    """Mosaic duplicate footprints per date. Sample matching locations on one fixed grid."""
    stride = max(1, int(np.ceil(np.sqrt(support.size / 1100000))))
    y, x = np.where(support[::stride, ::stride])
    y, x = y * stride, x * stride
    blocks = (y // 64) * grid["width"] + x // 64

    def mosaic(group):
        a = np.full((len(y), 6), np.nan, "float32")
        for row in sorted(group, key=lambda r: r["asset"]):
            empty = ~np.isfinite(a[:, 0])
            a[empty] = pixels(row, grid)[y[empty], x[empty]]
        return a

    samples = []
    for left, right in pairs:
        a, b = mosaic(left), mosaic(right)
        use = np.isfinite(a).all(1) & np.isfinite(b).all(1)
        entry = dict(source=[r["asset"] for r in left], target=[r["asset"] for r in right],
                     days=[left[0]["day"], right[0]["day"]], common=int(use.sum()))
        report["pairs"].append(entry)
        if use.any():
            samples.append((a[use], b[use], blocks[use], entry))
    return samples


def fit_link(samples, report):
    """Separate dates and geographic blocks before IR-MAD, then validate on all cover types."""
    report["usable_dates"] = len(samples)
    report["common_pixels"] = sum(len(s[0]) for s in samples)
    if len(samples) < 3:
        return "共同有效配对不足三期"
    ids = np.unique(np.concatenate([s[2] for s in samples]))
    test_ids = ids[::3]
    train, test = [], []
    for i, (a, b, block, entry) in enumerate(samples):
        held = np.isin(block, test_ids)
        if i % 3 == 2:
            entry["role"] = "validation"
            test.append((a[held], b[held], block[held]))
        else:
            entry["role"] = "training"
            use = ~held & bare(a) & bare(b)
            train.append((a[use], b[use], block[use]))
    x, y, blocks = (np.concatenate(parts) for parts in zip(*train))
    tx, ty, tb = (np.concatenate(parts) for parts in zip(*test))
    report.update(candidates=len(x), holdout=len(tx), holdout_blocks=len(np.unique(tb)))
    if len(tx) < 500 or report["holdout_blocks"] < 3:
        return "独立检验样本不足"
    if len(x) < 500:
        return "训练候选不足"
    try:
        prob, iterations = no_change(x, y)
    except np.linalg.LinAlgError as exc:
        report["failure"] = str(exc)
        if str(exc) == "insufficient effective samples":
            return "IR-MAD 迭代有效样本权重不足"
        return "协方差退化或未收敛"
    keep = prob >= 0.95
    x, y, blocks = x[keep].astype(float), y[keep].astype(float), blocks[keep]
    ids, counts = np.unique(blocks, return_counts=True)
    report.update(iterations=iterations, pixels=len(x), blocks=len(ids))
    if len(x) < 500 or len(ids) < 10 or counts.max() > 0.2 * len(x):
        return "稳定样本数量或分布不足"
    gains, biases = [], []
    for src, ref in zip(x.T, y.T):
        cov = np.cov(src, ref)
        if cov[0, 1] <= 0:
            return "波段无正相关"
        axis = np.linalg.eigh(cov)[1][:, -1]
        gain = float(axis[1] / axis[0])
        gains.append(gain)
        biases.append(float(ref.mean() - gain * src.mean()))
    if not np.isfinite([gains, biases]).all():
        return "拟合退化"
    report.update(gain=gains, bias=biases)
    if np.max(np.abs(biases)) > 0.015:
        return "截距超限"
    pre, post, truth = [metrics(a[:, None, :])[:, 0] for a in (tx, transform(tx, report), ty)]
    valid = np.isfinite(pre) & np.isfinite(post) & np.isfinite(truth)
    if valid.sum(0).min() < 500 or np.any(np.isfinite(pre) & np.isfinite(truth) & ~np.isfinite(post)):
        return "指标有效样本不足"
    before, after = [np.nanmean(np.where(valid, abs(z - truth), np.nan), axis=0, dtype=float)
                     for z in (pre, post)]
    report.update(metrics=list(METRICS), mae_before=before.tolist(), mae_after=after.tolist())
    if (after > before).any() or after[:6].mean() >= before[:6].mean():
        return "独立检验未改善"
    return "通过"


def required_links(rows):
    sensors = {r["sensor"] for r in rows if not r.get("coordinated")}
    return [link for link in LINKS if "L5" in sensors or (link == "L7_OLI" and "L7" in sensors)]


def sensor_model(row, reports=None):
    """Compose only contiguous validated links, starting on the input's native scale."""
    sensor = row["sensor"]
    path = []
    gain, bias = np.ones(6), np.zeros(6)
    target = sensor
    if row.get("coordinated"):
        target = "local_precoordinated"
    elif sensor in ("L8", "L9"):
        target = "OLI"
    else:
        for key, (source, _) in LINKS.items():
            link = (reports or {}).get(key, {})
            if target == source and link.get("status") == "通过":
                gain *= link["gain"]
                bias = bias * link["gain"] + link["bias"]
                target = "L7" if source == "L5" else "OLI"
                path.append(key)
    return dict(sensor_model=" + ".join(path) or "identity", target=target,
                gain=gain.tolist(), bias=bias.tolist())


def adjust(rows, grid, mask, audit=None, calibration=None):
    reports = {} if audit is None else audit
    candidates = rows if calibration is None else calibration
    with threadpool_limits(limits=1, user_api="blas"):
        for link in required_links(rows):
            report = {"pairs": []}
            reports[link] = report
            observations = overlap_samples(matched(candidates, link), grid, mask, report)
            report["status"] = fit_link(observations, report)
            del observations

    layers = {}
    for row in rows:
        item = sensor_model(row, reports)
        item.update(date=row["day"], id=row["id"])
        if not row["qc_counts"][0]:
            item["status"] = "无有效观测"
        elif item["sensor_model"] != "identity":
            item["status"] = "使用本地转换"
        else:
            item["status"] = "保留输入"
        layer = layers.setdefault(node(row), dict(scenes={}, component=0, verified=False))
        layer["scenes"][str(row["id"])] = item
    # A passed link identifies a shared scale. Annual and paired error checks remain separate.
    targets = {v["target"] for layer in layers.values() for v in layer["scenes"].values()
               if v["status"] == "使用本地转换"}
    for layer in layers.values():
        active = {v["target"] for v in layer["scenes"].values() if v["status"] != "无有效观测"}
        if len(active) == 1 and active <= targets:
            layer.update(component=1 if "OLI" in active else 2, verified=True)
    return layers
