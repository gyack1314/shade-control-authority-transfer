# 遮阳百叶的控制权交接与光照复核

所有动作只在本地仿真。时间为秒，角度单位为度。收单和实体采用是独立回报；照度的参考以实际探头位置为准。

`inputs/site.json` 存放站点设备、业务角色和现场参数。`inputs/events.jsonl` 每行一个 JSON 对象，`received`、`source`、`kind`、`data` 分别表示接收时刻、发送方、消息分类和字段。消息里的现场时刻可能早于系统接收。相同接收时刻按文件先后读取。

## 设备消息复放

兼容 Python 3.11，依赖由标准库提供。复放程序可写入标准输出，也可用 `--port` 连接本机监听程序。消息按接收顺序发送，接收时刻作为数据保留。

```sh
python3 device_feed.py inputs/events.jsonl
python3 -m unittest discover -s tests -v
```

## 控制权交接与试验观察服务

`control_service.py` 消费复放的事件流，为值班台维护：每台设备的实际控制者（授权 / 接管 / 释放与控制期）、三条相互独立的设备反馈（收单、角度、终态校验）、探头实际位置，以及日照试验的观察状态。设备状态只依据设备回报判定，不看控制者是否在线。

`inputs/site.json` 按组给出可独立接管的范围（`takeover_unit`）、控制期（`control_period`）、照度容差（`lux_tolerance`）、同组动作必须完成的时间（`action_delta_max`）与可接受的人工例外（`manual_exceptions`）；`controller_priority` 是操作优先关系，靠前者优先；`pairs` 是试验设备与邻区参照百叶的对应。

```sh
python3 control_service.py --events inputs/events.jsonl --view   # 复放并打印交班视图
python3 control_service.py --port 9000                            # 监听事件与查询
python3 device_feed.py inputs/events.jsonl --port 9000            # 另一个终端复放
```

监听端口上每行一个 JSON 对象：带 `kind` 的是事件（本地端、区域端与设备仿真可反复提交新试验、接管、释放与现场读数），带 `query` 的是查询：

- `{"query": "shift_view"}`：交班视图——各设备实际控制者、运动未决、已可用的光照对照与试验状态；未完整接管的组不会被标成试验完成。
- `{"query": "why_allowed", "device": "a"}`：为什么会允许下一次控制。
- `{"query": "authorize", "controller": "region", "devices": ["a", "b"]}`：逐台判定；只接管了半组时，全组动作不会被判为整体有效。
- `{"query": "signoff", "trial": "sun1"}`：当前是否适合签收观察，以及原因。
- `{"query": "trial", "id": "sun1"}`：试验状态与每台设备的处置（续做 `continue` / 重新找参照 `re_reference` / 只给人工汇报 `manual_report`）。

迟到的角度或终态回报只说明上一轮设备曾移动：按现场时刻排序，不会越过较新的人工动作改写当前朝向。旧控制期终止后，已执行的命令仍如实入历史，新收单则不再适用。探头移位期间或位置不符的读数不参与试验判定。
