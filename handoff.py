"""Publish compact year products. Keep review material outside the handoff."""
import gc
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from PIL import Image
import rasterio as rio

from seasonal_inputs import save_json


def workspace(target):
    target = Path(target).resolve()
    return target.with_name("." + target.name + ".anchor")


def locate(target):
    folder = workspace(target)
    return folder if (folder / "plan.json").exists() else Path(target)


def names(years):
    return {f"{year}{suffix}" for year in years for suffix in (".tif", "_QA.tif", ".png")}


def prepare(target, years):
    folder = workspace(target)
    if folder.is_symlink() or folder.resolve() != folder:
        raise ValueError("过程目录须为普通目录")
    if target.exists() and any(target.iterdir()):
        if not (folder / "plan.json").exists() or not {p.name for p in target.iterdir()} <= names(years):
            raise ValueError("请使用空交付目录或同一任务的目录")
    return folder


def write_year(folder, dest, year):
    sr = dest / f"{year}.tif"
    qa = dest / f"{year}_QA.tif"
    png = dest / f"{year}.png"
    shutil.copyfile(folder / f"{year}_SR.tif", sr)
    with rio.open(folder / f"{year}_QA.tif") as src, rio.open(folder / f"{year}_补绘掩膜.tif") as patch:
        profile = dict(src.profile, count=src.count + 1, bigtiff="IF_SAFER")
        with rio.open(qa, "w", **profile) as dst:
            dst.update_tags(references=patch.tags().get("references", "[]"))
            dst.descriptions = (*src.descriptions, "preview_edit")
            for _, window in src.block_windows(1):
                values = src.read(window=window)
                edited = patch.read(1, window=window).astype("int32")
                edited[values[0] == -9999] = -9999
                dst.write(values, indexes=list(src.indexes), window=window)
                dst.write(edited, dst.count, window=window)
    with rio.open(folder / f"{year}_展示.tif") as src:
        ratio = min(1, 2048 / max(src.shape))
        shape = (3, max(1, round(src.height * ratio)), max(1, round(src.width * ratio)))
        rgb = src.read(out_shape=shape, resampling=rio.enums.Resampling.average)
        Image.fromarray(rgb.transpose(1, 2, 0)).save(png)
    with Image.open(png) as preview:
        preview.verify()
    with rio.open(sr) as data, rio.open(qa) as quality:
        if (data.count != 6 or quality.count != 13 or data.shape != quality.shape
                or data.transform != quality.transform or data.crs != quality.crs):
            raise ValueError(f"{year} 交付栅格校验失败")


def publish(folder, target, years, existing):
    target.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=folder) as temp:
        stage = Path(temp)
        for year in years:
            write_year(folder, stage, year)
            gc.collect()
        if {p.name for p in stage.iterdir()} != names(years):
            raise ValueError("年度产品不齐")
        backup = stage / "old"
        backup.mkdir()
        moved = []
        try:
            for name in sorted(names(years)):
                file = target / name
                if file.exists():
                    file.replace(backup / name)
                moved.append(file)
                (stage / name).replace(file)
        except OSError:
            for file in reversed(moved):
                original = backup / file.name
                if original.exists():
                    original.replace(file)
                else:
                    file.unlink(missing_ok=True)
            raise
    save_json(folder / "products.json", dict(target=str(target), years=years,
              run=json.loads((folder / "status.json").read_text("utf8"))["visual_run"],
              files=json.loads((folder / "products.json").read_text("utf8"))["files"]
              if (folder / "products.json").exists() else {}))
    track(folder, existing)
    print("交付", target)


def track(folder, existing):
    previous = folder / "products.json"
    metadata = json.loads(previous.read_text("utf8"))
    record = metadata["files"]
    for path in folder.rglob("*"):
        if path in existing and path.relative_to(folder).as_posix() not in record:
            continue
        if path.is_file() and path.name not in (".running", "products.json"):
            record[path.relative_to(folder).as_posix()] = path.stat().st_size
    save_json(previous, metadata)


def clean(target):
    target = Path(target).resolve()
    folder = workspace(target)
    if not folder.exists():
        return
    if folder.resolve() != folder or folder.is_symlink():
        raise ValueError("过程目录位置异常")
    lock = folder / ".running"
    lock.touch(exist_ok=False)
    try:
        manifest = folder / "products.json"
        record = json.loads(manifest.read_text("utf8"))
        status = json.loads((folder / "status.json").read_text("utf8"))
        if record["target"] != str(target) or not status["complete"]:
            raise ValueError("请先完成交付")
        for name in names(record["years"]):
            if not (target / name).is_file() or not (target / name).stat().st_size:
                raise ValueError("缺少交付文件 " + name)
        paths = []
        for name in record["files"]:
            path = folder / name
            if not path.is_relative_to(folder) or path.resolve() != path or path.is_symlink():
                raise ValueError("过程文件路径异常")
            if path.is_file() and (path.stat().st_size == record["files"][name] or name == "status.json"):
                paths.append(path)
        for path in sorted(paths, key=lambda p: p.name in ("plan.json", "status.json")):
            path.unlink()
        manifest.unlink()
    finally:
        lock.unlink(missing_ok=True)
    for path in sorted(folder.rglob("*"), reverse=True):
        if path.is_dir() and not path.is_symlink() and not any(path.iterdir()):
            path.rmdir()
    if not any(folder.iterdir()):
        folder.rmdir()
    gc.collect()
    print("已清理生产缓存", target)
