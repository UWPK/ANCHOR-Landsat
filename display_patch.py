"""Export an Agent editing packet and clip the approved reply to the original ROI."""

import argparse
import csv
import json
from pathlib import Path
from datetime import date
from rasterio.windows import Window

import numpy as np
import rasterio as rio
from PIL import Image
from scipy import ndimage as ndi

from seasonal_inputs import pixels, write_tif


def main(argv=None, *, during_review=False):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--year", type=int, required=True)
    parser.add_argument("--mask", type=Path, help="同网格单带缺陷掩膜，非零为可编辑")
    parser.add_argument("--reply", type=Path, help="已审阅的整幅裁片 PNG")
    parser.add_argument("--patch-dir", type=Path, help="本轮补绘输出目录")
    parser.add_argument("--require-reference", action="store_true")
    parser.add_argument("--box", type=int, nargs=4, metavar=("X", "Y", "WIDTH", "HEIGHT"))
    args = parser.parse_args(argv)
    out = args.out.resolve()
    year = args.year
    folder = out / "review" / str(year)
    folder.mkdir(exist_ok=True)
    status = json.loads((out / "status.json").read_text("utf8"))
    if not status["complete"] and not (during_review and status.get("stage") == "review"):
        parser.error("先完成生产")
    with rio.open(out / f"{year}_SR.tif") as ds:
        grid = {k: ds.profile[k] for k in ("crs", "transform", "width", "height")}
        rgb = ds.read([3, 2, 1]).transpose(1, 2, 0)
    with rio.open(out / "review" / f"{year}_allowed.tif") as ds:
        allow = ds.read(1) > 0
    if args.mask:
        with rio.open(args.mask) as ds:
            if (
                ds.shape != allow.shape
                or ds.crs != grid["crs"]
                or ds.transform != grid["transform"]
            ):
                parser.error("掩膜网格不匹配")
            allow &= ds.read(1, masked=True).filled(0) > 0
    else:
        with rio.open(out / f"{year}_QA.tif") as ds:
            allow &= (ds.read(1) == 6) | ~np.isfinite(rgb).all(2)
    if args.reply and not args.box:
        args.box = json.loads((folder / "packet.json").read_text("utf8")).get("box")
    if args.box:
        x0, y0, w, h = args.box
        if max(w, h) > 160 or min(x0, y0) < 0 or min(w, h) < 1 or x0+w > allow.shape[1] or y0+h > allow.shape[0]:
            raise ValueError("缺陷框超出影像范围")
        allow[:y0] = False
        allow[y0+h:] = False
        allow[:, :x0] = False
        allow[:, x0+w:] = False
    if not allow.any():
        print("无待补绘缺口")
        return
    y, x = np.where(allow)
    crop = np.s_[max(0, y.min() - 16) : y.max() + 17, max(0, x.min() - 16) : x.max() + 17]
    permitted = allow[crop]
    if max(permitted.shape) > 192:
        raise ValueError("请用 --box 指定最大 160×160 的缺陷区域")
    record = dict(
        year=year, box=args.box, top=int(crop[0].start), left=int(crop[1].start), count=int(allow.sum())
    )
    if args.reply:
        packet = json.loads((folder / "packet.json").read_text("utf8"))
        if any(packet[k] != v for k, v in record.items()):
            parser.error("编辑位置已变更")
        with Image.open(args.reply) as im:
            if im.size != permitted.shape[::-1]:
                parser.error("回复须恢复到原始裁片像元尺寸后再写入")
            reply = np.asarray(im.convert("RGB"))
        if not np.array_equal(np.asarray(Image.open(folder / "mask.png"))[:, :, 3] == 0, permitted):
            parser.error("编辑范围已变更")
        rgba = np.zeros((*allow.shape, 4), "uint8")
        rgba[crop][:, :, :3] = reply
        if args.require_reference:
            support = np.zeros(permitted.shape, bool)
            for item in packet["references"]:
                if item["sensor"] not in ("MODIS", "Wayback", "GoogleEarth"):
                    with Image.open(folder / item["file"]) as image:
                        support |= np.asarray(image)[:, :, 3] == 255
            permitted &= support
        rgba[allow, 3] = 255
        patches = args.patch_dir or out / "patches"
        patches.mkdir(parents=True, exist_ok=True)
        target = patches / f"{year}.tif"
        history = []
        if args.require_reference and target.exists():
            with rio.open(target) as previous:
                if previous.transform != grid["transform"] or previous.crs != grid["crs"] or previous.shape != allow.shape:
                    raise ValueError("补绘网格已变化")
                history = json.loads(previous.tags().get("references", "[]"))
                prior = previous.read().transpose(1, 2, 0)
                rgba[~allow] = prior[~allow]
        refs = [{k: v for k, v in item.items() if k not in ("file", "download_log")}
                for item in packet["references"]]
        history.append(dict(box=packet.get("box"), sources=refs))
        write_tif(target, grid, rgba, ("R", "G", "B", "Alpha"), None,
                  references=json.dumps(history, ensure_ascii=False))
        print(patches / f"{year}.tif")
        return
    alpha = np.full((*permitted.shape, 4), 255, "uint8")
    alpha[permitted, 3] = 0
    Image.fromarray(alpha).save(folder / "mask.png")

    def preview(a, name):
        invalid = ~np.isfinite(a).all(2)
        if invalid.all():
            return False
        indices = ndi.distance_transform_edt(invalid, return_distances=False, return_indices=True)
        view = a[tuple(indices)]
        Image.fromarray(np.uint8(np.clip(view / 0.3, 0, 1) * 255)).save(folder / name)
        return True

    if not preview(rgb[crop], "base.png"):
        parser.error("整块无可用上下文")
    stats = json.loads((out / f"{year}_支撑.json").read_text("utf8"))
    plan = json.loads((out / "plan.json").read_text("utf8"))
    center = plan["tasks"][str(year)]["center_date"]
    window = Window(record["left"], record["top"],
                    permitted.shape[1], permitted.shape[0])
    with (out / "review/scenes.csv").open(encoding="utf-8-sig") as stream:
        rows = [r for r in csv.DictReader(stream) if int(r["id"]) in stats["sources"]]

    def read_ref(row):
        if plan["local"]:
            path = Path(row["asset"])
        elif row["sensor"] == "MODIS":
            path = out / "cache" / ("MODIS_" + row["day"] + ".tif")
        else:
            path = out / "cache" / (row["asset"].split("/")[-1] + ".tif")
        source = {"path": path}
        if row["sensor"] != "MODIS" and (out / "review/screening.csv").exists():
            source["qc_path"] = out / "review" / f"{int(row['id']):04d}_qc.tif"
        return pixels(source, grid, window)[:, :, [2, 1, 0]]

    # Measure actual support inside the defect, not scene-wide clear area.
    candidates = []
    for row in rows:
        if float(row["valid_fraction"]) <= 0:
            continue
        support = np.isfinite(read_ref(row)[permitted]).all(1)
        if support.any():
            lag = abs((date.fromisoformat(row["day"]) - date.fromisoformat(center)).days)
            candidates.append((row, support, lag))

    refs = []
    covered = np.zeros(permitted.sum(), bool)
    for side in ("early", "late", "extra", "coarse"):
        options = [
            (row, support, lag) for row, support, lag in candidates
            if (row["sensor"] == "MODIS") == (side == "coarse")
            and not any(item["id"] == row["id"] for item in refs)
            and (side != "early" or row["day"] <= center)
            and (side != "late" or row["day"] > center)
        ]
        if not options:
            continue
        row, support, lag = max(options, key=lambda item: (
            int((item[1] & ~covered).sum()) if side != "coarse" else 0,
            int(item[1].sum()), -item[2]
        ))
        if side != "coarse":
            covered |= support
        a = read_ref(row)
        valid = np.isfinite(a).all(2)
        rgba = np.zeros((*valid.shape, 4), dtype="uint8")
        rgba[valid, :3] = np.clip(a[valid] / 0.3 * 255, 0, 255)
        rgba[valid, 3] = 255
        name = f"ref_{row['day']}_{row['sensor']}_{row['id']}.png"
        Image.fromarray(rgba).save(folder / name)
        refs.append(dict(id=row["id"], day=row["day"], sensor=row["sensor"],
                         valid_pixels=int(support.sum()), file=name))
    from visual_sources import collect
    local = dict(grid, width=int(window.width), height=int(window.height),
                 transform=rio.windows.transform(window, grid["transform"]))
    record["reference_errors"] = collect(folder, local, date.fromisoformat(center), permitted, refs, covered)
    record["dates"] = [r["day"] for r in refs if "day" in r]
    record["references"] = refs
    record["fine_covered"] = int(covered.sum())
    record["instructions"] = (
        "仅修复 mask 透明区的残余条带和接缝。参考图透明处无观测。"
        "以多期共同支持的地物边界为准，MODIS 仅约束大范围色调。"
        "同期 Landsat 和 S2 确定水岸、植被及变化地物。Wayback 和 GoogleEarth 仅参考稳定结构。"
        "禁止新增道路、建筑、水岸或纹理。证据不足处沿用底图。"
        + "参考图顺序：" + "、".join(r["sensor"] + " " + r.get("day", "") for r in refs)
    )
    (folder / "packet.json").write_text(json.dumps(record, indent=2), "utf8")
    return record


if __name__ == "__main__":
    result = main()
    if result:
        print(result)
