"""第 2 步的紧凑景目录、原始过境身份和日期资格。"""

import re
from collections import defaultdict
from datetime import date
from math import isfinite


BANDS = ['Blue', 'Green', 'Red', 'NIR', 'SWIR1', 'SWIR2']
C2 = ('L5', 'L7', 'L8', 'L9')
S30 = 'HLSS30'
L30 = 'HLSL30'
RULES = 'V1.0'


def overpass(row):
    """拼合相邻行或瓦片，保留卫星/路径/过境日或真实轨道标识。"""
    day, sensor, props = row['day'], row['sensor'], row['metadata']
    if sensor in C2:
        path = props.get('WRS_PATH')
        return f'{sensor}/{int(path):03d}/{day}' if path is not None else None
    if sensor == L30:
        match = re.search(r'LC0([89])_[^_]+_(\d{3})\d{3}_(\d{8})_', props.get('LANDSAT_PRODUCT_ID') or '')
        if match:
            return f"L{match[1]}/{match[2]}/{date.fromisoformat(match[3])}"
    if sensor == S30:
        product = props.get('PRODUCT_URI') or ''
        match = re.search(r'(S2[A-Z])_MSIL1C_(\d{8}T\d{6})_N\d+_R(\d{3})_', product)
        if match:
            return f'{match[1]}/{match[3]}/{match[2]}'
        # 缺少卫星和轨道时不能把瓦片编号当作独立过境。

    if sensor not in (C2 + (L30, S30)):
        raise ValueError(f'未知传感器 {sensor}')
    return None


def catalogue(rows):
    unique = {}
    for row in rows:
        key = row['id']
        if key in unique and unique[key] != row:
            raise ValueError(f'同一资产 ID 的元数据冲突 {key}')
        unique[key] = row
    return [dict(unique[key], source=number, overpass=overpass(unique[key]))
            for number, key in enumerate(sorted(unique), 1)]


def check_calibration(calibration, task, site):
    if calibration is None:
        return
    if not isinstance(calibration, dict) or calibration.get('status') != 'approved':
        raise ValueError('S30 协调记录需要已批准的独立重叠验证')
    expected = {'site': site, 'zone_id': task['zone_id'], 'year': task['year'],
                'source': 'NASA/HLS/HLSS30/v002', 'target': 'Landsat C2 L2', 'bands': BANDS}
    for field, value in expected.items():
        if calibration.get(field) != value:
            raise ValueError(f'S30 协调记录的 {field} 与当前任务不符')
    if not isinstance(calibration.get('reviewer'), str) or not calibration['reviewer'].strip():
        raise ValueError('S30 协调记录缺少复核人')
    if not isinstance(calibration.get('version'), str) or not calibration['version'].strip():
        raise ValueError('S30 协调记录缺少方法版本')
    validation = calibration.get('validation')
    if not isinstance(validation, dict) or not validation.get('spatial_holdout'):
        raise ValueError('S30 协调记录须包含独立空间留出验证')
    if not isinstance(validation.get('evidence'), str) or not validation['evidence'].strip():
        raise ValueError('S30 协调记录须注明验证依据')
    for field in ('sample_count', 'held_out_count'):
        value = validation.get(field)
        if type(value) is not int or value <= 0:
            raise ValueError(f'S30 验证记录的 {field} 须为正整数')
    errors = []
    for field in ('gain', 'offset', 'mae_before', 'mae_after'):
        values = calibration.get(field) if field in ('gain', 'offset') else validation.get(field)
        if not isinstance(values, list) or len(values) != 6 or not all(
                type(value) in (int, float) and isfinite(value) for value in values):
            raise ValueError(f'S30 {field} 需要六个有限数值')
        if field.startswith('mae') and any(value < 0 for value in values):
            raise ValueError(f'S30 {field} 不能为负数')
        if field.startswith('mae'):
            errors.append(values)
    if min(calibration['gain']) <= 0:
        raise ValueError('S30 协调增益须为正数')
    if any(after >= before for before, after in zip(*errors)):
        raise ValueError('S30 空间留出误差须逐带优于协调前结果')


def scene_timing(day, task):
    offset = (date.fromisoformat(day) - date.fromisoformat(task['center_date'])).days
    return {'center_date': task['center_date'], 'offset_days': offset,
            'in_season': task['season_start'] <= day <= task['season_end'],
            'in_target_period': task['target_start'] <= day <= task['target_end']}


def by_date(rows, task, calibration=None, *, start=None, end=None):
    """默认在中心日首轮窗口内按日分组；同日相邻景保留给逐像元评分，绝不按整景剔除。"""
    start = start or task['target_start']
    end = end or task['target_end']
    if not task['search_start'] <= start <= end <= task['search_end']:
        raise ValueError('观测日期超出计划检索上限')
    selected = defaultdict(list)
    for row in rows:
        if not start <= row['day'] <= end or not row['overpass']:
            continue
        if row['sensor'] in C2 or (row['sensor'] == S30 and calibration is not None):
            selected[row['day']].append(row)
    return dict(sorted(selected.items()))


def monthly(rows, task, calibration=None):
    records = defaultdict(list)
    for row in rows:
        records[row['day'][:7]].append(row)
    first = date.fromisoformat(task['search_start']).replace(day=1)
    last = date.fromisoformat(task['search_end']).replace(day=1)
    while first <= last:
        month = first.strftime('%Y-%m')
        group = records[month]
        counts = [len({row['overpass'] for row in group
                       if row['sensor'] == sensor and row['overpass']})
                  for sensor in (*C2, S30)]
        landsat = {row['overpass'] for row in group
                   if row['sensor'] in C2 and row['overpass']}
        matched = {row['overpass'] for row in group
                   if row['sensor'] == L30 and row['overpass'] in landsat}
        unmatched = sum(not row['overpass'] for row in group)
        active = by_date(group, task, calibration)
        yield [month, *counts, len(matched), unmatched, len(active)]
        year, month_no = first.year + (first.month == 12), (first.month % 12) + 1
        first = date(year, month_no, 1)
