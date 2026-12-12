# China Commodities Engine

面向研究报告的本地 Wind 数据仓库：覆盖中国商品期货/期权、股指衍生品、国债期货和回购资金面，保存原始输入、程序计算指标、数据日期、范围及缺失状态。

手动 `data go` 优先快速发布当次可取得的数据。股指查看 `coverage.field_availability`，国债查看 `field_availability`。其中 `missing_by_field` 按字段列出缺值合约；同一合约的收盘、成交和持仓等可用数据仍可读取。组合回购日终按独立时点发布。

日终模式另查最近 20 个交易日的已发布字段。用 `scripts/run_wind_daily.py --plan` 离线查看 `field_review` 和 `field_repairs`。默认每次手动启动最多处理 6 个模块日期、24 次字段修复请求，20 秒后停止发新修复请求。正常日终、历史缺日和盘口有独立预算。详见[本地采集与修复规则](docs/LOCAL_WIND_DAILY.md)。

**请区分“代码已接入”和“数据已采集成功”。** 新模块的数据文件可能尚未生成，已有文件也可能来自旧schema。当前范围以本说明及配置为准，实际可用数据以同一Git提交下的manifest、源文件日期、schema、采样范围和质量字段为准。

## 给外部AI的读取入口

**Physical / External 由 LLM 自行检索，不属于本仓库应交付的数据。** 写报告时，不得因这两层没有文件、未更新或已从manifest移除，就判定仓库漏采、数据不完整或降低仓库覆盖率。若报告需要现货、供需或海外市场背景，由LLM另行查找可靠来源，注明来源链接、数据日期和检索时间；无法确认时明确写“外部检索未获得可靠数据”，不要写成“仓库缺数据”，也不要补造数值。此规则仅适用于已退役的这两层，其他在采模块的真实缺口仍须如实报告。

1. 固定一个Git提交，整个分析过程从同一提交读取，记录该提交SHA。
2. 全品种初筛可并行读同一提交的[雷达清单](data/chat/radar_manifest.json)和[商品初筛表](data/chat/radar_screen.json)，按清单的字节数和 SHA-256 核验。清单的可选 `commodity_context` 指向[商品持仓、日夜盘与样本明细](docs/CHAT_DATA.md#商品持仓日夜盘与样本明细)，可核对准确月份的可比持仓、同一主力的日夜盘收益、合约参数和期权标的覆盖。按品种键下钻同批报告分片。原生[Chat 清单](data/chat/manifest.json)保留 overview、报告和模块索引，早期提交或摘要不可用时沿这个入口读全 products 与 quality。`missing_sources`列出缺少的原件。
3. 报告输入：[ `data/report_input_latest.json` ](data/report_input_latest.json)。它是统一摘要与来源入口；各模块可能有不同日期，不等于全部市场都已更新到同一时点。
4. 商品读futures/market_state/night及options分片；股指读index_radar/index_history；国债读treasury_futures；回购读funding。需要逐合约或盘口细节时再下钻对应来源。
5. 分片每份不超过48 KiB，遵守索引顺序、JSON路径及Hash；完整还原必须读取全部分片。实际可用来源名称和文件路径以manifest为准，不猜路径。

先区分事实、程序计算、模型假设和缺失项，再写报告。`null`不是0；样本不代表全市场；当前查询时间不等于行情实际时间；`validation_passed`不自动证明无缺失、数据新鲜或可执行。
完整协议见 [Chat数据入口](docs/CHAT_DATA.md)。

## 仓库范围

| 模块 | 覆盖范围与默认取舍 | 原始输入与计算 | 数据位置 |
|---|---|---|---|
| 商品期货 | SHFE、INE、DCE、CZCE、GFEX中配置的商品，目标日全部有效具体合约 | Wind OHLC、结算、成交、持仓；程序计算期限结构、收益、波动率和状态 | `data/latest.json`、`snapshots/`、`market_state_latest.json` |
| 商品期权 | [产品配置](config/products.json)中的目标品种，默认`core_v1`活跃series核心样本 | Wind目录及报价；IV/Greeks/曲面能力按实际质量字段读取 | `data/options/` |
| 已完成商品夜盘 | 有夜盘安排的商品合约，实际会话完成后采集，无夜盘明确记录 | Wind分钟数据与源时间；夜盘交易日与自然日期分开 | `data/night_session/` |
| 股指期货 | IF、IH、IC、IM全部有效具体合约 | Wind报价；主力、期限结构、现金基差及同月期权联动 | `data/index_derivatives/` |
| 股指期权 | IO、HO、MO，默认 `report_v1`，通常 84 个、最多 126 个合约，可显式选择全链 | 收盘、结算分别按各自的平价远期和 Black-76 计算 IV、Delta、Gamma、RR、BF，默认收盘口径。PCR 限所选样本 | 同上，摘要见 `radar_latest.json`、`radar_history.json` |
| 指数与ETF | 指数000016/000300/000905/000852；ETF510050/510300/510500/512100 | 指数/ETF行情和原始份额；份额单位未核实，人民币申赎估算禁用 | 股指EOD的`cash_market` |
| 股指期权盘口 | 仅所选样本，独立WSQ观测 | 买一/卖一、挂单量及供应商日期/时钟；时间语义未确认，不参与EOD定价 | `data/index_derivatives/books/latest.json` |
| 国债期货 | TS（2年）、TF（5年）、T（10年）、TL（30年），全部有效具体合约 | Wind报价；程序计算主力、同品种跨期价差和持仓变化 | `data/treasury_futures/` |
| 回购资金面 | 银行间DR/R及沪深交易所回购，各1/7/14天，共12条序列 | 利率水平、1/3/5/20日BP变化与明确口径的利差；不代表资金净流量 | `data/funding/` |
| 商品仓单、基差和会员排名 | 自 2026-11-26 起，按品种查注册仓单、按具体合约查基差、按各品种当日主力合约查多头和空头各前 20 名 | Wind `ST_STOCK` 保留品种原单位，增减以前一交易日同口径计算。`ANAL_BASIS` 保留供应商原值及符号。会员榜分方向保留会员、名次、持仓和增减 | `data/commodity_details/latest.json.gz`、Chat 的 `commodity_details` |
| 商品期权历史盘口 | 当日 `core_v1` 样本，日盘截至 15:00 的最后一条 Wind 逐笔记录 | 买一、卖一、挂单量和实际行情时间。单边只保留有效侧，无逐笔记录留空。历史盘口用于复盘 | `data/options/` 合约分片及上述商品明细 |
| 元数据与核对 | 合约参数及核对等既有产物 | 独立读取其来源、日期和完整性 | `data/contract_meta.json`、`data/crosschecks/`等 |

商品具体产品以 [config/products.json](config/products.json) 为准。仓库不采个股，不联动股票或其他期权仓库。

Physical / External 已按用户要求退役：不再采集、发布或计入报告缺口。现货与海外背景由使用方LLM另行检索，必须注明独立来源及真实数据日期，不能视为本仓库已校验数据。统一报告schema v4移除了这两层及其派生basis/import_parities；旧数据可在Git历史查阅。

## 期权如何控制采集耗时

商品维持`core_v1`。股指默认`report_v1`：

- 最近两个未到期月份，另补主力期指对应月，最多三个月。
- 每月最多七对执行价，优先ATM、25/10 Delta两翼和先前已采样的持仓集中位置。
- 用完整目录选择样本，只查询所选报价。先前Delta偏离目标过远时，用明确标注的价格/波动率假设选执行价，不将选样假设当实际IV。
- 通常84个合约，相对2026-11-13实测760合约全目录，盘中逐合约请求数约少89%；这不是实机耗时保证。日终按多合约、单指标批量请求。
- 完整链仅在本机忽略配置中显式设置`index_options_scope=full_chain_v2`时采集。

PCR包括认沽/认购持仓比和成交比；Gamma是程序重算，再结合持仓与合约乘数得到无方向的集中节点。默认均只描述样本，不能写成全市场PCR、全部Gamma峰值或做市商净持仓。
股指模型利率是明确的1.5%固定假设；IV不可解或输入不合格时留空。25Δ容差为0.05、10Δ容差为0.03；同侧10Δ与25Δ选到同一执行价时，10Δ不就绪。合格指标与`approximate_metrics`观察值分开，RR25/BF25未就绪留空。样本执行价集合变化时，历史PCR/成交/持仓合计变化留空，避免把采样变化当资金迁移。
详见 [股指模块](docs/INDEX_DERIVATIVES.md)、[商品核心期权](docs/options-core.md)。

## 国债与回购口径

国债净价按每百元面值报价，不是收益率。缺少CTD、转换因子和DV01输入时，不计算IRR、CTD基差或风险中性跨品种套保比率。
国债通常15:15收盘，最后交易日仅上午；交易所回购15:30截止，分别处理，不能沿用股指15:00收盘判断。

回购覆盖DR001/DR007/DR014、R001/R007/R014、沪市GC001/GC007/GC014、深市R-001/R-007/R-014。
银行间日成交加权利率与交易所收盘报价分开，不以FR/FDR定盘利率替代DR/R。数据数值原样保留，单位按配置的年化百分数声明并记录依据，具体Wind路由/单位待首次实机验收，不按数值大小猜换算。
组合回购EOD保守在18:00后尝试，仍要求目标日真实返回值。缺项记录partial和空值，不用旧值填当日；同一次启动不循环重试，下一次用户启动再尝试。
盘中仅查询六条交易所回购的延迟分钟报价，银行间日加权利率仍独立保留其EOD日期。

本轮没有央行公开市场投放/到期/净投放、Shibor、买断式回购或现金国债收益率曲线。回购利率与利差不能写成资金流入/流出金额。
来源规则、接口与限制见 [国债及回购模块](docs/RATES.md)。

## 启动、时间与发布

在本仓库聊天中发送 **`data go`**，即授权一次增量更新。先同步 GitHub，逐项核对远端已经发布的数据与本次启动时各市场应有的数据。按模块比较交易日、实际夜盘时段或盘中截止时间，并检查覆盖和质量。只补已经到采集时点的缺口，校验后提交并推送 `data/`。没有缺口时直接结束，不连接 Wind，也不产生空提交。讨论状态或修改文档不会启动采集。执行步骤见 [AGENTS.md](AGENTS.md)。

- Windows：登录官方Wind后双击`START_WIND.cmd`；Mac：`START_WIND.command`。均调用同一个Python入口。
- 盘中截止为启动时间减5分钟并向下对齐5分钟边界；采集中跨过收盘也不改变已固定截点。保留每条实际行情时间及滞后。
- 股指09:30开盘、15:00收盘，国债15:15，交易所回购15:30；收盘后依模块自身边界与源日期处理EOD。回购组合EOD另有18:00保守尝试门槛。
- 已合格发布的日终、夜盘和截止时间已达到本次目标的盘中快照直接复用。日终按既定窗口补历史缺口。周六启动可补尚未发布的周五夜盘，按下个交易日归档，实际起止日期另存。
- 国债、回购独立检查缺日，不因商品或股指已完整而跳过。
- 盘口WSQ观测与延迟分钟快照及结算价分析分开。盘中不拿旧OI/Greeks补当前空值；5分钟bar量不等于全天累计量。
- `data/intraday/`及各模块`intraday/`每交易日保留一份、另有latest，后一次合格快照可覆盖同日文件，不是完整分钟历史库。

没有定时任务、登录/开机启动、后台常驻、GPT Automation、Scheduler Bridge或远端工作流触发。旧iFinD远端入口保持禁用，`IFIND_COLLECTION_STATE`默认为idle；旧脚本仅作兼容，不属于当前Wind入口。
不修改Trading Desk进程、订阅或登录，不调用stop/cancel/logout，不新增runner/launcher锁或登录通知。

## 文件、历史和质量

| 路径 | 用途 |
|---|---|
| `data/chat/manifest.json`、`overview.json`及模块分片 | 外部AI的小文件入口，保留原件路径和Hash |
| `data/report_input_latest.json` | 商品、股指、国债、回购及独立辅助层的统一摘要 |
| `data/latest.json`、`data/snapshots/` | 商品日盘EOD，不混夜盘或国债 |
| `data/night_session/` | 夜盘独立快照、日期和历史；按price_semantics/ohlcv_scope解释 |
| `data/options/` | 商品期权样本、质量、曲面能力与历史 |
| `data/wind_daily/field_quality.json` | 日终滚动核对明细。每个模块按日期列出缺值、结算价与次交易日昨结算差异、原始零值和已核对的修订，Chat 入口为 `field_quality` |
| `data/index_derivatives/` | 股指期货/期权、分析、现金市场、摘要、历史及独立盘口 |
| `data/treasury_futures/` | 国债EOD、逐日快照和独立分钟快照 |
| `data/funding/` | 回购EOD面板、缺项状态、利差及独立交易所分钟快照 |
| `tmp/wind-daily/raw/`、`normalized/` | 本机可恢复请求缓存，不提交Git，不作为外部AI正式入口 |

商品期货JSON快照保留21个交易日（含20日收益起点），紧凑历史及商品期权/夜盘JSON通常保留20日；期货/商品期权/夜盘长期Parquet通常252日；股指radar_history保留60个合格交易日。股指、国债和回购的dated snapshots不套用商品清理规则。
商品Market State的端点收益与股指/回购的严格连续日比较使用不同口径，按各字段窗口、日期和说明读取，不将不同模块的同名变化直接混用。

### 质量与有限历史回补

- 商品期权的 `core_available` 表示合约身份和来源日期可用。另读 `quality.research_fields.sample` 和 `positive_volume`，两者分别统计全样本和有成交合约的 IV、Delta、Gamma。负的看跌 Delta 和零 Gamma 都有效。会员榜按多空两侧记录 `member_rank_status`，空结果不能推断为无持仓。
- 期权日终结算零值留空，`raw_zero_fields` 保留异常记录。股指期权默认指标与 `*_close` 一致，`*_settle` 独立计算。跨日比较缺任何一端就留空。旧版本先核实 `analytics_version`，双口径版本为 `separate_prices_v3`。
- 回看 `field_quality` 时先核对 `through`。同合约相邻交易日的 `settle` 与 `pre_settle` 一致记入 `confirmed`，仅表示两次观测相符。无次日对照为 `unconfirmed`，不一致的正值列入 `mismatches`，均不宣称交易所最终确认。该文件在采用新代码的日终发布后生成。

- `realized_vol_20d_annualized_pct`只在同合约最近20个交易日收益齐全时给值；不足时为null。另保留`realized_vol_sample_annualized_pct`及`realized_vol_window`实际样本日期，不用跨缺日涨跌冒充单日收益。
- 用户启动后的日终流程额外检查最近21个交易日的商品期货及股指历史，独立于本机`start_date`。默认每次启动最多两个“模块×日期”，剩余列在`deferred_history_tasks`，不会在同次启动循环补完；盘中不执行这项历史回补。
- `max_history_days_per_run` 可设 0 关闭额外的整日缺失回补，允许 0—10。商品缺日任务只取期货，按当日目录、最多 200 个代码分批查询单字段 WSD，不重拉商品期权或夜盘，也不把单层历史标为整批完成。股指缺日任务不请求盘口。新补历史后离线重算相邻日指标，不回退 latest。已发布日期的字段修复用 `max_field_requests_per_run` 单独控制。
- 商品保持单期限`core_v1`及原数量预算；股指保持`report_v1`每月最多七对。使用当前参考价和前一交易日样本IV重新估计两翼位置，优先不同执行价，不为寻找合格Delta追加全链报价。选样假设不作为实际IV。

旧股指schema 1/core_v1仍可读；升级前原样保留到`index_derivatives/legacy_core/snapshots/`。新股指schema 2按`options_scope`区分报告样本与全链。
不同来源、旧版供应商数据与新Wind数据保留各自来源，不改旧日期，不把旧快照重新标成Wind。

## 验证状态与当前限制

- 既有Wind商品/夜盘与股指基础EOD有本机采集记录；实际日期和覆盖读已提交数据。
- 2026-11-14 Windows EOD实机完成11月11—13日补采、分析、校验与发布：每日16个股指期货、84个股指期权样本、12个国债期货合约和12/12条回购利率。Windows盘中与Mac新入口仍未整轮验收。
- 银行间路由和实际中文简称已通过本机WSS/WSD验收；年化百分数单位依据公开品种定义，不是Wind字段元数据自证。不保证其他账号权限，文件缺失或partial必须如实保留。
- ETF份额单位及盘口供应商时钟未闭环：不生成规范化ETF资金流，不把盘口观测称为15点收盘或可执行报价。
- Physical/External已退役，由使用方独立检索；商品期权不是全月份全执行价链。
- 源日期、唯一合约、目录/样本覆盖、单位、缺失和OHLC检查必须保留；供应商错误不能制造日期、零值或虚假成功。

## 本地环境与维护

使用独立Python 3.12 x64虚拟环境及官方WindPy SDK；不从PyPI安装同名WindPy包，不提交凭据、SDK、`.venv`或原始缓存。
环境安装见 [Windows交接](docs/WINDOWS_WIND_HANDOFF.md)；运行规则见 [本地Wind入口](docs/LOCAL_WIND_DAILY.md) 和 [AGENTS.md](AGENTS.md)，最新用户约定优先于历史文档。

只查看计划，不连接Wind或同步Git：

```powershell
.\.venv\Scripts\python.exe scripts\run_wind_daily.py --plan
```

从已有数据重建报告并校验，不提取新市场数据：

```powershell
.\.venv\Scripts\python.exe -m china_commodities.cli report-input --repair-futures-history
.\.venv\Scripts\python.exe -m china_commodities.cli validate
```

代码修改做必要的定向测试，日常取数做数据校验，不要求每次运行全仓测试。Git推送前同步远端、保留他人提交，不强推；有未提交代码时先处理代码变更，再运行数据发布。
单次耗时记录在本机 `tmp/wind-daily/run-timings/`，包括各模块墙钟时间、SDK耗时/请求数、缓存命中及Git发布时间；代码准备不计入本次提数入口耗时。该记录不作为发布门槛。
首次实机实验记录已保存：[2026-11-14取数及耗时](data/collection_runs/2026-11-14-wind-trial.json)。首轮100.328秒，银行间简称修复后的补验37.281秒；两轮入口运行合计137.609秒，不含代码准备、修复间隔与事后审计上传。此为有缓存的三日新增模块补数，商品/已完成夜盘未重复提取，不是全库冷启动耗时。
独立交易所备份见 [EXCHANGE_BACKUP](docs/EXCHANGE_BACKUP.md)，不随Wind入口运行，也不自行启用远端旧工作流。
