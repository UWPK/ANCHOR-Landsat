"""Earth Engine 逐景查询，支持已初始化会话、现有 GEE 凭据和智算云认证。"""

import json
import logging
import os
import sys
from pathlib import Path

import ee


def default_project():
    project = os.getenv("EE_PROJECT") or os.getenv("GEE_PROJECT")
    if project:
        return project
    folder = os.getenv("GEE_WORKSTATION")
    pointer = Path(__file__).with_name("workstation.path")
    if not folder and pointer.exists():
        folder = pointer.read_text("utf-8-sig").strip()
    if folder:
        config = Path(folder) / "config.json"
        projects = json.loads(config.read_text("utf-8-sig")).get("gee_projects", [])
        active = [item for item in projects if item.get("project_id")]
        if active:
            return next((p for p in active if p.get("is_default")), active[0])["project_id"]
    return None


def connect():
    """优先使用现有 EE 会话或本机凭据。无交互认证。"""
    sources = {key: f'LANDSAT/{platform}/C02/T1_L2' for key, platform in
               [('L5', 'LT05'), ('L7', 'LE07'), ('L8', 'LC08'), ('L9', 'LC09')]}
    sources.update(HLSL30='NASA/HLS/HLSL30/v002', HLSS30='NASA/HLS/HLSS30/v002')
    if not ee.data.is_initialized():
        project = default_project()
        try:
            ee.Initialize(project=project)
        except ee.EEException:
            if project or not os.environ.get("GEE_WORKSTATION"):
                raise
            sources = _workstation()
    ee.data.setDeadline(120000)
    ee.data.setMaxRetries(2)
    return sources


def _workstation():
    root = Path(os.environ['GEE_WORKSTATION']).resolve()
    if not (root / 'gee_auth.py').is_file():
        raise FileNotFoundError('请设置 GEE_WORKSTATION 指向智算云程序目录')
    sys.path.insert(0, str(root))
    from gee_auth import GEEAuthManager
    from services.collection_ids import HLS_COLLECTIONS, LANDSAT_COLLECTIONS

    logging.getLogger('gee_auth').disabled = True
    auth = GEEAuthManager()
    if not any(auth.initialize()[0] for _ in range(2)):
        raise RuntimeError('智算云初始化失败，请检查现有连接、项目权限及网络')
    collections = LANDSAT_COLLECTIONS | HLS_COLLECTIONS
    return {key: collections[key] for key in ('L5', 'L7', 'L8', 'L9', 'HLSL30', 'HLSS30')}
