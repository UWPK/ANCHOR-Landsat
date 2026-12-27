"""ANCHOR Landsat V1.1 · SHP 和年份驱动的年度反射率 Agent。"""

import argparse
import csv
from pathlib import Path

import requests
import json
import sys

import handoff
import workflow
import agent_review
import display_patch
import model_api
import produce
from seasonal_inputs import save_json


def configure(parser):
    parser.add_argument("--goal", default="", help="附加图审要求")
    parser.add_argument("--keep-work", action="store_true", help="图审通过后继续保留过程数据")
    parser.add_argument("--mode", choices=("host", "standalone"), help="默认由 Codex 或 Pi 主控")
    parser.add_argument("--review-api", action="store_true", help="发送真彩证据页给主控模型并执行图审")
    parser.add_argument("--edit-api", action="store_true", help="允许生图模型处理符合条件的展示区")


def validate(parser, args):
    args.delivery = args.out.resolve()
    args.out = handoff.prepare(args.delivery, args.years)
    if args.reuse:
        args.reuse = handoff.locate(args.reuse)
    if args.mode == "host" and args.review_api:
        parser.error("host 模式由宿主图审")
    args.review_api = args.review_api or args.mode == "standalone"
    if args.edit_api and (not args.review_api or args.patches):
        parser.error("自动补绘使用 --mode standalone --edit-api。宿主使用 propose 和 approve")
    try:
        if args.review_api:
            model_api.settings("MAIN")
        if args.edit_api:
            model_api.settings("IMAGE")
    except ValueError as error:
        parser.error(str(error))
    if args.review_api and (args.out / "status.json").exists():
        # Re-enter with the same corrected inputs on a repeat run.
        previous = read(args.out / "status.json")
        if previous.get("excluded"):
            args.exclude = sorted(set(previous["excluded"]) | set(args.exclude))


def read(path):
    return json.loads(path.read_text("utf8"))


def inspect_year(out, year, entry, events, goal):
    stats = read(out / f"{year}_支撑.json")
    prompt = workflow.context(out, year, [e for e in events if e["year"] == year], goal) + (
        f"检查 {year} 年 Landsat 真彩。首图为跨年总览，后续为原景、质控及修复阶段。"
        "检查残云、颗粒、条带、接缝和虚构地物。只排除质控后仍明显污染且可准确归因的景号。"
        "修复阶段有局部条带或接缝时设 edit 为 true，并给出原图缺陷框 box=[左列,上行,宽,高]，从0开始，宽高最多160，行列需加分块文件名中的偏移。仅输出 JSON，"
        '{"decision":"pass或revise","exclude":[整数景号],"edit":false,"note":"具体图像依据"}'
    )
    pages = [out / "review" / name for name in entry["pages"]]
    result = model_api.ask(prompt, [out / "全序列总览.png", *pages])
    ids = result["exclude"]
    if (result["decision"] not in ("pass", "revise") or type(result["edit"]) is not bool
            or not isinstance(result["note"], str) or not result["note"].strip()
            or not isinstance(ids, list) or any(type(i) is not int or i not in stats["sources"] for i in ids)
            or (result["decision"] == "pass" and (ids or result["edit"]))):
        raise ValueError("图审结果格式或景号无效")
    return result


def paint(out, year, patches, box):
    base = ["--out", str(out), "--year", year, "--mask", str(out / "review" / f"{year}_allowed.tif")]
    if not isinstance(box, list) or len(box) != 4 or any(type(n) is not int for n in box):
        raise ValueError("需要缺陷框")
    base.extend(["--box", *map(str, box)])
    packet = display_patch.main(base, during_review=True)
    if not packet or not packet["fine_covered"]:
        return False
    folder = out / "review" / year
    candidate = model_api.edit(folder, packet)
    if not candidate:
        return False
    display_patch.main([*base, "--reply", str(candidate), "--patch-dir", str(patches), "--require-reference"], during_review=True)
    return True


def review(args, run):
    out = args.out.resolve()
    log = out / "review" / "actions.json"
    events = read(log) if log.exists() else []
    for attempt in range(4):
        status = read(out / "status.json")
        path = out / "review" / f"visual_{status['visual_run']}.json"
        record = read(path)
        reject = set()
        changed = False
        patches = out / "patches" / status["visual_run"]
        protected = {int(scene) for scene, _ in args.reject}
        for year, entry in record["years"].items():
            if entry["decision"] == "pass":
                continue
            event = dict(year=year, run=status["visual_run"])
            events.append(event)
            try:
                result = inspect_year(out, year, entry, events[:-1], args.goal)
                event.update(decision=result["decision"], note=result["note"][:800])
                entry.update(decision=result["decision"], note=result["note"][:1000])
                if attempt == 3 or result["decision"] == "pass":
                    continue
                sources = read(out / f"{year}_支撑.json")["sources"]
                fine = set()
                with (out / "review/screening.csv").open(encoding="utf-8-sig") as stream:
                    for row in csv.DictReader(stream):
                        if int(row["retained"]) and int(row["id"]) in sources:
                            fine.add(int(row["id"]))
                requested = set(result["exclude"])
                if requested and requested <= fine - protected and fine - requested:
                    reject.update(requested)
                    event["excluded"] = sorted(requested)
                elif args.edit_api and result["edit"] and not reject:
                    if args.patches and not patches.exists():
                        import shutil
                        shutil.copytree(args.patches, patches)
                    event["painted"] = paint(out, year, patches, result.get("box"))
                    changed |= event["painted"]
            except (requests.RequestException, ValueError, KeyError, IndexError, TypeError, OSError, SystemExit) as error:
                # Persist only the class; provider errors may echo private request bodies.
                event["error"] = type(error).__name__
                if entry["decision"] == "pending":
                    entry["note"] = "接口未完成图审，真彩证据页已保存。"
                print(year, "模型调用或校验失败", event["error"])
        save_json(path, record)
        agent_review.render(out, record)
        status["visual"] = {y: e["decision"] for y, e in record["years"].items()}
        save_json(out / "status.json", status)
        save_json(out / "review" / "actions.json", events)
        if not (reject or changed):
            if all(v == "pass" for v in status["visual"].values()):
                return
            if attempt < 3 and any(v == "pending" for v in status["visual"].values()):
                continue
            raise RuntimeError("图审尚未通过，查看 review/actions.json 处理后复审")
        args.exclude = sorted(set(args.exclude) | reject)
        if reject:
            args.patches = None
        elif changed:
            args.patches = patches
        run(args)


def host_patch(command, argv):
    parser = argparse.ArgumentParser(description="ANCHOR Landsat 宿主补绘")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--year", required=True, type=int)
    if command == "propose":
        parser.add_argument("--box", nargs=4, type=int, required=True, metavar=("X", "Y", "W", "H"))
    args = parser.parse_args(argv)
    out = handoff.locate(args.out).resolve()
    year = str(args.year)
    lock = out / ".running"
    lock.touch(exist_ok=False)
    try:
        existing = set(out.rglob("*"))
        status = read(out / "status.json")
        if not status["complete"] or args.year not in status["years"]:
            parser.error("请先完成对应年份的生产")
        folder = out / "review" / year
        marker = folder / "proposal.json"
        run_id = status["visual_run"]
        base = ["--out", str(out), "--year", year, "--mask", str(out / "review" / f"{year}_allowed.tif")]
        if command == "propose":
            model_api.settings("IMAGE")
            marker.unlink(missing_ok=True)
            packet = display_patch.main([*base, "--box", *map(str, args.box)])
            if not packet or not packet["fine_covered"]:
                print("缺少可补绘的细尺度证据")
                return
            candidate = model_api.edit(folder, packet, host=True)
            save_json(marker, {"run": run_id})
            print("宿主对照 base.png、mask.png 和 ref_* 审阅", candidate)
        else:
            if not marker.exists() or read(marker)["run"] != run_id:
                parser.error("请先为当前批次生成候选")
            target = out / "patches" / run_id
            control = out.with_suffix(".anchor.json")
            if control.exists():
                job = read(control)
                if job.get("run") != run_id:
                    parser.error("请先调用 next 获取当前图审批次")
                if job.get("patches") and not (target / f"{year}.tif").exists():
                    import shutil
                    prior = Path(job["patches"]) / f"{year}.tif"
                    if prior.exists():
                        target.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(prior, target / prior.name)
            display_patch.main([*base, "--reply", str(folder / "candidate.png"),
                                "--patch-dir", str(target), "--require-reference"])
            print("已批准", target, "托管任务用 decide --decision revise --apply，前台模式用 --patches")
    finally:
        lock.unlink(missing_ok=True)
        if (out / "products.json").exists():
            handoff.track(out, existing)


def check():
    import ee
    from observation_cloud import connect

    for role in ("MAIN", "IMAGE"):
        try:
            model_api.settings(role)
            print(role, "配置齐全")
        except ValueError as error:
            print(role, error)
    try:
        connect()
        print("GEE", ee.Number(1).getInfo() == 1)
    except (ee.EEException, OSError, ValueError) as error:
        raise SystemExit(f"GEE 连接失败 {type(error).__name__}，请核对认证和 EE_PROJECT") from None


if __name__ == "__main__":
    if sys.argv[1:2] and sys.argv[1] in ("start", "next", "resume", "decide"):
        workflow.main(sys.argv[1], sys.argv[2:])
    elif sys.argv[1:2] == ["clean"]:
        parser = argparse.ArgumentParser()
        parser.add_argument("--out", type=Path, required=True)
        handoff.clean(parser.parse_args(sys.argv[2:]).out)
    elif sys.argv[1:] == ["check"]:
        check()
    elif sys.argv[1:2] in (["propose"], ["approve"]):
        host_patch(sys.argv[1], sys.argv[2:])
    else:
        produce.main(agent=sys.modules[__name__])
