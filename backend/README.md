# Quant Agent Backend (Python / FastAPI)

A 股投研平台后端：数据接入（AkShare / BaoStock / efinance）、AI 工具层（DeepSeek function calling）、WebSocket 行情广播、（后期）模拟交易与回测引擎。

完整设计见仓库根目录 [`SPEC.md`](../SPEC.md)。

## 目录结构

```
backend/
├── alembic/            # 数据库 revision 与迁移环境
├── alembic.ini
├── app/
│   ├── main.py          # FastAPI 入口
│   ├── core/            # 配置、统一响应、安全
│   ├── api/             # 路由（health + /api/v1 聚合）
│   ├── providers/       # DataProvider 抽象 + akshare/baostock/efinance 实现
│   ├── services/        # 行情调度、AI 工具层、撮合（后期）、回测（后期）
│   ├── models/          # ORM + schema（含 PIT 字段）
│   └── ws/              # WebSocket 基座
├── requirements.txt
└── .env.example
```

## 本地开发

> ⚠️ **Python 版本**：建议使用 **3.11 / 3.12**。`akshare`、`pandas` 等数据库在最新的 3.14 上可能尚无预编译 wheel，安装会失败或很慢。

```bash
# 1. 虚拟环境 + 依赖（推荐 python3.12）
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 2. 环境变量
cp .env.example .env   # 填入 DEEPSEEK_API_KEY 等

# 3. 迁移数据库并启动
alembic upgrade head
uvicorn app.main:app --reload --port 8000
```

生产环境必须将 `APP_ENV=production`。`JWT_SECRET` 仅接受 64 位 hex
（`openssl rand -hex 32`），或解码后至少 32 字节的 base64url
（`openssl rand -base64 48 | tr '+/' '-_' | tr -d '=\n'`）；服务拒绝默认值、
周期重复、低多样性弱串和 HS256 之外的算法。开发环境可使用示例默认值，但启动会记录警告。

登录失败按规范化邮箱与客户端 IP 分别持久化限流：默认 15 分钟内 5 次失败后锁定
15 分钟；注册按 IP 默认每小时 10 次。状态存于 `auth_throttles`，Postgres advisory
lock + row lock 保证多 worker 原子更新。默认忽略 `X-Forwarded-For`；部署在反向代理
后时，仅将代理网段以 CIDR 写入 `AUTH_TRUSTED_PROXIES`。解析会从 XFF 右向左剥离

**M20 Cookie 会话**：`POST /auth/login` / `refresh` 设置 HttpOnly `qa_access` + `qa_refresh`
（JSON 仅返回 `user`）；`GET /auth/ws-ticket` 签发最长 120 秒的独立 `ws` JWT 供 WebSocket 握手；
`get_current_user` 仍接受 `Authorization: Bearer`（脚本/pytest）。前端经同源
`/api/v1` rewrite，使 Cookie 落在前端域并由 Next `proxy.ts` SSR 门控。
可信代理，采用首个不可信 hop；直连 peer 不在可信网段或 XFF 含无效地址时忽略整个头。

注册接口采用防枚举响应：合法请求无论邮箱是否已存在都返回 HTTP 202 与相同
`{accepted:true,message}`，不签发 token。生产 pending 阶段不创建 `users` 行、也不保存
`password_hash`，只在 `email_verifications` 保存 email、请求姓名、有效期和 SHA-256 token
hash，原 token 仅交给 SMTP sender。同邮箱存在未过期 pending 时重复注册不会轮换或失效链接；
仅无 pending/已过期时生成新 token。邮箱持有者在 `/verify` 输入最终姓名和严格密码，
`POST /auth/verify` 原子消费 token 并创建 verified User；并发消费最多创建一个用户。未验证与
不存在账户使用同一登录失败消息。生产必须完整配置
`SMTP_HOST/PORT/USER/PASSWORD/FROM`、`FRONTEND_URL`，且
`AUTH_AUTO_VERIFY_REGISTRATION=false`，且 `FRONTEND_URL` 必须为 HTTPS（邮件内链接只允许
HTTPS）；否则启动失败。dev/test 默认自动验证，Docker/E2E 显式启用，以免本地依赖邮件服务。

登录校验无论账户是否存在、历史哈希为何，都固定执行一次 PBKDF2 与一次 bcrypt 验证：
真实哈希走其算法，另一算法走预生成 dummy hash。成功验证旧 bcrypt 后自动迁移为 PBKDF2。

- 健康检查：http://localhost:8000/health
- 接口文档（Swagger）：http://localhost:8000/docs

> 注：`requirements.txt` 暂未锁定版本；首次安装成功后建议 `pip freeze > requirements.lock` 固定。

## 数据接入（Phase 0）

前置：Postgres 已启动（仓库根目录 `docker compose up -d postgres`），且本机可访问公网（AkShare/BaoStock/efinance 需联网）。

数据源经 `app/providers` 的 `DataProvider` 抽象接入，按能力路由（历史/分钟/复权/标的 → BaoStock；实时快照 → efinance，退 AkShare）；落库到 Postgres（`app/models/market.py`，含 PIT 审计字段 `source`/`fetched_at`）。

### 免费盘后模式

默认关闭。在 API 和 worker 的环境中同时设置 `EOD_MODE=true`，重启两者并保持 worker 的 `ENABLE_SCHEDULER=true`。切回原模式时把开关设为 `false` 并重启。无需新增数据库迁移。

- 上海时间 16:30 按交易日同步不复权日线，先处理配置的指数、自选股，再处理清单中的其他股票。20:30 再查同一天的缺口。两次任务互斥。停机漏掉的交易日可用下方命令补采。
- 19:30 执行龙虎榜和已启用的自选股补充任务，包含复权、资金流、财务与新闻。早报和模型评估保留各自的开关、计划和数据可用性校验。
- BaoStock 提供当日正常交易清单与日线，实测清单覆盖沪深，未见北交所。当天清单失败时尝试 AKShare 上市清单，最后退到本地清单并报告降级。备用清单可能包含停牌股。只对个股使用 AKShare 新浪历史日线兜底。成交量按股、成交额按元校验，缺失数据不会补零。连续 10 个标的失败时停止请求，剩余代码计入缺口。
- 行情、AI 行情工具、选股和早报读本地收盘数据。股票列表只取最新已入库交易日，部分入库时列表可能不全，单股详情可回退到更早的收盘。收盘价按上海时间 15:00 标记，禁止实时撮合。原有次日开盘模拟仍要求事前信号和可审计数据。
- 单日入库无法直接提供完整历史、复权因子或历史股票池。首次使用需按研究范围补历史与复权，缺少前一日数据时涨跌幅为空。免费行情开关不改变已配置的模型或其他服务费用。

在 `backend` 目录执行，先用只读检查确认可用性。去掉 `--sample` 会逐只核验整份清单，可能耗时数小时。缺口或本地清单降级时退出码为 1。

```bash
python -m app.cli eod-sync --date 2026-12-14 --check-only --sample 6
python -m app.cli eod-sync --date 2026-12-14
python -m app.cli ingest-adjust --code 600000.SH --start 2024-01-01 --end 2026-12-14 --provider baostock
```

### 共享缓存与调度

配置 `REDIS_URL` 后，行情/指数快照、AI 配额和手动刷新冷却在 API 副本间共享；
worker 的私有成交事件通过 Redis Pub/Sub 扇出到持有用户 WebSocket 的 API 进程。
APScheduler 由可续租 Redis lease 选主，失去续租会立即停止本地 scheduler，其他 worker
可接管。dev/test 未配置 Redis 时自动使用原进程内实现；生产建议
`REDIS_REQUIRED=true`，Redis 异常会反映到 `/ready`。

```bash
# 创建/升级 schema（也可直接执行 alembic upgrade head）
python -m app.cli migrate

# 开发/CI 检查 ORM metadata 与当前 schema 是否漂移
alembic check

# 标的列表
python -m app.cli ingest-instruments

# 日K线（不复权）/ 复权因子 / 分钟K线
python -m app.cli ingest-daily  --code 600000.SH --start 2024-01-01 --end 2024-12-31
python -m app.cli ingest-adjust --code 600000.SH --start 2020-01-01 --end 2024-12-31
python -m app.cli ingest-minute --code 600000.SH --period 5 --start 2024-12-01 --end 2024-12-31

# 历史 ST 生效区间（默认 BaoStock，免费且无需 Token）
python -m app.cli ingest-status-history --code 600848.SH
# 批量回填自选股（也可用 --codes 显式指定）
python -m app.cli backfill-status-history
# 可选更丰富的名称变更源（需在 .env 配 TUSHARE_TOKEN）
python -m app.cli ingest-status-history --code 600848.SH --provider tushare

# 实时快照（不落库，验证连通性）
python -m app.cli quotes --codes 600000.SH,000001.SZ

# 龙虎榜（全市场，按日期范围）
python -m app.cli ingest-dragon-tiger --start 2025-01-01 --end 2025-12-31
```

调度器每日 16:05（Asia/Shanghai）也会自动落库近 7 日龙虎榜；个股详情「刷新数据」会顺带回填同期龙虎榜。

数据说明：日/分钟K线落库为**不复权**原始价，复权由 `adjust_factors` 表按需计算，以保证回测的时点正确性（PIT）。

历史风险警示由 `instrument_status_history` 保存生效区间。默认从 BaoStock 日线
`isST` 压缩为连续区间；可选 Tushare `namechange` 的完整单标的结果，调用时刻意不传
日期过滤条件，避免早期 `ann_date` 为空的有效区间被上游静默过滤。回测按每根 bar 的交易日查询当时状态：
主板 ST/*ST 使用 5%，创业板/科创板/北交所仍优先采用各自板块制度。未回填区间会在
`ruleQuality.historicalST` 标记为 `partial`/`unavailable`，不会拿当前简称倒灌历史。

财务摘要使用追加式 PIT 版本模型。规范化指标的 SHA-256 为 `vintage`；同一报告期
同值重抓只更新最近抓取审计且保留最早 `available_at`，指标变化则新增版本。数据源有
精确公告时间时优先使用 `announced_at`；仅有日期时标记 date 精度并保守到上海 15:00
可见；否则系统首次观察时间即 `available_at`。指标从 Provider 到 ingest 保持 Decimal，
按 ORM Numeric scale 量化、统一正负零后生成 vintage，不经过 binary float。
`GET /api/v1/market/financials?code=600000.SH&asOf=...` 可复原任一时点可见版本：
RFC3339 按其偏移转 UTC，无偏移时间按 `Asia/Shanghai`，`YYYY-MM-DD` 表示上海当日日末。
响应显式返回 `announcedAt` / `availableAt` / `availabilityQuality` / `source`；
AI `get_financials` 工具接受并复用相同的可选 `asOf`。

数据库 schema 由 Alembic 管理。Baseline 同时支持全新数据库和本分支前的历史
`create_all` 持久库；接管前会严格校验全部 legacy 表的列、类型、主键、唯一约束、外键、
命名 CHECK 约束、显式 server default 和必要索引，再补建本批新增的 `ingestion_runs`。
校验签名冻结在 baseline revision 中，不随未来 ORM metadata 变化；任何不匹配都会回滚且
不登记 revision。离线 `--sql` 输出仅适用于空库，不能接管已有库。
`python -m app.cli init-db` 仅为临时开发兼容入口，不用于部署。Baseline downgrade
明确禁用，避免误删全部生产表；回退请使用备份或经过评审的前向迁移。
财务 PIT 由前向 revision `20260717_0002` 安全重建并逐行复制旧表（旧行
`available_at=fetched_at`）；该 revision 的 downgrade 同样禁用，因为压平多个版本会丢失历史。
认证限流由前向 revision `20260717_0003` 新增 `auth_throttles` 表，不修改既有用户数据。
邮箱激活由 `20260717_0004` 增加 `users.email_verified_at` 与 `email_verifications`；
迁移时所有旧用户以 `email_verified_at=created_at` 标记为已验证，避免中断既有登录。

## 训练数据闭环

普通问答会话默认不采集训练轨迹。用户必须在生成前逐会话开启“允许本会话用于改进模型”；
只有完整落库的回答才保存不可逆脱敏后的输入、输出与工具轨迹。用户可随时撤回授权，
撤回会清空未冻结内容；若样本已进入数据集，则对应版本作废并删除 artifact。
个性化早报、深研、回测/模拟复盘和投资行为数据不进入首期闭环。

```bash
# 首次管理员引导：先只读检查并复制不可变 UUID；提升默认 dry-run
python -m app.cli admin inspect --email owner@example.com
python -m app.cli admin promote-existing \
  --email owner@example.com \
  --expected-user-id <inspect 返回的 UUID> \
  --expect-environment production
# 人工核对脱敏输出后，再增加 --apply；操作与审计记录同事务提交
python -m app.cli admin promote-existing \
  --email owner@example.com \
  --expected-user-id <inspect 返回的 UUID> \
  --expect-environment production --apply
python -m app.cli admin list

# 审计已由管理员批准的候选（PII、重复、格式、工具契约）
python -m app.cli training audit

# 查看是否达到 500 条总量、每类 50 条、validation 100 条的微调门槛
python -m app.cli training readiness

# 构建不可覆盖的版本化 train/validation JSONL
python -m app.cli training build --version dataset-2026-09-01
python -m app.cli training export --version dataset-2026-09-01

# 黄金集：结构校验；live 模式可输出 JSON/JUnit 并与基线比较
python scripts/ai_eval.py --offline
AI_EVAL_INPUT_COST_PER_MILLION=1 \
AI_EVAL_OUTPUT_COST_PER_MILLION=2 \
python scripts/ai_eval.py --json-output var/eval/current.json \
  --junit-output var/eval/current.xml \
  --baseline tests/reports/ai_eval_baseline_20260902.json

# 对已生成的 Candidate 离线复算指标、实现哈希，并交叉校验 JSON/JUnit
python scripts/ai_eval.py --offline \
  --baseline var/eval/current.json \
  --junit-baseline var/eval/current.xml \
  --require-passing-baseline
```

评测默认使用 checksum 固定的 `tests/fixtures/ai_eval/seed-ci-market-v1.json`，
并对每题做精确规范化工具参数和字段锚定事实校验；只有显式传 `--live-tools`
才访问当前数据库工具。真实价格必须按供应商账单配置，缺 token usage 或价格会直接阻断门禁。
黄金集现含 150 题，覆盖代码规范化、交易制度、PIT/复权、缺失数据、多工具、
提示注入、隐性荐股合规和回测边界。当前 150 题 DeepSeek 基线已固化为 JSON/JUnit；
它用于量化后续改进，不代表门禁已通过。首轮结果的工具准确率为 14.8%，应优先收紧
路由和参数提取，再考虑训练权重。
CI 只校验该“现状参考基线”的题目、fixture、usage 与价格完整性；模型晋级时必须让
新报告自身通过全部硬门禁，并可用
`--offline --baseline <candidate.json> --require-passing-baseline`
验证候选报告不可被失败基线冒充。
GitHub Actions 的手动工作流 `AI candidate evaluation` 使用冻结 fixture 运行完整
150 题评测；触发前必须配置仓库 secret `DEEPSEEK_API_KEY`，并按供应商账单填写
输入/输出 token 单价。报告、JUnit 和失败分析作为带 commit SHA 的 artifact 保存，
普通 push/PR 不会自动触发付费评测。
当前默认模型为 `deepseek-v4-flash`。V4 默认开启 Thinking，但本项目现有
function-calling 协议使用非思考模式，因此请求会显式发送
`thinking.type=disabled`；若未来启用 Thinking，必须同时持久化并逐轮回传
`reasoning_content`。

普通问答采用确定性优先路由：明确的行情、K 线、财务、资金流、筛选和回测意图
直接映射到最小工具集合；生产 Pydantic schema 统一规范代码与日期并拒绝冲突参数。
歧义实体继续回退模型路由，简单单工具事实可字段化渲染，多工具回答会注入来源明确的
证据摘要。`scripts/analyze_ai_eval.py` 可将报告失败归类为漏工具、多工具、参数、
诚实性、grounding 与合规问题。

`TRAINING_ARTIFACT_DIR` 必须是非公开、仅服务进程可读写的持久目录。生产 Compose 使用
私有 `trainingdata` volume。应用不会把训练 artifact 上传到 DeepSeek、LangSmith、Sentry
或 embedding 服务；实际 SFT/LoRA 必须在独立审批后执行。

策略定义采用 `signal-v1` 协议。内置策略与自定义 Python 均输出规范化的
`code/score/confidence/reason` 信号，不直接生成订单。参数、类型或源码变化会追加不可变
`strategy_versions` 记录；名称和描述修改不会产生新执行版本。可通过
`GET /strategies/{id}/versions` 和 `GET /strategies/{id}/versions/{version}` 审计。
定义更新必须携带当前 `expectedVersion`，陈旧写入返回 409；删除策略只隐藏并标记 head，
不会级联删除历史版本。受限信号可通过
`POST /strategies/{id}/versions/{version}/signals` 执行，版本协议不匹配时拒绝运行。

自定义源码入口固定为 `generate_signals(context, bars)`，只接受受控 AST 子集并在独立
进程执行。`STRATEGY_SANDBOX_TIMEOUT_SECONDS` 与 `STRATEGY_SANDBOX_MEMORY_MB`
配置资源上限。该进程隔离是应用层基线；生产接收非可信第三方代码前必须再部署无网络、
只读 rootfs、无 secret mount、drop capabilities 与 seccomp/AppArmor 的专用容器或 microVM。

M2 日线策略目录现含双均线、RSI、布林带、动量、唐奇安突破、截面动量、Z-Score
反转、价格量能多因子、资金流连续增强和 PIT 价值质量。保存策略回测可在 `POST /backtest/run`
携带 `strategyId`/`strategyVersion`；服务端会固定不可变版本和 Hash。
资金流写入 first-observed `capital_flow_vintages`，重复观测只更新 `last_seen_at`；
财务复用 `available_at` Vintage。两类策略缺少逐日可见数据时直接拒绝回测。

```bash
# 单日或分块历史物化严格 PIT 全 A 股票池
python -m app.cli build-pit-universe --date 2026-09-08
python -m app.cli build-pit-universe --start 2021-01-01 --end 2026-01-01
```

最多 20 个手工标的的日线回测可设置 `universeMode=pit_filtered`，请求区间每个
交易日都必须已物化，否则失败关闭。后端默认滑点 10bp，成交量上限为信号日成交量
1%，结果通过 `executionQuality`/`universeQuality` 披露限制与排除。
`POST /backtest/full-a` 可异步运行 `xs_momentum`/`composite_mf`：逐块读取日线、
逐日检查取消并更新租约，worker 中断后可回收重跑，且 `jobId` 保证结果幂等。
每日股票池完整性清单、过滤器、排除原因、调整后日线和最终运行均有 SHA-256 证据。
任一合格标的缺后复权因子、任一交易日缺沪深 300 基准都会拒绝整个全 A 回测。

M3 预测基础使用 `daily-pit-v7` 特征与相邻 XSHG 交易日的次日开盘→收盘标签，
禁止跨停牌/缺失日期拼接标签。LightGBM/XGBoost 候选经 Purged Walk-Forward、
isotonic 概率校准和 P10/P50/P90 分位数评测。候选 artifact 与 manifest 分别校验
SHA-256；模型版本先在数据库占位，原生文件只有绑定独立可信 manifest checksum 后
才能加载。Champion 晋级需要四类市场状态和全部 OOS 折通过，并写入管理员不可变审计。
v7 保持 v6 的滞后一日资金流，并追加 PE/PB/PS、股息率、总市值及截面排名；旧 v1–v4
Champion 可继续加载。模型 manifest、运营推理和 Challenger 承诺均绑定训练时的不可变行业
、资金流及估值快照 ID。截面排名使用模型注册时
固定的股票池且先于标签检查，市场/个股窗口均要求连续 XSHG 日期；评测还要求按日期聚类的
准确率 95% 下界大于 50%。

v5 曾因错误采用 17:00 资金流可用时点而作废，模型运行已标记 invalidated/failed。v7 固定
20 标的封闭评估为 LightGBM 51.44%（下界 49.54%）和 XGBoost 51.57%
（下界 49.61%），均未晋级。组合权威层继续使用 first-observed 行业 Vintage；
预测特征只使用另行固定的 SW2021 有效期快照，两类证据不得互相替代。

```bash
python -m app.cli prediction train --version 2026-W37 --provider lightgbm \
  --codes 600000.SH,000001.SZ --start 2023-01-01 --end 2026-09-09
python -m app.cli prediction infer --date 2026-09-09 \
  --codes 600000.SH,000001.SZ
python -m app.cli prediction recover --version 2026-W37
```

`GET /predictions?code=600000.SH&asOf=2026-09-09` 按当时已发生的 Champion 晋级和
预测推理时间返回 PIT 结果；管理员可用 `POST /predictions/models/{id}/promote`
晋级已验证候选。

`POST /portfolio/regime` 只提供明确标注的非权威规则预览。内部组合器已实现 20 万
权益、2 倍总敞口、单票 20%、行业 30%、相关策略池 25%、预计日损失 2% 和
15/18/20% 回撤规则。先以 first-observed 方式采集行业：

```bash
python -m app.cli ingest-industry --code 600000.SH
```

`POST /portfolio/authoritative-preview` 仅接收最多 20 个代码和最新已物化交易日，
在一个 `REPEATABLE READ` 事务内锁定服务端账户/持仓，并读取估值日收盘价、PIT
行业、Champion 预测、基准、市场宽度和风险档案。结果与证据追加落库且
`executionApproved=false`；客户端不能提交或覆盖这些风险事实，该接口不会下单。
详见 `docs/prediction-portfolio-design.md`。

M4 使用 `POST /decisions` 将同一份 M3 权威证据依次送入研究员、独立盲审反证官、
固定两轮质询、确定性投资委员会和一票否决风险官。`GET /decisions` 与
`GET /decisions/{id}` 可回放六阶段输出及前序/事件 Hash。相同用户、交易日和代码集合
幂等；中断运行由五分钟租约和 claim token 恢复。数据库触发器阻止已完成运行、事件和
所绑定 M3 组合证据被更新、删除或转移租户。所有输出保持 `executionApproved=false`。

M5 私人控制面位于 `/decision-room`：

- `POST /totp/enroll` + `/totp/confirm` 启用 TOTP；恢复码仅显示一次
- `POST /step-up` 生成五分钟、一次性、用途绑定凭证；恢复码只允许
  `reset_totp`/`delete_account`
- `PATCH /mode`、`POST /decisions/{id}/override` 和
  `POST /kill-switch/release` 必须消费对应 step-up
- `POST /kill-switch/activate` 可立即人工触发，不要求先取得二次验证
- `/notifications` 返回持久化风险通知；私有 WS 同步 `decision.*` 事件

人工覆盖只能作用于 M4 风险官已批准标的，仍检查单票、行业、杠杆和预计损失限制；
风险否决或 Kill Switch 不可人工绕过。飞书仅发送事件级别、短消息和站内路径，
`FEISHU_WEBHOOK_URL` 只接受飞书官方 HTTPS bot 地址。投递与用户 artifact 清理都通过
带 claim lease 的数据库 outbox 重试，控制面始终返回 `executionEnabled=false`。

M6 `POST /evolution/models/{modelRunId}/enroll` 将 validated 模型登记为 Challenger。
每日 17:30 调度先结算前一日不可变承诺，再为最新 PIT 交易日写
`/evolution/{id}/commit`；`/evaluate` 只结算已存在且签名有效的承诺。首次晋级需要
60 日模拟和 20 日影子，模型晋级 API 会独立重算全部观察和 HMAC 转换链，不能仅修改
program 状态绕过。生产必须配置与 JWT/Fernet 原始密钥材料不同的
`EVOLUTION_ATTESTATION_KEY` 和稳定 `EVOLUTION_ATTESTATION_KEY_ID`；轮换时把旧
`id=key` 保留在 `EVOLUTION_ATTESTATION_PREVIOUS_KEYS`，直至相关计划结束。

模拟持仓按次日开盘、T+1、100 股整手、信号日成交量 1%、涨跌停、10bp 滑点和历史
佣金/印花税逐日结算。60/20 门禁或滚动质量失败自动降级；漏掉收盘承诺不可回填。
决策室 `/behavior` 使用同一撮合规则比较人工覆盖与原策略，失败记录逐条重试/隔离。

M7 提供基于东财官方文档的 `gm.api` adapter 与终端入口
`python -m app.broker.emt_bridge`。账户/策略 ID 加密保存并与环境配置双向核对；委托意图
采用用户幂等键、一次性 `submit_broker_simulation` step-up、数据库每秒流控和 at-most-once
发送状态，连接中断后进入 `uncertain` 并通过委托/成交回报对账，绝不盲目重发。

当前安全边界是**只读准备态**：官方 `MODE_LIVE` 同时用于仿真与实盘，公开 SDK 没有
账户类型字段，因此 `OfficialEmtAdapter.simulation_account_verified` 固定为 `false`，
bridge 仅同步资金、持仓、委托和成交；`POST /broker/rehearsal-orders` 只生成
`blocked_account_type` 记录，不调用 `order_volume`，演练也不可能标记通过。配置中的确认
短语、账户 ID 和报备文件只作为附加控制，不能替代官方可验证账户类型。详见
`docs/emt-simulation-readiness.md`。

预测运营 API 为管理员专用 `/prediction-ops`。手动 `POST /jobs` 只做幂等入队；
worker 每 30 秒认领。设置 `PREDICTION_OPS_ENABLED=true` 与明确的
`PREDICTION_OPS_CODES` 后，调度器在指定星期入队 3–5 年滚动训练，并在工作日收盘后入队
每日推理。执行过程同时持有 session advisory lock 和可续租 job lease；模型/forecast
写事务锁定 job 与 Champion 行，旧 worker 不能发布。

`GET /prediction-ops` 返回模型注册表、M6 进度、作业历史和训练完整率。完整率覆盖训练窗口
前 134 天 warmup，检查每日 PIT 清单、OHLC 顺序、成交量/金额、后复权因子、沪深 300 和
ingestion audit；结果缓存五分钟。

全市场历史数据可断点引导：

```bash
python -m scripts.bootstrap_prediction_market \
  --start 2021-04-25 --end 2026-09-11 --phase market
python -m scripts.bootstrap_prediction_market \
  --start 2021-04-25 --end 2026-09-11 --phase benchmark
python -m scripts.bootstrap_prediction_market \
  --start 2021-04-25 --end 2026-09-11 --phase status
python -m scripts.bootstrap_prediction_market \
  --start 2021-12-13 --end 2026-09-11 --phase industry
python -m scripts.bootstrap_prediction_market \
  --start 2021-11-01 --end 2026-09-11 --phase moneyflow \
  --moneyflow-codes 600036.SH,000001.SZ
python -m scripts.bootstrap_prediction_market \
  --start 2021-11-01 --end 2026-09-11 --phase daily_basic \
  --daily-basic-codes 600036.SH,000001.SZ
python -m app.cli build-pit-universe \
  --start 2021-04-25 --end 2026-09-11
```

`market` 对 `daily`/`adj_factor` 分页，每个交易日在一个事务内比较 API 响应与持久行的
规范化 Hash，再写不可变 manifest；manifest 存在后数据库禁止修改对应股票日线/因子。
`industry` 使用 SW2021 一级分类及 `index_member_all` 纳入/剔除日期，先合并同一行业的
连续区间、拒绝跨行业重叠，再写入内容 Hash 固定的不可变快照。SW2021 特征可用日期不得早于
2021-12-13；API 返回的更早纳入日期仅作为来源审计值保存。
`moneyflow` 按固定代码池抓取主动买卖单历史，将万元精确转换为元，并按官方更新时间设置为
上海交易日 19:00 可用；17:30 信号因此只能读取前一交易日及更早数据。固定范围、代码 Hash、
内容 Hash 和可用时点策略共同组成不可变快照。
`daily_basic` 同样按固定池形成不可变快照，官方 15:00–17:00 更新的数据保守按 17:00
可用；PE 亏损空值通过独立缺失标记进入模型，不把缺失伪装成正常估值。
`status` 分别维护无重叠名称/ST 区间和独立 `suspend_d` 日证据。审计阶段只接受 Tushare
停牌证据解释缺失 K 线。详见 `docs/prediction-data-bootstrap.md`。

## WebSocket 行情推送（`/ws/v1`）

调度器把数据源刷新进内存缓存；一个异步推送循环每 `WS_PUSH_SECONDS`（默认 3s）把订阅主题的最新缓存推给客户端（只读缓存、不发起网络请求，故不阻塞）。

- 连接：`ws://localhost:8000/ws/v1`（可选 `?token=<ws JWT>`；浏览器经 `GET /auth/ws-ticket` 领取最长 120 秒短时票，普通 access JWT 不接受）
- 客户端 → 服务端：`{"type":"subscribe","payload":{"topics":[...]}}` / `unsubscribe` / `{"type":"ping"}`
- 服务端 → 客户端：`{"type":"update","topic","payload","timestamp"}` / `pong` / `subscribed` / `welcome` / `error`
- 主题：`market.indices`（指数概览）、`market.quote.<code>`（如 `market.quote.600000.SH`）

浏览器控制台快速验证：

```js
const ws = new WebSocket('ws://localhost:8000/ws/v1');
ws.onmessage = (e) => console.log(JSON.parse(e.data));
ws.onopen = () => ws.send(JSON.stringify({ type: 'subscribe', payload: { topics: ['market.indices', 'market.quote.600000.SH'] } }));
```

前端已提供 `src/lib/ws/marketSocket.ts`（自动重连/心跳）与 `src/hooks/useMarketSocket.ts`，Phase 1 看盘页直接复用。

## AI 看盘问答（DeepSeek 工具层，`POST /api/v1/ai/chat`）

DeepSeek 通过 function calling 调用工具（`get_market_overview` / `get_quotes` / `get_kline` / `search_instruments`）取**真实落库/缓存数据**作答，流式 SSE 输出。内置合规守卫：不杜撰、缺数据明说、不输出确定性买卖指令、附免责声明。

- 前置：`.env` 配置 `DEEPSEEK_API_KEY`；浏览器经同源 Cookie 鉴权，脚本可用 Bearer access token。
- 响应：`text/event-stream`，每帧 `data: {"delta": "..."}`，结束 `data: [DONE]`。

```bash
# Cookie 会话（浏览器同源 /api/v1）或脚本 Bearer
curl -N -X POST localhost:8000/api/v1/ai/chat \
  -H "Authorization: Bearer <access-token>" -H 'Content-Type: application/json' \
  -d '{"messages":[{"role":"user","content":"上证指数现在多少？600000 今天表现如何？"}]}'
```


### 沪深历史缺口回填

在 backend 目录运行，使用当前环境的 PostgreSQL 连接。下载证券基础表时应包含期间退市的证券。按股票上市日和退市日裁剪交易日，优先自选股，再处理配置的指数和其他股票。清单按当前查询结果生成，不能单独作为历史时点股票池。

```bash
mkdir -p artifacts/eod-20261214
python -m scripts.backfill_free_history --start 2023-12-14 --end 2026-12-14 \
  --catalog artifacts/eod-20261214/basic.json --fetch-catalog \
  --log artifacts/eod-20261214/progress.jsonl
python -m scripts.backfill_free_history --start 2023-12-14 --end 2026-12-14 \
  --catalog artifacts/eod-20261214/basic.json --apply \
  --log artifacts/eod-20261214/progress.jsonl
```

- 第一条 Python 命令只保存清单并预览范围。第二条会向数据库追加缺失行和覆盖审计。请在已有任务退出后再重跑。可用 `--codes 000001.SZ 600000.SH` 仅处理指定代码。
- 区间内已知停牌且无日线的交易日按停牌统计。盘中临停保留当天有效行情。新数据使用未复权价格，后复权因子按原有基准和 BaoStock 累计因子变化率计算。已有状态与新 ST 证据冲突时保留原记录并记录异常。指数跳过已经锁定的快照日期，数量见 `protectedSessions`。
- JSONL 每个标的一行，`n` 表示本轮进度，`daily` 与 `adjust` 表示本次新增行数，`skipped` 表示无需补采或区间内无交易日，`error` 表示需复核。连续 10 个异常自动停止。重跑时按数据库实际缺口恢复。脚本不会生成付费源历史快照或启动模型训练。

### 轻量盘后研究

在本地 backend/.env 设置 `LIGHT_MODE=true`，用 `python -m app.cli migrate` 升级数据库后启动应用。拆分部署时 API 和 worker 需要相同设置。单体模式在应用运行时执行调度。默认配置示例保持关闭，切回时设置 `LIGHT_MODE=false` 并重启。旧行情、早报、模拟记录和历史回测功能均保留。

- 轻量模式自动使用盘后行情，停用实时抓取、盘中订单撮合、长期预测训练调度和演化调度。历史回填脚本仍可人工调用，不会自动续跑。
- 16:30 和 20:30 仅同步当日市场缺口。19:30 自选股按需补齐最近 120 个交易日，保留已锁定快照。普通股票日线展示最近 5 个交易日，资金流取 20 个交易日，财务取最新 8 个报告期，新闻取近 30 天。窗口控制补采和常用查询，不会删除更早的数据。历史时点查询仍按可用时间筛选。
- 21:15 和 23:15 按上海交易日运行，先核验到期样本，再尝试写入当日唯一名单。至少 90% 的在市股票需有连续五日有效数据。取五日价格变化、当日成交额相对前四日均值的倍数、最大日内振幅三个排名的等权和，排除当日最高价与最低价相同的标的，记录规则前五名。使用未复权价格，除权可能影响排序。
- 默认 `LIGHT_AI_ENABLED=false`。此时自动早报使用本地数据摘要，自动选股只运行规则。开启后将候选池前 15 名的数字指标交给同一已配置模型，分别从动量、成交额、波动风险三个角度独立评议。至少两票入选，最多五只。自动评议和模型早报会产生模型费用，手动聊天使用原有配置。
- 验证只用下一个交易日的开盘价和收盘价。缺数据、停牌或一字板时整期保持待验证，不跨日替代。规则和 AI 分开统计正收益样本占比、每日等权复合毛收益和最大回撤。该指标是观察组合的价格表现，未模拟费用、滑点、真实成交或 A 股 T+1 卖出限制。不会发单或自动训练。
- 行情页、早报和登录后的 `GET /api/v1/market/forward-review` 可查看结果。`python -m app.cli forward-review` 只读，附加 `--run` 可在当日收盘后手动执行一次。缺口过大时返回 `insufficient_data`，不会事后补造关注名单。
