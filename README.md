# 离线巡检终端的步骤换版与证据接续

异地售后站点用离线巡检终端做带图片的维修步骤确认。本项目用合成步骤包与巡检事件
联调三类角色：管理员（打包/下发/禁用）、现场技师（采集证据、接手终端）、
站点服务（配置门禁、证据账本、回传调度、签收与班长看板）。

时间为秒，尺寸为合成存储单位。`loaded` 表示实际启用。步骤语义由 `input`、`after`
和 `evidence` 定义，文案（`text`）另计。仅标准库，兼容 Python 3.11。

## 输入

- `inputs/site.json`：站点容量、回传发送槽、设备资产块数、两个步骤包 v1/v2 与部件 SHA-256。
- `inputs/events.jsonl`：每行一个 JSON 对象，`received`/`source`/`kind`/`data`。
  现场时刻可能早于系统接收时刻；相同接收时刻按文件先后读取。
- `inputs/package-parts.json`：四个合成部件的文本载荷，UTF-8 SHA-256 登记在站点资料。

## 模块

| 模块 | 职责 |
| --- | --- |
| `field_inspect/crypto.py` | 规范 JSON、SHA-256、设备追加哈希链 |
| `field_inspect/models.py` | 步骤包、工单、步骤状态、证据、offer 等领域模型 |
| `field_inspect/packages.py` | 步骤差异分类、迁移计划（沿用/重做/新增）、内容与能力门禁 |
| `field_inspect/storage.py` | 内容寻址共享存储、钉选与暂存回收、证据独立留档 |
| `field_inspect/terminal.py` | 设备端：分段核对、三门禁切换、证据链、断网队列、重启声明、接手查询 |
| `field_inspect/site.py` | 站点权威状态：复放事件、迁移落地、人工替代、回传槽、签收评估、看板 |
| `field_inspect/synthetic.py` | 合成包与事件构造器，供自定义联调场景 |
| `field_inspect/replay.py` | 复放 CLI，输出完整看板 JSON |
| `field_inspect/server.py` | 运行服务：TCP 帧入口（对齐 device_feed）+ HTTP 看板/接手/班长提交 |
| `device_feed.py` | 既有消息复放器，可直连运行服务的 TCP 端口 |

## 规则如何落地

1. **任务组成**：设备系列 + 工单 + 适用步骤版 + 所需本地证据；未开工任务直接采用新包。
2. **部分接收与实际切换分离**：`offer`/`segment` 只登记和核对内容，`loaded` 才是启用。
   切换必须同时通过内容门禁（包内部件全部核对到）、阶段门禁（前置步骤成立）、
   能力门禁（新版仪表代次在设备适用能力内），任一不满足则拒绝切换并保留现场状态。
3. **在途任务迁移**：仅文案变化且旧证据仍可对照时沿用，步骤上保留改动经过；
   仪表代次（`input`）或前置顺序（`after`）变化把该步骤及其下游标为 `redo`，
   旧证据只能留痕、随后被新证据标记 `superseded`，禁止用新版开工表回填旧操作。
4. **区域临时禁用**：按设备与工单资格（版本 + 区域 + 未完成）生成人工替代位
   `placeholder`，禁用步骤不接受现场证据，只有班长 `manual` 批准能关闭。
5. **断网与稀缺存储**：断网证据在站点内排队，恢复后按 `send_slots` 回传；
   相同图片按哈希共用块数，在途工单钉住所需部件，停用通知不能回收它；
   容量不足先入站点暂存，换版时只回收无任何钉选的部件再提升暂存。
6. **紧急下发**：`offer` 带 `occupies_pending` 声明是否占用旧工单等待交付的回传结果；
   打包完成本身不改变工单、不产生签收。
7. **签收权威**：只有站点实际从终端核对到的现场证据（`receipt`）才能推进签收，
   迟到的旧版确认与旧版 `loaded` 声明只能留痕，不能推进已改版检查。
8. **重启**：设备持久化追加日志与状态快照，重启后声明打开过的版本、部件与阶段。
9. **班长看板与接手**：看板给出每台设备的活动版本、补做项、可沿用结果与站点回传能力；
   接手查询返回原设备可检视证据（含载荷哈希）与仍未签收的检查。

## 运行

```sh
# 一键联调，打印迁移、步骤状态、回传与签收结论
python3 run_demo.py

# 复放并输出完整权威状态 JSON（可加 --out、--handover R1、--state-dir）
python3 -m field_inspect.replay

# 运行服务：TCP 收设备帧，HTTP 提供看板
python3 -m field_inspect.server --tcp-port 9101 --http-port 9102
python3 device_feed.py inputs/events.jsonl --port 9101
#   GET  http://127.0.0.1:9102/dashboard
#   GET  http://127.0.0.1:9102/handover?work=R1
#   POST http://127.0.0.1:9102/events   body 为 JSON 事件或事件数组

# 测试
python3 -m unittest discover -s tests -v
```

`--state-dir` 会为每台终端写出 `*.journal.jsonl`（哈希追加链）与
`*.state.json`（重启快照）。
