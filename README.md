# 单孔岩芯补取定位系统（FastAPI + SQLite + Docker Compose）

化验室按孔深补取岩芯时，切样员需要凭**箱号 + 唯一段号 + 段内实物刻度**找到可切位置。
本系统以整数毫米、半开区间 `[起点, 终点)`（含首不含尾）建模芯段与切样，提供：

- 芯段登记：箱号、唯一段号、芯段实长、孔深起点；同孔芯段按孔深不得重叠；
- 补取定位：给定起止孔深，返回**缺芯 / 已取 / 可取**三类区间；已取与可取区间带
  `box_no`、`segment_no`、`scale_start_mm/scale_end_mm`（段内刻度，从 0 起）；
- 切样登记：凭段号与段内刻度区间登记已切芯料，碰到已取部分（或本笔内重叠）**整笔退回**；
- 孔深起点成批校深：先 `preview` 核对、再 `apply` 生效；校正后若出现重叠则**整批退回**；
  核对期间切样登记照常；生效后已取位置按段内刻度自动换算到新孔深；
- 每次定位查询在**单个 SQLite 只读事务**内读取同一时刻的孔深起点与取样记录；
- 数据落 SQLite，Docker Compose 一键启动，`/docs`（Swagger UI）可直接演示完整流程。

---

## 一、需求对照

| 任务要求 | 实现位置 | 自测覆盖 |
| --- | --- | --- |
| FastAPI 单孔补取定位 | `app/main.py`、`app/services.py::compute_location` | `tests/test_api.py` |
| 登记箱号、唯一段号、芯段实长、孔深起点 | `POST /api/v1/segments`（`schemas.SegmentCreate`） | `test_register_segment_fill_gap_then_overlap_rejected` |
| 芯段按孔深不得重叠 | 写事务内全量两两判交，冲突返回 409 及双方区间 | 同上 + 演示第 5 步 |
| 整数毫米、含首不含尾、段内刻度从零起 | `app/intervals.py` 统一半开整数区间；刻度映射 `孔深=起点+刻度` | `tests/test_intervals.py`（6 项） |
| 给出起止孔深，返回缺芯/已取/可取 | `GET /api/v1/holes/{code}/location?start_mm=&end_mm=` | 分区不变量、裁剪、纯缺芯等用例 |
| 已取/可取带箱号、段号、段内刻度 | `LocatedIntervalOut`（`box_no/segment_no/scale_*`，已取还带 `sample_ids/codes`） | `test_location_seed_partition_and_known_intervals` |
| 已切芯料凭段号和刻度登记，碰到已取整笔退回 | `POST /api/v1/samples` 与原子批量 `POST /api/v1/samples/batch` | 重叠 409、越界 400、批量回滚、同刻并发只成一笔 |
| 孔深起点成批校正，重叠整批退回 | `POST .../depth-corrections/preview` 与 `POST .../depth-corrections`（单事务重校验 + 回滚 + 审计表） | 合法平移、非法整批回滚、多页批次冲突 |
| 核对校深期间照常登记切样 | preview 不落库、不持锁；登记与校深均用 `BEGIN IMMEDIATE` 串行写 | `test_registration_works_during_correction_workflow` + 4 线程并发混合测试 |
| 校深生效后已取位置随芯段换算到新孔深 | 切样只存段内刻度，查询时用当前 `depth_start_mm` 换算 | `test_apply_valid_correction_shifts_taken_positions`（`[800,900)`→`[810,910)`，刻度不变） |
| 每次查询按同一时刻的孔深和取样记录出结果 | 每请求一连接，定位在单个 `BEGIN` 事务内读完全部数据；响应带 `generated_at` 与 `depth_revision` | 并发校深/登记/查询下的快照不变量测试 |
| 数据存 SQLite | `app/database.py`（WAL、busy_timeout、外键、CHECK 约束），文件路径 `CORE_DB_PATH` | 全部测试使用临时库 |
| Docker Compose 启动、/docs 演示 | `Dockerfile`、`docker-compose.yml`、启动种子 `app/seed.py`、`scripts/demo_flow.sh` | Compose YAML/Dockerfile 静态校验；脚本对真实服务跑通 |
| 交付前核对改动并自测，写明功能/实测/待补 | 本 README + `docs/selftest-run.log` + `docs/demo-run.log` | 28 项 pytest 全绿、演示脚本 15 步通过、独立不变量校验通过 |

---

## 二、已实现功能清单

1. **钻孔管理**：`GET/POST /api/v1/holes`、`GET /api/v1/holes/{code}`；启动自带演示孔 `ZK-01`，也可新建其他孔（不同孔的孔深互不影响）。
2. **岩芯箱视图**：`GET /api/v1/boxes`（箱号、芯段数、累计实长）、`GET /api/v1/boxes/{box_no}/segments`——切样员按箱找段、读实物刻度。
3. **芯段登记**：`GET/POST /api/v1/segments`、`GET /api/v1/segments/{segment_no}`（含该段全部切样）。
   - `segment_no` 全局唯一（主键）；`length_mm>0`、`depth_start_mm>=0` 均有 Pydantic 与 SQLite CHECK 双重约束；
   - 同孔芯段半开区间相交即 `409 SEGMENT_OVERLAP`，响应给出候选区间、冲突段（箱号/段号/双方孔深区间）与交集。
4. **补取定位**：`GET /api/v1/holes/{hole_code}/location`。
   - 输出 `missing`（缺芯，仅孔深区间）、`taken`（已取，合并同段相交/相邻记录并附 `sample_ids/sample_codes`）、`available`（可取，芯段扣除已取后的剩余刻度区间）；
   - 每条区间含 `depth_start_mm/depth_end_mm/length_mm`；已取/可取另含 `box_no、segment_no、scale_start_mm、scale_end_mm`；
   - `summary` 给出三类长度与 `partition_complete`（三类长度之和必须等于查询长度）；
   - 查询窗可任意裁剪，区间与刻度均按裁剪后的实际范围输出。
5. **切样登记**：
   - `POST /api/v1/samples`：单条 `{segment_no, scale_start_mm, scale_end_mm, sample_code?, operator?, note?}`；
   - `POST /api/v1/samples/batch`：一笔多条，库内冲突、批内互撞、样号重复、刻度越界任一发生即**整个事务回滚**；
   - 相邻区间（如 `[100,200)` 与 `[200,250)`）按半开语义允许；`scale_end_mm` 不得超过芯段实长。
   - `GET /api/v1/samples?segment_no=&hole_code=` 返回记录及其**当前孔深换算**。
6. **孔深校深批次**：
   - `POST .../depth-corrections/preview`：只试算不落库，返回每段 `old/new/delta`、套用后的全孔区间与 `conflicts`（`valid:false` 时 HTTP 仍 200，便于 /docs 核对）；
   - `POST .../depth-corrections`：`BEGIN IMMEDIATE` 事务内以**当前最新状态**重算重叠，合法则写批次/明细审计表、更新起点、`holes.depth_revision+1`；非法抛 `409 CORRECTION_OVERLAP` 并回滚整批；
   - `GET .../depth-corrections` 与 `GET /api/v1/depth-corrections/{id}` 查审计历史。
7. **一致性与并发**：
   - 定位查询单连接单只读事务快照；响应回显 `generated_at`（UTC）与 `depth_revision`；
   - 所有写操作 `BEGIN IMMEDIATE` + `busy_timeout=20s` + WAL，校验与插入在同一写锁内，多线程/多请求下查重叠无竞态；
   - 同步路由在路由函数内自建/关闭 SQLite 连接，规避连接跨线程使用问题（自测中发现并修复，见第五节）。
8. **部署与演示**：多阶段语义的 `Dockerfile`（python:3.12-slim、非 root 用户、健康检查）、`docker-compose.yml`（命名卷持久化 `/data/core.db`、端口 8000、健康检查、重启策略）；首次启动幂等写入演示数据；`/docs` 为中文 Swagger UI，接口带中文说明与示例。

---

## 三、区间与换算语义（全系统统一）

- 所有长度/刻度/孔深均为**整数毫米**；区间一律半开 `[start, end)`，含首不含尾。
- 芯段 `S`：实长 `L`，孔深起点 `D`（段内刻度 `0` 对应的孔深），占据孔深 `[D, D+L)`；
  段内刻度 `t ∈ [0, L)` 对应孔深 `D + t`。
- 切样 `C` 只保存**段内刻度区间** `[s0, s1)`（不固化孔深），其孔深区间恒为
  `[D_current + s0, D_current + s1)`。因此校深修改 `D` 后，已取/可取位置“随芯段换算”，
  无需改动任何取样记录。
- 任意查询窗 `[Q0, Q1)` 的结果三分：
  - 缺芯 = `[Q0,Q1) − 全部芯段覆盖并集`；
  - 已取 = 各芯段内切样刻度映射到孔深后的并集（展示时合并相邻/相交项）；
  - 可取 = 芯段覆盖（裁剪到查询窗）− 该段已取并集。
  三者长度之和恒等于 `Q1−Q0`（`summary.partition_complete=true`）。

### 演示种子（启动自动写入，库文件为空时）

| 箱号 | 段号 | 实长 mm | 初始孔深起点 | 种子已取刻度 |
| --- | --- | --- | --- | --- |
| BX-01 | SEG-ZK01-01 | 600 | 0 | `[100,200)` SMP-ZK01-001；`[400,450)` SMP-ZK01-002 |
| BX-02 | SEG-ZK01-02 | 500 | 750 | `[50,150)` SMP-ZK01-003（孔深 `[800,900)`） |
| BX-03 | SEG-ZK01-03 | 400 | 1300 | 无（整段可取） |

查询 `[0,1700)` 初始即得：缺芯 `[600,750)`（150）+ `[1250,1300)`（50）= 200 mm；
已取 250 mm；可取 1250 mm。

---

## 四、数据模型（SQLite）

- `holes(code PK, name, depth_revision, created_at)`：钻孔与校深版本号；
- `boxes(box_no PK, note, created_at)`：岩芯箱；
- `segments(segment_no PK, hole_code FK, box_no FK, length_mm CHECK>0, depth_start_mm CHECK>=0, created_at)`，
  索引 `(hole_code, depth_start_mm)`、`(box_no)`；
- `samples(id PK, sample_code UNIQUE NULLS 可重复, segment_no FK, scale_start_mm, scale_end_mm, operator, note, created_at)`，
  CHECK 保证 `0<=s0<s1`；
- `depth_corrections(id PK, hole_code FK, reason, operator, status, revision_after, created_at)`；
- `depth_correction_items(id PK, correction_id FK ON DELETE CASCADE, segment_no, old/new_depth_start_mm, delta_mm)`。

连接启用 `PRAGMA journal_mode=WAL`、`foreign_keys=ON`、`busy_timeout=20000`；
数据库路径由环境变量 `CORE_DB_PATH` 控制（容器内 `/data/core.db`，挂命名卷 `core-sampling-core-data`）。

---

## 五、启动与演示

### 5.1 Docker Compose（交付主路径）

```bash
cd /workspace
docker compose up --build          # 构建并启动，首次自动建表+写入 ZK-01 演示数据
# 浏览器打开 http://localhost:8000/docs （Swagger UI，可直接 Try it out）
# 健康检查：curl http://localhost:8000/health
docker compose logs -f             # 看日志
docker compose down                # 停止
docker compose down -v             # 停止并删除数据卷（重置演示数据）
```

容器内健康检查调用 `/health`；Compose 自带 healthcheck，`docker ps` 可见 healthy。

### 5.2 本地直接运行（无 Docker 时）

```bash
cd /workspace
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
# 另开终端跑演示脚本（脚本用 curl + python3 -m json.tool）：
BASE=http://127.0.0.1:8000 bash scripts/demo_flow.sh
# 或只做不变量核对：
python3 scripts/verify_location.py http://127.0.0.1:8000 ZK-01 0 1700
```

### 5.3 自动化自测

```bash
pip install -r requirements-dev.txt   # pytest、httpx、PyYAML
pytest -q                              # 28 项：功能 18 + 并发 4 + 区间数学 6
```

并发用例由 `tests/conftest.py` 拉起真实 `uvicorn` 子进程（127.0.0.1:8765 + 临时库），
用多线程 HTTP 验证写串行化与查询快照不变量。

### 5.4 /docs 演示脚本的 15 步（`scripts/demo_flow.sh`，实测日志 `docs/demo-run.log`）

1. `/health`、`/`；2. 钻孔/箱列表与 `BX-02` 箱内段；
3. 查 `ZK-01 [0,1700)` 三类区间；
4. 登记芯段 `SEG-ZK01-04`（BX-04，150 mm，起点 600）填满缺口 → **201**；
5. 登记与 SEG-01 重叠的 `SEG-DEMO-BAD [500,600)` → **409 SEGMENT_OVERLAP**；
6. 在可取区间登记补取切样 `SEG-ZK01-03` 刻度 `[100,200)`（孔深 `[1400,1500)`）→ **201**；
7. 对已取 `[150,250)` 再登记 → **409 SAMPLE_OVERLAP**，并指出交集刻度 `[150,200)`；
8. 批量两笔互撞 → **409**，随后查询确认两条均未落库（整批退回）；
9. preview 校深 `SEG-ZK01-02 750→760`（+10）→ `valid:true`；
10. **核对期间**登记 `SEG-ZK01-03 [250,300)` → **201**；
11. preview 非法校深 `SEG-ZK01-02→1200`（与 SEG-03 `[1300,1700)` 重叠）→ `valid:false`；
12. 生效该非法批次 → **409 CORRECTION_OVERLAP**，起点不变、版本不增、无历史；
13. 生效合法批次 `750→760` → **201**，`revision_after:1`；
14. 重新查询 `[0,1700)`：SMP-ZK01-003 孔深由 `[800,900)` 平移到 **`[810,910)`**（刻度仍 50–150）；
    缺芯变为 `[750,760)` 与 `[1260,1300)`；summary `missing=50 / taken=400 / available=1250`，
    `partition_complete=true`；
15. 校深审计历史与 `BX-02` 箱视图（SEG-02 新起点 760）。

---

## 六、API 一览（前缀 `/api/v1`，交互文档 `/docs`）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查（执行 `SELECT 1`） |
| GET | `/` | 服务信息与文档入口 |
| GET/POST | `/api/v1/holes` | 钻孔列表 / 登记钻孔 |
| GET | `/api/v1/holes/{code}` | 钻孔详情（含 revision、段/样计数） |
| GET | `/api/v1/boxes` | 岩芯箱列表 |
| GET | `/api/v1/boxes/{box_no}/segments` | 箱内芯段（找实物刻度） |
| GET/POST | `/api/v1/segments` | 芯段列表（`hole_code/box_no` 过滤）/ 登记 |
| GET | `/api/v1/segments/{segment_no}` | 芯段详情 + 切样 |
| GET/POST | `/api/v1/samples` | 切样列表（`segment_no/hole_code`）/ 单笔登记 |
| POST | `/api/v1/samples/batch` | 原子批量登记（冲突整笔退回） |
| GET | `/api/v1/holes/{code}/location?start_mm=&end_mm=` | **补取定位主接口** |
| POST | `/api/v1/holes/{code}/depth-corrections/preview` | 校深批次试算核对 |
| POST | `/api/v1/holes/{code}/depth-corrections` | 校深批次生效（重叠整批退回） |
| GET | `/api/v1/holes/{code}/depth-corrections` | 校深历史 |
| GET | `/api/v1/depth-corrections/{id}` | 校深批次明细 |

统一错误体：`{"error":{"code":"...","message":"...","details":{...}}}`，
业务冲突为 `409`（`SEGMENT_OVERLAP / SAMPLE_OVERLAP / CORRECTION_OVERLAP / SEGMENT_EXISTS / HOLE_EXISTS / SAMPLE_CODE_EXISTS`），
资源不存在 `404`，刻度越界/区间非法 `400`，请求体约束 `422`。

---

## 七、实测结果（本交付环境真实执行）

**环境**：Linux x86_64，Python 3.11.2（系统无 pip/venv，且沙箱无 Docker CLI/守护进程）；
为完成本地自测，将 `fastapi==0.165.0、uvicorn[standard]==0.55.0、pydantic==2.14.4、
httpx==0.29.0、pytest==9.2.0、PyYAML==6.0.2` 安装到 `/tmp/pydeps` 后以
`PYTHONPATH=/tmp/pydeps:/workspace` 运行；容器内依赖以 `requirements.txt` 为准（同版本）。

1. **静态检查**：`python3 -m py_compile app/*.py tests/*.py` 通过；
   `bash -n scripts/demo_flow.sh` 通过；`docker-compose.yml` 经 PyYAML 解析通过
   （1 个服务 `core-sampling-location`、1 个命名卷、端口 `8000:8000`、healthcheck 完整）；
   `Dockerfile` 关键指令（基础镜像、依赖层、`COPY app`、`EXPOSE 8000`、`HEALTHCHECK`、
   uvicorn CMD）核对存在。
2. **自动化测试**：`python3 -m pytest tests/ -v` → **28 passed in 4.63s**
   （完整输出归档 `docs/selftest-run.log`）。修复后连续多轮执行均为 22/28 全绿、无 flaky：
   - `tests/test_api.py` 18 项：种子分区与精确区间、查询裁剪、纯缺芯、404/400、
     登记后转已取、重叠拒绝且不写入、相邻允许、刻度越界/422/未知段、批量原子回滚、
     样号唯一、芯段填缺口/重叠/段号重复、跨孔隔离、校深 preview 合法与非法、
     非法批次整批回滚（起点/版本/历史均不变）、合法校深平移已取孔深、核对期间登记；
   - `tests/test_concurrency.py` 4 项（真实 uvicorn 子进程 + 线程池）：
     20 个互不相交切片并发全部 201（共 20 条、长度合计 2000）；
     12 线程同刻同区间仅 1 笔 201、其余 11 笔 409、库内仅 1 条；
     10 切片登记 + 1 次校深 + 4 个循环查询并发，无错误，所有查询 `partition_complete`
     且同一响应内同段换算原点唯一，终态校深到 70100、整段 1000 mm 全部已取；
     两个并发合法校深串行生效、审计均落库；
   - `tests/test_intervals.py` 6 项：半开相邻不重叠、合并、扣除缺口/已取/越界切口、长度不变量。
   并发夹具服务器日志统计 78 个请求：`200×29、201×38、409×11`，**无 500、无 Traceback**。
3. **端到端演示**：以全新库 `CORE_DB_PATH=/tmp/demo-core.db` 启动
   `uvicorn app.main:app --port 8000`，运行 `scripts/demo_flow.sh` → **退出码 0**，
   完整输出归档 `docs/demo-run.log`（1027 行）。脚本自身记录的 20 个请求块状态码为
   `200×12、201×4、409×4`，与 15 步预期逐一吻合（4 个 409 分别为：芯段重叠、
   切样撞已取、批量内冲突、非法校深批次）；
   - 初始定位 `[0,1700)`：`missing=200 / taken=250 / available=1250`，`partition_complete=true`；
   - 演示后（补登 2 条切样、补登 SEG-04、校深 +10）：独立校验脚本
     `python3 scripts/verify_location.py` 输出
     `missing=50mm taken=400mm available=1250mm query=1700mm`、
     `intervals: missing=2 taken=5 available=9`、**VERIFY OK**；
   - 校深平移实测：`SMP-ZK01-003` 刻度 `[50,150)` 不变，孔深 `[800,900)` → `[810,910)`；
   - 四类 409 响应均带结构化 `details`（冲突双方、交集区间、批次内下标），
     被拒操作经后续 GET 证实未落库。
4. **/docs 可用性**：运行中服务 `GET /docs` → 200；`/openapi.json` → 标题
   “单孔岩芯补取定位 API 1.0.0”，14 个路径全部注册；测试中 TestClient 亦断言 `/docs` 与 schema。
5. **自测中发现并修复的真实缺陷**：初版用 FastAPI yield 依赖持有每请求 SQLite 连接，
   同步生成器依赖的进入/退出与同步路由可能落在 anyio 线程池的不同线程，并发下触发
   `sqlite3.ProgrammingError: SQLite objects created in a thread...`（20 并发时 17 个 500，
   且子进程日志管道未排空曾导致后续请求超时）。修复为：路由函数内用
   `database.connection()` 上下文在同一工作线程开闭连接；测试夹具将子进程日志重定向到文件。
   修复后 28 项测试与并发风暴全部通过。

> 说明：本沙箱未安装 Docker/容器运行时，因此**镜像构建与 `docker compose up` 未在本机实际执行**；
> Compose 配置与 Dockerfile 已通过语法/指令静态校验，应用本身已用与容器内相同的依赖版本
> （requirements.txt 锁定版本）经 uvicorn 真实运行并完成全流程自测。请在有 Docker 的环境
> 执行 `docker compose up --build` 做最终复验（预期与本地 uvicorn 结果一致）。

---

## 八、交付前核对

- 交付文件（均在 `/workspace`，初始 git 提交为空，以下为本次新增；`.gitignore` 已忽略
  `__pycache__/、.pytest_cache/、*.db*、data/、.venv/`）：
  - 应用：`app/`（`main.py、services.py、database.py、intervals.py、schemas.py、seed.py、config.py、errors.py`）；
  - 部署：`Dockerfile、docker-compose.yml、.dockerignore、requirements.txt、requirements-dev.txt、pyproject.toml`；
  - 测试与脚本：`tests/`（4 个文件 28 用例）、`scripts/demo_flow.sh`、`scripts/verify_location.py`；
  - 证据与说明：`README.md`、`docs/selftest-run.log`、`docs/demo-run.log`。
- 已核对：无数据库文件或 `data/` 目录进入交付树；所有路由经 OpenAPI 与真实 HTTP 双重验证；
  测试使用临时 SQLite 库，不污染演示数据；演示服务器已停止、端口 8000 已释放。
- 按约定未自动创建 git 提交；如需我提交到 `main`（或新开分支）并附 Co-Authored-By 信息，告知即可。

---

## 九、待补项 / 已知限制

1. **Docker 实机构建未在本沙箱执行**（环境无 docker）；需在带 Docker Compose 的环境跑一次
   `docker compose up --build` 与 `pytest`（容器外或开发容器内）做最终签收。
2. 暂无认证/授权与操作审计界面：`operator` 为自由文本，校深批次有审计表，切样仅有
   `created_at/operator/note`，没有修改/删除/纠错接口与变更历史；真实投产建议加登录、
   角色（切样员/校深员/管理员）与操作留痕。
3. 未做独立前端页面；演示入口是 FastAPI 自带 `/docs`（任务要求）与 JSON API，
   `scripts/demo_flow.sh` 可脚本化走查。
4. Schema 演进目前靠 `CREATE TABLE IF NOT EXISTS`；后续加字段需要引入迁移（如 Alembic 或版本化 DDL）。
5. SQLite + WAL + `BEGIN IMMEDIATE` 对单孔/单项目级并发足够（自测 20 并发写无丢失）；
   若多钻孔高并发或多副本部署，建议迁移 PostgreSQL（区间判交逻辑在 Python 层，SQL 仅做存取，迁移成本低）。
6. 时间戳以 SQLite `datetime('now')`/UTC 存储与返回；容器设置了 `TZ=Asia/Shanghai` 但不改变 SQLite 的 UTC 基准，
   如需本地时区展示可在前端转换或统一加时区字段。
7. 登记模型支持“刻度区间”；若现场习惯只报一个切点刻度加样长，可再加
   `scale_mm + length_mm` 的录入适配层（底层仍归一成半开区间）。
