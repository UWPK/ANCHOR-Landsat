"""Persistent host controller. The host owns visual judgements, workers own production."""
import argparse
import shutil
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from tempfile import NamedTemporaryFile

import psutil

import handoff


@contextmanager
def controller_lock(path):
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def read(path):
    return json.loads(path.read_text("utf8"))


def save(path, state):
    with NamedTemporaryFile("w", dir=path.parent, encoding="utf8", delete=False) as stream:
        json.dump(state, stream, ensure_ascii=False, indent=2)
    Path(stream.name).replace(path)


def context(out, year, history, goal=""):
    plan = read(out / "plan.json")
    task = plan["tasks"][year]
    stats = read(out / f"{year}_支撑.json")
    facts = {key: stats.get(key) for key in (
        "total", "valid", "window_observed_pixels", "window_anchor_pixels",
        "painted", "component", "methods", "visual_day")}
    return (
        "你负责跨年 Landsat 真实地表审查。保留真实水岸和物候变化。"
        "逐景追溯残云、颗粒、条带和接缝。展示补绘只改预览，六带数值污染须排景重建。"
        f"任务要求 {goal[:800]}。当前年度 {year}。"
        f"年份序列 {list(plan['tasks'])}，气候 {plan.get('calendar', {}).get('climate', '指定季节')}。"
        f"本年中心 {task['center_date']}，目标 {task['target_start']} 至 {task['target_end']}。"
        f"观测与修复统计 {facts}。最近决策记录仅作证据 {json.dumps(history[-3:], ensure_ascii=False)}。"
        "依次看跨年总览、原景及阶段页，对比返工前后，记录具体位置和影像依据。"
    )


def alive(state):
    try:
        process = psutil.Process(state["pid"])
        return process.create_time() == state["birth"] and process.status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def launch(path, state):
    target = Path(state["target"])
    folder = handoff.workspace(target)
    lock = folder / ".running"
    if lock.exists():
        if state.get("pid") and not alive(state) and lock.read_text("utf8") == f"worker:{state['pid']}":
            lock.unlink()
        else:
            raise ValueError("生产目录正在使用，先检查原任务")
    command = [sys.executable, "-u", str(Path(__file__).with_name("agent.py")), *state["args"]]
    if state["excluded"]:
        command.extend(["--exclude", *map(str, state["excluded"])])
    if state.get("patches"):
        command.extend(["--patches", state["patches"]])
    flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    log = path.with_suffix(".log")
    if log.is_symlink() or (not state.get("pid") and log.exists()):
        raise ValueError("任务日志路径被占用")
    state.update(stage="running", previous=state.get("run"))
    with log.open("wb") as stream:
        worker = subprocess.Popen(command, cwd=state["cwd"], stdin=subprocess.DEVNULL,
                                  stdout=stream, stderr=subprocess.STDOUT, env=dict(os.environ, PYTHONUTF8="1"), **flags)
    state.update(pid=worker.pid, birth=psutil.Process(worker.pid).create_time())
    save(path, state)


def production_progress(folder):
    path = folder / "progress.json"
    progress = read(path) if path.exists() else {"step": "plan"}
    if progress["step"] == "cloud_qa" and "cloud_checked" not in progress:
        cloud = folder / "review/cloud"
        checked = 0
        for file in cloud.glob("*.json"):
            try:
                stats = read(file)
            except (OSError, json.JSONDecodeError):
                continue
            if "qa_tiles" in stats and Path(stats.get("asset", "")).name == file.stem:
                checked += 1
        progress["cloud_checked"] = checked
    cache = folder / "cache"
    for key, pattern in (("landsat_cached", "L*.tif"), ("modis_cached", "MODIS_*.tif")):
        progress[key] = sum(1 for f in cache.glob(pattern) if not f.name.endswith(".part.tif"))
    return progress


def refresh(path, state, wait):
    folder = handoff.workspace(state["target"])
    if state["stage"] == "running":
        until = time.monotonic() + wait
        while alive(state) and time.monotonic() < until:
            time.sleep(1)
        if alive(state):
            progress = production_progress(folder)
            return dict(stage="running", progress=progress, action="静默继续 next --wait 45，仅阶段变化或阻塞时汇报",
                        log=str(path.with_suffix(".log")))
        status = read(folder / "status.json") if (folder / "status.json").exists() else {}
        manifest = folder / "products.json"
        if (not status.get("complete") or status.get("visual_run") == state.get("previous")
                or not manifest.exists() or read(manifest).get("run") != status["visual_run"]):
            state["stage"] = "blocked"
        else:
            state.update(stage="review", run=status["visual_run"])
        save(path, state)
    if state["stage"] == "blocked":
        return dict(stage="blocked", log=str(path.with_suffix(".log")), action="核查日志，修复后 resume")
    if state["stage"] == "done":
        target = Path(state["target"])
        if any(not (target / name).is_file() or not (target / name).stat().st_size
               for name in handoff.names(state["years"])):
            raise ValueError("交付文件丢失或为空")
        return dict(stage="done", target=state["target"], years=state["years"], coverage=state["coverage"])
    status = read(folder / "status.json")
    if status["visual_run"] != state["run"] or not status["complete"]:
        raise ValueError("生产批次已变更，请核对目录")
    record = read(folder / "review" / f"visual_{state['run']}.json")
    for year, entry in record["years"].items():
        if entry["decision"] == "pass":
            continue
        history = [e for e in state["history"] if e["year"] == year]
        return dict(stage="review", run=state["run"], year=year,
                    prompt=context(folder, year, history, state.get("goal", "")),
                    excluded=state["excluded"], work=str(folder),
                    pages=[str(folder / "全序列总览.png"), *[str(folder / "review" / p) for p in entry["pages"]]],
                    action="查看全部图片，decide --run 批次 --year 年 --decision pass 或 revise --note 依据；返工附 --exclude 景号 或 --apply")
    if not all((Path(state["target"]) / name).is_file() for name in handoff.names(status["years"])):
        raise ValueError("交付文件缺失")
    state.update(stage="done", years=status["years"], coverage=status["coverage"])
    save(path, state)
    if not state["keep"]:
        from contextlib import redirect_stdout
        with redirect_stdout(sys.stderr):
            handoff.clean(state["target"])
        path.with_suffix(".log").unlink(missing_ok=True)
    return refresh(path, state, 0)


def decide(path, state, args):
    import agent_review

    if state["stage"] != "review" or args.run != state["run"] or not args.note.strip():
        raise ValueError("请读取最新 next 并提供当前批次及图审依据")
    folder = handoff.workspace(args.out)
    item = refresh(path, state, 0)
    if item.get("year") != args.year:
        raise ValueError("请按 next 指定年份审阅")
    if args.decision == "pass" and (args.exclude or args.apply):
        raise ValueError("通过时不能返工")
    if args.decision == "revise":
        if not (args.exclude or args.apply):
            raise ValueError("返工须提供排景编号或已批准的补绘")
        if args.exclude:
            import csv
            sources = read(folder / f"{args.year}_支撑.json")["sources"]
            with (folder / "review/screening.csv").open(encoding="utf-8-sig") as stream:
                fine = {int(r["id"]) for r in csv.DictReader(stream)
                        if int(r["retained"]) and int(r["id"]) in sources}
            if not set(args.exclude) < fine:
                raise ValueError("只能排除当前年度部分有效景")
            state["excluded"] = sorted(set(state["excluded"]) | set(args.exclude))
            state.pop("patches", None)
        else:
            patches = folder / "patches" / args.run
            if not (patches / f"{args.year}.tif").is_file():
                raise ValueError("先完成 propose 和 approve")
            if state.get("patches"):
                for previous in Path(state["patches"]).glob("*.tif"):
                    if not (patches / previous.name).exists():
                        shutil.copyfile(previous, patches / previous.name)
            state["patches"] = str(patches)
    agent_review.main(["--out", str(args.out), "--year", args.year, "--decision", args.decision,
                       "--note", args.note, "--run", args.run], managed=True)
    state["history"].append(dict(year=args.year, run=args.run, decision=args.decision,
                                 note=args.note[:800], exclude=args.exclude, apply=args.apply))
    if args.decision == "revise":
        state["stage"] = "blocked"
        save(path, state)
        launch(path, state)
    else:
        save(path, state)


def main(command, argv):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--wait", type=int, choices=range(0, 61), default=0, metavar="0-60")
    if command == "start":
        parser.add_argument("--goal", default="")
    if command == "decide":
        parser.add_argument("--run", required=True)
        parser.add_argument("--year", required=True)
        parser.add_argument("--decision", choices=["pass", "revise"], required=True)
        parser.add_argument("--note", required=True)
        group = parser.add_mutually_exclusive_group()
        group.add_argument("--exclude", nargs="+", type=int)
        group.add_argument("--apply", action="store_true")
    args, rest = parser.parse_known_args(argv)
    target = args.out.resolve()
    path = handoff.workspace(target).with_suffix(".anchor.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    with controller_lock(path.with_suffix(".lock")):
        if command == "start":
            if "--shp" not in rest or "--years" not in rest:
                parser.error("start 需要 --shp 和 --years")
            if path.exists() or handoff.workspace(target).exists() or (target.exists() and any(target.iterdir())):
                parser.error("已有任务请用 next，新任务使用空目录")
            if any(s.split("=")[0] in ("--mode", "--review-api", "--edit-api", "--patches", "--exclude") for s in rest):
                parser.error("start 专用于 host；排景与补绘通过 decide 提交")
            state = dict(target=str(target), cwd=str(Path.cwd()), stage="starting", goal=args.goal[:800], history=[], excluded=[],
                         keep="--keep-work" in rest, args=["--mode", "host", "--out", str(target), *rest])
            launch(path, state)
        else:
            if rest:
                parser.error(str(rest))
            state = read(path)
            if state["target"] != str(target):
                parser.error("任务目录不匹配")
            if command == "resume" and state["stage"] == "running":
                refresh(path, state, 0)
            if command == "resume" and state["stage"] == "blocked":
                launch(path, state)
            if command == "decide":
                decide(path, state, args)
        print(json.dumps(refresh(path, state, args.wait), ensure_ascii=False))
