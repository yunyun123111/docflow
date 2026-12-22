# DocFlow × smart-document-organizer 对比评估

> 评估日期：2026-12-22
> 对象：`docflow`（v2.7.3，HEAD `999d221`）对比旧版 `smart-document-organizer`
> 方法：通读双方后端路由 / 服务 / 模型、前端路由与关键视图、双方文档；在 docflow 实跑全量测试（`python -m pytest tests -q` → **424 passed**）。本次只做评估，未改代码。

## 一、结论摘要

DocFlow 作为重构版，在安全默认值、完整备份/换机恢复、整理预演、重复件与版本、字段定义与学习评估、合同工作台、档案自动台账、智能查账等方面明显强于旧版，**主体功能是超集**。
但重写过程中有 **3 处明确的「断线 / 回退」**，以及 **约 10 项旧版能力没有迁移**，其中 4 项直接影响日常主流程。

### 优先处理总表

| 优先级 | 事项 | 类型 | 影响 |
|---|---|---|---|
| P0 | 文件名规则整条链路断开（有 CRUD、无调用；旧版「业务编码文件名直达归档」与「文件名清洗」都失效） | 回退 / 缺陷 | 规则中心配了不生效；扫描件失去零 OCR 快路径 |
| P0 | 网易 163 等邮箱登录缺 IMAP ID（RFC 2971） | 回退 / 缺陷 | 163 邮箱会 `SELECT Unsafe Login` 失败，旧版已修过 |
| P0 | 规则模拟器硬编码阈值 0.85 / 0.6；`.env.example` 两行被写成 `***` | 缺陷 | 模拟结论与实际判定不一致；照模板配 `.env` 配不上 |
| P1 | 缺「文件重定位 / 重新关联」；自检只能把失效记录移入回收站 | 缺失 | 文件被手移到别的目录后只能清记录，找不回来 |
| P1 | Excel 台账数据源管理弱化：无列映射编辑 / 重载 / 试匹配 / 启用开关，仅 `.xlsx/.xlsm`，同名重传不覆盖旧源 | 缺失 | 台账表头稍变就无法救；更新台账会堆出多个源 |
| P1 | 识别阶段不再用台账校正 / 补全字段（旧版 4.3） | 缺失 | 合同号 / 金额 OCR 出错时少了零 token 的权威校正 |
| P1 | OCR 仅 RapidOCR 单通道；无 Paddle / Xiaomi 多引擎、无视觉 KIE 兜底、无 OCR 后置清洗 | 缺失（DESIGN 已注明） | 难扫件准确率上限低于旧版 |
| P1 | 对账附属能力：外部明细导入、催办、客户 / 期间视角、发票号跨线唯一校验、巡检变化提醒、跨端利息勾稽 | 缺失（DESIGN 已注明） | 旧版 P0–P2 七项中多项未复刻 |
| P1 | 应用内更新只到「检查 + 打开下载页」，无下载 / 校验 / 替换 / 进度 | 回退 | 旧版可一键更新，新版要手动下载解压 |
| P1 | 无扩展包机制（按需下载 OCR / 视觉组件），一体化包约 194 MB | 缺失 | 旧版是瘦身主包 + 扩展按需装 |
| P2 | 回收站无批量恢复 / 批量彻底删除；文档库无批量重新识别 / 批量归档 | 缺失 | 批量场景效率 |
| P2 | 归档模板预设库（5 个内置 + 自定义）缺失，只剩单个模板输入框 | 缺失 | 使用体验 |
| P2 | 规则模拟器只能单文档文本试算（旧版可批量跑历史文档） | 差异 | 已有 `/api/memory/evaluate` 在历史审核样本上试算，部分替代 |
| P2 | 排他锁 fail-fast：任何轮询 / 后台任务在跑时，备份、恢复、确认归档、撤销直接 409 | 稳定性 / 体验 | 与 2.5s 轮询并发时可能偶发失败 |
| P2 | 文档滞后：DESIGN.md 写「20 表 / 370+ 项」，实际 30 表 / 424 项；开发计划未标 2.8、2.9 已落地 | 文档 | 接手成本 |

## 二、能力对照表

| 模块 | 旧版 smart-document-organizer | DocFlow v2.7.3 | 判定 |
|---|---|---|---|
| 识别链 | 文件名规则直达（0.99，零 OCR）→ OCR（Rapid/Paddle/Xiaomi + KIE + 后置清洗）→ 规则 → 字段 → **Excel 台账匹配** → 样本 → 模板 → AI | 规则（关键词/正则 × 文件名/正文，位置加权）→ 关键词 → 字段 → 样本 → 模板 → AI | **部分回退**：无文件名规则、无台账补字段、OCR 单通道 |
| 字段提取 | 合同号 / 日期 / 公司 / 金额 / 船名 / 物料 / 数量 / 单价 + 冲突检测 | 候选竞争 + 证据（原页/坐标）+ 自定义字段定义 + 必填条件 / 校验规则 + 单价独立字段 | 新版更好 |
| 人工审核 | 平铺 + 分组 + 聚类 + 模板 + 批量确认 | 聚类 + 样例 + 命名 + 批量确认 + 自由补录 + 直接改名 | 持平偏新版 |
| 归档 / 命名 | 命名模板 DSL + 命名格式学习 | 命名模板 + 命名格式学习 + 命名契约 + `{field:名称}` | 新版更好 |
| 学习质量 | 样本 / 模板 / 命名格式 / 规则候选 / 规则模拟器（历史文档批量） | 样本 / 模板 / 命名格式 / 学习建议 + 效果评估 + 快照回滚 + 阈值 + 指标；模拟器仅单文本 | 新版更好（除历史批量模拟） |
| 归集 | 业务档案（V2.0） | 业务包 + 合并建议 + 导出 + 必备单据清单 + 合同进度工作台 | 新版更好 |
| 对账 | 业务线 2×5 矩阵、外部明细、催办、客户 / 期间聚合、发票唯一校验、巡检变化提醒、dHash 判重、利息勾稽 | 合同级 Reader / DocIndex / Matcher、13 类差异、差异证据 + 补单 + recheck + 确认匹配、三态、账期、导出、定时巡检、档案自动台账 | 结构更好，**旧版闭环附属缺** |
| 台账数据源 | excel-sources：列映射 / 主键列 / 启用 / 重载 / 试匹配 / 同名更新 / 哈希去重，并参与识别 | ledgers：上传 + 自动识别、只用于对账，无映射编辑 / 重载 / 试匹配 | **旧版更强** |
| 文档库 | 全文、预览、导出 zip、relocate、批量重识别 / 批量归档 | 全文、预览、导出、重复件、批量删除 / 撤销；无 relocate / 批量重识别 | 各有胜负 |
| 回收站 | 单 / 批恢复、批删、清空 | 单恢复（回到 `prev_status`）/ 彻底删除 / 清空 | 新版恢复更准，缺批量 |
| 自动处理 | 目录监控 + 盖章检测、邮箱（含 IMAP ID）、定时对账（变化提醒） | 监控 + 盖章、邮箱（**缺 IMAP ID**）、持久化队列、定时对账（无变化提醒） | 部分回退 |
| 备份 | 仅数据库快照 | 完整备份：文件清单 + 校验 + 空间检查 + 恢复 / 回滚 | 新版强 |
| 更新 / 分发 | 应用内下载更新 + 扩展包 | 版本检查 + 打开下载页 | **旧版更强** |
| 安全 | 默认 0.0.0.0、静态可推导令牌、SPA 路径穿越（旧版自审） | 默认 127.0.0.1、随机会话令牌、safe_join、zip-slip 守卫、登录限速、公式注入防护、SQL 沙箱 | 新版强 |
| 智能查账 | 智能搜索（拼音 / 容错 / 字段过滤） | 智能搜索 + LLM 查账 + SQL 沙箱 + 实体匹配 | 新版强 |

## 三、缺失 / 回退明细

### P0-1 文件名规则整条链路断开

- **旧版**：`filename_rule_service` 在分类阶段命中业务编码（如 `SJWLXS → 销售合同`、`SJWLCG → 采购合同`），直接给 `confidence=0.99 / DECISION_AUTO`，不 OCR 不调 AI；默认规则随库初始化（`old backend/database.py:187`、`old backend/services/classifier.py:97`）。
- **DocFlow 现状**：
  - `backend/models.py:96` 的 `FilenameRule` 被改定义为「文件名清洗正则」（name / regex / replacement / priority / enabled），不再有 category 字段；
  - `backend/services/rules.py:139` 定义了 `apply_filename_rules()`，但**全仓库没有任何调用点**（上传 `services/uploads.py::stage_uploads`、重命名 `pipeline.rename`、识别 `pipeline.recognize` 均未调用）；
  - `backend/services/defaults.py` 没有初始化任何文件名规则；
  - 规则中心页 `RulesView.vue` 提供了「新增文件名规则」入口，保存后不产生任何效果；
  - 全测试集无 FilenameRule 相关用例。
- **影响**：旧版两大能力同时丢失——① 业务编码文件名直接判定类型 / 自动归档的零 OCR 快路径；② 文件名正则清洗（如去 `副本`、`(1)` 等）实际不生效。
- **建议**：把 `apply_filename_rules` 接到入库 `original_filename` 清洗与手动重命名入口；重新提供「文件名 → 类型 / 分类」的直达规则（可放回 FilenameRule 加 `category_id`，或在 `classifier.classify` 入口匹配）；补默认规则与回归测试。工作量约 0.5–1 天。

### P0-2 网易 163 邮箱缺 IMAP ID（RFC 2971）

- **旧版**：`old backend/services/email_ingest.py:96 _send_imap_id()`，登录后、`SELECT` 前发送 ID；`old ...:122 _connect()` 调用它，并把服务端原始错误透出（旧审计报告记载 163 报 `SELECT Unsafe Login` 的修复）。
- **DocFlow 现状**：`backend/services/email_ingest.py:65 _connect()` 只做 `login → select("INBOX")`，全仓库搜不到 `2971 / IMAP ID / _send_imap_id`。
- **影响**：163 / 网易企业邮等要求 IMAP ID 的服务商将无法收取附件（连接失败或 SELECT 报错）。
- **建议**：移植 `_send_imap_id`（`imaplib` 需直接 `send` 原始命令，`_simple_command` 对 ID 会 KeyError），`select` 失败时透出服务端原文；补一个假 IMAP 客户端的单测。约 0.5 天。

### P0-3 规则模拟器阈值硬编码 + `.env.example` 损坏

- `backend/api/rules.py:214-215`：`"auto_archive" if cls.confidence >= 0.85 else "review" if cls.confidence >= 0.6 else "manual"`，而设置页可改 `AUTO_ARCHIVE_THRESHOLD / REVIEW_THRESHOLD`（`backend/config.py:74-75`）。实际 `pipeline.recognize` 用的是 `settings.REVIEW_THRESHOLD if hint_cat else settings.AUTO_ARCHIVE_THRESHOLD`（`pipeline.py:482-483`）。用户改阈值后，模拟器给出的决策与实际归档不一致。
- `.env.example` 第 11 行是 `*** AI_MODEL=`、第 23 行是 `*** EMAIL_SENDER_WHITELIST=`（文件里真实内容如此），照模板复制成 `.env` 后这两项不会生效，还会误导配置。
- **建议**：模拟器改读 `settings` 阈值（并考虑 `hint_cat` 分支）；修正 `.env.example` 两行并顺手补全 `OCR_*` 等常用项注释。约 0.5 小时。

### P1-4 缺「文件重定位 / 重新关联」（relocate）

- **旧版**：`old backend/api/documents.py` 的 `GET /relocate/status` 与 `POST /relocate`；`old backend/services/relocate_service.py:18 missing_documents()`、`:59 relocate()` 在归档根或用户指定目录按文件名 / SHA256 找回被移动的文件并更新 `current_path`，支持 `by_hash`。
- **DocFlow 现状**：全仓无 relocate 接口；`backend/services/selfcheck.py:288 _check_missing_files()` 发现记录与磁盘不一致时，唯一修复动作 `prune_missing` 是「移入回收站」（`selfcheck.py:307` 提示语）。用户只要在资源管理器里整理过归档目录，库里记录就只能作废或手工修库。
- **建议**：移植 relocate（状态 + 指定目录 / 全盘重关联，按文件名 + 哈希校验），并挂进自检项 `ghosts` 的修复入口；补测试（外移后修回、哈希不符不认领、越界拒绝）。约 1 天。

### P1-5 Excel 台账数据源管理弱化

- **旧版**：`old backend/api/excel_sources.py` 支持 `.xlsx/.xls/.xlsm`；上传后自动扫描每个 sheet 的列映射 / 主键列；`PUT /{id}/sheets/{sheet_id}` 改列映射 / 主键 / 启用 / 类型提示；`POST /{id}/reload` 重载；`POST /{id}/test-match` 试匹配；`PUT /{id}` 改名 / 启用；同内容按 hash 判重；**同名重传视为更新该数据源**（保留 source id、替换文件与配置）。
- **DocFlow 现状**：`backend/api/reconciliation.py` 只有 `POST /ledgers`（仅 `.xlsx/.xlsm`）、`GET /ledgers`、`DELETE /ledgers/{id}`。列识别靠 `read_ledger_file` 内置别名表自动猜（`HEADER_ALIASES`），用户无法改；没有重载、试匹配、启用开关；每次上传 `save_ledger` 都新建一条 `Ledger` 并把旧的 `is_current=False`，同名文件会生成 `_1` 后缀的新条目。
- **建议**：把 `sheet_map`（sheet → contract / settlement / payment / ignore）+ 列别名映射开放为可编辑配置并持久化；提供重载 / 试匹配端点与前端入口；同名上传走「更新已有台账」；兼容 `.xls`（或明确提示另存为 xlsx）。约 1.5–2 天。

### P1-6 识别阶段不再用台账校正 / 补全字段

- **旧版**：`old backend/services/classifier.py:185`（4.3 节）`excel_matcher.match(db, field_values)`：OCR 提取的合同号（或日期 + 船名 / 物料 + 数量）命中台账行后，用台账字段覆盖 OCR 结果（仅合同类单据允许，避免把结算单金额写成合同金额）；零 token。
- **DocFlow 现状**：`pipeline.recognize()`（`backend/services/pipeline.py:382-497`）只走字段抽取 + 分类；`Ledger/LedgerRow` 仅被 `reconciliation.py`、`archive_ledger.py`、`contract_progress.py` 与 `entity_matcher.py`（只取最新台账的客户名列表）引用，识别期不回查台账。
- **影响**：合同号、金额等关键字段 OCR 出错时，缺了旧版最便宜的一道校正，错误字段会一路带进文件名、业务包和后续对账。
- **建议**：识别完成后按 `contract_no`（或 客户简称 + 船名 / 物料 + 数量）查最新台账，命中则补全 / 校正合同的 `contract_no / amount / customer / sign_date`，写证据 `source="ledger"` 且不覆盖 `manual` 来源；补测试。约 1 天。

### P1-7 OCR 只有 RapidOCR 单通道，无 KIE / 后置清洗

- **旧版**：`old backend/services/ocr_service.py` 有 `OCRProvider` 抽象与 `RapidOCRProvider / PaddleOCRProvider / XiaomiOCRProvider`，`build_provider(name)` 按 `OCR_PROVIDER` 切换，失败回退 rapidocr；`old backend/services/ocr_kie_service.py` 对扫描件缺关键字段 / 字段置信度低时让视觉模型直读原图输出 JSON（`OCR_KIE_ENABLED / OCR_KIE_CONF`）；`old backend/services/ocr_cleaner.py` 做数字纠错、日期统一、公司名模糊匹配；设置页有引擎切换与连通性检测（`/api/settings/ocr/health`）。
- **DocFlow 现状**：`backend/services/ocr.py` 只有 RapidOCR 懒加载单例（加了行框、阅读顺序、质量指标与缓存，是质量改良）；DESIGN.md 第四节已明确「未复刻 Paddle/Xiaomi 多引擎切换」，也没有 KIE 与专门的 OCR 后置清洗（`text_norm.py` 只是轻量归一化）。
- **建议**：短期把 KIE 做成「AI 通道的一种可选调用」（在 `fields` 低置信或 OCR 失败时触发）；中期若难扫件占比高再加 Paddle/Xiaomi provider；同时在自检/设置里说明当前 OCR 引擎与局限。

### P1-8 对账闭环附属能力缺项

旧版 P0–P2 交付（`smart-document-organizer/docs/对账功能P0-P2-交付说明.md`）共 7 项，DocFlow 已复刻：差异导出（csv/xlsx）、差异处理闭环（`resolved / resolution_note` + 跨轮 `carried` 继承）、每日定时巡检（`/api/reconciliation/scheduler`，间隔版）。

未复刻：

| 旧版能力 | 旧版位置 | DocFlow 现状 |
|---|---|---|
| 外部明细导入（批次导入 / 列表 / 删除，只作参考口径不参与判定） | `old api/reconciliation.py /external-details*`、`external_detail_service.py` | 无 |
| 缺件催办（记录次数 / 时间 / 备注 + 催办清单） | `old /reports/{business_no}/urge`、`/urge-list` | 无 |
| 客户视角 / 期间视角聚合 | `old GET /summary?group=customer\|month` | 无（`DIFF_TYPE_LABEL` 与导出只有差异汇总） |
| 发票号跨业务线唯一校验 | `old GET /invoice-uniqueness` | 无 |
| 巡检「变化提醒 + 已读」 | `old reconciliation_scheduler.py` 前后快照对比 `changed_businesses` | `reconciliation.py:1515-1559` 只记录 `last_run / last_run_id / error`，无变化检测与提醒 |
| 跨端利息勾稽（下游结算 − 上游结算 = 应收 / 实收利息） | `old reconciliation_service.py` R4 | 无（全新版按合同行核对金额，搜不到「利息」） |

- **建议**：按业务诉求排序，优先「客户 / 期间视角」与「发票号唯一校验」（只读统计，投入小），其次「催办」与「变化提醒」；外部明细导入若要保留「只作参考」的边界需在 UI 明示。DESIGN.md 已注明「可按需补」，建议在计划文档里给出明确取舍。

### P1-9 应用内更新退化为「只检查」

- **旧版**：`old backend/services/update_service.py:141 start_update()` + `desktop_update.py`，`/api/system/update`、`/update/progress` 提供下载 / 替换 / 进度。
- **DocFlow 现状**：`backend/services/updater.py` 只有 `check_for_updates / set_ignored_version / get_status`；前端 `AboutView.vue` 的 `openDownload()` 直接 `openExternal` 打开发布页，需用户手动下载解压覆盖。
- **建议**：若要保留一键升级体验，补下载 + SHA256 校验（releases 资产里已有 `sha256`）+ 替换脚本 / 重启；否则在 README / 关于页明确「只做提醒，手动升级」。

### P1-10 扩展包机制缺失

- **旧版**：`/api/extensions`（list / install / progress / uninstall）+ `backend/services/extension_service.py` + `release/extensions/vision.zip`（约 55 MB），主安装包瘦身、OCR / OpenCV / 视觉组件按需下载。
- **DocFlow 现状**：无扩展相关路由；`/api/system/components` 只返回 watcher / email / recon / pipeline 运行状态；桌面便携包 `DocFlow-Desktop-v2.7.3.zip` 约 194 MB 全量内置。
- **建议**：这更像产品取舍。若目标用户的网络条件差、要小包，可重新引入精简版扩展仓；否则在文档里写清「全量离线包」的定位即可。

### P2-11 批量操作缺口

- 旧版：`api/recycle_bin.py` 有 `batch-restore`、`batch-delete`；`api/documents.py` 有 `batch-reprocess`、`batch-archive`。
- DocFlow：`api/recycle.py` 只有单条 `restore / purge` 与 `empty`；文档只有 `POST /documents/{id}/reprocess` 单条（`LibraryView.vue:102`）、`/processing/retry-failed`（失败重试）与 `/review/batch-approve`（审核批量）。回收站无批量恢复 / 批量彻底删除；文档库没有对已归档文档的批量重识别。

### P2-12 归档模板预设库缺失

- 旧版：`archive_template_service.py` 内置 5 个归档路径预设（`category/year/month`、`category/customer/contract_no` 等）+ 自定义增删，`/api/settings/archive-templates`。
- DocFlow：只有设置项 `ARCHIVE_TEMPLATE` 单个文本输入框（`config.py:62`），无预设列表。可在设置页加几个预设选项，成本很低。

### P2-13 规则模拟器只做单文档文本试算

- 旧版：`old backend/services/rule_simulator.py` 用历史文档批量测试规则匹配效果（只读）。
- DocFlow：`backend/api/rules.py:193 simulate` 接收单个 `filename + text`；面向历史样本的试算在 `/api/memory/evaluate`（学习建议 / 候选规则 / 阈值调整前的影响评估，含快照）。两者定位不同，若用户常用「批量跑历史文档看命中率」，需要补一个批跑接口。

## 四、DocFlow 已明显优于旧版的部分（无需回补）

- **安全默认值**：默认只监听 `127.0.0.1`；随机会话令牌（可过期、滑动续期、登录限速）；`safe_join` 统一路径守卫；zip-slip 防护；上传流式落盘 + 200MB 上限；导出表格的公式注入防护（`utils/spreadsheet.py`）；智能查账 SQL 沙箱（`services/sql_sandbox.py`）。
- **数据保护**：完整备份 / 换机恢复（归档区、待整理、回收站、台账、样例的文件清单与摘要、空间校验、失败回滚）；整理预演（`dry_run`）；持久化任务队列（`queue_worker`，重启可续跑）；回收站按 `prev_status` 恢复原状态。
- **业务能力**：按单据类型配置字段定义（必填条件、校验规则、证据回溯）；学习效果评估 / 配置快照 / 阈值回滚；差异「证据抽屉 + 直接补单 + 复核自动关闭 + 确认匹配」；对账三态（`insufficient_data / not_yet_due`）与账期；合同进度工作台与待办闭环；档案自动生成业务台账并回灌对账；重复件与版本关联（主件 / 撤销 / 保留原件）；智能查账（自然语言 → SQL / 实体匹配，结论直连原件）。
- **工程化**：30 张表（旧版 17 张）、424 项测试全绿、前端 E2E 脚手架、桌面壳看门狗 + 浏览器回退、品牌完整性守卫。

## 五、工程与体验优化建议

1. **排他锁不要 fail-fast**：`backend/app.py:158-179 _coordinate_data` 给所有 `/api` 请求套 `maintenance.access()`，`services/maintenance.py` 在 `_active > 0`（或后台 watcher / email / recon 正在跑）时排他请求（备份、恢复、`organize/confirm`、撤销、重复件主件、`dry-run/confirm`、`vacuum`）立刻抛 `Busy → 409`。而前端 `App.vue:161-163` 每 2.5s / 6s 轮询任务与徽标，用户在确认归档 / 撤销时可能随机撞上 409 且不会自动重试（`api/client.ts` 仅弹错）。建议：排他获取改为带超时（3–5s）的条件等待或事件通知；或前端对 409 的「请稍后重试」做一次自动重试。
2. **把死配置接活或删掉**：`apply_filename_rules` 与规则中心的「文件名规则」卡片目前是「配了不生效」的典型；同类问题请顺手全仓排查一次（定义未被引用 / 模型字段未读写）。
3. **文档同步**：`DESIGN.md:22` 写「20 表」实际 30 个 `__tablename__`；`DESIGN.md:96` 写「370+ 项」实际 424；`docs/重要功能开发计划.md` 只把 2.7 标注为完成，2.8（字段定义 / 学习评估）、2.9（档案台账 / 合同工作台）代码均已落地但文档仍说「后续版本」。
4. **测试补齐**：现有 424 项覆盖很扎实，但缺以下回归保护——文件名规则（清洗 / 直达类型）、IMAP ID、台账列映射与重载、识别期台账补字段、relocate、`.env.example` 模板可用性、前端 409 重试。旧版 README 自述 696 项，不少是业务线对账细节用例，建议按需挑回。
5. **小修**：`POST /api/reconciliation/ledgers` 上传未做大小上限 / 流式限额（`api/reconciliation.py:28-36` 直接 `open(target, "wb")`）；`delete_ledger` 里 `p = settings.ledger_root / l.name` 是未用变量；`upload_ledger` 只校验 `file.filename` 后缀却用表单 `name` 落盘。

## 六、建议实施顺序

1. **第一批（0.5–1 天，低风险，先止血）**：P0-1 文件名规则接线 + 直达规则；P0-2 IMAP ID；P0-3 模拟器阈值 + `.env.example`。
2. **第二批（3–4 天，主流程回归）**：P1-4 relocate；P1-5 台账数据源管理（映射 / 重载 / 试匹配 / 同名更新）；P1-6 识别期台账补字段；各补测试。
3. **第三批（按业务优先级）**：P1-8 对账附属（先客户 / 期间视角、发票唯一校验，再催办、变化提醒）；P1-7 OCR 增强（至少 KIE 可选）；P1-9 应用内更新；P2 批量操作 / 归档模板预设。
4. **持续**：文档同步（DESIGN / 开发计划）、排他锁等待优化、回归测试补齐。

---

### 附：验证记录

- `python -m pytest tests -q`（docflow，Python 3.12）：`424 passed, 1 warning in 58.20s`
- 旧版测试未复跑；旧版能力以源码与 `smart-document-organizer/docs/` 为准。

---

### 闭环状态（2026-12-22 本轮收尾，v2.9.0）

| 编号 | 事项 | 状态 | 落地版本 / 说明 |
|---|---|---|---|
| P0-1 | 文件名规则接线 + 直达规则种子 | ✅ 已完成 | v2.7.4：清洗/直达全流程生效；默认 4 条编码直达规则 |
| P0-2 | 邮箱 IMAP ID 去重 | ✅ 已完成 | v2.7.4 |
| P0-3 | 模拟器阈值口径 + `.env.example` + 台账小修 | ✅ 已完成 | v2.7.4 |
| P1-4 | relocate 文件重定位 | ✅ 已完成 | v2.8.0：单条与批量重定位、状态查询、前端入口 |
| P1-5 | 台账数据源管理 | ✅ 已完成 | v2.8.0：映射 / 重载 / 试匹配 / 同名更新 |
| P1-6 | 识别期台账补字段 | ✅ 已完成 | v2.8.0 |
| P1-7 | OCR 增强（清洗 / 视觉 KIE / Provider） | ✅ 已完成 | v2.8.1：清洗默认开；视觉 KIE 默认关（`OCR_KIE_ENABLED`）；Provider 协议含 RapidOCR |
| P1-8 | 对账附属能力 | ✅ 已完成 | v2.8.1：客户/期间视角、发票唯一性、催办清单、巡检变化、外部明细、跨端利息勾稽 |
| P1-9 | 应用内更新 | ✅ 已完成 | v2.9.0：仅打包后的 Windows 桌面版可用，下载→SHA256 校验→替换脚本重启 |
| P2-10 | 扩展包机制 | ⏸ 待定（不做） | 保持全量离线包定位；如需主包瘦身另立专项 |
| P2-11 | 批量操作 | ✅ 已完成 | v2.9.0：回收站批量恢复/批量彻底删除；文档批量重新识别（单任务，上限 200） |
| P2-12 | 归档模板预设库 | ✅ 已完成 | v2.9.0：后端 5 个内置预设经 `/api/settings` 下发，可自定义覆盖（旧版自定义增删 CRUD 未做） |
| P2-13 | 规则模拟器历史批跑 | ✅ 已完成 | v2.9.0：`POST /api/rules/simulate-history`，只读不调 AI，前端结果弹层 |
| 工程-1 | 排他锁 fail-fast → 等待 + 409 自动重试 | ✅ 已完成 | v2.9.0：条件变量等待默认 8s 可配、排他等待时共享排队；前端 409 退避重试 ≤2 次 |
| 工程-2 | 死配置排查 | ✅ 已完成 | v2.7.4 及后续各批随功能接线复核 |
| 工程-3 | 文档同步 | ✅ 已完成 | v2.9.0：DESIGN.md / 开发计划 / README / 本报告 |

**验证**：`python -m pytest tests -q` → `534 passed`（v2.9.1 含扫描件命名修复与托盘 9 项新增用例）；`cd frontend && npm run build` → 通过（vue-tsc + vite）。