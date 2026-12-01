"""控制权交接与日照试验观察服务。

在合成百叶与照度探头上联调：消费 device_feed 复放的事件流，为值班台
维护每台设备的实际控制者、三条相互独立的设备反馈（收单 / 角度 / 终态
校验）、探头实际位置与日照试验观察状态，并回答值班查询——下一次控制
为何被允许、当前是否适合签收观察。

事件与查询都是每行一个 JSON 对象：

    python3 control_service.py --events inputs/events.jsonl --view
    python3 control_service.py --port 9000
    python3 device_feed.py inputs/events.jsonl --port 9000   # 另一个终端

查询见 README.md。
"""
from __future__ import annotations

import argparse
import json
import socketserver
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent

DEFAULTS = {
    "takeover_unit": "device",  # 可独立接管的范围：device 单台 / group 整组
    "control_period": 60,       # 控制期（秒）
    "lux_tolerance": 18,        # 照度容差
    "action_delta_max": 10,     # 同组动作必须完成的时间（秒）
    "manual_exceptions": [],    # 可接受的人工例外
}


class Site:
    """站点配置：分组及现场参数、参照对、操作优先关系。"""

    def __init__(self, raw):
        self.defaults = dict(DEFAULTS)
        self.defaults.update({key: raw[key] for key in DEFAULTS if key in raw})
        self.defaults.update(raw.get("defaults", {}))
        self.priority = list(raw.get("controller_priority", []))
        self.groups = {}
        self.device_group = {}
        for name, spec in raw.get("groups", {}).items():
            if isinstance(spec, list):  # 兼容只列设备名的写法
                spec = {"devices": spec}
            merged = {**self.defaults, **spec}
            devices = list(merged.pop("devices"))
            self.groups[name] = {"name": name, "devices": devices, **merged}
            for device in devices:
                self.device_group[device] = name
        self.pairs = dict(raw.get("pairs", {}))

    def rank(self, controller):
        """操作优先关系：controller_priority 靠前者优先，未知控制者最低。"""
        try:
            return self.priority.index(controller)
        except ValueError:
            return len(self.priority)

    def group_of(self, device):
        name = self.device_group.get(device)
        if name is None:
            return {"name": None, "devices": [device], **self.defaults}
        return self.groups[name]


def load_site(path):
    return Site(json.loads(Path(path).read_text(encoding="utf-8")))


@dataclass
class Motion:
    """一次动作的三条独立反馈：收单、角度、终态校验。"""

    action: str
    epoch: int | None = None
    received_at: int | None = None   # 收单回报的系统时刻
    moved: dict | None = None        # 角度回报：actual / angle
    attested: dict | None = None     # 终态校验：at / angle
    authorized: bool | None = None
    note: str | None = None

    @property
    def pending(self):
        """已收单但既无角度回报也无终态校验。"""
        return self.received_at is not None and self.moved is None and self.attested is None

    @property
    def unverified(self):
        """已报角度但未经终态校验。"""
        return self.moved is not None and self.attested is None


@dataclass
class Device:
    name: str
    angle: int | None = None
    angle_actual: int | None = None  # 当前朝向对应的现场时刻
    angle_source: str | None = None
    history: list = field(default_factory=list)  # (actual, angle, source)，按现场时刻排序
    motions: dict = field(default_factory=dict)  # action -> Motion
    notes: list = field(default_factory=list)    # (received, 说明)

    def orient(self, actual, angle, source):
        """按现场时刻更新朝向；迟到的旧回报只入历史，不改写当前朝向。"""
        self.history.append((actual, angle, source))
        self.history.sort(key=lambda entry: entry[0])
        if self.angle_actual is None or actual >= self.angle_actual:
            self.angle, self.angle_actual, self.angle_source = angle, actual, source
            return True
        return False

    def angle_at(self, when):
        angle = None
        for actual, value, _ in self.history:
            if actual > when:
                break
            angle = value
        return angle


@dataclass
class Grant:
    controller: str
    devices: list
    epoch: int
    until: int
    kind: str   # authority 授权 / takeover 接管
    at: int     # 接收时刻


@dataclass
class Trial:
    id: str
    group: str
    target: int
    start: int
    until: int
    controller: str = "region"


class ControlService:
    """事件驱动的交接与试验观察状态机。"""

    def __init__(self, site):
        self.site = site
        self.now = -1
        self.devices = {}
        self.grants = []
        self.releases = []       # (controller, epoch, device, at)
        self.connectivity = {}   # controller -> [(at, online)]
        self.probes = {}         # probe -> [(actual, location)]
        self.relocations = []    # (probe, start, end) 移位期间
        self.readings = []       # 现场照度读数
        self.trials = {}
        self.warnings = []       # (received, 说明)
        self._lock = threading.RLock()

    # ---- 事件入口 ----

    def apply(self, record):
        with self._lock:
            try:
                received = record["received"]
                source = record["source"]
                kind = record["kind"]
                data = record["data"]
            except (KeyError, TypeError) as exc:
                raise ValueError(f"事件缺少字段：{exc}")
            if type(received) is not int or not isinstance(source, str) or not isinstance(data, dict):
                raise ValueError("事件时间或格式无效")
            handler = getattr(self, f"_on_{kind}", None)
            if handler is None:
                raise ValueError(f"未知事件类型 {kind!r}")
            self.now = max(self.now, received)
            return handler(received, source, data)

    def _warn(self, received, message):
        self.warnings.append((received, message))
        return [message]

    # ---- 控制权交接 ----

    def _on_authority(self, received, source, data):
        return self._grant(received, data, "authority")

    def _on_takeover(self, received, source, data):
        return self._grant(received, data, "takeover")

    def _grant(self, received, data, kind):
        controller = data["controller"]
        devices = list(data["devices"])
        epoch = data["epoch"]
        label = "授权" if kind == "authority" else "接管"
        if not self._online_at(controller, received):
            # 失联期间只允许继续已明确取得的适用权，不接受新的授权或接管
            return self._warn(received, f"{controller} 失联，拒绝新的{label}（epoch {epoch}）")
        if kind == "takeover":
            for device in devices:
                group = self.site.group_of(device)
                if group["takeover_unit"] == "group" and set(devices) != set(group["devices"]):
                    return self._warn(received, f"{device} 所在组只能整组接管，拒绝部分接管 {devices}")
        until = data.get("until")
        if until is None:
            until = received + self.site.group_of(devices[0])["control_period"]
        warnings = []
        for device in devices:
            holder, holder_grant = self.controller_of(device, received)
            if holder and holder != controller and self.site.rank(holder) < self.site.rank(controller):
                warnings.append(f"{device} 现由更优先的 {holder} 持有（epoch {holder_grant.epoch}），"
                                f"{controller} 的{label}暂不生效")
        self.grants.append(Grant(controller, devices, epoch, until, kind, received))
        for message in warnings:
            self.warnings.append((received, message))
        return warnings

    def _on_release(self, received, source, data):
        controller = data.get("controller", source)
        epoch = data["epoch"]
        for device in data["devices"]:
            self.releases.append((controller, epoch, device, received))
        return []

    def _on_offline(self, received, source, data):
        self.connectivity.setdefault(source, []).append((received, False))
        return []

    def _on_online(self, received, source, data):
        self.connectivity.setdefault(source, []).append((received, True))
        return []

    def _grant_active(self, grant, device, at):
        if not (grant.at <= at <= grant.until):
            return False
        return not any(r[0] == grant.controller and r[1] == grant.epoch and r[2] == device and r[3] <= at
                       for r in self.releases)

    def controller_of(self, device, at=None):
        """设备在指定时刻的实际控制者（操作优先关系 + 控制期 + 释放）。"""
        at = self.now if at is None else at
        best = None
        for grant in self.grants:
            if device not in grant.devices or not self._grant_active(grant, device, at):
                continue
            key = (self.site.rank(grant.controller), -grant.epoch, -grant.at)
            if best is None or key < best[0]:
                best = (key, grant)
        if best is None:
            return None, None
        return best[1].controller, best[1]

    def _online_at(self, controller, at):
        current = True
        for when, online in sorted(self.connectivity.get(controller, [])):
            if when > at:
                break
            current = online
        return current

    # ---- 设备反馈：收单、角度、终态校验各自独立 ----

    def _device(self, name):
        return self.devices.setdefault(name, Device(name))

    def _motion(self, name, data):
        device = self._device(name)
        motion = device.motions.setdefault(data["action"], Motion(data["action"]))
        if data.get("epoch") is not None:
            motion.epoch = data["epoch"]
        return device, motion

    def _on_ready(self, received, source, data):
        self._device(source).orient(data["actual"], data["angle"], "ready")
        return []

    def _on_received(self, received, source, data):
        _, motion = self._motion(source, data)
        motion.received_at = received
        return self._check_motion(source, motion, received)

    def _on_moved(self, received, source, data):
        device, motion = self._motion(source, data)
        motion.moved = {"actual": data["actual"], "angle": data["angle"]}
        if "reason" in data:
            motion.moved["reason"] = data["reason"]
        warnings = self._check_motion(source, motion, received)
        if not device.orient(data["actual"], data["angle"], motion.action):
            # 迟到的角度回报：说明上一轮设备曾移动，但不越过较新的动作改写当前朝向
            device.notes.append((received, f"{motion.action} 的现场时刻 {data['actual']} 不晚于当前朝向时刻 "
                                           f"{device.angle_actual}，仅记录历史"))
        return warnings

    def _on_attested(self, received, source, data):
        device, motion = self._motion(source, data)
        motion.attested = {"at": data["at"], "angle": data["angle"]}
        if not device.orient(data["at"], data["angle"], f"{motion.action}:attested"):
            device.notes.append((received, f"{motion.action} 的终态校验（{data['at']}）不晚于当前朝向时刻 "
                                           f"{device.angle_actual}，仅记录历史"))
        return []

    def _check_motion(self, name, motion, at):
        """核对动作所属控制期：旧控制期能终止与命令可能已执行是两件事。"""
        if motion.epoch is None or motion.authorized is not None:
            return []
        grant = next((g for g in self.grants if g.epoch == motion.epoch and name in g.devices), None)
        when = motion.received_at if motion.received_at is not None else at
        holder, _ = self.controller_of(name, when)
        if grant is None:
            motion.authorized, motion.note = False, f"动作 {motion.action} 引用未知 epoch {motion.epoch}"
        elif not self._grant_active(grant, name, when):
            motion.authorized, motion.note = False, f"epoch {motion.epoch} 控制期在 {when} 已终止"
        elif holder != grant.controller:
            motion.authorized, motion.note = False, (f"动作 {motion.action} 属于 {grant.controller}，"
                                                     f"但 {when} 时 {name} 由 {holder} 控制")
        else:
            motion.authorized = True
            return []
        return self._warn(at, f"{name}：{motion.note}——全组动作对该设备无效")

    # ---- 现场读数与探头 ----

    def _on_lux(self, received, source, data):
        self.readings.append({"probe": source, "device": data["device"], "when": data["when"],
                              "location": data["location"], "lux": data["lux"]})
        self.probes.setdefault(source, [(data["when"], data["location"])])
        return []

    def _on_move_sensor(self, received, source, data):
        probe = data["probe"]
        entries = self.probes.setdefault(probe, [])
        if not entries:
            entries.append((-10 ** 9, data["from"]))
        entries.append((data["actual"], data["to"]))
        entries.sort(key=lambda entry: entry[0])
        if "until" in data:  # 移位期间
            self.relocations.append((probe, data["actual"], data["until"]))
        return []

    def _on_trial(self, received, source, data):
        if data["group"] not in self.site.groups:
            raise ValueError(f"未知百叶组 {data['group']!r}")
        trial = Trial(id=data["id"], group=data["group"], target=data["target"],
                      start=data["from"], until=data["until"],
                      controller=data.get("controller", "region"))
        self.trials[trial.id] = trial
        return []

    # ---- 观察判定 ----

    def location_at(self, probe, when):
        current = None
        for actual, location in sorted(self.probes.get(probe, [])):
            if actual > when:
                break
            current = location
        return current

    def reading_valid(self, reading):
        """读数有效性：以探头实际位置为准，移位期间的读数不算。"""
        probe = reading["probe"]
        if probe not in self.probes:
            return False, f"探头 {probe} 位置未知"
        actual = self.location_at(probe, reading["when"])
        if actual != reading["location"]:
            return False, f"探头 {probe} 实际在 {actual}，读数声称 {reading['location']}"
        if any(p == probe and start <= reading["when"] <= end for p, start, end in self.relocations):
            return False, f"探头 {probe} 移位期间"
        return True, None

    def valid_readings(self, device):
        return [r for r in self.readings if r["device"] == device and self.reading_valid(r)[0]]

    def moving_at(self, device, when):
        """按已知反馈判断设备在现场时刻 when 是否可能在移动。"""
        state = self.devices.get(device)
        if state is None:
            return False
        for motion in state.motions.values():
            start = motion.received_at
            if start is None:
                start = motion.moved["actual"] if motion.moved else None
            if start is None:
                continue
            if motion.moved:
                end = motion.moved["actual"]
            elif motion.attested:
                end = motion.attested["at"]
            else:
                end = float("inf")  # 已收单未回报：视为仍在运动
            if start <= when <= end:
                return True
        return False

    def comparisons(self, device, window=None):
        """设备与邻区参照百叶的可用光照对照（按现场时刻）。"""
        pair = self.site.pairs.get(device)
        if pair is None:
            return []
        group = self.site.group_of(device)
        found = []
        for own in self.valid_readings(device):
            for ref in self.valid_readings(pair):
                if abs(own["when"] - ref["when"]) > group["action_delta_max"]:
                    continue
                if window and not (window[0] <= own["when"] <= window[1]
                                   and window[0] <= ref["when"] <= window[1]):
                    continue
                if self.moving_at(device, own["when"]) or self.moving_at(pair, ref["when"]):
                    continue  # 正在移动的百叶不能拿来结束试验
                delta = abs(own["lux"] - ref["lux"])
                found.append({"device": device, "reference": pair,
                              "when": max(own["when"], ref["when"]),
                              "lux": own["lux"], "reference_lux": ref["lux"],
                              "delta": delta, "ok": delta <= group["lux_tolerance"]})
        found.sort(key=lambda item: item["when"])
        return found

    def _motion_controller(self, device, motion):
        if motion.epoch is None:
            return None
        grant = next((g for g in self.grants if g.epoch == motion.epoch and device in g.devices), None)
        return grant.controller if grant else None

    def trial_status(self, trial_id):
        with self._lock:
            return self._trial_status(self.trials[trial_id])

    def _trial_status(self, trial):
        group = self.site.groups[trial.group]
        window = (trial.start, trial.until)
        devices = {}
        for name in group["devices"]:
            state = self.devices.get(name)
            holder, _ = self.controller_of(name)
            usable = [c for c in self.comparisons(name, window)
                      if c["ok"] and state and state.angle_at(c["when"]) == trial.target]
            pair = self.site.pairs.get(name)
            interventions = []
            if state:
                for motion in state.motions.values():
                    if not motion.moved or not (trial.start <= motion.moved["actual"] <= trial.until):
                        continue
                    actor = self._motion_controller(name, motion)
                    if actor != trial.controller:
                        reason = motion.moved.get("reason")
                        interventions.append({"action": motion.action, "by": actor,
                                              "actual": motion.moved["actual"],
                                              "accepted": reason in group["manual_exceptions"] if reason else False})
            reference_ok = bool(pair and self.valid_readings(pair) and not self.moving_at(pair, self.now))
            if holder != trial.controller:
                plan = "manual_report"   # 控制权不在试验执行端：只给人工汇报
            elif not reference_ok:
                plan = "re_reference"    # 参照失效（探头移位或参照在运动）：重新找参照
            else:
                plan = "continue"        # 设备与探头正常：续做
            devices[name] = {"controller": holder,
                             "angle": state.angle if state else None,
                             "angle_actual": state.angle_actual if state else None,
                             "validated": bool(usable),
                             "comparison": usable[-1] if usable else None,
                             "interventions": interventions,
                             "plan": plan}
        all_validated = all(item["validated"] for item in devices.values())
        fragmented = len({item["controller"] for item in devices.values()}) > 1
        complete = all_validated and not fragmented  # 未完整接管不能按试验完成上报
        if complete:
            status = "complete"
        elif self.now < trial.start:
            status = "scheduled"
        elif self.now <= trial.until:
            status = "active"
        else:
            status = "incomplete"
        return {"id": trial.id, "group": trial.group, "target": trial.target,
                "window": [trial.start, trial.until], "status": status,
                "complete": complete, "fragmented": fragmented, "devices": devices}

    # ---- 值班查询 ----

    def why_allowed(self, device):
        """为什么会允许下一次控制：列出各授权/接管的效力与优先关系。"""
        with self._lock:
            holder, grant = self.controller_of(device)
            reasons = []
            mine = sorted((g for g in self.grants if device in g.devices), key=lambda g: (g.at, g.epoch))
            for item in mine:
                label = "接管" if item.kind == "takeover" else "授权"
                released = next((r[3] for r in self.releases
                                 if r[0] == item.controller and r[1] == item.epoch and r[2] == device), None)
                if grant is item:
                    reasons.append(f"{item.controller} 的 epoch {item.epoch} {label}当前有效"
                                   f"（{item.at} 起，至 {item.until}）")
                elif released is not None:
                    reasons.append(f"{item.controller} 的 epoch {item.epoch} {label}已于 {released} 释放")
                elif item.until < self.now:
                    reasons.append(f"{item.controller} 的 epoch {item.epoch} 控制期至 {item.until}，已终止")
                elif holder and self.site.rank(item.controller) > self.site.rank(holder):
                    reasons.append(f"{item.controller} 的 epoch {item.epoch} 仍有效，但 {holder} 优先")
                elif item.controller == holder:
                    reasons.append(f"{item.controller} 的 epoch {item.epoch} 已被 epoch {grant.epoch} 取代")
                else:
                    reasons.append(f"{item.controller} 的 epoch {item.epoch} 仍有效")
            if holder:
                stronger = [c for c in self.site.priority if self.site.rank(c) < self.site.rank(holder)]
                if stronger:
                    reasons.append(f"优先于 {holder} 的 {'、'.join(stronger)} 当前无有效授权")
                online = self._online_at(holder, self.now)
                reasons.append(f"{holder} 当前{'在线' if online else '失联'}；失联期间只允许继续已明确取得的适用权")
            else:
                online = False
                reasons.append("当前无有效控制者")
            return {"device": device, "controller": holder,
                    "epoch": grant.epoch if grant else None,
                    "until": grant.until if grant else None,
                    "online": online, "reasons": reasons,
                    "note": "设备状态以收单、角度、终态校验的回报为准，不能只看控制者在线"}

    def authorize(self, controller, devices):
        """逐台判定下一次控制；只接管半组时，全组动作不是整体有效。"""
        with self._lock:
            result = {}
            for name in devices:
                holder, grant = self.controller_of(name)
                why = []
                if holder == controller:
                    why.append(f"{controller} 持有 epoch {grant.epoch}（至 {grant.until}）")
                    if not self._online_at(controller, self.now):
                        why.append(f"{controller} 失联，不能发起新动作")
                elif holder:
                    why.append(f"{name} 现由 {holder} 控制（epoch {grant.epoch}，至 {grant.until}）")
                    if self.site.rank(holder) < self.site.rank(controller):
                        why.append(f"{holder} 优先于 {controller}")
                else:
                    why.append(f"{name} 当前无有效控制者")
                allowed = holder == controller and self._online_at(controller, self.now)
                result[name] = {"allowed": allowed, "reasons": why}
            return {"controller": controller, "devices": result,
                    "group_valid": all(item["allowed"] for item in result.values())}

    def signoff(self, trial_id):
        """当前是否适合签收观察，以及每一项原因。"""
        with self._lock:
            trial = self.trials[trial_id]
            status = self._trial_status(trial)
            window = (trial.start, trial.until)
            reasons = []
            for name, item in status["devices"].items():
                state = self.devices.get(name)
                pair = self.site.pairs.get(name)
                if not item["validated"]:
                    if not self.valid_readings(name):
                        reasons.append(f"{name} 无有效现场读数")
                    elif not [c for c in self.comparisons(name, window) if c["ok"]]:
                        reasons.append(f"{name} 在窗口内无容差内的有效对照")
                    else:
                        reasons.append(f"{name} 对照时刻未处于目标角度 {trial.target}")
                    if pair and not self.valid_readings(pair):
                        reasons.append(f"参照 {pair} 无有效读数（探头移位或缺失）")
                for hit in item["interventions"]:
                    if not hit["accepted"]:
                        reasons.append(f"{name} 有未列入人工例外的人工动作 {hit['action']}"
                                       f"（{hit['by']}，现场 {hit['actual']}）")
                if state:
                    for motion in state.motions.values():
                        if motion.pending:
                            reasons.append(f"{name} 的动作 {motion.action} 已收单未回报角度")
                        elif motion.unverified:
                            reasons.append(f"{name} 的动作 {motion.action} 未经终态校验")
            if status["fragmented"]:
                reasons.append("组内控制权分散，不能按全组有效上报")
            if not status["complete"]:
                reasons.append("试验未完整，不能签收为完成")
            return {"trial": trial_id, "appropriate": not reasons, "reasons": reasons}

    def shift_view(self):
        """交班视图：实际控制者、运动未决、已可用的光照对照与试验状态。"""
        with self._lock:
            names = set(self.site.device_group) | set(self.devices) | {r["device"] for r in self.readings}
            devices = {}
            for name in sorted(names):
                state = self.devices.get(name)
                holder, grant = self.controller_of(name)
                usable = [c for c in self.comparisons(name) if c["ok"]]
                devices[name] = {
                    "group": self.site.device_group.get(name),
                    "controller": holder,
                    "epoch": grant.epoch if grant else None,
                    "until": grant.until if grant else None,
                    "angle": state.angle if state else None,
                    "angle_actual": state.angle_actual if state else None,
                    "pending": sorted(m.action for m in state.motions.values() if m.pending) if state else [],
                    "unverified": sorted(m.action for m in state.motions.values() if m.unverified) if state else [],
                    "reference": self.site.pairs.get(name),
                    "comparison": usable[-1] if usable else None,
                    "notes": [text for _, text in state.notes] if state else [],
                }
            return {"now": self.now,
                    "devices": devices,
                    "controllers": {c: {"online": self._online_at(c, self.now)} for c in self._controllers()},
                    "probes": {p: {"location": self.location_at(p, 10 ** 9)} for p in sorted(self.probes)},
                    "actions": self._actions(),
                    "trials": {tid: self._trial_status(t) for tid, t in self.trials.items()},
                    "warnings": [f"[{when}] {text}" for when, text in self.warnings]}

    def _controllers(self):
        known = set(self.site.priority) | set(self.connectivity)
        known.update(g.controller for g in self.grants)
        return sorted(known)

    def _actions(self):
        """同组动作的完成情况：各设备状态与完成时间差。"""
        actions = {}
        for name in sorted(self.devices):
            for motion in self.devices[name].motions.values():
                entry = actions.setdefault(motion.action, {"devices": {}, "moved_actual": {}})
                if motion.authorized is False:
                    state = "unauthorized"
                elif motion.pending:
                    state = "pending"
                elif motion.unverified:
                    state = "unverified"
                else:
                    state = "done"
                entry["devices"][name] = state
                if motion.moved:
                    entry["moved_actual"][name] = motion.moved["actual"]
        for entry in actions.values():
            actuals = list(entry["moved_actual"].values())
            groups = {self.site.device_group.get(name) for name in entry["moved_actual"]}
            if len(actuals) >= 2 and len(groups) == 1:
                group = self.site.groups.get(groups.pop())
                if group:
                    spread = max(actuals) - min(actuals)
                    entry["spread"] = spread
                    entry["within_delta"] = spread <= group["action_delta_max"]
        return actions

    # ---- 查询分发 ----

    def handle_query(self, obj):
        query = obj["query"]
        if query == "shift_view":
            return self.shift_view()
        if query == "why_allowed":
            return self.why_allowed(obj["device"])
        if query == "authorize":
            return self.authorize(obj["controller"], list(obj["devices"]))
        if query == "signoff":
            return self.signoff(obj["trial"])
        if query == "trial":
            return self.trial_status(obj["id"])
        raise ValueError(f"未知查询 {query!r}")


class _Handler(socketserver.StreamRequestHandler):
    """每行一个 JSON 对象：带 kind 的是事件，带 query 的是查询。"""

    def handle(self):
        try:
            for line in self.rfile:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line.decode("utf-8"))
                    service = self.server.service
                    if "query" in obj:
                        with service._lock:
                            reply = service.handle_query(obj)
                    else:
                        reply = {"ok": True, "warnings": service.apply(obj)}
                except (ValueError, KeyError) as exc:
                    reply = {"ok": False, "error": str(exc)}
                self.wfile.write((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
        except (ConnectionError, BrokenPipeError):
            pass  # 复放程序发完即断开属正常情况


def main():
    parser = argparse.ArgumentParser(description="控制权交接与日照试验观察服务")
    parser.add_argument("--site", type=Path, default=ROOT / "inputs" / "site.json")
    parser.add_argument("--events", type=Path, help="预载事件文件（JSONL）")
    parser.add_argument("--port", type=int, help="监听本机端口：每行一个事件或查询")
    parser.add_argument("--view", action="store_true", help="打印交班视图")
    args = parser.parse_args()
    service = ControlService(load_site(args.site))
    if args.events:
        with args.events.open(encoding="utf-8") as source:
            for number, line in enumerate(source, 1):
                if not line.strip():
                    continue
                try:
                    service.apply(json.loads(line))
                except ValueError as exc:
                    raise SystemExit(f"第 {number} 行：{exc}")
    if args.view or args.port is None:
        print(json.dumps(service.shift_view(), ensure_ascii=False, indent=2))
    if args.port is not None:
        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        with Server(("127.0.0.1", args.port), _Handler) as server:
            server.service = service
            print(f"监听 127.0.0.1:{args.port}", file=sys.stderr)
            server.serve_forever()


if __name__ == "__main__":
    main()
