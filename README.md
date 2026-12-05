# 双色提花返工助手

试织双色提花时，若发现浮线过长或藏线叠位，本工具计算**最少要拆几行**并给出补织针位。

## 规则建模

- 方格图每行 W 针、共 n 行（最多 24 行 × 16 针），两个不同的非空白字符代表两色。
- 每个连续同色针段的**两端边界是天然固线点**（布边或异色段交界）。
- 段内可加藏线点（只允许段内针缝，边界缝不能录）。
- 相邻固线点之间的跨针数不得超过设定的浮线上限 L。
- 相邻两行不得在同一针缝藏线。
- 目标（字典序）：
  1. 尽量多保留从首行起的连续已织行（即最少拆行）；
  2. 在该前提下，使补织各行的藏线总数最少。

求解器 `app/solver.py` 用自底向上的子集（SOS）动态规划在掩码空间
`2^(W-1)` 上求全局最优，天然支持“前缀保留失败后继续向前拆行”的回溯，
24×16 最坏规格实测约 0.6 秒。

## 功能

- 粘贴等宽双色方格图、设置 L，SQLite 持久化图样/实录/方案。
- 逐行录入实织藏线针缝（段边界缝与针幅外录入会被拒绝；
  浮线超限、相邻行同缝等“返工理由”允许如实记录，由求解器判定拆除）。
- **渐进拆行提示（返工页优化）**：完整针位方案尚未算出时，`diagnose_hints`
  立即给出拆行链——图样有解且实录存在浮线超限/相邻行同缝时，先标出
  **从第一处违规行到图样末行的必拆区间**（图上琥珀虚线框 + “必拆区间”
  标记），并把最优最少拆行解中**额外证实必拆的更早行**标为红色
  “已证实必拆”；提示按末行优先逐行执行，每步签发带 `hint_id` 的令牌。
- **提示驱动报拆**：`POST /unravel-hint` 入账时只接受仍有效、且
  `hint.next_row` 与客户端所报行、数据库当前最大实录行三者一致的提示；
  报拆成功后实录立即更新、版本 +1，并返回基于剩余实录的下一提示。
  同一求解 session 内的提示报拆被登记为授权变更，慢任务结束时按
  **当前剩余实录**重算并采纳完整方案，图上待拆清单只列还没报拆的行，
  仍沿用“最少拆行、再最少藏线”的字典序规则。
- **失效边界**：手工录入/重录、手工“从末行报拆”、修改 L 等任何其他
  实录或上限变化，都会作废全部旧提示与在途 session；迟到方案按 stale
  丢弃，前端用错误响应里带回的当前实录重新渲染。
- 从头织也无解时，提示与求解都只报无解（`solvable=false`、无拆行步骤），
  全部实录原样保留。
- 后台线程异步求解；每次改变状态（录入/报拆/改 L）版本号 +1 并清空旧方案，
  迟到的计算结果按版本号丢弃，**不会恢复旧指引**。
- 图上红框标注完整方案待拆行、琥珀/红色标注提示必拆行、▼ 标注补织/实织藏线针缝。

## 启动（Docker Compose）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

SQLite 数据保存在命名卷 `jacquard-data`（容器内 `/data/jacquard.db`）。
环境变量 `SOLVE_DELAY`（秒，默认 0）可给完整求解加延时，便于演示
“完整图出来前先按提示拆几行”；Compose 已透传宿主变量：

```bash
SOLVE_DELAY=8 docker compose up --build
```

## 本地开发

```bash
python3 -m pip install -r requirements.txt
JACQUARD_DB=./data/jacquard.db python3 -m app      # http://localhost:8000
python3 -m pytest -q                                # 单元 + 集成测试（40 项）
SOLVE_DELAY=8 JACQUARD_DB=/tmp/demo.db python3 -m app
```

## API 摘要

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/patterns` | 新建图样 `{grid_text, max_float}` |
| GET | `/api/patterns/<id>` | 图样全量状态（含实录与最新方案） |
| PATCH | `/api/patterns/<id>/limit` | 修改浮线上限 L（作废旧提示/方案） |
| POST | `/api/patterns/<id>/rows/<r>/record` | 录入第 r 行藏线缝 `{gaps:[...]}` |
| POST | `/api/patterns/<id>/hints` | 立即签发渐进拆行提示（快速诊断，不含针位） |
| POST | `/api/patterns/<id>/unravel-hint` | 凭 `{hint_id, row}` 按提示报拆当前末行 |
| POST | `/api/patterns/<id>/unravel` | 手工从末行报拆一条实录；带 `hint_id/row` 时等同提示路径 |
| POST | `/api/patterns/<id>/solve` | 提交后台求解，返回 `job_id` 与即时 `hint` |
| GET | `/api/jobs/<job_id>` | 查询任务（running/done/stale/error，含 adopted/guided_versions） |

提示对象关键字段：`solvable`、`first_violation_row`、`violations[]`
（`kind=boundary|float|conflict`）、`span_rows`（首违规→末行）、
`forced_rows`（已证实必拆，升序）、`steps[]`（报拆顺序，末行优先，
`kind=span|proven`）、`next_row`。提示报拆失败返回 409 与
`code=hint_invalid|target_mismatch|no_records`，响应体附带 `state`
供前端退回显示当前实录。

## 验收实测记录（2026-12-05，SOLVE_DELAY=8，gunicorn 1 worker×4 threads）

- **场景一**：L=2，图样 `AAAB/AAAA/AAAA`，三行藏线缝依次录 `[1]`、
  `[2,3]`、`[2]`。即时提示：首违规在行 2（与行 1 同缝 2），区间
  `span_rows=[2]`；最优解另证实行 1 必拆，提示链 `[行2(span) → 行1(proven)]`。
  两次提示报拆在求解提交后约 0.03 秒内完成（实录 v4→v6，剩行 0 `[1]`）；
  第三次无步骤报拆被 409 `target_mismatch` 拒绝，重复消费旧提示被 409
  `hint_invalid` 拒绝；完整任务在 +8.10 秒 `done/adopted=true`，按剩余实录
  出图 `tuck_gaps=[[1],[2],[1,3]]`、`retained=1`、`rows_to_rip=[]`。
  **完整图出来前共可按提示拆 2 行（行 2、行 1）。**
- **场景二**：L=2，`AAAB/ABAB` 两行录空藏线（mask=0 仍为实录行）。
  提示判定行 0 空藏线浮线 3>L=2，首违规行 0，链 `[行1 → 行0]`，
  `next_row=1`；错指行 0 的提交被 409 `target_mismatch` 拒绝且实录不变。
  改 L=4（v4）后提交旧提示 → 409 `hint_invalid`（原因
  `max_float changed to 4`），错误体带回当前实录（2 行、空藏线、L=4）；
  L=4 下新提示 `steps=[]`（空藏线合法，无需拆行）。
- **无解分支**：L=1 的 `AAAB/AAAB/AAAB` 录 `[1,2]` 三行，提示与求解均
  `solvable=false`、无拆行步骤，3 行实录全部保留。
- 自动化：`pytest -q` 共 **40 项全部通过**（含与暴力枚举对照的随机测试、
  提示链/陈旧提示/会话采纳的 API 集成测试）；内联 JS 通过 `node --check`。

### 待补项 / 已知限制

- 本沙箱无 Docker 守护进程且无 root，未能实际执行 `docker compose up --build`；
  已校验 compose YAML 与变量插值，并用 Dockerfile 中完全相同的 gunicorn
  命令 + requirements 锁定版本在本机完成上述端到端实测。
- 提示与任务状态保存在单进程内存（与 Dockerfile 的 `gunicorn --workers 1`
  一致）；若将来扩为多 worker/多副本，需把 hint/session 注册表迁入 SQLite/Redis。
- 页面刷新后内存中的提示令牌会丢失，需重新点“获取拆行提示”（实录与已采纳
  方案均在 SQLite，刷新即显示当前实录与完整图）。
- `SOLVE_DELAY` 是人工演示延时；真实求解在 24×16 最坏规格约 0.6 秒。
