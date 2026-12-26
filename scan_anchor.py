"""L7 narrow gaps: estimate same-day spectra from local changes on similar pixels."""

import numpy as np
from scipy.ndimage import distance_transform_edt
from scipy.spatial import cKDTree


def transfer(target, reference, common, missing):
    """Predict all six bands together using only real, paired neighbours."""
    sites = np.argwhere(common)
    query = np.argwhere(missing)
    # Search in joint position / reflectance space, then enforce a hard footprint.
    def features(coords):
        return np.column_stack((coords / 8, reference[tuple(coords.T)] / 0.045))

    tree = cKDTree(features(sites))
    for start in range(0, len(query), 2048):
        points = query[start:start + 2048]
        distance, index = tree.query(features(points), k=min(32, len(sites)))
        neighbours = sites[index]
        near = np.max(abs(neighbours - points[:, None]), axis=2) <= 16
        weights = near / (0.2 + distance ** 2)
        y, x = neighbours.transpose(2, 0, 1)
        base = reference[tuple(points.T)]
        change = target[y, x] - reference[y, x]
        prediction = base + np.einsum("ij,ijk->ik", weights, change) / np.maximum(
            weights.sum(1, keepdims=True), 1e-10
        )
        ok = (near.sum(1) >= 8) & (prediction >= -0.2).all(1) & (prediction <= 1.61).all(1)
        yield tuple(points[ok].T), prediction[ok], weights[ok].sum(1)


def anchor_series(days, values, gaps):
    """Always read donors from the untouched cube. Never cascade synthetic dates."""
    result = values.copy()
    valid = np.isfinite(values).all(3)
    for i, day in enumerate(days):
        if day not in gaps or not valid[i].any():
            continue
        holes = gaps[day] & ~valid[i] & (distance_transform_edt(~valid[i]) <= 8)
        if not holes.any():
            continue
        total = np.zeros_like(values[i])
        mass = np.zeros(holes.shape, dtype="float32")
        used = np.zeros_like(mass, dtype=int)
        for j in np.argsort(abs(days - day), kind="stable"):
            missing = holes & valid[j] & (used < 4)
            if not missing.any():
                continue
            common = valid[i] & valid[j]
            if common.sum() < 8:
                continue
            for pos, pred, strength in transfer(values[i], values[j], common, missing):
                weight = strength / (16 + abs(days[j] - day))
                total[pos] += pred * weight[:, None]
                mass[pos] += weight
                used[pos] += 1
        good = mass > 0
        result[i, good] = total[good] / mass[good, None]
    return result
