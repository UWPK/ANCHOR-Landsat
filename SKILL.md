---
name: anchor-landsat
description: ANCHOR Landsat 根据 SHP 和年份生产跨年六带反射率、真彩图和逐像元质量记录，支持 Codex、Pi 宿主图审和局部补绘。
---

# ANCHOR Landsat V1.1

从技能目录调用已有入口。使用现有 Conda 环境，本机优先 geepy12。全部年份一起传入。按任务替换路径，复用同一组生产参数。配置见 [README.md](README.md)。

用户只需给 SHP 和年份。宿主选择新的输出目录。默认让工程自动选月，读取 plan.json 核对全序列中心月日一致。用户指定成图季时传 --season，扩大辅助资料范围用 --support，示例见 README.md。返工沿用原日历，汇报中心日、成图季和辅助期。

**MODIS 坐标约束**：下载或复用前阅读 [MODIS 下载与坐标对齐](README.md#modis-下载与坐标对齐agent-必读)。原始 MOD09GA 为正弦投影。调用 seasonal_inputs.py 的 modis_refs，由 GEE 按主网格 CRS 和原点输出 480 m 缓存，再按块最近邻对齐至 30 m。禁止重贴 CRS 或重复投影。错位时按 README 核查缓存网格，失配则换新输出目录重新下载。

**生产与复核**：新任务使用独立输出目录。已有 V1.1 任务先用 next 检查进程，正在运行时禁止重复启动。下载阶段中断且尚未排景的任务可用 resume 继续，旧清单由代码重新核验。读取 next 的 cloud_qa、cloud_checked 和各缓存数。review/cloud_inventory.csv 包含云端跳过的景，排景使用 review/scenes.csv 的实际编号。边界差异由工程按像元修正。查看 review/boundary.json 与 cloud_inventory.csv 的 qa_tiles_checked，只有异常块需局部 QA 复核。按对齐后的结果决定取舍，即使只有一个有效边界像元也保留。禁止按总数误差或低覆盖率自行删景。MODIS 按原下载网格统计，按块对齐，超出缓存预算时由 WarpedVRT 读取。GPU 自动探测，主控无需安装或改写运行环境。

**跨年审查**：逐年核对中心月日和目标窗。单侧只能用六带完整的 MODIS 时间差分校正，缺证据时使用目标窗内其他候选或回退层。对照 QA 来源与支撑检查单侧、历史和空间补全区域，报告覆盖率与实测支撑。不得逐年改选月份或将远期单景直接作为年度结果。

## 宿主执行协议

1. 新任务先运行 agent.py check，再运行 agent.py start --shp 区域.shp --years 2000:2025 --out 成果目录。可用 --goal 记录用户额外图审要求。需要保留过程时加 --keep-work。已有 .成果目录.anchor.json 时直接执行第 2 步。
2. 在当前任务内反复运行 agent.py next --out 成果目录 --wait 45。工具超时应长于等待时间，短工具改用 --wait 15。每次按返回的 stage 行动。running 时静默继续 next，使用返回的进度字段，禁止重复扫描缓存或逐景播报。仅阶段变化、实质阻塞、用户询问时简短汇报。后台启动、等待超时、数值 complete、文件出现都属于中间进展。宿主有定时唤醒能力时可安排同一会话接续，避免重复启动。
3. review 时读取 prompt 和 pages 列出的全部图片，分批看完后再决策。使用返回的 run 与 year。通过时执行 agent.py decide --out 成果目录 --run 批次 --year 年份 --decision pass --note "具体图像依据"。逐年继续，直至 done。
4. 确认数值污染且能归因时执行 agent.py decide --out 成果目录 --run 批次 --year 年份 --decision revise --exclude 8 10 --note "景号与污染位置"。仅排除确证景。自动累积排景并启动新批次，回到第 2 步，复审全部年份。
5. 仅有展示缺陷时，按授权执行 agent.py propose --out 成果目录 --year 年份 --box 左列 上行 宽 高。使用原图零基坐标，单边最多 160。对照过程目录 review/年份 下的 base.png、mask.png、ref_* 和 candidate.png。核实无位移与新增地物后执行 agent.py approve --out 成果目录 --year 年份。多个框逐一审批，再执行 agent.py decide --out 成果目录 --run 批次 --year 年份 --decision revise --apply --note "修复位置与参考依据"。返回第 2 步。补绘只影响展示。先排景后补绘。
6. blocked 时检查返回的日志末尾，解决原因后运行 agent.py resume --out 成果目录 --wait 45，再按 stage 继续。遇到缺授权、无法归因或无可行修复时保留现场并报告具体阻塞。禁止以无依据的 pass 结束。仅 done 时交接每年 YYYY.tif、YYYY_QA.tif 和 YYYY.png。
7. 对话中断后，新宿主用相同输出目录从第 2 步继续。跨会话恢复依赖本机任务记录。若旧任务由直接 --mode host 启动，按原流程查看 review/图审记录.md，使用 agent_review.py 登记结论，沿用原命令返工。

独立模式使用 agent.py --mode standalone --shp 区域.shp --years 2000:2025 --out 成果目录，启用自动补绘追加 --edit-api。
