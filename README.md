# 离线巡检终端的步骤换版与证据接续

时间为秒，尺寸为合成存储单位。loaded 表示实际启用。步骤语义由 input、after 和 evidence 定义，文案另计。

`inputs/site.json` 存放站点设备、业务角色和现场参数。`inputs/events.jsonl` 每行一个 JSON 对象，`received`、`source`、`kind`、`data` 分别表示接收时刻、发送方、消息分类和字段。消息里的现场时刻可能早于系统接收。相同接收时刻按文件先后读取。

`inputs/package-parts.json` 包含四个合成部件的文本载荷，每个部件的 UTF-8 SHA-256 登记于站点资料。合成容量计费以 assets 列出的设备占用块数为准。

## 设备消息复放

兼容 Python 3.11，依赖由标准库提供。复放程序可写入标准输出，也可用 `--port` 连接本机监听程序。消息按接收顺序发送，接收时刻作为数据保留。

```sh
python3 device_feed.py inputs/events.jsonl
python3 -m unittest discover -s tests -v
```
