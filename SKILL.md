---
name: anchor-landsat
description: ANCHOR Landsat 根据 SHP 和年份生产跨年六带反射率、真彩图和逐像元质量记录，支持 Codex、Pi 宿主图审和局部补绘。
---

# ANCHOR Landsat V1.0

从技能目录调用已有入口。使用现有 Conda 环境，本机优先 geepy12。全部年份一起传入。按任务替换路径，复用同一组生产参数。配置见 [README.md](README.md)。

用户只需给 SHP 和年份。宿主选择新的输出目录。默认让工程自动选月，读取 plan.json 核对全序列中心月日一致。用户指定成图季时传 --season，扩大辅助资料范围用 --support，示例见 README.md。返工沿用原日历，汇报中心日、成图季和辅助期。

**MODIS 坐标约束**：下载或复用前阅读 [MODIS 下载与坐标对齐](README.md#modis-下载与坐标对齐agent-必读)。原始 MOD09GA 为正弦投影。调用 seasonal_inputs.py 的 modis_refs，由 GEE 按主网格 CRS 和原点输出 480 m 缓存，再由 pixels 最近邻对齐至 30 m。禁止重贴 CRS 或重复投影。错位时按 README 核查缓存网格，失配则换新输出目录重新下载。

1. 运行 agent.py check。host 由当前宿主亲自图审，MAIN 可以留空。使用已有 GEE 登录，按用户授权调用外部生图服务。
2. 运行 agent.py --mode host --shp 区域.shp --years 2000:2025 --out 成果目录。过程文件位于同级 .成果目录.anchor。查看其中的全序列总览.png 和 review/图审记录.md 链接的逐年真彩页。
3. 对明确污染的景，按 review/scenes.csv 编号，原命令追加 --exclude 8 10 重算，合并已有排除项。先完成排景再补绘。
4. 需补绘的年份运行 agent.py propose --out 成果目录 --year 2018 --box 12 20 80 48。替换示例框为缺陷左列、上行、宽、高（原图零基像元，单边最多 160）。大范围分框逐次提案和批准。查看 review/2018/ 的 base.png、mask.png、ref_*.png 和 candidate.png，确认条带改善且地物边界一致后执行 agent.py approve --out 成果目录 --year 2018。跳过无参考或引入虚假地物的候选。所有年份审完后，原命令追加 --patches 加批准命令打印的目录，集中执行一次。
5. 先读过程目录的 status.json 和验收结果.csv，确认 complete 为 true、各年 coverage 为 1，记录历史背景及空间补全数量。对最终图逐年执行 agent_review.py --out 成果目录 --year 2018 --decision pass --note "图审依据"。残留缺陷用 revise 并记录原因。
6. 全年图审通过后自动清理过程目录。向用户仅交接每年 YYYY.tif、YYYY_QA.tif 和 YYYY.png。需要复核时生产命令加 --keep-work，完成后运行 agent.py clean --out 成果目录。

独立模式使用 agent.py --mode standalone --shp 区域.shp --years 2000:2025 --out 成果目录，启用自动补绘追加 --edit-api。
