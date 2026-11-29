# 排练反复与批注服务

FastAPI + SQLite 服务：接收小节清单与带编号的反复段，展开演奏顺序，并把批注绑定到**某一次经过**（第几遍）而不是某个位置。

## 规则实现

| 要求 | 实现 |
| --- | --- |
| 每段 1～4 遍 | `app/domain.py::normalize_score`，Pydantic 层 `strict=True` 拒绝字符串 `"2"` |
| 最多两层嵌套 | 计算每个段的嵌套深度，> 2 报错 |
| 区间不得交叉或相同 | 两两比较：只允许**不相交**或**包含**；相同区间单独报错 |
| 外段重来时内段从第一遍走起 | `iter_occurrences` 的递归展开对每个外段遍次重新从 `pass=1` 渲染内段 |
| 演奏顺序 / 每次所处各段遍次 | `GET /scores/{id}/performance`，每步返回 `occurrence_id` 与 `passes: [{number, pass}]`（外层在前） |
| 改遍数后保留的经过带着原批注 | 批注按 `occurrence_id = [小节id, [[段号, 遍次], ...]]` 存储，与序号无关；保留的 id 不变，批注随行走 |
| 删去的经过批注单列 | 改谱时把找不到对应 occurrence 的批注移入 `removed_annotations` 表，`GET .../annotations/removed` 查询 |
| 改回遍数也不自动挂回 | 从未把 `removed_annotations` 的批注写回 `annotations`；测试 `test_removed_ledger_records_each_removal_once` / `test_retained_occurrence_keeps_annotation_after_passes_change` 覆盖 |
| 凭旧顺序交批注，以写入时的谱为准 | 提交时总是用**当前 revision** 的 occurrence 集合判定；`base_revision` 仅用于把旧顺序的 `step_index` 翻译成 occurrence id，以及审计。旧位置上已不存在的经过 → 退回 |
| 读取旧版本时显示当时的批注 | 每次批注写入/修改/移除都追加一条不可变 `annotation_versions` 记录（带 revision）；`revision=` 读取旧版时按该 revision 及之前的事件重放，见下节 |
| 同一次经过还在就收下 | `occurrence_id`、`measure_id+passes`、`base_revision+step_index` 三种定位方式，解析出的 occurrence 在当前谱中存在即接受 |
| SQLite 保存谱与批注 | 谱每次修改写入不可变 `revisions` 快照；批注表 + 移除台账 + 提交审计表 |
| Docker Compose + `/docs` | `Dockerfile`、`docker-compose.yml`，首次启动自动 seed 演示谱，Swagger 在 `http://localhost:8000/docs` |

### 经过的身份（关键设计）

```text
occurrence_id = JSON([measure_id, [[section_number, pass], ...]])
例：m5 在外段第 2 遍、内段第 1 遍 → ["m5", [[1, 2], [2, 1]]]
```

identity 不含演奏序号，所以：

- 把外段遍数 2 → 3 时，原来"外段第 2 遍"的经过整体后移，但 id 不变，批注跟着走；
- 内段遍数 3 → 2 时，"内段第 3 遍"的经过消失，其批注进入移除台账；之后改回 3，该 id 重新出现，但批注**不会**自动挂回（需要重新提交）。

### 历史批注的时间线

批注除了在当前 `annotations` 表里保存最新状态，还会把**每一次写入、修改、移除**追加到
`annotation_versions`（`event` 为 `created` / `updated` / `removed`，并记录发生时的
`revision`）。因此：

- `GET /scores/{id}/performance?revision=1&include_annotations=true` 与
  `GET /scores/{id}/annotations?revision=1` 读的是**版本 1 当时**的文字；
- 后来新增的批注不会出现在旧版本（事件 revision 晚于所读版本，被过滤）；
- 后来修改的批注，旧版本仍显示旧文字（旧版本取该时刻最后一条事件）；
- 被后续改谱移除的批注，在移除前的版本里照常显示，之后版本不再显示；
- 不带 `revision` 或 `revision=当前版本` 时仍读当前表，显示最新文字；
- 批注的移动、移除台账、按旧顺序提交的现有语义不变：提交仍以写入时的当前谱为准，
  新写入的批注在写入 revision 起才可见。
- 旧数据库首次启动会自动回填历史表：未被改过的批注放到其创建 revision，被改过的放到
  当前 revision（无法还原被覆盖的旧文字，不让旧版本凭空出现一段它从未有过的文字），
  移除台账中的批注放到移除前一个 revision。

## 运行

```bash
docker compose up --build
# Swagger:  http://localhost:8000/docs
# 演示谱首启自动创建；也可 POST /demo/reset 重建
```

本地（不用容器）：

```bash
pip install -r requirements.txt
REHEARSAL_DB=./rehearsal.db uvicorn app.main:app --reload
```

## 主要接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/scores` | 建谱（校验结构），返回 revision 1 |
| GET | `/scores` | 谱列表 |
| GET | `/scores/{id}` | 谱详情 + 版本历史 |
| PUT | `/scores/{id}` | 改谱：新 revision，返回 `kept_annotations` / `removed_annotations` |
| GET | `/scores/{id}/performance?revision=&include_annotations=` | 演奏顺序；可看旧版本，`include_annotations=true` 时批注为该版本当时的文字 |
| POST | `/scores/{id}/annotations` | 提交批注（`base_revision` 可选） |
| GET | `/scores/{id}/annotations?revision=` | 批注（含所在经过）；带 `revision` 时读该版本当时的状态 |
| GET | `/scores/{id}/annotations/removed` | 已删经过的批注台账 |
| GET | `/scores/{id}/submissions` | 提交审计 |
| POST | `/demo/reset` | 重建演示数据 |

### 提交示例（指挥拿着旧顺序）

```json
{
  "base_revision": 1,
  "annotations": [
    {"step_index": 25, "text": "这里收住"},
    {"occurrence_id": "[\"m2\",[[1,1]]]", "text": "进入轻一点"},
    {"measure_id": "m5", "passes": [{"number":1,"pass":2},{"number":2,"pass":1}], "text": "按段号定位"}
  ]
}
```

响应分开列 `accepted` 与 `rejected`（含 `reason`：`occurrence_not_in_current_score`、`step_index_out_of_range` 等），整批不会因个别失效项失败。

### 在 `/docs` 演示历史批注

1. `POST /demo/reset` 重建演示谱：版本 1 有三条批注，改谱到版本 2 时移除了
   `内层第三遍：铜管收住`，并把开头那条改成 `开头再轻一点（修订）`。
2. `GET /scores/{id}/performance?revision=1&include_annotations=true`：
   版本 1 的顺序里能看到三条原始批注（含已被移除的那条）。
3. `GET /scores/{id}/annotations?revision=1`：三条旧文字；去掉 `revision`
   或传 `revision=2`：只剩下两条最新文字，且开头显示修订后的文字。
4. `POST /scores/{id}/annotations` 带 `base_revision: 1` 新增一条，再读
   `revision=1` 不会出现它；读当前版本才会出现。
5. `GET /scores/{id}/annotations/removed`：被移除批注的台账（含移除 revision）。

## 测试

```bash
pip install -r requirements-dev.txt
pytest -q
```

实测：**46 passed**（`tests/test_api.py` 39 条 + `tests/test_revision_annotations.py` 7 条），覆盖嵌套展开、外段重来内段归 1、遍历/相同/三层嵌套拒绝、批注随行、删除台账、旧顺序提交、版本快照、审计，以及按 revision 读取历史批注（新增不串入旧版、修改保留旧文字、移除仍留在原旧版、旧顺序提交只出现在写入版本、旧库回填）。

## 未完成 / 说明

- 当前环境无 Docker daemon，`docker compose up` 未实际跑过；镜像构建与 compose 启动在具备 Docker 的机器上执行。本地已用 uvicorn 启动同一应用，验证 `/health`、`/docs`、`/openapi.json` 与完整的演示流程（新增/修改/移除后读取旧版本）。
- 历史表 `annotation_versions` 在旧库上只做一次性回填；回填前已被覆盖的旧文字无法恢复（见上文回填规则）。
- 并发控制依赖 SQLite `BEGIN IMMEDIATE` + `busy_timeout`，单进程演示足够；未做多副本写扩展。
- 批注只有纯文本，没有富文本、作者/权限模型。
- 未提供前端页面（仅 Swagger UI）。
