"""Chen et al. SDC §3.2 spatial buffer and VI Hampel screen, before calibration."""

import csv
import warnings
from contextlib import ExitStack
from itertools import groupby

import numpy as np
import rasterio as rio
from rasterio.windows import Window
from scipy.ndimage import convolve, distance_transform_edt

from seasonal_inputs import pixels, windows


def screen_block(rows, grid, win):
    shape = (len(rows), win.height, win.width)
    vi = np.full(shape, np.nan, dtype="float32")
    valid = np.zeros(shape, bool)
    obscured = np.zeros(shape, bool)
    rejected = np.zeros(shape, dtype="uint8")
    days = np.array([row["day_offset"] for row in rows])
    for i, row in enumerate(rows):
        sr, cloud = pixels(row, grid, win, screening=True)
        valid[i] = np.isfinite(sr[:, :, 0])
        if cloud.any():
            obscured[i] = distance_transform_edt(~cloud) <= 5
            rejected[i, valid[i] & obscured[i]] = 1
        if row.get("reject"):
            with rio.open(row["reject"]) as src:
                if (src.count != 1 or src.shape != (grid["height"], grid["width"])
                        or src.crs != rio.crs.CRS.from_user_input(grid["crs"])
                        or src.transform != grid["transform"]):
                    raise ValueError(f"图审掩膜与生产格网不一致 {row['reject']}")
                reject = src.read(1, window=win, masked=True).filled(0) != 0
            rejected[i, valid[i] & (rejected[i] == 0) & reject] = 3
        red = sr[:, :, 2]
        keep = valid[i] & (rejected[i] == 0) & (red != 0)
        np.divide(sr[:, :, 3], red, out=vi[i], where=keep)

    # Each date contributes at most one sample, even for overlapping paths.
    unique = np.unique(days)
    kernel = np.ones((3, 3), dtype="uint8")
    kernel[1, 1] = 0
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="All-NaN slice encountered")
        series = np.stack([np.nanmedian(vi[days == d], axis=0) for d in unique])
        for d in unique:
            neighbours = series[(unique != d) & (abs(unique - d) <= 30)]
            if len(neighbours) < 3:
                continue
            enough = np.isfinite(neighbours).sum(0) >= 3
            if not enough.any():
                continue
            center = np.nanmedian(neighbours, axis=0)
            mad = np.nanmedian(abs(neighbours - center), axis=0)
            for i in np.flatnonzero(days == d):
                spike = enough & (abs(vi[i] - center) > 5 * mad)
                votes = convolve((spike | obscured[i]).astype("uint8"), kernel, mode="constant")
                rejected[i, spike & (votes > 4)] = 2
    return valid, rejected


def screen_year(rows, grid, mask, folder):
    counts = np.zeros((len(rows), 4), dtype="int64")
    paths = [folder / f"{r['id']:04d}_qc.tif" for r in rows]
    with ExitStack() as stack:
        files = [stack.enter_context(rio.open(
            path, "w", driver="GTiff", **grid, count=1, dtype="uint8",
            tiled=True, compress="deflate",
        )) for path in paths]
        for core in windows(grid, 256):
            # Five pixels for cloud distance and one for the majority test.
            x = max(0, core.col_off - 6)
            y = max(0, core.row_off - 6)
            win = Window(x, y, min(grid["width"], core.col_off + core.width + 6) - x,
                         min(grid["height"], core.row_off + core.height + 6) - y)
            inner = Window(core.col_off - x, core.row_off - y, core.width, core.height).toslices()
            valid, rejected = screen_block(rows, grid, win)
            for i, dst in enumerate(files):
                codes = rejected[i][inner]
                dst.write(codes, 1, window=core)
                original = valid[i][inner] & mask[core.toslices()]
                counts[i] += np.bincount(codes[original], minlength=4)
    for row, path, count in zip(rows, paths, counts):
        row["qc_path"] = path
        row["qc_counts"] = count.tolist()
        # Yan & Roy fill-and-fit training-set coverage rule, applied to this ROI.
        row["train_ok"] = bool(count[0] >= 0.25 * mask.sum())


def screen(rows, grid, mask, folder):
    for _, group in groupby(sorted(rows, key=lambda r: r["year"]), key=lambda r: r["year"]):
        screen_year(list(group), grid, mask, folder)
    with (folder / "screening.csv").open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.writer(stream)
        writer.writerow(["id", "day", "sensor", "initial", "buffer_removed", "hampel_removed",
                         "visual_removed", "retained", "retained_fraction", "coverage_pass"])
        total = int(mask.sum())
        for row in rows:
            kept, buffer, spike, visual = row["qc_counts"]
            writer.writerow([row["id"], row["day"], row["sensor"], kept + buffer + spike + visual,
                             buffer, spike, visual, kept, kept / total, int(row["train_ok"])])
