# atlabel — 装甲板 Agent 自动标注服务（armor-ulm 18 列约定）

atlabel 把原始图片制作为可训练的装甲板标注数据集：单进程 FastAPI 守护进程持有 SQLite（WAL）与本地文件；视觉 LLM agent 通过 MCP server 的固定 12 个工具（8 个单张 + 4 个批量）看图、预览、提交；人工在只读网页上判断“可用/不可用”，被驳回的图片回到 agent 二次审查；最后导出 armor-ulm 可直接加载的数据集。

## 边界

- 格式的唯一依据：https://github.com/zz17360039377-sys/armor-ulm 提交 9559111f36d01702ded3ec411cad31536109b5b3（data.yaml 与 18 列标签约定）。工作区旧标签全部忽略，两个 ZIP 只当作图片来源。
- 服务端不运行任何模型（不加载检测模型、不调用 LLM），不训练；不改原图（仅 EXIF 转正与必要的格式转换，正向 RGB JPEG 原样保存字节）；不读旧标签。
- 服务端拒绝越界标注：未看完必看分块、小目标未放大、未预览或预览后改动对象、几何非法、对非 IMAGE_UNUSABLE 驳回的条目丢弃等都会被拒绝。
- 角点夹紧规则：出画或不可定位的角点由 agent 夹紧到 [0,1] 图像边界并记 v=0 后再提交；服务端不会自动夹紧，越界坐标会被拒绝（OBJECT_INVALID 等字段/几何校验错误，仅容忍约 1e-6 的数值误差）。
- agent 侧只有 12 个标注工具（8 个单张工具 + get_annotation_batch / view_regions_batch / preview_batch / submit_batch），没有导出、删除、接受、审核工具；导出与人工审核只能由人通过网页或 CLI 操作。
- 18 列标签（空格分隔，无表头）：颜色id 车辆id cx cy w h lt_x lt_y v lb_x lb_y v rb_x rb_y v rt_x rt_y v。颜色 id：0 红 / 1 蓝 / 2 灰；车辆 id：0 哨兵 / 1 一号 / 2 二号 / 3 三号 / 4 四号 / 5 前哨站 / 6 基地；角点顺序 lt→lb→rb→rt；v∈{0,1,2}；浮点 6 位小数；框由服务端取四角 AABB。
- 对象与四点语义：一个对象 = 同一块装甲板的中央面板（1–4 号看数字，0/5/6 按结构、尺寸、安装位置）+ 左右成对灯条；四个点是左/右灯条的上/下短边中点（lt=左灯条上短边中点，lb=左灯条下，rb=右灯条下，rt=右灯条上），lt–rt、lb–rb 是横向长边，lt–lb、rt–rb 是竖向短边。不要把不同装甲板的灯条连成一个对象。

## 环境

- Windows 10/11 + PowerShell 5.1；Python 3.12（pyproject 要求 ≥3.11）。
- 以下命令都在仓库根（MCP 目录）执行，使用 .\.venv\Scripts\python.exe。安装后也可使用 atlabel 与 atlabel-mcp 两个入口命令（与 python -m atlabel.cli、python -m atlabel.mcp_server 等价）。

## 安装

    cd E:\数据集标注\MCP
    python -m venv .venv
    # 若本机 python 指向 MSYS2（例如本工作区），请改用 py -3.12 -m venv .venv 并确认 .\.venv\Scripts\python.exe 存在
    .\.venv\Scripts\python.exe -m pip install --upgrade pip
    .\.venv\Scripts\python.exe -m pip install -e ".[dev]"

    # 可选：只跑浏览器 E2E 时才需要下载 Chromium
    .\.venv\Scripts\python.exe -m playwright install chromium

## 快速开始

1. 新建项目并摄入图片（输入可以是图片目录或 .zip；按规范图内容哈希去重，重复图记录为来源别名）：

       .\.venv\Scripts\python.exe -m atlabel.cli init E:\标注项目 E:\数据集标注\数据集\YOLO格式数据集.zip E:\数据集标注\数据集\四点格式数据集.zip --name armor-batch

2. 查看队列与配置：

       .\.venv\Scripts\python.exe -m atlabel.cli status E:\标注项目
       .\.venv\Scripts\python.exe -m atlabel.cli stats E:\标注项目

3. 启动守护进程（REST + MCP /mcp + 只读复核网页，默认只绑定 127.0.0.1:8765）：

       .\.venv\Scripts\python.exe -m atlabel.cli serve E:\标注项目 --host 127.0.0.1 --port 8765

4. 人工在浏览器打开 http://127.0.0.1:8765/ 复核“待复核”条目（见“复核网页”）。

5. 让视觉 LLM agent 通过 MCP 接入：Streamable HTTP 地址 http://127.0.0.1:8765/mcp（推荐），或 stdio 薄桥 atlabel-mcp。agent 运行规范见 harness/playbook.md。

6. 人工接受足够条目后导出并校验：

       .\.venv\Scripts\python.exe -m atlabel.cli export E:\标注项目
       .\.venv\Scripts\python.exe -m atlabel.cli validate-export E:\标注项目\exports\<export_id>

## 目录与数据位置

    <project_dir>/
      project.yaml               项目配置（校验后写入；contract_version 与 guideline_version 固化）
      guideline.md               当前标注规范全文（版本化）
      store/
        app.db                   SQLite（WAL）单写者状态：items、item_sources、revisions、claims、views、previews、reviews、submissions、events、exports
        images/<item_id>.jpg     规范图（正向 RGB JPEG 原样字节，或 EXIF 转正/格式转换后的 JPEG；写入后不改）
        cache/                   预留缓存目录（当前未启用预览缓存，可删）
      exports/<export_id>/       不可变导出，已存在的 export_id 不会被覆盖

导出目录（armor-ulm 约定）：

    data.yaml
    images/train/at_<item_id>.jpg
    labels/train/at_<item_id>.txt
    images/val/at_<item_id>.jpg
    labels/val/at_<item_id>.txt
    manifest.json

- data.yaml 必含 nc_vehicle: 7、nc_color: 3、nc: 21、kpt_shape: [4, 3]、flip_idx: [1, 0, 3, 2]、7 项 vehicle_names、颜色外层/车辆内层 21 项 names。
- manifest.json 记录：上游仓库与提交、切分策略与泄漏风险、计数与类别分布、分辨率与长宽比直方图、逐文件 sha256、逐条修订与审核元数据、数据库快照与统计。

## CLI

| 命令 | 说明 |
| init <project_dir> <inputs...> [--name NAME] [配置项] | 新建项目并摄入图片（目录或 .zip） |
| ingest <project_dir> <inputs...> | 向已有项目追加摄入 |
| serve <project_dir> [--host 127.0.0.1] [--port 8765] | 启动单写者守护进程（REST、/mcp、只读网页） |
| status <project_dir> | 队列各状态计数、活跃/过期租约、冻结参数 |
| stats <project_dir> | 审核、返工、分布统计 |
| config show <project_dir> | 查看配置 |
| config set <project_dir> [--scan-mode auto\|fine] [--val-ratio R] [--rework-limit N] [--lease-seconds S] [--group-range NAME:START-END ...] | 修改配置并写回 project.yaml，同时按新配置重新渲染 guideline.md 并更新数据库中的规范文本；--group-range 可重复，会整体替换 split.group_ranges |
| split suggest <inputs...> | 只输出压缩包 readme 中的候选编号分段，不自动生效 |
| export <project_dir> [--include-empty] [--export-id ID] | 导出人工已接受且非空（除非 --include-empty）的条目；导出前自动独立校验 |
| validate-export <export_dir> [--allow-empty] | 独立重读校验导出目录（不复用契约的格式化/解析/几何函数）；不通过退出码为 1 |

默认参数（可在 project.yaml 调整）：view_default_max_side=1280、view_max_side=1600、view_min_side=256、lease_seconds=1800、max_tiles=48、val_ratio=0.1、rework_limit=2、small_object_px=48、small_object_min_view_px=160、small_object_margin=0.15；角点校验 corner_order_min_vector_px=4.0、corner_order_axis_min_cos=0.7、edge_pairing_suspect_ratio=0.75；扫描返回长边上限 standard=800、highres=1024、highres_4k=1280、ultra=1280、fine=1600。view_image 省略 max_side 时取 min(view_default_max_side, 请求区域原生长边) 不做无信息上采样；preview 输出长边封顶为 min(view_default_max_side, 原图长边) 且支持 include_image=false。清晰度覆盖阈值：全图 = min(原图长边, view_default_max_side)，分块 = min(preset.return_long_side, 该分块原生长边)；低清视图保留审计但不计入覆盖，并在 coverage/evidence 的 low_resolution_views 返回 retry_max_side。

`config set` / `save_config` 会按当前生效配置重新渲染 `guideline.md` 并同步更新数据库中存储的规范文本，因此标注规范（视图上限、放大阈值、返工轮数等）始终与配置一致。`contract_version` 与 `guideline_version` 固化到代码常量，不能通过配置修改；手工改 `project.yaml` 中的版本会被 `CONFIG_INVALID` 拒绝。

## MCP 接入

服务端固定暴露 12 个工具：单张工具 project_status、claim_items、get_item、scan_plan、view_image、preview_annotation、submit_annotation、confirm_discard，以及批量工具 get_annotation_batch、view_regions_batch、preview_batch、submit_batch；3 个资源：atlabel://guideline、atlabel://schema、atlabel://project；2 个提示：annotate-next、reannotate-rejected。业务错误以文本 JSON 返回（ok:false，error.code/message/fix/details），不是 MCP 协议错误。批量上限：单次认领 1–4 条、max_images 默认 16（上限 64）、max_bytes 默认 6,000,000（上限 64,000,000）、view_regions_batch 1–12 项、preview_batch/submit_batch 1–8 项；同一次 get_annotation_batch 认领的整组条目应合并为一次 preview_batch 与一次 submit_batch（不要逐项调用，规范/提示词/playbook 已同步）。逐项隔离失败，未返回的 pending/超预算图片不记录覆盖。HTTP REST 对应 /api/batches/claim、/api/batches/views、/api/batches/previews、/api/batches/submits。

方式 A：Streamable HTTP（守护进程内置，推荐）

    URL: http://127.0.0.1:8765/mcp

方式 B：stdio 薄桥（只做 HTTP 转发，不承载业务逻辑，不自动拉起守护进程）

    command: atlabel-mcp    （等价：.\.venv\Scripts\python.exe -m atlabel.mcp_server）
    env:
      ATLABEL_URL=http://127.0.0.1:8765
      ATLABEL_ACTOR=vision-agent
      ATLABEL_MODEL=<视觉模型名>
      ATLABEL_RUN_ID=<本次运行编号>

MCP 客户端配置示例（stdio）：

    {
      "mcpServers": {
        "atlabel": {
          "command": "atlabel-mcp",
          "env": {
            "ATLABEL_URL": "http://127.0.0.1:8765",
            "ATLABEL_ACTOR": "vision-agent",
            "ATLABEL_MODEL": "your-vision-model",
            "ATLABEL_RUN_ID": "run-01"
          }
        }
      }
    }

agent 的完整操作规范、二次审查流程与错误恢复见 harness/playbook.md。

## 复核网页

浏览器打开 http://127.0.0.1:8765/ ：

- 左栏：8 个状态页签（默认“待复核”）+ 轮次/来源/分辨率标记/有告警/空目标筛选 + 条目列表；二次审查条目排在前面并带徽标。
- 中栏：原图 + 只读 SVG 叠加（bbox、四角点、LT/LB/RB/RT 标记、颜色·车型文字）；可切到原图对照；适配 / 1:1 缩放；点击图片切换缩放。叠加层不拦截点击，没有拖拽控制点或编辑控件。
- 右栏：修订号、状态、来源、对象列表、告警、agent 备注、上次人工驳回、修订历史与审核历史。
- 只有“待复核”条目显示“可用 / 不可用”操作；其他状态隐藏操作并显示只读说明。
- 鼠标驳回分三步：点“不可用”→ 在原因面板选一项原因（IMAGE_UNUSABLE 可再选细化项）并可填写备注 → 点“提交不可用”确认；选择原因不会自动提交，避免误触驳回。
- 键盘：A 接受；R 打开不可用原因面板；输入框内不触发快捷键；面板打开时 1–7 选择原因；Esc 关闭；备注可选（最多 1000 字）。
- 7 类驳回原因：MISSED_OBJECT（漏标）、EXTRA_OBJECT（多标/误标）、BOX_CORNER_ERROR（角点/框不准）、COLOR_ERROR（颜色错误）、VEHICLE_ERROR（车型错误）、IMAGE_UNUSABLE（图片不可用）、OTHER（其他）；只有 IMAGE_UNUSABLE 可再选细化项 BLURRY / DUPLICATE / NO_ARMOR / NOT_TARGET。
- “可用”表示图片与当前叠加标注都合格；被驳回进入 rework（驳回次数超过 rework_limit 后进入 parked）；零目标图默认不导出。
- 审核者姓名保存在浏览器 localStorage；提交带 expected_revision，条目已被他人处理时提示冲突并刷新。

## 数据格式与切分

- 标签行 18 列空格分隔、无表头：颜色id 车辆id cx cy w h lt_x lt_y v lb_x lb_y v rb_x rb_y v rt_x rt_y v；cx/cy/w/h 与角点坐标为整图归一化 [0,1] 的 6 位小数；v∈{0,1,2}。
- 每个对象一行；没有对象的条目在默认导出中不出现（--include-empty 才会写入空标签文件）。
- 切分：优先按 project.yaml 的 split.group_ranges（来自压缩包 readme 编号分段，经人工确认后通过 atlabel init --group-range 或 config set --group-range 配置）分组；分组规则只影响之后摄入的新条目，已摄入条目保持入队时的切分依据，不会因事后修改配置而重算。未配置或未匹配的条目回退按 item_id（规范图 SHA-256 前 16 位）哈希并标记 leakage_risk=true。manifest.json 的 split_policy 写明依据与提示。编号分段不等于逐帧视频分组，仍需抽查近帧泄漏。
- 导出要求 train 与 val 都非空；先在临时目录完成独立校验（validate_export），通过后才改名为正式 export_id 目录。

## 测试

    # 全量（含 Playwright E2E；未安装 Chromium 时浏览器用例自动跳过）
    .\.venv\Scripts\python.exe -m pytest -q

    # 不含浏览器 E2E
    .\.venv\Scripts\python.exe -m pytest -m "not e2e" -q

    # 只跑浏览器 E2E（需先 playwright install chromium）
    .\.venv\Scripts\python.exe -m pytest -m e2e -q

    # 端到端验收（20 张多分辨率图：MCP 标注 -> 人工接受 -> 导出 -> 独立校验）
    .\.venv\Scripts\python.exe -m pytest tests/test_end_to_end.py -q

    # 固定基准集协议对比脚本（single vs batch；batch 协议按整组合并 view/preview/submit）
    .\.venv\Scripts\python.exe scripts\benchmark_baseline.py --help

    # 真实视觉模型 Token 基准（20 张固定清单；单张 vs 批量；凭据运行时读取，不写日志/文件）
    .\.venv\Scripts\python.exe scripts\benchmark_baseline.py freeze --project E:\标注项目 `
        --manifest test-artifacts\model_bench_20\manifest.json --limit 20 --seed atlabel-benchmark-v1
    .\.venv\Scripts\python.exe scripts\benchmark_model.py prepare --source-project E:\标注项目 `
        --manifest test-artifacts\model_bench_20\manifest.json --work-dir test-artifacts\model_bench_20\work
    .\.venv\Scripts\python.exe scripts\benchmark_model.py run `
        --project test-artifacts\model_bench_20\work\single_project `
        --manifest test-artifacts\model_bench_20\manifest.json `
        --run-dir test-artifacts\model_bench_20\runs\single --protocol single --run-id bench20-single
    .\.venv\Scripts\python.exe scripts\benchmark_model.py run `
        --project test-artifacts\model_bench_20\work\batch_project `
        --manifest test-artifacts\model_bench_20\manifest.json `
        --run-dir test-artifacts\model_bench_20\runs\batch --protocol batch --batch-size 4 --run-id bench20-batch
    .\.venv\Scripts\python.exe scripts\benchmark_model.py compare `
        --single test-artifacts\model_bench_20\runs\single --batch test-artifacts\model_bench_20\runs\batch

说明：benchmark_model 用 MCP 工具循环驱动真实 OpenAI-compatible 视觉模型（默认读取本机 MCode config 的 custom_provider.commandcode，可用 --provider/--model/--mcode-config 覆盖）；每条都提交 objects=[]，只量化协议流程（claim/看图/预览/提交）与工具/图片 Token 开销，不代表标注质量。Token 取自 API usage（缺失记 null），费用未提供单价时记 null；输出 model_calls.jsonl、tools.jsonl、conversations.jsonl、items.jsonl、run.json、summary.json，compare 生成 comparison.json。脚本会校验运行后全部条目为 pending_review 且无活跃 claim。

## 上游兼容性验证（可选，由人工在 armor-ulm 环境执行）

    git clone https://github.com/zz17360039377-sys/armor-ulm upstream/armor-ulm
    git -C upstream/armor-ulm checkout 9559111f36d01702ded3ec411cad31536109b5b3

    # 在已装好 torch/cv2 等依赖的 armor-ulm Python 环境中运行（脚本只从外部检出导入 verify_image_label_dual，不复制其源码）：
    <armor-ulm 环境 python> E:\数据集标注\MCP\scripts\upstream_compat.py --armor-ulm upstream\armor-ulm --dataset E:\标注项目\exports\<export_id>

退出码 0=通过，1=校验失败，2=参数/环境/提交不匹配。

## 安全与常见问题

- 默认只监听 127.0.0.1，没有登录鉴权；不要把 serve 暴露到公网或不可信网络。确需远程访问时用 SSH 端口转发或受控反向代理。
- 守护进程不可达：MCP 工具返回 INTERNAL 并提示先运行 atlabel serve；stdio 桥不会自动拉起守护进程。
- 导出失败 EXPORT_INVALID：常见原因是 train/val 有一侧为空、没有已接受条目或导出校验失败；按 details 修复后换新的 export_id 重新导出（旧导出不可变）。
- 旧标签与旧版数据集不作为输入；两个 ZIP 只作为图片来源。需要分组切分时先 split suggest 看候选，确认后在首次摄入前配置（atlabel init --group-range NAME:START-END ...）再摄入；已摄入条目不会因事后修改 split.group_ranges 而重算，新规则只作用于后续摄入的新条目。
- 浏览器 E2E 未安装 Chromium 时会跳过并给出原因，不影响其余测试。
