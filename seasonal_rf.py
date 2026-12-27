"""Seasonal reflectance reconstruction with a shared multi-output random forest."""

from collections.abc import Mapping

import os

import numpy as np
from sklearn.ensemble import RandomForestRegressor


_MAX_TRAIN_SAMPLES = 50_000
_PIXEL_CHUNK = 512
_RANDOM_STATE = 2012
_WINDOW_HALF_WIDTH = 20


def _integer_vector(name, values, *, allow_empty=True):
    array = np.asarray(values)
    if array.ndim != 1:
        raise ValueError(f"{name} 必须是一维整数数组")
    if array.size == 0:
        return np.empty((0,), dtype=np.int64)
    if np.issubdtype(array.dtype, np.bool_) or not np.issubdtype(array.dtype, np.integer):
        raise ValueError(f"{name} 必须是整数数组")
    array = array.astype(np.int64, copy=False)
    if not allow_empty and array.size == 0:
        raise ValueError(f"{name} 不能为空")
    return array


def _nearest_indices(days, valid, targets):
    """Return nearest valid rows strictly before and after each target day."""
    target_count = targets.size
    pixel_count = valid.shape[1]
    previous = np.full((target_count, pixel_count), -1, dtype=np.int32)
    following = np.full((target_count, pixel_count), -1, dtype=np.int32)
    if target_count == 0 or days.size == 0 or pixel_count == 0:
        return previous, following

    for row, day in enumerate(days):
        start = int(np.searchsorted(targets, day, side="right"))
        if start >= target_count:
            continue
        columns = np.flatnonzero(valid[row])
        if columns.size:
            previous[start:, columns] = row

    for row in range(days.size - 1, -1, -1):
        day = days[row]
        stop = int(np.searchsorted(targets, day, side="left"))
        if stop <= 0:
            continue
        columns = np.flatnonzero(valid[row])
        if columns.size:
            following[:stop, columns] = row

    return previous, following


def _make_baseline(
    targets,
    days,
    values,
    valid,
    coarse_series,
    coarse_targets,
):
    """Construct a six-band baseline for every pixel and target day."""
    target_count = targets.size
    pixel_count = values.shape[1]
    baseline = np.full((target_count, pixel_count, 6), np.nan, dtype=np.float32)
    if target_count == 0 or pixel_count == 0:
        return baseline

    previous, following = _nearest_indices(days, valid, targets)
    # If the closest single-sided date has no match, use the closest paired date.
    paired = valid & np.isfinite(coarse_series).all(2)
    if paired.any() and not np.array_equal(paired, valid):
        paired_before, paired_after = _nearest_indices(days, paired, targets)
        left_only = (previous >= 0) & (following < 0) & (paired_before >= 0)
        right_only = (following >= 0) & (previous < 0) & (paired_after >= 0)
        previous[left_only] = paired_before[left_only]
        following[right_only] = paired_after[right_only]
    for target_idx, target_day in enumerate(targets):
        left_row = previous[target_idx]
        right_row = following[target_idx]
        has_left = left_row >= 0
        has_right = right_row >= 0
        target_coarse = coarse_targets[target_idx]

        left_values = np.full((pixel_count, 6), np.nan, dtype=np.float32)
        right_values = np.full((pixel_count, 6), np.nan, dtype=np.float32)
        left_coarse = np.full((pixel_count, 6), np.nan, dtype=np.float32)
        right_coarse = np.full((pixel_count, 6), np.nan, dtype=np.float32)

        left_columns = np.flatnonzero(has_left)
        if left_columns.size:
            rows = left_row[left_columns]
            left_values[left_columns] = values[rows, left_columns]
            left_coarse[left_columns] = coarse_series[rows, left_columns]

        right_columns = np.flatnonzero(has_right)
        if right_columns.size:
            rows = right_row[right_columns]
            right_values[right_columns] = values[rows, right_columns]
            right_coarse[right_columns] = coarse_series[rows, right_columns]

        # STARFM temporal difference term. Never mix corrected and uncorrected bands.
        def adjust(anchor, reference):
            paired = np.isfinite(reference).all(1) & np.isfinite(target_coarse).all(1)
            corrected = anchor.copy()
            corrected[paired] += target_coarse[paired] - reference[paired]
            paired &= ((corrected >= -0.2) & (corrected <= 1.61)).all(1)
            corrected[~paired] = anchor[~paired]
            return corrected, paired

        left_adjusted, left_pair = adjust(left_values, left_coarse)
        right_adjusted, right_pair = adjust(right_values, right_coarse)

        result = np.full((pixel_count, 6), np.nan, dtype=np.float32)
        both = has_left & has_right
        only_left = has_left & ~has_right & left_pair
        only_right = ~has_left & has_right & right_pair


        if np.any(both):
            left_day = days[left_row[both]]
            right_day = days[right_row[both]]
            fraction = (target_day - left_day) / (right_day - left_day)
            fraction = fraction.astype(np.float32)[:, None]
            result[both] = (1.0 - fraction) * left_adjusted[both] + fraction * right_adjusted[both]
        if np.any(only_left):
            result[only_left] = left_adjusted[only_left]
        if np.any(only_right):
            result[only_right] = right_adjusted[only_right]


        baseline[target_idx] = result

    return baseline


def _merge_reservoir(current_x, current_y, current_priority, new_x, new_y, rng):
    """Uniformly keep at most 50,000 training pairs without a growing candidate list."""
    if new_x.shape[0] == 0:
        return current_x, current_y, current_priority

    new_priority = rng.random(new_x.shape[0])
    if current_x.shape[0] + new_x.shape[0] <= _MAX_TRAIN_SAMPLES:
        return (
            np.concatenate((current_x, new_x), axis=0),
            np.concatenate((current_y, new_y), axis=0),
            np.concatenate((current_priority, new_priority), axis=0),
        )

    all_x = np.concatenate((current_x, new_x), axis=0)
    all_y = np.concatenate((current_y, new_y), axis=0)
    all_priority = np.concatenate((current_priority, new_priority), axis=0)
    keep = np.argpartition(all_priority, _MAX_TRAIN_SAMPLES - 1)[:_MAX_TRAIN_SAMPLES]
    order = np.argsort(all_priority[keep], kind="stable")
    keep = keep[order]
    return all_x[keep], all_y[keep], all_priority[keep]


_GPU_DISABLED = False
_DLLS = []


def gpu_backend():
    """Load optional CuPy lazily, keeping the existing Conda environment intact."""
    global _GPU_DISABLED
    if _GPU_DISABLED or os.getenv("ANCHOR_GPU", "auto") == "0":
        return None
    try:
        import sys
        from pathlib import Path

        local = Path(os.getenv("LOCALAPPDATA", ".")) / "ANCHOR-Landsat" / "cuda11-py312"
        if os.name == "nt" and sys.version_info[:2] == (3, 12) and local.is_dir() and not _DLLS:
            sys.path.append(str(local))
            toolkit = local / "nvidia"
            os.environ["CUDA_PATH"] = str(toolkit / "cuda_runtime")
            for library in ("cuda_runtime", "cuda_nvrtc"):
                bin_dir = str(toolkit / library / "bin")
                os.environ["PATH"] = bin_dir + os.pathsep + os.environ["PATH"]
                _DLLS.append(os.add_dll_directory(bin_dir))
        import cupy as cp
        if cp.cuda.runtime.getDeviceCount() and cp.cuda.runtime.memGetInfo()[0] >= 768 * 1024**2:
            return cp
    except (ImportError, OSError, RuntimeError, MemoryError) as error:
        print("使用 CPU", type(error).__name__, flush=True)
    _GPU_DISABLED = True
    return None


def _weighted_geometric_median(points, weights, valid):
    global _GPU_DISABLED
    cp = gpu_backend() if points.shape[1] >= 4096 else None
    if cp is not None:
        try:
            result = _median(cp.asarray(points), cp.asarray(weights), cp.asarray(valid), cp)
            return cp.asnumpy(result)
        except (ImportError, OSError, RuntimeError, MemoryError, cp.cuda.compiler.CompileException) as error:
            _GPU_DISABLED = True
            print("GPU 不可用，后续使用 CPU", type(error).__name__, flush=True)
    return _median(points, weights, valid, np)


def _median(points, weights, valid, xp):
    """Weighted geometric median in six dimensions, using modified Weiszfeld updates."""
    target_count, pixel_count, _ = points.shape
    output = xp.full((pixel_count, 6), xp.nan, dtype=xp.float64)
    if target_count == 0 or pixel_count == 0:
        return output

    point_values = xp.where(valid[:, :, None], points, 0.0).astype(xp.float64)
    effective_weights = xp.where(valid, weights[:, None], 0.0).astype(xp.float64)
    total_weight = effective_weights.sum(axis=0)
    has_value = total_weight > 0.0
    if not xp.any(has_value):
        return output

    denominator = xp.where(has_value, total_weight, 1.0)
    estimate = xp.sum(effective_weights[:, :, None] * point_values, axis=0)
    estimate /= denominator[:, None]
    active = has_value.copy()

    for _ in range(256):
        if not xp.any(active):
            break
        difference = point_values - estimate[None, :, :]
        distance = xp.sqrt(xp.sum(difference * difference, axis=2))
        coincident = distance <= 1e-12
        coincident_weight = xp.sum(effective_weights * coincident, axis=0)
        noncoincident_weight = xp.where(coincident, 0.0, effective_weights)
        safe_distance = xp.maximum(distance, 1e-300)

        inverse_distance = noncoincident_weight / safe_distance
        inverse_total = xp.sum(inverse_distance, axis=0)
        standard_update = xp.sum(inverse_distance[:, :, None] * point_values, axis=0)
        standard_update /= xp.where(inverse_total > 0.0, inverse_total, 1.0)[:, None]

        gradient = xp.sum(
            noncoincident_weight[:, :, None] * difference / safe_distance[:, :, None],
            axis=0,
        )
        gradient_norm = xp.sqrt(xp.sum(gradient * gradient, axis=1))
        at_optimum = active & (gradient_norm <= coincident_weight * (1.0 + 1e-12) + 1e-15)
        active[at_optimum] = False
        moving = xp.flatnonzero(active & has_value)
        if moving.size == 0:
            break

        ratios = coincident_weight[moving] / xp.maximum(gradient_norm[moving], 1e-300)
        ratios = xp.minimum(ratios, 1.0)
        old_estimate = estimate[moving]
        new_estimate = (1.0 - ratios[:, None]) * standard_update[moving] + ratios[
            :, None
        ] * old_estimate
        step = xp.sqrt(xp.sum((new_estimate - old_estimate) ** 2, axis=1))
        scale = 1.0 + xp.sqrt(xp.sum(old_estimate * old_estimate, axis=1))
        converged = step <= 1e-7 * scale
        estimate[moving] = new_estimate
        active[moving[converged]] = False

    output[has_value] = estimate[has_value]
    return output


def reconstruct(days, values, offsets, coarse=None, history=None, anchors=None, training_values=None):
    """Reconstruct a six-band seasonal reflectance surface for one spatial block.

    Parameters follow the caller's contract: ``days`` are sorted relative days,
    ``values`` is ``(N, H, W, 6)`` with NaN for missing pixels, and ``offsets``
    are consecutive target-day offsets within the +/-20 day kernel.  Target-day
    observations are protected directly.  A single random forest is fitted per
    call after excluding every target date from residual training.
    """
    day_array = _integer_vector("days", days)
    if day_array.size > 1 and np.any(np.diff(day_array) <= 0):
        raise ValueError("days 必须严格递增且同日已去重")

    value_array = np.asarray(values)
    if (
        value_array.ndim != 4
        or value_array.shape[0] != day_array.size
        or value_array.shape[-1] != 6
    ):
        raise ValueError("values 形状必须是 (len(days), H, W, 6)")
    n_days, height, width, _ = value_array.shape
    pixel_count = height * width

    offset_array = _integer_vector("offsets", offsets)
    if offset_array.size:
        if np.any(offset_array < -_WINDOW_HALF_WIDTH) or np.any(offset_array > _WINDOW_HALF_WIDTH):
            raise ValueError("offsets 必须位于 [-20, 20]")
        if offset_array.size > 1 and np.any(np.diff(offset_array) != 1):
            raise ValueError("offsets 必须是连续递增的目标日")

    if coarse is not None and not isinstance(coarse, Mapping):
        raise ValueError("coarse 必须是整数日期到数组的字典")
    coarse_source = {} if coarse is None else coarse

    history_values = None
    if history is not None:
        history_array = np.asarray(history)
        if history_array.shape != (height, width, 6):
            raise ValueError("history 形状必须是 (H, W, 6)")
        history_values = history_array.reshape(pixel_count, 6)

    needed_days = set(day_array.tolist()) | set(offset_array.tolist())
    coarse_arrays = {}
    for day in needed_days:
        if day in coarse_source:
            array = np.asarray(coarse_source[day])
            if array.shape != (height, width, 6):
                raise ValueError(f"coarse[{day}] 形状必须是 (H, W, 6)")
            coarse_arrays[day] = array

    if pixel_count == 0:
        return (
            np.empty((height, width, 6), dtype=np.float32),
            np.empty((height, width), dtype=np.float32),
            np.empty((height, width), dtype=np.float32),
        )

    kernel_weights = 21.0 - np.abs(offset_array.astype(np.float64))
    full_weight = float(kernel_weights.sum())
    if offset_array.size == 0 or full_weight <= 0.0:
        return (
            np.full((height, width, 6), np.nan, dtype=np.float32),
            np.zeros((height, width), dtype=np.float32),
            np.zeros((height, width), dtype=np.float32),
        )

    flat_values = value_array.reshape(n_days, pixel_count, 6)
    train_values = flat_values
    if training_values is not None:
        if training_values.shape != value_array.shape:
            raise ValueError("训练影像和实测序列须逐日对齐")
        train_values = training_values.reshape(flat_values.shape)
    flat_history = history_values

    target_date_set = set(offset_array.tolist())
    training_rows = np.array(
        [row for row, day in enumerate(day_array.tolist()) if day not in target_date_set],
        dtype=np.int64,
    )
    training_targets = day_array[training_rows]

    def coarse_series_for_chunk(start, end, chunk_pixels):
        series = np.full((n_days, chunk_pixels, 6), np.nan, dtype=np.float32)
        for row, day in enumerate(day_array.tolist()):
            array = coarse_arrays.get(day)
            if array is not None:
                series[row] = np.asarray(array.reshape(pixel_count, 6)[start:end], dtype=np.float32)
        return series

    def coarse_for_targets(targets, start, end, chunk_pixels):
        result = np.full((targets.size, chunk_pixels, 6), np.nan, dtype=np.float32)
        for row, day in enumerate(targets.tolist()):
            array = coarse_arrays.get(day)
            if array is not None:
                result[row] = np.asarray(array.reshape(pixel_count, 6)[start:end], dtype=np.float32)
        return result

    rng = np.random.default_rng(_RANDOM_STATE)
    train_x = np.empty((0, 6), dtype=np.float32)
    train_y = np.empty((0, 6), dtype=np.float32)
    train_priority = np.empty((0,), dtype=np.float64)

    if training_targets.size and n_days:
        for start in range(0, pixel_count, _PIXEL_CHUNK):
            end = min(start + _PIXEL_CHUNK, pixel_count)
            chunk_pixels = end - start
            chunk_values = np.asarray(train_values[:, start:end, :], dtype=np.float32)
            valid = np.all(np.isfinite(chunk_values), axis=2)
            active_training = valid[training_rows].any(axis=1)
            if not np.any(active_training):
                continue

            rows = training_rows[active_training]
            targets = day_array[rows]
            coarse_series = coarse_series_for_chunk(start, end, chunk_pixels)
            coarse_targets = coarse_for_targets(targets, start, end, chunk_pixels)
            baseline = _make_baseline(
                targets,
                day_array,
                chunk_values,
                valid,
                coarse_series,
                coarse_targets,
            )
            observed = chunk_values[rows]
            usable = valid[rows] & np.all(np.isfinite(baseline), axis=2)
            if not np.any(usable):
                continue

            new_x = baseline[usable].astype(np.float32, copy=False)
            new_y = (observed[usable] - new_x).astype(np.float32, copy=False)
            train_x, train_y, train_priority = _merge_reservoir(
                train_x, train_y, train_priority, new_x, new_y, rng
            )

    model = None
    if train_x.shape[0] > 0:
        model = RandomForestRegressor(
            n_estimators=128,
            min_samples_leaf=12,
            max_features=0.7,
            random_state=_RANDOM_STATE,
            n_jobs=max(1, min(4, int(os.getenv("ANCHOR_RF_JOBS", "2")))),
        )
        model.fit(train_x, train_y)
        lower, upper = train_x.min(0), train_x.max(0)

    prediction_values = flat_values if anchors is None else anchors.reshape(flat_values.shape)
    flat_result = np.full((pixel_count, 6), np.nan, dtype=np.float32)
    observed_weight = np.zeros((pixel_count,), dtype=np.float32)
    covered_weight = np.zeros((pixel_count,), dtype=np.float32)

    day_to_row = {day: row for row, day in enumerate(day_array.tolist())}
    if offset_array.size:
        chunk = _PIXEL_CHUNK
        if pixel_count >= 4096 and n_days <= 100 and gpu_backend() is not None:
            chunk = 8192
        for start in range(0, pixel_count, chunk):
            end = min(start + chunk, pixel_count)
            chunk_pixels = end - start
            measured = np.isfinite(flat_values[:, start:end, :]).all(2)
            chunk_values = np.asarray(prediction_values[:, start:end, :], dtype=np.float32)
            valid = np.all(np.isfinite(chunk_values), axis=2)
            coarse_series = coarse_series_for_chunk(start, end, chunk_pixels)
            coarse_targets = coarse_for_targets(offset_array, start, end, chunk_pixels)
            baseline = _make_baseline(
                offset_array,
                day_array,
                chunk_values,
                valid,
                coarse_series,
                coarse_targets,
            )

            protected = np.zeros((offset_array.size, chunk_pixels), dtype=bool)
            anchored = protected.copy()
            observed_at_target = np.zeros((offset_array.size, chunk_pixels, 6), dtype=np.float32)
            for target_idx, target_day in enumerate(offset_array.tolist()):
                row = day_to_row.get(target_day)
                if row is None:
                    continue
                columns = np.flatnonzero(valid[row])
                if columns.size:
                    anchored[target_idx, columns] = True
                    protected[target_idx] = measured[row]
                    observed_at_target[target_idx, columns] = chunk_values[row, columns]

            candidate = baseline.copy()
            baseline_complete = np.all(np.isfinite(baseline), axis=2)
            predict_mask = (~anchored) & baseline_complete
            # Plan §4.2: outside training support retain the temporal baseline.
            if model is not None:
                predict_mask &= ((baseline >= lower) & (baseline <= upper)).all(2)
            if model is not None and np.any(predict_mask):
                predictions = model.predict(baseline[predict_mask])
                candidate[predict_mask] = baseline[predict_mask] + predictions.astype(np.float32)
            candidate[anchored] = observed_at_target[anchored]

            candidate_valid = np.all(np.isfinite(candidate), axis=2)
            candidate[~candidate_valid] = np.nan

            observed_weight[start:end] = (
                np.sum(kernel_weights[:, None] * protected, axis=0) / full_weight
            )
            covered_weight[start:end] = (
                np.sum(kernel_weights[:, None] * candidate_valid, axis=0) / full_weight
            )

            median = _weighted_geometric_median(candidate, kernel_weights, candidate_valid)
            # Only fall back when the whole window lacks a fine-scale candidate.
            missing = ~np.isfinite(median).all(1)
            if missing.any():
                coarse_valid = np.isfinite(coarse_targets).all(2) & missing[None, :]
                usable = coarse_valid.any(0)
                if usable.any():
                    median[usable] = _weighted_geometric_median(
                        coarse_targets[:, usable], kernel_weights, coarse_valid[:, usable]
                    )
                    covered_weight[start:end][usable] = (kernel_weights @ coarse_valid[:, usable]) / full_weight
                historical = missing & ~usable
                if flat_history is not None:
                    median[historical] = flat_history[start:end][historical]
            flat_result[start:end] = median.astype(np.float32)

    return (
        flat_result.reshape(height, width, 6),
        observed_weight.reshape(height, width),
        covered_weight.reshape(height, width),
    )
