# 客渡跳板潮相标定

芦港短渡运营站靠泊班的纯后端工作流。靠泊时记录潮相分钟和跳板高度。同一个潮周期首尾在原表中相距最远，风浪会留下孤立摆动，轮班人员难以按潮相核对跳板量程。向靠泊交班程序提供周期特征、基准高度、观测残差和过量程复查名单。

## 本机启动

```bash
cp .env.example .env
docker compose up -d --build --wait
curl --fail http://127.0.0.1:18252/healthz
curl --fail http://127.0.0.1:18252/api/workflow
```

直接访问 API 使用端口 19252，通过网关使用 18252，PostgreSQL 映射至 17752。所有对外端口绑定到回环地址。`/openapi.json` 提供请求与响应结构。Redis、PostgreSQL、API、后台作业和 Nginx 网关各自带健康检查。

首次启动会按 `SEED_DEMO=true` 准备 `ramp-calibration-pier2.csv` 的合成观测及三种角色。可在容器里执行 `docker compose exec -T backend python -m scripts.seed_demo` 重跑装载。密码 `Local-ramp-2026!` 仅供本地演示。非演示部署应设置独立的 `JWT_SECRET` 和 `POSTGRES_PASSWORD`，禁用 `SEED_DEMO`，并按部署环境配置 TLS。手工清理使用 `docker compose down`。只有明确要清除本地数据时才加 `-v`。

| 用户 | 角色权限 |
|---|---|
| analyst | 导入观测、提交计算、浏览并下载已发布产物 |
| reviewer | 审核门槛、记录最终结论、读取审计、下载已发布产物 |
| reader | 查看观测、运行摘要和已发布产物 |

## 按班次交接

1. 分析员在 08:30 从 `POST /api/auth/login` 获得令牌。
2. 值班员通过 `GET /api/ramp-cycles` 定位 `ramp-calibration-pier2.csv`。自有批次通过 `POST /api/ramp-cycles` 以名称和 JSON 行导入。CSV 文件通过 `POST /api/ramp-cycles/csv?name=<文件名>` 上传，请求类型为 `text/csv`。
3. 通过 `POST /api/runs` 提交 `dataset_id` 及可选 `parameters`。重复请求复用 `Idempotency-Key`。
4. 运行从 `queued` 进入 `running`，最终保存 `succeeded` 或 `failed`。使用 `GET /api/runs/{id}` 获取结果。通过 `GET /api/runs/{id}/triage` 分页取得待复核项。
5. 审核员检查 傅里叶谐波编码 指标 `holdout_mae_cm`。门槛为 ≤ 8.5，低质量输出只能拒绝。
6. 审核员向 `PUT /api/runs/{id}/review` 写入 `approve` 或 `reject` 及说明。
7. 下游从 `GET /api/runs/{id}/release` 取带输入 SHA-256 的发布清单，并从同前缀的 `release.csv` 获取观测级或特征级交付。

登录请求样例

```bash
curl --fail http://127.0.0.1:18252/api/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"analyst","password":"Local-ramp-2026!"}'
```

后续请求需提供 `Authorization: Bearer <access_token>`。读接口使用 `limit`、`offset` 分页。数据名称在同一工程内唯一，重复上传相同内容返回同一批次 ID。

## 下游接口

批准后可从 `GET /api/runs/{id}/release/feature-vector` 获取可选列特征投影。下游可按 `mode=all|routine|review` 筛选，并以 `limit` 和 `offset` 分页。每次分页都返回发布批次 SHA-256。

## 观测与算法

每行均需提供批次内唯一的 `id`。范围、参数默认值和错误由 `/api/workflow` 与 API 共同约束。

| 字段 | 输入范围 |
|---|---|
| `tide_minute` | 0–744 |
| `ramp_height_cm` | 0–400 |

调优字段为 `harmonics`。可查阅 `backend/src/domain/algorithm.py` 中的拟合、指标和导出字段。`fixture.py` 固定模拟数据随机种子，作业保存输入哈希及算法参数。演示数据用于验证代码和交接流程，门槛为该模拟团队的验收设置。

## 换潮位钟后的放单（换钟放单）

靠泊班换上新的潮位钟后，已获批曲线仍按旧钟读数解释，不重算曲线。换钟放单把新钟读数按“同一潮次唯一的分钟偏移”换算回旧钟坐标，并决定是否另放复查单。规则在 `backend/src/domain/clockchange.py` 与 `backend/src/domain/ledger.py` 中唯一实现，存储层只做事务持久化。

判定口径：

1. 同一潮次共用一个分钟偏移；时钟按 745 分钟一个周期首尾回绕。迟到的对钟记录各给一个偏移范围，所有范围取交集得到当前“可行偏移”，后到的对钟只会收窄交集。
2. 旧钟已领的复查照做，继续占住原分钟；落在原量程内的新钟读数由原曲线流程覆盖，不另放单。
3. 新钟分钟只有在**所有可行偏移下都超原量程、且回绕后的目标分钟都没被领过**时才放单。
4. 偏移交集无解，或不同偏移下判定分歧（部分可放、部分在量程内或撞占用），一律挂起；后续对钟收窄或占用变化会自动重判挂起单。已放单若因新对钟/新占用失去依据，会撤回并把补录回挂，原单号不复用。
5. 补录与领单并发时，以潮次行锁（`SELECT ... FOR UPDATE`）串行化，按落账那一刻的可行偏移与占用判定。
6. 按单号可回读领单时的曲线、可行偏移依据、占用分钟与完整事件线索（`lineage`）。

接口（写操作限 analyst，领单限 reviewer，读接口任意已登录角色）：

| 方法与路径 | 作用 |
|---|---|
| `POST /api/clock-cycles` | 登记潮次，绑定一条**已审核通过**的曲线运行，原量程取该曲线观测分钟 |
| `POST /api/clock-cycles/{id}/syncs` | 录入一条迟到对钟偏移范围（端点可空表示开区间） |
| `POST /api/clock-cycles/{id}/legacy-claims` | 导入旧钟已领复查，占住原分钟 |
| `POST /api/clock-cycles/{id}/backfills` | 新钟补录落账，返回 released/suspended/in_range/conflict |
| `POST /api/clock-cycles/{id}/orders/{no}/claim` | 领单；落账时按当前偏移与占用再校验并固化依据 |
| `GET /api/clock-cycles/{id}/orders/{no}` | 按单号回读曲线与偏移依据、占用分钟、线索 |
| `GET /api/clock-cycles/{id}` | 潮次视图：可行偏移、对钟范围、占用分钟、单据/补录计数 |

补录与单据状态、可行偏移、对钟范围分别落 `clock_backfills`、`clock_orders`、`clock_syncs` 表，事件线索落 `clock_events`，迁移见 `backend/migrations/003_*.sql` 与 `004_*.sql`。

## 测试

纯后端规则与编排均有 pytest 覆盖，内存仓库版本无需 PostgreSQL/Redis：

```bash
cd backend
python -m pytest -q
```

- `tests/test_clockchange.py`：回绕、范围交集、三态判定、放单/挂起/撤回、并发串行化等领域规则。
- `tests/test_clock_service.py`：回放重建账本、差异落库、领单复核、按单号回读的服务编排。
- `tests/test_clock_http.py`：FastAPI 路由、鉴权角色、入参校验与端到端状态流转。

## 源码

- `backend/src/domain/` 定义观测、算法、复核门槛和样本。
- `backend/src/routes/`、`schemas/`、`services/`、`models/` 分别处理 HTTP、数据结构、业务和查询。
- `backend/src/worker.py` 执行后台任务。PostgreSQL 保存队列和领取租约，Redis 加速唤醒并执行请求配额。
- `backend/migrations/` 保存数据库约束。角色、作业状态及审核枚举同时见 `backend/src/enums.py`。

本地开发可在宿主机运行 Python 3.11。安装 `backend/requirements.txt` 并设置 `DATABASE_URL`、`REDIS_URL`、`JWT_SECRET` 后，在 `backend/` 执行 `uvicorn src.app:app` 及 `python -m src.worker`。也可以直接通过 Compose 验证完整工作流。

License: MIT
