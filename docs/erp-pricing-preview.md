# ERP 文件对账

## 手动只算价

在 WSL 项目根目录运行 `PYTHONPATH=backend .venv/bin/python -m app.erp_workflow`。无需启动网页或 worker。未指定采集号时会使用本项目配置的账号读取真实来源，按部门依次处理。本入口在本进程内关闭价格提交，不改全局开关，也不暂停其他已运行的任务。算完即退出，不创建提交任务，留存的价格不会自动补交。
该命令一次调用完成四类候选抓取、原件归档、清洗入库、统一规则筛选和计算、待提价数据归档。
它只使用现有 Python 适配器和规则引擎，没有大模型调用，也不上传价格。

终端结束时会打印算价通过的条数、总报告以及各批待提交清单的路径。四部门运行的总报告 `result.json` 按部门列出状态；完整空名单、限流或失败的部门可能只有状态，没有清单。生成算价报告的批次在各自的 `runtime_dir/erp-workflows/<运行号>/` 下保存：

- `pending-prices.json`：仅包含算价通过的目标及其原始明细、公式和价格证据。
- `unresolved.json`：保存准备缺项、全局问题和全部未就绪判定（包括正常的不调价）。
- `result.json`：绑定采集号、报告号及报告 SHA256，记录统计和运行结论。

退出码 `0` 表示本次数据评估无未解决缺项；`2` 表示已归档，但仍有缺项或待处理；`1` 表示运行失败。
`completed` 只说明这次只读评估完成，不能证明真实数据正确性或价格已生效。
合成数据用 `synthetic=true` 标识。`blocked` 表示没有可提价结果且仍缺条件，不能将空待提价文件解释为成功。

只读实时运行按订单隔离原生明细未就绪、订单状态冲突或缺少在线子 SKU 映射：这些订单保留具体原因，但不再连带排除同店或同 SKU 的其他正常订单。若某一类 ERP 候选名单本身未取全，报告会指明名单名称，受影响部门不能将其当作零订单继续算价。以下显式文件回放仍要求补充证据与选定采集一致。

显式回放使用 `--capture-id <采集号>`，可附 `--evidence <证据.json>`，以及成对的
`--erp-details <明细.xlsx> --sales-variants <在线.xlsx>`。证据仍须绑定该采集编号，命令不自动改写绑定关系。
真实抓取接入四候选财务导出，并在抓取后自动查询公司当前汇率。按用户2026-11-11确认，查询的北京时间日期为业务使用日，原接口生效日期仍保留为空。
汇率观察独立保存在 `runtime_dir/source-fx/`，并随预览引用保留原配置、日期策略和展示倒数；计算直接使用原报价的精确比值，读取失败不回退旧配置。
独立明细亏损和完整在线状态仍待自主接入。实时命令能自主保存缺项报告，但在这些来源接入之前不能宣称真实算价闭环通过。

管理员在工作台进入 **运行配置 → ERP 采集对账与只读算价**。填写命令行或管理员采集返回的 `capture_id`，点 **生成只读报告**。可同时选择 **ERP 商品明细 XLSX** 和 **销售在线变体 XLSX**，核对采集订单到在线变体的匹配。取得稳定明细 ID、亏损、在线状态和汇率等独立证据后，附上补充 JSON 再运行。每次生成独立报告，可凭采集和报告编号回读或下载。

报告保存到当前运行目录的 `erp-pricing-previews/`。采集原始证据留在 `source-captures/`。预览 API 如下，均要求管理员登录。

| 入口 | 输入 |
| --- | --- |
| `POST /api/sources/erp/captures/{capture_id}/pricing-previews` | 补充证据 JSON 对象或 `null` |
| `POST /api/sources/erp/captures/{capture_id}/pricing-previews/from-exports` | multipart 文件 `erp_details`、`sales_variants` 和可选 `evidence_json` |
| `GET /api/sources/erp/captures/{capture_id}/pricing-previews/{preview_id}` | 采集编号及报告编号 |
| `POST /api/sources/erp/captures/{capture_id}/pricing-previews/{preview_id}/reconciliation` | 文件模式入队，返回 `job_id` |

原单可通过同一采集编号和 `orderid` 在采集接口回查。回查结果区分重复财务行、导出缺行、子批失败、未发起和试抓未选中。

财务覆盖按子批核对编号、请求名单、最终轮询状态和批次状态。按子批记录的行数切分归档财务行，核对订单归属及缺行、重复行和越界记录。时点按采集、子批轮询、原件接收的顺序核对。完成导出后的缺行或重复若能通过完整明细证据定位到在线目标，只挂起受影响的目标。无法核实子批覆盖或定位目标时，相应来源视为不完整。

## 核对两份导出

- ERP 商品明细使用「订单编号」「平台」「店铺」「商品SKU列表」「订单数量」「SKU修正毛利」。选中采集的财务表还须提供订单级「item ID」父产品候选集合。
- 销售在线变体使用「店铺名称」「站点」「产品ID」「商品ID」「本地子sku」「平台子sku」。按同店、候选父产品与本地子 SKU 找唯一在线变体。保存商品 ID 和平台子 SKU，保留平台子 SKU 中实际存在的 `@`、`#` 等字符。歧义保留证据引用与原因。
- 导出使用单工作表的 XLSX，必需字段采用原始值。上传正文限 5 MiB。每个工作表的实际坐标限 5 万行、128 列，每份 XLSX 展开限 128 MiB。原始文件的 SHA256 和物理行号组成引用。销售重复变体保留首个匹配引用，歧义保留能证明冲突的匹配。
- 第一次可只上传两份导出，下载报告取得各条 `detail_ref`。附补充证据时，每条已确认明细填写对应 `detail_ref`，`detail_id` 仍由独立来源确认。系统逐订单核对物理行覆盖，再比对在线变体和数量。不一致的记录留在报告中。映射阶段只观察 SKU 修正毛利是否有值，具体算价金额取自独立亏损证据。

## 本地样例

采集夹具沿用今天的四组批量结构和财务字段。订单、店铺、商品、费率和价格均为合成数据。样例覆盖同单跨来源、同 SKU 跨单、同单多个 SKU、销量保护和缺少明细亏损。

在项目根目录运行下列命令，直接读取样例并打印摘要和价格建议。

~~~bash
PYTHONPATH=backend .venv/bin/python - <<'PY'
import json
from pathlib import Path
from app.services.erp_pricing import preview_pricing

fixtures = Path("tests/fixtures")
capture = json.loads((fixtures / "erp-pricing-capture.sample.json").read_text(encoding="utf-8"))
evidence = json.loads((fixtures / "erp-pricing-evidence.sample.json").read_text(encoding="utf-8"))
report = preview_pricing(capture, evidence)
print(report["summary"])
for result in report["decisions"]:
    print(result["key"]["sku"], result["reason"], result["target_actual"], result["upload_price"])
PY
~~~

MY 站样例中，A 选中订单 `000001` 的明细 `01`，单件亏损为 1.20 CNY。按样例汇率折为 0.72 MYR，从当前实际价 18.00 得到目标实际价 18.72 MYR，含税上传建议为 20.80 MYR。C 保留缺少明细亏损的原因。

桌面程序独立保存的 `result.json` 可由本机操作者显式登记。把命令中的文件路径替换为本次的完整路径，在 WSL 仓库根目录运行，打印的编号可用于工作台回读。

~~~bash
PYTHONPATH=backend .venv/bin/python - /path/to/result.json <<'PY'
import json
from pathlib import Path
import sys
from app.adapters.erp_pricing import BulkCapture
from app.config import get_settings
from app.services.erp_capture_store import save_capture

data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
BulkCapture.model_validate(dict(data, capture_id="desktop-import"))
print(save_capture(get_settings().runtime_dir, data)["capture_id"])
PY
~~~

桌面试抓和单组采集可用来核对名单和缺项。四类完整范围和商品、费用、时点证据仍由各阶段分别验收。
