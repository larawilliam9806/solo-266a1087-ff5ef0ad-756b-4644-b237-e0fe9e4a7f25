# Kubernetes 故障恢复演练台

一个使用 Flask 的本地演练页面，提供两个相互独立的工具：

1. **故障恢复试算**：上传最多 **8 台节点**的 JSON 快照，选择一台故障节点，试算其最多 **8 个在线 Pod** 如何迁入健康节点。求解器会给出完整落点和需要停用的可中断批作业 Pod，并保证停用数量最少。
2. **Service 入口排查**：针对 `externalTrafficPolicy: Local` 的单个 Service，导入 EndpointSlice 全量清单并回放 watch JSON 记录，逐个负载均衡器入口判断是否存在已就绪且未终止的本地端点，输出建议摘除的入口，并正确处理 watch 410 过期与换列（relist）。

> 本工具只做离线试算，不会连接 Kubernetes，也不会真正停用、迁移任何 Pod 或修改任何负载均衡器。

## 功能与约束

- JSON 文件上传或文本粘贴，支持字段别名和 Kubernetes 风格内存字符串。
- 页面展示节点可用区、可分配内存，以及每个 Pod 的位置、应用、类型、内存请求、卷可用区和可中断标记。
- 只迁移故障节点上的 `online` Pod；故障节点上的批作业 Pod 不纳入迁移。
- 健康节点上的 Pod 默认原地保留。
- 只有 `type: "batch"` 且 `interruptible: true` 的 Pod 可被停用。
- 落点必须同时满足：
  - 停用选中的批作业后，Pod 内存请求总和不超过节点可分配内存；
  - Pod 有卷可用区时，落点节点必须位于同一可用区；
  - 同一 `app` 的副本不能位于同一节点；
  - 所有待迁移在线 Pod 都必须有落点；不输出部分方案。
- 若存在完整方案，目标函数是 **停用 Pod 数量最少**。
- 无完整方案时明确提示“无法恢复”，并给出常见阻塞原因。

## Docker Compose 启动

```bash
docker compose up --build
```

启动后访问：

- 页面：<http://localhost:5000>
- Service 入口排查页：<http://localhost:5000/traffic>
- 健康检查：<http://localhost:5000/healthz>
- 示例快照：<http://localhost:5000/examples/snapshot.json>

停止：

```bash
docker compose down
```

## 本地直接运行

需要 Python 3.11+：

```bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python wsgi.py
```

也可以使用：

```bash
flask --app wsgi run --debug
```

## JSON 快照格式

最小规范格式如下，内存数字默认使用 MiB：

```json
{
  "nodes": [
    {
      "name": "node-a",
      "zone": "az-a",
      "allocatableMemoryMiB": 12288
    },
    {
      "name": "node-b",
      "zone": "az-b",
      "allocatableMemoryMiB": 8192
    }
  ],
  "pods": [
    {
      "name": "order-0",
      "node": "node-a",
      "app": "order",
      "type": "online",
      "memoryRequestMiB": 2048,
      "volumeZone": "az-a",
      "interruptible": false
    },
    {
      "name": "batch-cleanup-1",
      "node": "node-b",
      "app": "cleanup",
      "type": "batch",
      "memoryRequestMiB": 4096,
      "volumeZone": null,
      "interruptible": true
    }
  ]
}
```

仓库自带可恢复与不可恢复两个示例，可在首页点击按钮载入：[`examples/snapshot.json`](examples/snapshot.json)、[`examples/unrecoverable.json`](examples/unrecoverable.json)。

### 兼容字段

除规范字段外，解析器还支持常见别名，例如：

- 节点：`nodeName`、`availabilityZone`、`az`、`status.allocatable.memory`
- Pod：`nodeName`、`appName`、`workloadType`、`memoryRequest`
- 内存：`resources.requests.memory`、`512Mi`、`2Gi`、`1000M`
- 卷：`volumeAz`、`volumeAvailabilityZone`、`volume.zone`
- 中断：`canEvict`、`evictable`、`preemptible`
- 中文字段：`可用区`、`可分配内存`、`位置`、`应用`、`类型`、`内存请求`、`卷可用区`、`能否中断`

## JSON API

```bash
curl -sS http://localhost:5000/api/recover \
  -H 'Content-Type: application/json' \
  -d '{
    "failed_node": "k8s-node-1",
    "snapshot": {
      "nodes": [],
      "pods": []
    }
  }'
```

也可以直接把快照和 `failed_node` 放在同一个 JSON 对象中提交。

成功响应的关键字段：

```json
{
  "feasible": true,
  "success": true,
  "minimumStoppedPods": 1,
  "placements": [
    {"pod": "search-7", "node": "k8s-node-2", "zone": "az-a"}
  ],
  "stops": [
    {"pod": "batch-reindex", "node": "k8s-node-2", "reason": "..."}
  ],
  "nodeReports": []
}
```

无法恢复时 HTTP 200，响应中 `feasible: false`，并包含 `blockers`；快照或参数不合法时返回 HTTP 400。

## 求解思路

由于故障节点最多有 8 个在线 Pod，可以用位掩码表示 Pod 子集（最多 `2^8 = 256`）。

1. 对每台健康节点，枚举可能整体放入该节点的 Pod 子集。
2. 对每个子集：
   - 校验子集内部没有相同应用；
   - 校验每个卷可用区；
   - 处理同应用现存 Pod：不可停用则该子集无效，可停用则列入必要停用集合；
   - 对内存缺口，从其余可中断批作业中按内存请求从大到小选择最少数量的 Pod。
3. 用位掩码动态规划逐节点合并子集，保证每个在线 Pod 恰好分配一次。
4. 在完整掩码的方案中选择停用总数最小的方案。

该方法是精确枚举，不是贪心近似。测试中还使用随机小规模实例与“全部落点组合 × 全部停用子集”的暴力结果进行了一致性对比。

## Service 入口排查（externalTrafficPolicy: Local）

入口页面：<http://localhost:5000/traffic>（首页与导航栏均有入口）。

### 操作流程

1. **校验快照并勾选入口节点**：上传与试算台相同格式的快照（最多 8 台节点）。值班员在页面上勾选外部负载均衡器正在转发流量的节点；未勾选的节点即使存在就绪端点，也不会产生摘除建议。
2. **导入 EndpointSlice 全量清单**：为采用 `externalTrafficPolicy: Local` 的**单个** Service 导入一个或多个 EndpointSlice 的全量 JSON 清单（支持 `EndpointSlice` 单对象、`EndpointSliceList`、`{"items": [...]}` / `{"slices": [...]}` 包装）。可在同一 JSON 中附带 `Service` 对象，页面会校验其 `externalTrafficPolicy` 必须为 `Local`，并拒绝混入其他 Service 的切片。
3. **回放 watch 记录**：粘贴单条 watch JSON 对象或对象数组，并在页面上选择该批记录**所属的那次清单**。支持 `ADDED` / `MODIFIED` / `DELETED`，以及 `type: "ERROR"` 携带 410 Gone 的 `Status` 对象。
4. **查看逐入口判定**：页面逐个入口显示“已就绪且未进入终止状态”的本地端点数量与端点明细，把计数为 0 的节点列为**建议从负载均衡器摘除**的入口。

### 判定与状态语义

- 只有 `conditions.ready === true`、端点自身未终止、所属切片也未处于终止状态（无 `deletionTimestamp` / 终止 finalizer）、且 `nodeName` 落在具体节点上的端点，才会计入该节点的“就绪本地端点”。`ready: null`（未知）、`ready: false`、终止中的端点一律不计入。
- **删除切片后，其他切片仍报告的就绪端点继续计入**：节点计数按切片增量维护，删除时只扣减被删切片的贡献。
- **处理单条切片变更不会重扫全部切片**：`ADDED` / `MODIFIED` 只重算该切片自身的摘要并做节点计数差额，`DELETED` 不读取任何其他切片，复杂度与切片总数无关（有单测用 mock 验证）。
- **watch 报 410 后**：端点视图立即标为**过期**，摘除建议**暂停**（最后一次判定仍展示但标记为冻结，不可直接执行），期间任何 watch 事件都被拒绝。
- **换列（relist）**：导入一份完整的新清单后，视图基于新清单全量重建并恢复新鲜，才能继续回放新 watch 的记录。
- **旧 watch 的迟到记录不能改动新视图**：每条记录必须显式选择所属清单；清单换入新版本后，携带旧清单 id 的记录会被拒绝且状态保持不变。

排查会话以无状态“状态令牌”形式保存在浏览器端、随请求回传，因此 gunicorn 多 worker 部署下不需要会话亲和。

### 入口排查 JSON API

所有接口都是 `POST` + JSON，错误返回 HTTP 400 与 `{"ok": false, "error": "..."}`。

| 接口 | 作用 | 关键字段 |
| --- | --- | --- |
| `/api/traffic/session` | 校验快照并创建排查会话 | `snapshot`、`trafficNodes`（可选） |
| `/api/traffic/nodes` | 更新勾选的负载均衡器入口节点 | `state`、`trafficNodes` |
| `/api/traffic/manifest` | 导入 EndpointSlice 全量清单（基线） | `state`、`manifest` |
| `/api/traffic/watch` | 回放一批 watch 记录 | `state`、`records`、`manifestId` |
| `/api/traffic/relist` | 410 后换入完整新清单 | `state`、`manifest` |
| `/api/traffic/view` | 仅重建页面视图 | `state` |

成功响应统一为 `{"ok": true, "state": <下一状态令牌>, "view": {...}}`，其中 `view.entries[]` 含每个入口的 `readyLocalEndpointCount`、`hasReadyLocalEndpoint`、`recommendRemove` 与端点明细，`view.removalCandidates` 是建议摘除的节点列表，`view.stale` / `view.recommendationsPaused` 表示过期与建议暂停状态。

```bash
curl -sS http://localhost:5000/api/traffic/session \
  -H 'Content-Type: application/json' \
  -d '{"snapshot": {"nodes": [{"name": "node-a", "allocatableMemoryMiB": 1024}], "pods": []},
       "trafficNodes": ["node-a"]}'
```

### 入口排查示例文件

- [`examples/traffic-snapshot.json`](examples/traffic-snapshot.json)：4 台节点的快照
- [`examples/traffic-manifest.json`](examples/traffic-manifest.json)：Service（Local）+ 3 个 EndpointSlice 的全量清单，含未就绪端点与终止切片
- [`examples/traffic-watch.json`](examples/traffic-watch.json)：MODIFIED、DELETED 与 410 Gone 三条 watch 记录
- [`examples/traffic-manifest-relist.json`](examples/traffic-manifest-relist.json)：410 之后换入的完整新清单

## 测试

```bash
python -m unittest discover -s tests -v
```

或：

```bash
pip install pytest
pytest -q
```

## 目录结构

```text
.
├── app/
│   ├── __init__.py       # Flask factory
│   ├── memory.py         # MiB / Kubernetes memory quantity parsing
│   ├── normalize.py      # snapshot validation and aliases
│   ├── routes.py         # recovery planner HTML + JSON routes
│   ├── solver.py         # exact bitmask DP planner
│   ├── traffic_engine.py # Service 入口排查纯 Python 状态机（无 Flask 依赖）
│   └── traffic_routes.py # 入口排查页面与 JSON API 路由
├── examples/snapshot.json
├── examples/traffic-*.json
├── static/
├── templates/
├── tests/
├── Dockerfile
├── docker-compose.yml
└── requirements.txt
```
