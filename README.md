# 遮阳百叶的控制权交接与光照复核

所有动作只在本地仿真。时间为秒，角度单位为度。收单和实体采用是独立回报；照度的参考以实际探头位置为准。

`inputs/site.json` 存放站点设备、业务角色和现场参数。`inputs/events.jsonl` 每行一个 JSON 对象，`received`、`source`、`kind`、`data` 分别表示接收时刻、发送方、消息分类和字段。消息里的现场时刻可能早于系统接收。相同接收时刻按文件先后读取。

## 设备消息复放

兼容 Python 3.11，依赖由标准库提供。复放程序可写入标准输出，也可用 `--port` 连接本机监听程序。消息按接收顺序发送，接收时刻作为数据保留。

```sh
python3 device_feed.py inputs/events.jsonl
python3 -m unittest discover -s tests -v
```
