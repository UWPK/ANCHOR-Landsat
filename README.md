# ANCHOR Landsat V1.1

输入面 SHP 和年份，输出统一 30 m 网格上的年度反射率、真彩图和跨年变化。程序在全部处理结束后一次验收。每年区内六带完整率必须为 100%。

## 运行

解压后在本目录运行。使用 Python 3.12 Conda 环境。首次在线取数先完成 Earth Engine 认证并设置 EE_PROJECT。SHP 同目录保留 .dbf、.shx、.prj。

```powershell
$pythonExe = Join-Path $env:CONDA_PREFIX 'python.exe'
& $pythonExe -m pip install -r requirements.txt
$env:EE_PROJECT = '你的云项目ID'
& $pythonExe -c "import ee; ee.Authenticate()"
& $pythonExe agent.py start --shp 'D:/input/lake.shp' --years 2000:2025 --out 'D:/result/lake'
```

## 主控方式

- **host**（默认）由 Codex 或 Pi 阅读真彩证据页，调用现成命令完成返工。仅补绘需要 IMAGE 配置。
- **standalone** 在命令行独立执行，MAIN 负责图审，启用 --edit-api 时加配 IMAGE。

相同任务重复运行复用场景。变更研究区、季节或年份时指定新目录。--exclude 8 10 可按 review/scenes.csv 中的编号排景，--reject 8 mask.tif 仅排除该景同网格掩膜内的污染像元。

## 长任务与会话接续

宿主使用 start 一次启动独立生产进程，之后按 [SKILL.md](SKILL.md) 的执行协议持续调用 next。新会话提供同一输出目录即可接手。原有直接 --mode host 命令仍可用于前台手动生产。

```powershell
& $pythonExe agent.py next --out 'D:/result/lake' --wait 45
```

| stage | 下一步 |
|---|---|
| running | 静默继续 next，仅阶段变化或阻塞时汇报。cloud_checked 只统计含边界核验记录的清单，缓存数排除 .part.tif。每次最多等待 60 秒。 |
| review | 用 prompt 和 pages 看图，按当前批次执行 decide。pass 推进下一年，revise 携带 --exclude 或 --apply 自动重算，旧批次决策失效。 |
| blocked | 根据 log 查清原因，处理后用 resume 恢复，复用已缓存影像。 |
| done | 全年数值验收及图审完成，交付年度三文件。 |

固定审查规则与工作流构成长期知识。plan.json 保存日历与网格，输出目录同级的 .lake.anchor.json 保存任务参数、批次、排景与决策历史。每次图审只提取当前年度的统计、最近三条同年记录及证据页，并附跨年总览。可用 --goal 传入额外图审要求。独立模式的决策记录位于 review/actions.json。任务记录留在本机，完成后保留小型状态文件供查询。

后台进程独立于每次 next 调用。宿主若关闭整个进程树，下一次 next 可识别中断。修复后 resume 从已保存的输入重新生产。宿主图审需要活跃对话或宿主调度器唤醒。无宿主值守时可选 standalone 并配置 MAIN。生产阶段已生成的文件在图审通过前属于待审结果。

## 模型接入

将目录命名为 anchor-landsat 放入宿主的技能目录，或直接运行命令行。Codex 和 Pi 可共享 ~/.agents/skills/anchor-landsat。启用 API 时在运行环境中注入以下变量。

|角色|模型变量|密钥变量|地址变量|接口|
|---|---|---|---|---|
|视觉主控|SR_MAIN_MODEL|SR_MAIN_API_KEY|SR_MAIN_BASE_URL|POST /chat/completions|
|展示补绘|SR_IMAGE_MODEL|SR_IMAGE_API_KEY|SR_IMAGE_BASE_URL|POST /images/edits|

地址默认 https://api.openai.com/v1，兼容网关填到 /v1。两端独立配置，同一服务商可把同一个授权密钥注入两个变量。主控需要支持多图输入和 JSON 输出。生图端接收多张 PNG 和透明掩膜，返回 1024 方图的 b64_json。

```powershell
& $pythonExe agent.py --shp 'D:/input/lake.shp' --years 2012,2018 --out 'D:/result/review' --mode standalone --edit-api
```

独立模式发送全序列总览、逐景和分阶段真彩页。主控给出污染景号或补绘指令，程序核验景号、保留有效来源，最多执行四轮图审（含初审），每次重算后复审。--edit-api 允许发送局部底图、掩膜及多时相参考。补绘限于允许掩膜与细尺度参考覆盖的交集，主控复核候选图后写入展示层。单个缺陷框最大 160×160 个原始像元。调用失败时保留数值成果，接口状态见 review/actions.json。

## 宿主操作

在 PowerShell 7 中设置环境变量，在同一终端启动宿主。已启动的桌面客户端可在用户环境变量中设置后重启。模型 ID 使用服务商实际提供的名称。

```powershell
$env:SR_IMAGE_BASE_URL = 'https://api.openai.com/v1'
$env:SR_IMAGE_MODEL = '生图模型ID'
$env:SR_IMAGE_API_KEY = Read-Host '生图 Key' -MaskInput
& $pythonExe agent.py check
```

check 验证 GEE 连接及模型变量是否齐全。独立模式同理配置 SR_MAIN_BASE_URL、SR_MAIN_MODEL 和 SR_MAIN_API_KEY。宿主按 [SKILL.md](SKILL.md) 中的命令审图、生成候选和批准写回。

## 下载

GEE 项目依次读取 EE_PROJECT、GEE_PROJECT 和 V5.0 的默认项目。可用 GEE_WORKSTATION 指向 V5.0 目录，或在 agent.py 旁的 workstation.path 写一行目录路径。发布包省略本机路径与密钥。

Landsat 按原生 UInt16 DN 和三个 Byte 掩膜传输，本机执行 DN × 0.0000275 − 0.2，DN 0 保留为缺测。MODIS 按 Int16 传输，本机乘 0.0001。默认最多并发 3 景 Landsat、3 批 MODIS 或 2 批预览。ANCHOR_WORKERS 可向下限制网络并发。临时网络错误仅对失败任务低并发续传一次。

### MODIS 下载与坐标对齐（Agent 必读）

[MOD09GA V6.1 产品手册](https://lpdaac.usgs.gov/documents/925/MOD09_User_Guide_V61.pdf)所述原始陆地瓦片采用正弦投影（Sinusoidal）。反射率和 QC_500m 标称 500 m，state_1km 标称 1 km。原始瓦片、工程下载缓存和计算网格的空间定义不同。

1. **下载前**读取 plan.json 的 grid。SHP 转成 WGS84 几何用于定位。生产网格使用当地 UTM，极区使用 EPSG:3413 或 EPSG:3031。全序列沿用同一 CRS 和左上角像元外边界。禁止把经纬度当米或把原始正弦坐标直接标成 EPSG:4326。
2. **云端输出**交给 seasonal_inputs.py 的 modis_refs。GEE 应用质量掩膜后，computePixels 显式传入主网格 crsCode、affineTransform 和 dimensions。下载步长为 480 m（16 × 30 m），X 为 +480、Y 为 −480，旋转项为 0，原点与主网格一致。宽、高分别为主网格宽、高除以 16 后向上取整。480 m 是工程采样间距。
3. **本地读取**时，cache/MODIS_日期.tif 已经使用目标投影。标准缓存按块索引到 30 m 主网格，其余数据通过 WarpedVRT 最近邻对齐。保留 NoData，禁止再次指定正弦投影、直接拉伸数组或把上采样结果计为 Landsat 独立实测。
4. **复用或发现错位时**，对照 plan.json 核对缓存的 CRS、仿射变换、宽高和覆盖范围。右侧及下侧各允许向外多覆盖不足 480 m。对齐后逐项核对 30 m 主网格的 CRS、变换、宽高。缓存不符时使用新输出目录重新下载，跳过旧缓存复用。外部原始瓦片须保留真实源 CRS 和变换，缺失时先从产品元数据恢复，禁止猜测坐标系。

## 云端筛选与本地加速

1. GEE 先查完整辅助期目录。按下方边界规则对齐研究区，再对每景 Landsat 汇总共同观测、云和有效像元。review/cloud_inventory.csv 保留全部候选，qa_tiles_checked 记录该景单独复核的分块数。有效像元数大于零即保留该景和有观测的块。复核后有效像元为零才跳过整景。[GEE 区域归约](https://developers.google.com/earth-engine/guides/reducers_reduce_region)
2. 大图的 QA 真彩预览每批最多 8 景，GEE 输出长边 240 像元的 RGB，小图及缺失预览用本地降采样。正式计算保持 30 m。Landsat 请求块上限 1280 × 1280，六个 UInt16 和三个 Byte 共约 24.6 MB，低于 [computePixels 限额](https://developers.google.com/earth-engine/reference/rest/v1/projects.image/computePixels)。云端清单、缩略图和已完成的原景分别缓存。review/scenes.csv 只给进入生产的影像编号，排景以该表为准。
3. MODIS 只取入选 Landsat 配对日和目标窗内所需日期。在 480 m 网格统计有效面积，每格权重取其覆盖的区内 30 m 像元数。逐年缓存粗网格，预算为可用内存的 1/12 且至多 384 MiB。按块用整型行列索引取值，非标准网格或超预算部分走 WarpedVRT。二次质控、同日去重、传感器校准、逐窗口支撑、随机森林和最终验收使用本地主网格，保留逐景返工能力。
4. 本地清单采用 3 个读线程，随机森林默认 2 个工作线程，ANCHOR_RF_JOBS 可设 1 至 4。GPU 可用且显存余量至少 768 MiB 时，大块六带几何中位数可由 CuPy 执行，小块和无 GPU 环境走 NumPy。设置 ANCHOR_GPU=0 强制 CPU。Windows 机器可在独立 Conda 环境安装[匹配 CUDA 的 CuPy](https://docs.cupy.dev/en/latest/install.html)。本机另支持 Python 3.12 在 %LOCALAPPDATA%/ANCHOR-Landsat/cuda11-py312 下的独立运行库。发布包只含源码与工作流。[cuGeo Raster 安装说明](https://nvidia.github.io/cugeo/raster/how-to/install.html)以 Linux 为前提。

### 边界像元对齐

- 以 SHP 在本地 30 m 主网格的像元中心掩膜为准。每批新场景共用一次掩膜比对。按 1280 像元分块读取 GEE 单带研究区掩膜，对照本地掩膜逐像元查找遗漏和多计位置，覆盖孔洞、多面和跨块边缘。即使像元总数相等也执行位置核对。
- 按整型行列号在 GEE 补回遗漏像元并去掉多计像元。再读修正块验证。统计使用完整网格矩形及修正后的掩膜，避免原矢量边界二次裁切。review/boundary.json 记录本地像元数、补入数、移除数、提交修正数及需局部复核的块。
- 每批修正 4096 个位置，多批合成一张掩膜供全批影像复用。每个分块的区内像元数仅计算一次。超出单次请求预算（32 批）的块、修正复核不一致的块、云端缺组或分块像元数异常的块，单独读取 observed、cloud、valid 三个字节掩膜，按本地范围重算。其他块继续使用云端结果。云端请求失败时保留已完成记录，恢复后重试。
- 新任务使用新输出目录。V1.1 下载阶段中断且尚未排景的任务可沿用原目录 resume。已完成下载的原景可复用，旧版缺少边界核验记录的逐景统计会重新计算。已有排景或局部掩膜时先核对新清单的资产与景号对应关系。--reuse 只回放已有清单，无法补回旧清单之外的影像。

## 单侧时间校正与跨年使用

每年使用同一中心月日与目标窗。每个目标日先保护该日实测，双侧有值时按实际时间间隔插值。单侧观测借鉴 [Gao 等（2006）STARFM](https://modis.gsfc.nasa.gov/sci_team/pubs/abstract.php?id=02614) 的时间差分项，采用以下工程实现。

    目标日估计 = 锚点日 Landsat + 目标日 MODIS − 锚点日 MODIS

- 单侧取最近的可配对锚点，两个日期均须通过 MODIS 质量检查，六带共同有效且修正后在工程反射率范围内。无配对时该像元当日放弃单侧估计。训练和预测使用相同限制。实际 L7 扫描缺口修补仍作为估计锚点。
- 先在目标窗内对有支撑的逐日结果按距中心日权重取几何中位数。整窗无细尺度候选时，依次使用目标窗 MODIS 加权几何中位数、其他任务年份同一目标窗的历史中位数、区内空间补全。若整区无供体，先查任务年份之外的同窗数据。历史背景仅取目标窗，禁止把整季中位数当作同期背景。
- QA 第 1 带记录来源，第 2 带记录观测支撑，第 3 带为窗内实测天数，第 6 带为实测权重（除以 10000）。第 3 类当年估计包含粗分辨率回退。历史或空间补全像元用于连续展示，跨年变化统计应区分这些来源。统一目标日可以约束日期漂移，无法消除混合像元、突发地表变化和观测稀疏的影响。

## 缺陷区域参考影像

只在发起补绘时取数。缺陷框与可编辑掩膜相交后，按有效位置外扩 16 像元并截到产品边界。三个来源并行请求，按同一裁片网格对齐。每个宿主提案只处理一个框，多个框按顺序批准后集中写回。独立模式在一轮内每年处理一个框。

- Sentinel-2 自 2017 年起查询中心日前后各 20 天，按最近清晰像元组成真彩。优先 S2_SR_HARMONIZED，空集合时使用 S2_HARMONIZED 和 QA60。后者是顶层大气反射率。
- Esri World Imagery Wayback 使用最近发布版本的 15 级瓦片，内存拼接。published 是发布日期，capture_sample 是中心点拍摄日期抽样（Unix 毫秒）。来源为 Esri 及元数据标注的供应商。
- Google Earth 历史影像查询 15 级可用日期，选择最接近目标日的档期，按确切日期获取临时小图。新机器解压 [GEHistoricalImagery](https://github.com/Mbucari/GEHistoricalImagery/releases) 后将 ANCHOR_GE_EXE 指向可执行文件，或加入 PATH。本机客户端在 runtime/GE/gdal 下。

Landsat 和同期 Sentinel-2 决定补绘可用位置，MODIS 辅助色调。底图仅辅助稳定结构。获取失败时继续使用其余来源，详情见过程目录 review/年份/packet.json。生图只影响 PNG 和 QA 中的展示标记。

## 生产与验收

1. 合并研究区面，按 30 m 像元中心定义区内范围。在线生产按下方规则为整个研究区确定一套日历，每年共用成图季中点和前后各 20 天的目标窗，短季裁到季内。
2. 获取 Landsat 5、7、8、9 Collection 2 Level-2，结合云影缓冲和时间序列筛查。原生反射率按 L5→L7、L7→L8/9 分段检查，独立验证通过才转换。结果见 sensor_links.json 和 scale.json。
3. 同日去重，L7 扫描缺口先用同年邻期和邻域实测补估。以时序估计和 MODIS 为基础，用窗口外合格样本训练随机森林校正残差。保留目标日实测，按距中心日的权重取六带几何中位数。
4. 目标窗无有效细尺度候选时按下方顺序回退。整年无可用供体时按年份距离查找其他年份同一目标窗。最后从研究区内最近的完整像元复制整组六带。全部资料均无有效供体时返回输入错误。
5. 图审及返工结束后，Python 逐块复读最终 SR 和 QA，检查坐标系、网格、波段顺序、区外 NoData、区内六带有限值和来源码。验收失败返回非零退出码。

## 交付与清理

--out 指向最终交付目录。每年仅交付三个文件。

|文件|用途|
|---|---|
|2018.tif|六带 Float32 反射率，Blue、Green、Red、NIR、SWIR1、SWIR2|
|2018_QA.tif|唯一质量图。第 1 带按 1 至 6 表示全实测、混合、当年估计、历史背景、缺失、空间补全。第 2 至 12 带保留观测、时差、权重、尺度和误差标记。第 13 带 preview_edit 标记展示补绘位置。references 标签记录已用补绘参考|
|2018.png|真彩预览，长边最多 2048 像素|

例如 --out D:/result/lake，过程目录为 D:/result/.lake.anchor。逐年导出后回收临时内存。托管宿主和独立模式逐年全部 pass 后自动清理。失败或待审任务保留复算资料。--keep-work 可保留全套过程数据用于复查或 --reuse。清理完成后重新生产需使用新输出目录。

```powershell
& $pythonExe agent.py clean --out 'D:/result/lake'
```

## 自动选月与跨年比较

用户提供 SHP 和年份，宿主指定输出目录。在线首次运行只查询一次固定生态分区，所有年份共用，包括 2000 年以前的任务。合并面内采用同一日历，大范围跨气候区时代表主导分区。

| 时间范围 | 用途 |
|---|---|
| 成图季 | 固定平年中点为中心日。跨年季按结束年命名，例如 2018 年的 12—3 月从 2017 年 12 月开始。 |
| 目标窗 | 中心日 ±20 天，最终六带合成只汇总窗内逐日估计与实测。跳过 2 月 29 日，闰年保持相同月日。 |
| 辅助期 | 一次检索全部 Landsat 候选，配对 MODIS。按目标窗、前后一个日历月、成图季和辅助期累计统计支撑。季内邻期可插值、修补条带，季外合格景可参与残差训练和传感器校准。季外像元不计入成图季实测和同期历史背景。 |

按需在原命令追加 `--season 06-01 09-30 --support 04-01 10-31`，表示每年围绕 8 月 1 日成图，4—10 月提供辅助样本。只指定 `--season` 时两期相同。只指定 `--support` 时自动定成图季。辅助期须完整包含成图季，全年写 `01-01 12-31`，跨年季的全年从该季起点滚动一年。两个参数均省略时自动选月。离线本地输入缺少气候记录时沿用半球默认季节。

### 选月依据与工程参数

使用 [RESOLVE 2017 生态分区](https://developers.google.com/earth-engine/datasets/catalog/RESOLVE_ECOREGIONS_2017) 近似表示气候与植被条件，分区依据见 [Dinerstein 等（2017）](https://doi.org/10.1093/biosci/bix014)。按像元面积汇总研究区内各 BIOME_NUM，以主导类型查表。默认约 500 m，大区自动降低采样分辨率。纬度取面内代表点。仅在无分区覆盖时用纬度兜底。以下月份、纬度边界和窗口宽度为工程约定。

| 判定顺序（取首个匹配项） | 北半球成图季 | 北半球辅助期 |
|---|---|---|
| 寒带、山地草灌、苔原（6、10、11）或绝对纬度 ≥60° | 7—8 月 | 6—9 月 |
| 地中海型（12） | 3—5 月 | 2—6 月 |
| 荒漠与旱生灌丛（13） | 6—9 月 | 4—10 月 |
| 绝对纬度 <23.5° | 全年 | 全年 |
| 热带及亚热带森林、草原或红树林（1、2、3、7、14），或绝对纬度 <35° | 5—10 月 | 全年 |
| 其余温带 | 6—9 月 | 5—10 月 |

南半球整表平移六个月。热带全年成图季仍以固定中点附近 41 天合成。对季风、双季作物或特定水文期有明确要求时，可一次指定整条序列的成图季。

过程目录 plan.json 保存自动选月证据和逐年日期，返工与复用沿用原日历。最终反射率 TIF 标签 center_date、window、season、support 保留日期。改变日历时使用新输出目录并统一重算待比较年份。相同日期约束减少季节漂移，跨年分析结合 QA 中的实测权重、估计来源和辐射尺度分量判断。

## 封装依据

[Earth-Agent](https://github.com/opendatalab/Earth-Agent) 将 RGB 和多光谱分析封装为工具。[Earth-Agent-Pro](https://arxiv.org/abs/2609.12533) 用专家技能限定工具执行。[gee-agent-skill](https://github.com/Fwrog/gee-agent-skill) 展示了技能目录、Python CLI 和可追溯记录的组合。本项目将数值计算和准入规则固定在 Python 中，模型负责图审决策与展示补绘。
