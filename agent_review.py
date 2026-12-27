"""Build true-colour evidence pages. Visual decisions are supplied by the reviewing Agent."""

import argparse
import handoff
import json
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import rasterio as rio
from PIL import Image, ImageDraw, ImageOps

from seasonal_inputs import preview, save_json, windows


def rgb(sr):
    return np.uint8(np.clip(np.nan_to_num(sr[:, :, [2, 1, 0]], nan=0) / 0.3, 0, 1) * 255)


def panel(images, columns, size):
    page = Image.new("RGB", (columns * size, ((len(images) + columns - 1) // columns) * (size + 24)), "white")
    draw = ImageDraw.Draw(page)
    for i, (title, image) in enumerate(images):
        x, y = i % columns * size, i // columns * (size + 24)
        draw.text((x + 4, y + 4), title, fill="black")
        tile = ImageOps.contain(image, (size - 2, size - 2), Image.Resampling.NEAREST)
        page.paste(tile, (x + (size - tile.width) // 2, y + 24 + (size - tile.height) // 2))
    return page


def source_pages(folder, year, rows, grid, mask, training):
    pages = []
    cells = []
    for row in rows:
        if not sum(row["qc_counts"]):
            continue
        label = f"#{row['id']} {row['day']} {row['sensor']}"
        before = dict(row)
        before.pop("qc_path")
        for name, source in (("QA", before), ("QC", row)):
            thumb = preview(source, grid, mask)
            role = " train" if name == "QC" and row["id"] in training else ""
            cells.append((f"{label} {name}{role}", thumb))
    for start in range(0, len(cells), 16):
        name = f"{year}_sources_{start // 16 + 1:03}.png"
        panel(cells[start:start + 16], 4, 240).save(folder / name)
        pages.append(name)
    return pages


def annual_pages(out, year, grid, mask, rows, training, day, original, repaired, annual):
    folder = out / "review"
    pages = source_pages(folder, year, rows, grid, mask, training)
    with rio.open(out / f"{year}_展示.tif") as src:
        display = src.read().transpose(1, 2, 0)
    for win in windows(grid, 512):
        region = win.toslices()
        inside = mask[region]
        if not inside.any():
            continue
        images = []
        if day:
            for title, data in (("QC", original), ("L7 repair", repaired)):
                view = data[region].copy()
                view[~inside] = 0
                images.append((f"{day} {title}", Image.fromarray(view)))
        images.extend([(f"{year} annual SR", Image.fromarray(rgb(annual[region]))),
                       (f"{year} display", Image.fromarray(display[region]))])
        name = f"{year}_stages_r{win.row_off}_c{win.col_off}.png"
        panel(images, 2, max(320, win.width + 2, win.height + 2)).save(folder / name)
        pages.append(name)
    return pages


def begin(out, pages):
    folder = out / "review"
    key = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
    record = {"run": key, "years": {str(y): {"pages": files, "decision": "pending", "note": ""}
                                     for y, files in pages.items()}}
    save_json(folder / f"visual_{key}.json", record)
    render(out, record)
    return key


def render(out, record):
    lines = ["# Agent 真彩图审", "", "[全序列同拉伸总览](../全序列总览.png)", "",
             "逐年看原景 QA、二次质控 QC、代表日修复、年度 SR 和展示图。黑色区结合 QA 核实。",
             "对照相邻年份检查条带、云雾、接缝、水岸和道路。外观通过与定量可比分开记录。"]
    names = {"pending": "待看图", "pass": "外观通过", "limited": "保留并注明限制", "revise": "需处理"}
    for year, entry in record["years"].items():
        lines.extend(["", f"## {year}　{names[entry['decision']]}", "", entry["note"], ""])
        lines.extend(f"- [{p}]({p})" for p in entry["pages"])
    tmp = out / "review/图审记录.part"
    tmp.write_text("\n".join(lines) + "\n", "utf8")
    tmp.replace(out / "review/图审记录.md")


def main(argv=None, managed=False):
    parser = argparse.ArgumentParser(description="逐年查看所列图片后登记视觉结论")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--year", required=True)
    parser.add_argument("--decision", required=True, choices=["pass", "limited", "revise"])
    parser.add_argument("--note", required=True)
    parser.add_argument("--run")
    args = parser.parse_args(argv)
    out = handoff.locate(args.out)
    lock = out / ".running"
    lock.touch(exist_ok=False)
    try:
        existing = set(out.rglob("*"))
        status = json.loads((out / "status.json").read_text("utf8"))
        if args.run and args.run != status["visual_run"]:
            parser.error("图审批次已过期")
        if not status.get("complete") or not args.note.strip():
            parser.error("须完成计算并填写图审依据")
        path = out / "review" / f"visual_{status['visual_run']}.json"
        record = json.loads(path.read_text("utf8"))
        if args.year not in record["years"]:
            parser.error("年份不在任务内")
        entry = record["years"][args.year]
        if not all((out / "review" / p).is_file() for p in entry["pages"]):
            parser.error("图审材料缺失")
        entry.update(decision=args.decision, note=args.note.strip())
        save_json(path, record)
        render(out, record)
        status["visual"] = {y: e["decision"] for y, e in record["years"].items()}
        save_json(out / "status.json", status)
        if (out / "products.json").exists():
            handoff.track(out, existing)
        cleanup = not managed and not status.get("keep_work") and all(v in ("pass", "limited") for v in status["visual"].values())
    finally:
        lock.unlink(missing_ok=True)
    if cleanup and out != args.out and (out / "products.json").exists():
        handoff.clean(args.out)


if __name__ == "__main__":
    main()
