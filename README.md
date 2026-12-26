# ANCHOR Landsat V1.0

输入面 SHP 和年份，输出统一 30 m 网格上的年度反射率、真彩图和跨年变化。程序在全部处理结束后一次验收。每年区内六带完整率必须为 100%。

## 运行

解压后在本目录运行。使用 Python 3.12 Conda 环境。首次在线取数先完成 Earth Engine 认证并设置 EE_PROJECT。SHP 同目录保留 .dbf、.shx、.prj。

```powershell
$pythonExe = Join-Path $env:CONDA_PREFIX 'python.exe'
& $pythonExe -m pip install -r requirements.txt
$env:EE_PROJECT = '你的云项目ID'
& $pythonExe -c "import ee; ee.Authenticate()"
& $pythonExe agent.py --mode host --shp 'D:/input/lake.shp' --years 2000:2025 --out 'D:/result/lake'
```

## 主控方式

- **host**（默认）由 Codex 或 Pi 阅读真彩证据页，调用现成命令完成返工。仅补绘需要 IMAGE 配置。
- **standalone** 在命令行独立执行，MAIN 负责图审，启用 --edit-api 时加配 IMAGE。

相同任务重复运行复用场景。变更研究区、季节或年份时指定新目录。--exclude 8 10 可按 review/scenes.csv 中的编号排景，--reject 8 mask.tif 仅排除该景同网格掩膜内的污染像元。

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

独立模式发送全序列总览、逐景和分阶段真彩页。主控给出污染景号或补绘指令，程序核验景号、保留有效来源，集中返工一次并复审。--edit-api 允许发送局部底图、掩膜及多时相参考。补绘限于允许掩膜与细尺度参考覆盖的交集，主控复核候选图后写入展示层。单个缺陷框最大 160×160 个原始像元。调用失败时保留数值成果，接口状态见 review/actions.json。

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

Landsat 按原生 UInt16 DN 和三个 Byte 掩膜传输，本机执行 DN × 0.0000275 − 0.2，DN 0 保留为缺测。MODIS 按 Int16 传输，本机乘 0.0001。默认最多并发 6 景 Landsat 或 3 批 MODIS，ANCHOR_WORKERS 可设 1 至 8。临时网络错误仅对失败任务低并发续传一次。

## 缺陷区域参考影像

只在发起补绘时取数。缺陷框与可编辑掩膜相交后，按有效位置外扩 16 像元并截到产品边界。三个来源并行请求，按同一裁片网格对齐。每个宿主提案只处理一个框，多个框按顺序批准后集中写回。独立模式在一轮内每年处理一个框。

- Sentinel-2 自 2017 年起查询中心日前后各 20 天，按最近清晰像元组成真彩。优先 S2_SR_HARMONIZED，空集合时使用 S2_HARMONIZED 和 QA60。后者是顶层大气反射率。
- Esri World Imagery Wayback 使用最近发布版本的 15 级瓦片，内存拼接。published 是发布日期，capture_sample 是中心点拍摄日期抽样（Unix 毫秒）。来源为 Esri 及元数据标注的供应商。
- Google Earth 历史影像查询 15 级可用日期，选择最接近目标日的档期，按确切日期获取临时小图。新机器解压 [GEHistoricalImagery](https://github.com/Mbucari/GEHistoricalImagery/releases) 后将 ANCHOR_GE_EXE 指向可执行文件，或加入 PATH。本机客户端在 runtime/GE/gdal 下。

Landsat 和同期 Sentinel-2 决定补绘可用位置，MODIS 辅助色调。底图仅辅助稳定结构。获取失败时继续使用其余来源，详情见过程目录 review/年份/packet.json。生图只影响 PNG 和 QA 中的展示标记。

## 生产与验收

1. 合并研究区面，按 30 m 像元中心定义区内范围。北半球默认 6—9 月，南半球默认上年 12 月至当年 3 月。全期共用季节中点及前后各 20 天的目标窗。
2. 获取 Landsat 5、7、8、9 Collection 2 Level-2，结合云影缓冲和时间序列筛查。原生反射率按 L5→L7、L7→L8/9 分段检查，独立验证通过才转换。结果见 sensor_links.json 和 scale.json。
3. 同日去重，L7 扫描缺口先用同年邻期和邻域实测补估。以时序估计和 MODIS 为基础，用窗口外合格样本训练随机森林校正残差。保留目标日实测，按距中心日的权重取六带几何中位数。
4. 空洞使用其他年份同期背景，局部缺测扩大到该年生长季。整组缺少有效细尺度观测时按年份距离搜索相邻季节。最后从研究区内最近的完整像元复制整组六带。全部资料均无有效供体时返回输入错误。
5. 图审及返工结束后，Python 逐块复读最终 SR 和 QA，检查坐标系、网格、波段顺序、区外 NoData、区内六带有限值和来源码。验收失败返回非零退出码。

## 交付与清理

--out 指向最终交付目录。每年仅交付三个文件。

|文件|用途|
|---|---|
|2018.tif|六带 Float32 反射率，Blue、Green、Red、NIR、SWIR1、SWIR2|
|2018_QA.tif|唯一质量图。第 1 带按 1 至 6 表示全实测、混合、当年估计、历史背景、缺失、空间补全。第 2 至 12 带保留观测、时差、权重、尺度和误差标记。第 13 带 preview_edit 标记展示补绘位置。references 标签记录已用补绘参考|
|2018.png|真彩预览，长边最多 2048 像素|

例如 --out D:/result/lake，过程目录为 D:/result/.lake.anchor。逐年导出后回收临时内存。宿主图审全部 pass 或 limited、独立模式全部 pass 时自动清理。失败或待审任务保留复算资料。--keep-work 可保留全套过程数据用于复查或 --reuse。清理完成后重新生产需使用新输出目录。

```powershell
& $pythonExe agent.py clean --out 'D:/result/lake'
```

## 封装依据

[Earth-Agent](https://github.com/opendatalab/Earth-Agent) 将 RGB 和多光谱分析封装为工具。[Earth-Agent-Pro](https://arxiv.org/abs/2609.12533) 用专家技能限定工具执行。[gee-agent-skill](https://github.com/Fwrog/gee-agent-skill) 展示了技能目录、Python CLI 和可追溯记录的组合。本项目将数值计算和准入规则固定在 Python 中，模型负责图审决策与展示补绘。
