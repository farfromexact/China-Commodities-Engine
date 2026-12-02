# Chat 小文件入口

固定研究截点前已发布的商品仓 Git 提交，可以并行读 `data/chat/radar_manifest.json` 与 `data/chat/radar_screen.json`。原生入口是 `data/chat/manifest.json`。
所有导出 JSON 不超过 48 KiB（UTF-8 字节）；这是本项目的文件大小约定，不代表已在所有 Chat 连接器实测通过。

1. 用雷达清单里的 `screen.path`、`bytes`、`sha256` 核验首读文件。原生清单的 `commodity_screen` 指向同一文件。旧提交、摘要缺失或校验失败时，读同一提交的原生清单、overview、report 索引和所有含 `products` 或 `quality` 的分片。`sections=["$"]` 表示该页包含整个报告。
2. 逐行读取商品初筛表，核对 `rows` 的不同品种数等于 `product_count`。从 `overview.json` 和模块索引核对候选品种所用的质量信息与执行限制。
3. 重点品种按索引的 `product_keys` 下钻期货、Market State、夜盘、合约参数和 `options_交易所_品种`。执行报价位于 report 的 `execution_prices` 分片，仍为 EOD 参考，不因导出变为实时可成交报价。

4. 股指衍生品读 `index_radar` / `index_history`，按需读 `index_derivatives` / `index_books`；国债期货读 `treasury_futures` / `treasury_intraday`；回购读 `funding` / `funding_intraday`。这些是manifest来源名称，实际路径以manifest为准。新增代码不保证对应数据已生成，缺项看 `missing_sources`。回购partial、样本PCR/Gamma、未核验ETF单位及盘口时间限制均须保留。

每个模块 index 记录原件路径/Hash、日期、列表条数、品种及分片路径/字节数/Hash。原件JSON的Hash统一按LF换行计算，gzip按压缩字节计算，详见source_hash_basis；content_sha256核对解析后的完整内容。导出目录禁用Git换行转换，分片Hash在Windows/Mac及远端保持一致。
顶层 manifest 很小，不放全量行情。完整原件继续保留。

## 统一雷达入口与品种定位

雷达清单的 `schema_version` 为整数 1，`domain` 为 `commodities`，`source_manifest` 为 `data/chat/manifest.json`。`trade_date` 是本批商品快照的交易日。已校验的次交易日夜盘可以先于该交易日日盘发布。盘中 `as_of` 取带时区的快照截止时间，已完成夜盘取该时段内 Wind 已返回的最晚行情时间。当前 WSD 日终原件只有交易日，清单 `as_of` 为 null。原生 `current_market_snapshot.as_of` 的日终 15:00 表示收盘边界。`generated_at` 是报告生成时间。

正文格式为 `radar_commodity_screen_v2`。`layout="inline"` 时每个品种一行，`columns` 给出列序。`sector_index`、`current_contract_month_index` 用 `labels` 解码，最后的 `product_quality_index` 指向完整的 `product_quality` 记录。两项换月标记沿用 0/1/null，收益、持仓、波动率和曲线指标保留源精度与缺值。`product_eod_date` 记录这些日终指标的日期。另读 `night_session` 的交易日和会话起止，以及 `module_freshness`、`missing_sources`、`limitations` 和各模块质量。

按 `details[product_key].pointer` 在 `source.full_report` 中取完整对象。同一条定位的 `source_pages` 按索引顺序列出对应的现有报告分片。分片内的 `path` 是原件路径，例如 `["products",64]`。整报告或整列表装入一个片段时，从其 `value` 继续按路径下钻。一个品种跨页时，收齐列出的页并按该品种路径还原。原件哈希见 `source.full_report_sha256` 和 `source.full_report_content_sha256`，分片哈希见 `source.report_index`。清单与正文均从读端固定的同一提交取得。

若正文超过 48 KiB，固定的 `radar_screen.json` 返回 `layout="json_path_fragments_v1"` 和有序 `parts`。逐页核验 `path/bytes/sha256`，按下文的 JSON 路径还原完整正文，再校验 `content_sha256`（紧凑 UTF-8 JSON 加一个 LF）。日终、盘中、夜盘与历史修订随原件一起发布，重试沿用已校验的数据树。空商品集合或旧报告格式由原生清单的 `commodity_screen_unavailable` 说明。

## 文件内容

分片为 `{"fragments":[{"path":["products",0],"value":{...}}]}`。
`path` 是原 JSON 的键/数组下标；`value` 是未经改写的原值。
过大的对象/数组先给 `container: "object"/"array"`，后续按顺序填入其子项。
小对象整体保留，空值、空数组、单位和质量说明均保留。需要还原完整模块时按 index.parts 顺序读全，不能用选择性下钻冒充全量取得。
期权 gzip 分片转成普通 JSON；原压缩文件 Hash 与解压内容 Hash 分开记录。

同一批所有文件必须从同一固定 Commit 读取，实际 Commit 由读取方记录；不向提交内写一个无法自引用的“本提交 SHA”。
不要凭模型重新抄写 JSON 后声称通过原字节 Hash 校验。文件可直接读取但无法原样落盘时，可继续已取得的局部研究，明确未完成的计算/校验。

## 时间含义

`current_market_snapshot` 指定当前 EOD 或盘中快照。`intraday` 现在只表示该指针选中了盘中；`has_night_session` 单独表示汇总包含夜盘。
收益、RV、OI 等原有指标仍是 EOD 口径；`frequency` 描述这些基础模块，不代表指针选择的最新行情频率。
盘中 5分钟 bar 成交量不等于全天量，实际行情时间不等于截点，缺结算/OI/Greeks继续为空。
夜盘按源字段 `price_semantics` / `ohlcv_scope` 解释；Wind 的 `last_completed_bar_close` / `completed_night_5min_bars` 不套用旧实时供应商快照口径，也不冒称交易所核验收盘。
不同模块可合法保留不同日期。`data_fresh` 是原模块状态，不自动证明适用于本次研究截点。

## 更新

正常 `report-input` / Wind 日常发布自动生成导出，不另加启动步骤。
仅从当前已有文件重新导出（不提数、不联网）：

```powershell
.\.venv\Scripts\python.exe scripts/export_chat_data.py
```

导出时检查文件大小、拆分还原、品种唯一性和明细定位。Hash 供读端核对。缺少的模块记入清单，已声明的期权分片缺失时会报错。
没有新增锁、调度、重试或远端触发。真实 Chat 的读取、落盘和报告归档仍须在对应环境验收。


## 2026-11-16 Physical / External 退役

用户决定不再需要这两层：移除采集CLI及实现/映射配置、当前发布快照、Chat分片和报告入口；不得恢复、自动补采或将其缺失计入报告质量。相关现货/海外背景由使用方LLM另行检索并标注来源日期，不冒充本仓库校验产物。统一报告schema升级为4，删除physical/external、对应freshness/status/source_paths，以及derived_inputs中的basis/import_parities；其余Wind模块及已有商品原生proxy_basis语义保留。历史版本留在Git历史，本次不启动任何行情采集。
