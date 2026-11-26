# CSI 卷挂卸演练台

一个使用 Flask 的本地演练页面：用已校验快照里的节点开一场 **CSI 卷挂卸演练**。值班员在网页上申请挂载或卸载，再按申请编号登记成功或失败的模拟回执，全程只模拟**同一驱动的独占卷**（同一时间最多挂在一台节点）。

> 本工具只做离线模拟，不会连接 Kubernetes 或真实存储系统。

## 演练规则

- 快照中填写各节点的**挂卷上限**和卷的**初始挂载位置**；未挂载的卷可不填节点。
- **挂载申请一经受理**，立即占用该卷和目标节点的挂卷名额（卷进入「挂载中」）。
- 挂载**成功**后转为「已挂载」；**失败**时卷与节点名额一并释放。
- **卸载成功**才释放卷和节点名额；卸载**失败**后该卷仍算「已挂载」。
- 同一卷**等待回执**期间，拒绝对它的新申请；互不冲突的申请照常受理。
- 受理与占用在同一临界区内完成：并发申请不会让同一卷占上多台节点，也不会让节点超额。
- **已结算**的申请再收到回执时直接忽略，卷的当前状态和节点占用保持原样。
- 状态实时落盘（原子写），**服务重启后**仍可按原编号结算待回执的申请。
- 控制台展示卷状态、节点占用和待回执的申请编号；申请被拒时说明原因。

## Docker Compose 启动

```bash
docker compose up --build
```

启动后访问：

- 页面：<http://localhost:5000>
- 控制台：<http://localhost:5000/console>
- 健康检查：<http://localhost:5000/healthz>
- 示例快照：<http://localhost:5000/examples/snapshot.json>

停止：

```bash
docker compose down          # 保留演练状态（命名卷 drill-data）
docker compose down -v       # 连同状态一起清空
```

演练状态持久化在命名卷 `drill-data` 的 `/app/data/drill-state.json`，容器重启后待回执申请仍可按原编号结算。服务以**单 worker + 多线程**运行，保证「受理—占用」检查的原子性。

## 本地直接运行

需要 Python 3.11+：

```bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python wsgi.py
```

状态文件默认写到 `./data/drill-state.json`，可用环境变量 `DRILL_STATE_FILE` 修改。

## 演练流程

1. **开始演练**：在首页上传或粘贴快照，校验通过后建立演练（会覆盖进行中的演练）。
2. **申请挂载 / 卸载**：在控制台选择卷（和目标节点）提交申请。受理后得到申请编号（`R-0001`、`R-0002`…），被拒绝时页面说明原因。
3. **登记回执**：按申请编号登记「成功」或「失败」的模拟回执；每条待回执申请旁也有一键登记按钮。
4. 重复 2–3 直到演练结束；「结束演练」会清空全部状态。

## JSON 快照格式

```json
{
  "driver": "csi.drill.local",
  "nodes": [
    { "name": "node-a", "attachLimit": 2 },
    { "name": "node-b", "attachLimit": 1 }
  ],
  "volumes": [
    { "name": "vol-order", "node": "node-a" },
    { "name": "vol-search" }
  ]
}
```

- `driver`（可选）：CSI 驱动名，默认 `csi.drill.local`；卷若单独标注驱动，必须与之一致（只模拟同一驱动）。
- `nodes[].attachLimit`：节点挂卷上限，必填，非负整数。
- `volumes[].node`：初始挂载节点，选填；不填表示初始未挂载。初始挂载总数不能超过节点上限。
- 规模限制：最多 16 台节点、64 个卷。

兼容别名字段：`nodeName` / `maxAttach` / `volumeLimit` / `attachedTo` / `initialNode`，以及中文 `驱动`、`节点`、`挂卷上限`、`卷`、`挂载节点` 等。

仓库自带两个示例，可在首页一键载入：[`examples/snapshot.json`](examples/snapshot.json)（标准）、[`examples/tight.json`](examples/tight.json)（名额紧张，便于演示拒绝）。

## JSON API

```bash
# 开始 / 重置演练
curl -sS http://localhost:5000/api/snapshot -H 'Content-Type: application/json' \
  -d '{"nodes":[{"name":"node-a","attachLimit":2}],"volumes":[{"name":"vol-1"}]}'

# 查看状态（卷状态、节点占用、待回执编号）
curl -sS http://localhost:5000/api/state

# 申请挂载 / 卸载（受理返回 201，冲突返回 409 并说明原因）
curl -sS http://localhost:5000/api/requests -H 'Content-Type: application/json' \
  -d '{"op":"attach","volume":"vol-1","node":"node-a"}'
curl -sS http://localhost:5000/api/requests -H 'Content-Type: application/json' \
  -d '{"op":"detach","volume":"vol-1"}'

# 登记回执（重复回执为幂等 no-op；编号可写 R-0001 / 1 / r-0001）
curl -sS http://localhost:5000/api/receipts -H 'Content-Type: application/json' \
  -d '{"requestId":"R-0001","result":"success"}'

# 结束演练
curl -sS -X POST http://localhost:5000/api/reset
```

## 测试

```bash
python -m unittest discover -s tests -v
```

覆盖：快照校验、挂卸状态机、待回执排他、节点名额、回执幂等、重启续算，以及多线程并发下「同卷唯一受理、节点不超额、回执只结算一次」。

## 目录结构

```text
.
├── app/
│   ├── __init__.py       # Flask factory
│   ├── normalize.py      # 快照校验与字段别名
│   ├── store.py          # 线程安全状态机 + 原子落盘
│   └── routes.py         # HTML 页面 + JSON API
├── examples/             # 标准 / 紧张两个示例快照
├── static/
├── templates/
├── tests/
├── Dockerfile
├── docker-compose.yml
└── requirements.txt
```
