# ERP 采集操作

## 按部门测采集耗时

`scripts/benchmark_erp_department_capture.py` 参考四类导出工具，直接下载指定部门的候选名单与订单财务原件。只用于查看抓取结果和耗时，不生成定价快照、不写生产数据库、不上传价格、不发送钉钉消息。

现有四个部门的精确筛选名称为：`Tiktok一部`、`Tiktok五部`、`Tiktok十二部`、`Tiktok二十二部`。通过必填且可重复的 `--department` 指定，多个部门串行采集；名称不设白名单。默认每个部门抓四类全部订单，`--max-orders N` 只限制每类订单明细导出的数量，候选名单仍完整采集。

账号读取**本项目根目录** `.env` 的 `LR_ERP_USERNAME` / `LR_ERP_PASSWORD`，同名环境变量优先。不读取上级目录配置或压缩包的账号。平台、平台 ID、集团和请求间隔分别读取 `LR_ERP_CAPTURE_PLATFORM`、`LR_ERP_CAPTURE_PLATFORM_ID`、`LR_ERP_CAPTURE_BLOC`、`LR_ERP_CAPTURE_REQUEST_INTERVAL_SECONDS`，未配置时沿用项目默认值。无需开启真实提交、数据库或钉钉配置。

在 WSL 的项目根目录先小量试抓：

```bash
.venv/bin/python scripts/benchmark_erp_department_capture.py --department Tiktok一部 --max-orders 20
```

该部门四类全量（不加 `--max-orders`）：

```bash
.venv/bin/python scripts/benchmark_erp_department_capture.py --department Tiktok一部
```

四个部门串行全量：

```bash
.venv/bin/python scripts/benchmark_erp_department_capture.py \
  --department Tiktok一部 --department Tiktok五部 \
  --department Tiktok十二部 --department Tiktok二十二部
```

在 Windows 项目副本根目录，用该副本的虚拟环境：

```powershell
.\.venv\Scripts\python.exe scripts\benchmark_erp_department_capture.py --department Tiktok一部 --max-orders 20
```

其他参数：`--source loss_allocatable` 可只抓一类并可重复指定；`--batch-size` 默认 1000；`--request-interval` 覆盖配置中的请求最小间隔（通常为 16 秒）；`--output` 指定输出根目录。禁止发货固定每页 100 条。任务查询最多 225 次，按请求间隔执行，任务创建仅提交一次，失败或未知不自动重提。该脚本不借用生产进程的请求节流状态；手动运行时请留意是否已有生产采集在使用同一账号。

默认每轮输出到 `output/erp-department-<时间与随机编号>/`：

- `progress.log`：同时打印到终端的阶段、分页和批次进度，不输出凭据、令牌或下载地址。
- 根目录 `result.json`：整轮状态、起止时间、实际耗时、请求数、限流次数、各阶段耗时及跨部门/来源按文本订单号去重后的计数。
- 各部门/来源目录：`候选名单.json`、亏损来源的 `亏损池.xlsx`、`订单明细-001.xlsx` 等原始文件，以及该组的 `result.json` 检查点。包含本次任务名称，便于人工核对未知或等待失败的任务，不保存带权限下载地址。
- 每组报告记录候选数、选取并尝试导出的订单数、下载行数、下载唯一订单数、缺失及额外返回的订单号、部门不符/未知行数、文件大小、失败页和批次。失败或未返回数据不会补零。空名单是正常的零订单；后页失败保留前页名单，单批失败继续其他批次和来源。动态总数变化不作为失败。

`timing.http_seconds` 为 HTTP 请求耗时，`timing.throttle_seconds` 为请求间隔等待耗时。`timing.stages` 分别记录 `login`（登录）、`candidate_collection`（名单采集）、`export_submit`（导出提交）、`task_wait`（任务查询等待）、`download`（下载落盘）、`parse`（Excel 解析）。阶段耗时包含该阶段发生的请求及等待；名单采集也包含亏损池解析，因此这些字段**有重叠，不能相加当作整轮耗时**，整轮以 `elapsed_seconds` 为准。各组另有自己的计时差值。

完整采到所选数据且未发现缺行、部门归属等问题时退出码为 0，否则为 1 并保留结果。小量运行的 `complete` 仅表示选中样本完成，根报告 `sample_only=true`；这些下载结果不代表已具备提价资格。按 Ctrl+C 中断时保留已有原件和来源检查点，汇总会标记中断；检查点中 `running` 的批次可能已提交，重新启动脚本会创建新一轮，不会自动恢复旧任务。

原始 Excel、订单名单及报告均含真实业务数据，应仅本地留存，不提交 Git 或转发到公共位置。实际耗时需要手动运行观察；模拟单元测试不代表真实 ERP 采集验收。

## 独立桌面程序

用 `scripts/build_erp_desktop.py` 从批量采集源码生成独立脚本。运行仅依赖 httpx 和 openpyxl，不读取项目 `.env`；密码由操作者交互输入，仅留在进程内存。每轮输出独立目录，保存原始 XLSX 及 `result.json`；默认每类试抓 20 笔，用 `--all` 全量。

## 与人工导出核对

在 WSL 项目根目录执行 `.venv/bin/python scripts/run_erp_capture.py --salesperson 莫雯舒 --all`，可在当前 ERP 账号可见范围内导出该销售员四类来源的候选订单和财务明细。

采集器先在 `/Api/daysell/selectSellman` 按 `userName` 精确匹配唯一人员。亏损池传 `username=姓名`，核对原始名单的「销售员」列。禁止发货页的销售员下拉框用 `userID` 作选项值，订单列表请求传 `shopUsernameid=人员ID`，每页用返回行的 `shopUsername` 核对姓名。四类财务表都逐行核对「销售员」。名单销售员缺失或不符时，该来源停止导出。财务表归属不符时，保留原件并标记该批失败。

人工核对时选同一平台、集团、订单状态和销售员。亏损池的财务复核选「待处理」，日期和差额留空。禁止发货列表勾选「禁止发货」。

订单核对表以人工订单财务导出的列序为基准，新增财务列及亏损池独有字段追加，后者带“亏损池·”前缀。仅对已返回的财务行按订单号附加信息，缺列留证；原始 XLSX 保持原样。订单级财务完整不代表存在 SKU 明细亏损或完整在线定价证据。
