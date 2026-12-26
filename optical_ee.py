"""GEE 会话内的逐景质控、逐日选源和像元观测支撑。"""

from datetime import date


import ee

from observation_catalog import BANDS, C2, L30, S30, by_date


STAGES = ['footprint', 'scan_ok', 'data_ok', 'cloud_ok', 'shadow_ok', 'snow_ok',
          'saturation_ok', 'terrain_ok', 'air_ok', 'valid']
LOSSES = ['lost_scan', 'lost_fill', 'lost_cloud', 'lost_shadow', 'lost_snow',
          'lost_saturation', 'lost_terrain', 'lost_air']
SUMMARY = ['clear_days', 'first_day', 'last_day', 'longest_gap', 'footprint_days',
           *LOSSES, 'snow_days', 'air_review_days', 'slc_off_days',
           'overlap_days', 'overlap_range', 'farthest_day', 'farthest_distance', 'medoid_day']
HLS_BANDS = {L30: ['B2', 'B3', 'B4', 'B5', 'B6', 'B7'],
             S30: ['B2', 'B3', 'B4', 'B8A', 'B11', 'B12']}


def flagged(qa, bits):
    return qa.bitwiseAnd(bits).neq(0)


def legacy_opacity(image):
    opacity = image.select('SR_ATMOS_OPACITY').unmask(-9999)
    normalized = opacity.multiply(0.001)
    # BAP 源码阈值 0.2/0.3；按 library.js 的归一化输入与原式计算。
    score = ee.Image.constant(1).subtract(
        normalized.subtract(0.05).multiply(-0.2).exp().add(1).pow(-1))
    score = score.where(normalized.lt(0.2), 1).where(normalized.gt(0.3), 0)
    invalid = opacity.lt(0)
    review = normalized.gte(0.2).And(normalized.lte(0.3)).Or(invalid)
    # LEDAPS 在部分场景没有不透明度反演。缺值降低评分并提示审阅。
    return score.where(invalid, 0).unmask(0), normalized.gt(0.3), review


def oli_aerosol(image):
    aerosol = image.select('SR_QA_AEROSOL').unmask(0)
    level = aerosol.rightShift(6).bitwiseAnd(3)
    valid = flagged(aerosol, 2)
    interpolated = flagged(aerosol, 32)
    # C2 bits 6–7 distinguish climatology, low, medium and high retrievals.
    score = level.remap([0, 1, 2, 3], [0.5, 1, 0.5, 0])
    score = score.where(interpolated, score.multiply(0.5)).where(valid.Not(), score.multiply(0.5))
    review = level.eq(2).Or(level.eq(3)).Or(interpolated).Or(valid.Not())
    return score, level.eq(3), review, flagged(aerosol, 1)


def landsat(image, sensor):
    oli = sensor in ('L8', 'L9')
    band_numbers = [2, 3, 4, 5, 6, 7] if oli else [1, 2, 3, 4, 5, 7]
    raw = image.select([f'SR_B{number}' for number in band_numbers], BANDS)
    reflectance = raw.multiply(0.0000275).subtract(0.2).float()
    pixel = image.select('QA_PIXEL').unmask(1)
    saturation = image.select('QA_RADSAT').unmask(0)
    fill = flagged(pixel, 1).Or(raw.unmask(0).reduce(ee.Reducer.min()).eq(0))
    dilation = flagged(pixel, 2)
    cirrus = flagged(pixel, 4) if oli else ee.Image.constant(0)
    cloud = flagged(pixel, 8).Or(dilation).Or(cirrus)
    shadow = flagged(pixel, 16)
    snow = flagged(pixel, 32)
    sat_bits = sum(1 << (number - 1) for number in band_numbers)
    saturated = flagged(saturation, sat_bits)
    dropped = flagged(saturation, 512) if sensor == 'L7' else ee.Image.constant(0)
    terrain = flagged(saturation, 2048)
    qa = [pixel, saturation]
    if oli:
        air_score, air_bad, air_review, air_fill = oli_aerosol(image)
        fill = fill.Or(air_fill)
        qa.append(image.select('SR_QA_AEROSOL'))
    else:
        opacity = image.select('SR_ATMOS_OPACITY')
        air_score, air_bad, air_review = legacy_opacity(image)
        qa.extend([opacity, image.select('SR_CLOUD_QA')])
    flags = {'scan': dropped, 'fill': fill, 'cloud': cloud, 'shadow': shadow,
             'snow': snow, 'saturation': saturated, 'terrain': terrain, 'air': air_bad}
    return raw, reflectance, qa, flags, snow, air_score, air_review


def hls(image, sensor, calibration):
    raw = image.select(HLS_BANDS[sensor], BANDS)
    reflectance = raw.float()
    if sensor == S30 and calibration is not None:
        reflectance = raw.multiply(ee.Image.constant(calibration['gain']))
        reflectance = reflectance.add(ee.Image.constant(calibration['offset'])).float()
    fmask = image.select('Fmask').unmask(255).toUint8()
    empty = fmask.eq(255)
    cloud = flagged(fmask, 7)
    shadow = flagged(fmask, 8)
    snow = flagged(fmask, 16)
    level = fmask.rightShift(6).bitwiseAnd(3)
    air_score = level.remap([0, 1, 2, 3], [0.5, 1, 0.5, 0])
    air_bad = level.eq(3)
    review = level.gte(2)
    qa = [fmask, image.select(['SZA', 'SAA', 'VZA', 'VAA'])]
    flags = {'scan': ee.Image.constant(0), 'fill': empty.Or(raw.mask().reduce(ee.Reducer.min()).Not()),
             'cloud': cloud, 'shadow': shadow, 'snow': snow,
             'saturation': ee.Image.constant(0), 'terrain': ee.Image.constant(0), 'air': air_bad}
    return raw, reflectance, qa, flags, snow, air_score, review


def scene_masks(image, sensor):
    """原生 QA 四类面积掩膜；observed 包含云，valid 使用该源完整 QA。"""
    image = ee.Image(image)
    if sensor in C2:
        raw, _, _, flags, _, _, review = landsat(image, sensor)
        pixel = image.select('QA_PIXEL').unmask(1)
        cloud = flagged(pixel, 8)
        if sensor in ('L8', 'L9'):
            cloud = cloud.Or(flagged(pixel, 4))
    else:
        raw, _, _, flags, _, _, review = hls(image, sensor, None)
        cloud = flagged(image.select('Fmask').unmask(255).toUint8(), 3)
    observed = flags['scan'].Or(flags['fill']).Not()
    valid = observed
    for key in ('cloud', 'shadow', 'snow', 'saturation', 'terrain', 'air'):
        valid = valid.And(flags[key].Not())
    # 以六个光学波段的共同观测范围统计面积。
    domain = raw.mask().reduce(ee.Reducer.min()).unmask(0).gt(0)
    return {name: value.And(domain).unmask(0).rename(name).toByte()
            for name, value in {'observed': observed, 'cloud': cloud.And(observed),
                                'shadow': flags['shadow'].And(observed),
                                'air_review': review.And(observed), 'valid': valid}.items()}

def scene_record(row, calibration=None, *, image=None):
    """逐景计算 QA 和 1500 米云影邻近度，不把场景级云量用作像元掩膜。"""
    image = ee.Image(row['id'] if image is None else image)
    sensor = row['sensor']
    if sensor in C2:
        raw, values, qa, flags, snow, air_score, air_review = landsat(image, sensor)
    else:
        raw, values, qa, flags, snow, air_score, air_review = hls(image, sensor, calibration)
    projection = raw.select(0).projection()
    scale = projection.nominalScale()
    footprint = raw.select(0).unmask(0).multiply(0).add(1).clip(image.geometry()).rename('footprint')
    steps = [('scan_ok', 'scan'), ('data_ok', 'fill'), ('cloud_ok', 'cloud'),
             ('shadow_ok', 'shadow'), ('snow_ok', 'snow'),
             ('saturation_ok', 'saturation'), ('terrain_ok', 'terrain'), ('air_ok', 'air')]
    stages = {'footprint': footprint}
    valid = footprint
    reasons = footprint.multiply(0)
    for bit, (stage, failure) in enumerate(steps):
        bad = flags[failure].unmask(0, False)
        valid = valid.And(bad.Not()).rename(stage)
        stages[stage] = valid
        reasons = reasons.add(bad.multiply(1 << bit))
    # 原始 QA 与逐项损失保留。复核裁决只收紧最终选源掩膜。
    for exclusion in row.get('review_exclusions', []):
        if exclusion['action'] == 'exclude':
            valid = valid.multiply(0)
        elif exclusion['action'] == 'mask':
            region = ee.Geometry(exclusion['geometry'], geodesic=False)
            blocked = ee.Image.constant(1).clip(region).unmask(0, False)
            valid = valid.And(blocked.Not())
        else:
            raise ValueError('未知的视觉复核掩膜类型')
    stages['valid'] = valid.rename('valid')
    contamination = flags['cloud'].Or(flags['shadow']).unmask(0, False)
    radius = ee.Number(1500).divide(scale).ceil().int()
    distance = contamination.reproject(projection).fastDistanceTransform(radius, 'pixels', 'squared_euclidean')
    distance = distance.sqrt().multiply(scale).unmask(1500).min(1500)
    cloud_score = distance.subtract(750).multiply(-0.008).exp().add(1).pow(-1)
    slc_mode = row['metadata'].get('SENSOR_MODE_SLC')
    slc_off = sensor == 'L7' and (slc_mode == 'OFF' or (not slc_mode and row['day'] >= '2003-05-31'))
    sensor_score = 0.3 if slc_off else 1.0
    score = cloud_score.add(air_score).add(sensor_score).add(1).divide(4).float()
    # 三种显示共用六带的原始数据范围。云影等仍可在原景中核查，选源再叠加完整 QA。
    values = values.updateMask(stages['data_ok'])
    selected = ee.Image.cat([values, score.rename('score'),
                             ee.Image.constant(row['source']).toInt32().rename('source'),
                             ee.Image.constant(int(slc_off)).toByte().rename('slc_off'),
                             air_review.rename('air_review').toByte()])
    evidence = ee.Image.cat([raw.rename(['raw_' + band for band in BANDS]), *qa,
                             *[stages[name].toByte() for name in STAGES],
                             reasons.rename('reasons').toInt16(), snow.rename('snow').toByte(),
                             air_review.rename('air_review').toByte(), distance.rename('cloud_distance_m')])
    return {'selected': selected, 'stages': ee.Image.cat([stages[name].toByte() for name in STAGES]),
            'evidence': evidence, 'id': row['id'], 'source': row['source'],
            'day': row['day'], 'sensor': sensor, 'overpass': row['overpass']}


def merge_day(records, ordinal, source_count):
    """候选真实景逐像元评分。过境重叠只选择一组共同六带，不逐带拼接。"""
    ranked, stage_images = [], []
    for record in records:
        source = record['selected'].select('source')
        rank = record['selected'].select('score').double().multiply(1000000).round()
        rank = rank.multiply(source_count + 1).subtract(source).rename('rank')
        candidate = record['selected'].addBands(rank).updateMask(record['stages'].select('valid'))
        ranked.append(candidate)
        stage_images.append(record['stages'])
    chosen = ee.ImageCollection.fromImages(ranked).qualityMosaic('rank')
    stages = ee.ImageCollection.fromImages(stage_images).max().unmask(0, False)
    losses = []
    for index, name in enumerate(LOSSES):
        before = stages.select(STAGES[index])
        after = stages.select(STAGES[index + 1])
        losses.append(before.And(after.Not()).rename(name).toByte())
    spectra = ee.ImageCollection.fromImages([r['selected'].select(BANDS)
                                              .updateMask(r['stages'].select('valid')) for r in records])
    count = spectra.count().reduce(ee.Reducer.min())
    spread = spectra.max().subtract(spectra.min()).reduce(ee.Reducer.max())
    spread = spread.updateMask(count.gte(2)).unmask(0, False).rename('overlap_range')
    overlap = count.gte(2).rename('overlap_days').toByte()
    day_band = ee.Image.constant(ordinal).toInt16().rename('day').updateMask(chosen.select('source').mask())
    air_reviews = ee.ImageCollection.fromImages([r['evidence'].select('air_review')
                                                  .And(r['stages'].select('cloud_ok'))
                                                  for r in records]).max().unmask(0, False)
    ancillary = [stages.select('footprint').rename('footprint_days'),
                 stages.select('snow_ok').Not().And(stages.select('shadow_ok')).rename('snow_days').toByte(),
                 chosen.select('slc_off').rename('slc_off_days'),
                 air_reviews.rename('air_review_days').toByte()]
    return ee.Image.cat([chosen.select(BANDS + ['source']), chosen.select('score'), *ancillary,
                         *losses, overlap, spread, day_band]).set('ordinal', ordinal)


def daily_records(rows, task, calibration=None):
    start = date.fromisoformat(task['target_start'])
    result = []
    for day, group in by_date(rows, task, calibration).items():
        ordinal = (date.fromisoformat(day) - start).days + 1
        records = [scene_record(row, calibration) for row in group]
        result.append(merge_day(records, ordinal, len(rows)).set('date', day))
    return result


def center_support(observations):
    """按距中心日的有符号日差及有效掩膜统计。日差缺失保留掩膜。"""
    before = []
    after = []
    exact = ee.Image.constant(0).toByte()
    for offset, valid in observations:
        if offset == 0:
            exact = exact.Or(valid.unmask(0, False))
        else:
            distance = ee.Image.constant(abs(offset)).toInt16().updateMask(valid)
            if offset < 0:
                before.append(distance)
            else:
                after.append(distance)

    def nearest(images):
        if not images:
            return ee.Image.constant(0).toInt16().selfMask()
        return ee.ImageCollection.fromImages(images).min()

    left = nearest(before)
    right = nearest(after)
    has_left = left.unmask(0, False).gt(0)
    has_right = right.unmask(0, False).gt(0)
    # 0 无，1 仅前，2 仅后，3 双侧，4 当日。仅表示时间位置。
    kind = has_left.add(has_right.multiply(2)).where(exact, 4).rename('center_support')
    closest = left.unmask(400, False).min(right.unmask(400, False)).where(exact, 0)
    return ee.Image.cat([kind, left.rename('before_days'), right.rename('after_days'),
                         closest.updateMask(kind.neq(0)).rename('nearest_days')])


def window_classes(timing, before_days, after_days):
    """用最近有效日距精确回算嵌套窗口，避免重复加载每轮影像。"""
    left = timing.select('before_days').lte(before_days).unmask(0, False)
    right = timing.select('after_days').lte(after_days).unmask(0, False)
    exact = timing.select('center_support').eq(4)
    return left.add(right.multiply(2)).where(exact, 4).toByte()


def reconstruction_inputs(rows, task, calibration=None):
    """第二步统计与图审、重建共用同一批日影像和逐像元来源。"""
    center = date.fromisoformat(task['center_date'])
    first = date.fromisoformat(task['search_start'])
    last = date.fromisoformat(task['search_end'])
    full = dict(task, target_start=first.isoformat(), target_end=last.isoformat())
    groups = by_date(rows, full, calibration)
    days = daily_records(rows, full, calibration)
    observations = [((date.fromisoformat(day) - center).days, image.select('day').mask())
                    for day, image in zip(groups, days, strict=True)]
    timing = center_support(observations)
    # 过境日序号与来源均可回查，每个方向仅取最近的有效实测。
    if days:
        offset = (center - first).days + 1
        sources = []
        for image in days:
            ordinal = image.select('day')
            source = image.select('source')
            sources.append(ee.Image.cat([
                source.updateMask(ordinal.eq(offset)).rename('center_source'),
                source.updateMask(ordinal.eq(ee.Image.constant(offset).subtract(
                    timing.select('before_days')))).rename('before_source'),
                source.updateMask(ordinal.eq(ee.Image.constant(offset).add(
                    timing.select('after_days')))).rename('after_source'),
            ]))
        timing = timing.addBands(ee.ImageCollection.fromImages(sources).mosaic())
    else:
        empty = ee.Image.constant([0, 0, 0]).toInt32().selfMask()
        timing = timing.addBands(empty.rename(['center_source', 'before_source', 'after_source']))
    return groups, days, timing


def support(days, length):
    """按自然日数统计逐像元支撑与最长连续缺口，两端缺口计入。"""
    if not days:
        return ee.Image.constant([0, 0, 0, length] + [0] * (len(SUMMARY) - 4))\
            .rename(SUMMARY).toFloat()
    collection = ee.ImageCollection.fromImages(days).sort('ordinal')
    count = collection.select('day').count().rename('clear_days').unmask(0, False)
    first = collection.select('day').min().rename('first_day').unmask(0, False)

    def accumulate(image, state):
        image, state = ee.Image(image), ee.Image(state)
        day = image.select('day').unmask(0, False)
        last = state.select('last_day')
        interval = day.subtract(last).subtract(1).max(0).where(day.eq(0), 0)
        longest = state.select('gap').max(interval)
        last = last.where(day.gt(0), day)
        return last.rename('last_day').addBands(longest.rename('gap')).toInt32()

    initial = ee.Image.constant([0, 0]).rename(['last_day', 'gap']).toInt32()
    state = ee.Image(collection.iterate(accumulate, initial))
    last = state.select('last_day').rename('last_day')
    tail = ee.Image.constant(length).subtract(last).max(0)
    longest = state.select('gap').max(tail).rename('longest_gap')
    simple = ['footprint_days', *LOSSES, 'snow_days', 'air_review_days',
              'slc_off_days', 'overlap_days']
    totals = collection.select(simple).sum().unmask(0, False)
    overlap_range = collection.select('overlap_range').max().unmask(0, False)
    # 服务端嵌套集合逐像元计算所有有效日期的六带欧氏距离之和；平局取最早日期。
    spectra = collection.select(BANDS + ['day'])
    def total_distance(candidate):
        candidate = ee.Image(candidate)
        def pair(other):
            other = ee.Image(other)
            return other.select(BANDS).subtract(candidate.select(BANDS)).pow(2).reduce(ee.Reducer.sum()).sqrt().rename('d')
        total = spectra.map(pair).sum().rename('total')
        return total.addBands(candidate.select('day')).updateMask(candidate.select('day').mask())
    sums = spectra.map(total_distance)
    minimum = sums.select('total').min()
    medoid_day = sums.map(lambda image: ee.Image(image).select('day').updateMask(ee.Image(image).select('total').eq(minimum))).min().rename('medoid_day')
    medoid = spectra.map(lambda image: ee.Image(image).select(BANDS).updateMask(ee.Image(image).select('day').eq(medoid_day))).mosaic()
    # 仅提示距离真实 Medoid 最远的日期，不自动剔除。
    if len(days) >= 3:
        def distance(image):
            image = ee.Image(image)
            value = image.select(BANDS).subtract(medoid).pow(2).reduce(ee.Reducer.sum()).sqrt()
            return value.rename('distance').addBands(image.select('day'))

        distances = collection.map(distance)
        candidate = distances.qualityMosaic('distance')
        farthest_distance = candidate.select('distance').updateMask(count.gte(3)).unmask(0, False)
        farthest_day = candidate.select('day').updateMask(count.gte(3)).unmask(0, False)
    else:
        farthest_day = ee.Image.constant(0)
        farthest_distance = ee.Image.constant(0)
    return ee.Image.cat([count, first, last, longest, totals, overlap_range.rename('overlap_range'),
                         farthest_day.rename('farthest_day'), farthest_distance.rename('farthest_distance'), medoid_day.unmask(0, False)])\
        .select(SUMMARY).toFloat()
