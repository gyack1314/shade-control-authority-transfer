"""回放合成事件流，检查控制权交接与试验观察的判定。"""
import json
from pathlib import Path
import socket
import subprocess
import sys
import time
import unittest

from control_service import ControlService, load_site


ROOT = Path(__file__).resolve().parents[1]
EVENTS = ROOT / "inputs" / "events.jsonl"


def replay(service, records):
    for record in records:
        service.apply(record)
    return service


def base_service():
    return ControlService(load_site(ROOT / "inputs" / "site.json"))


def authority(service, devices, epoch=1, until=100, at=0, controller="region"):
    return service.apply({"received": at, "source": "desk", "kind": "authority",
                          "data": {"controller": controller, "devices": devices,
                                   "epoch": epoch, "until": until}})


class ReplayTest(unittest.TestCase):
    """inputs/events.jsonl 的完整叙事：接管、失联、迟到终态、探头移位。"""

    @classmethod
    def setUpClass(cls):
        cls.service = base_service()
        for line in EVENTS.read_text(encoding="utf-8").splitlines():
            cls.service.apply(json.loads(line))
        cls.view = cls.service.shift_view()

    def test_actual_controllers(self):
        devices = self.view["devices"]
        self.assertEqual((devices["a"]["controller"], devices["a"]["epoch"]), ("region", 3))
        self.assertEqual((devices["b"]["controller"], devices["b"]["epoch"]), ("region", 3))
        self.assertEqual(devices["c"]["controller"], "region")
        self.assertEqual(devices["d"]["until"], 90)

    def test_stale_final_state_keeps_manual_angle(self):
        a = self.service.devices["a"]
        self.assertEqual((a.angle, a.angle_actual), (15, 17))  # 较新的人工动作 local1
        self.assertIn((14, 42, "turn1"), a.history)            # 迟到的终态只说明曾移动
        self.assertTrue(a.notes)
        self.assertEqual(self.view["devices"]["a"]["angle"], 15)

    def test_feedback_channels_are_independent(self):
        b = self.service.devices["b"]
        self.assertEqual(b.motions["turn1"].received_at, 12)          # 收单
        self.assertEqual(b.motions["turn1"].moved["actual"], 20)      # 角度
        self.assertEqual(b.motions["turn1"].attested["at"], 36)       # 终态校验
        self.assertEqual(self.view["devices"]["a"]["unverified"], ["local1", "turn1"])

    def test_probe_relocation_invalidates_reading(self):
        reading = self.service.readings[-1]  # p-c 在 37 声称位于 C
        ok, reason = self.service.reading_valid(reading)
        self.assertFalse(ok)
        self.assertIn("p-c", reason)
        self.assertEqual(self.view["probes"]["p-c"]["location"], "A")

    def test_trial_not_reported_complete(self):
        status = self.service.trial_status("sun1")
        self.assertFalse(status["complete"])
        self.assertEqual(status["status"], "incomplete")
        self.assertTrue(status["devices"]["b"]["validated"])   # 未受影响的部分保留
        self.assertFalse(status["devices"]["a"]["validated"])

    def test_available_comparison(self):
        comparison = self.view["devices"]["b"]["comparison"]
        self.assertEqual((comparison["delta"], comparison["ok"]), (8, True))
        self.assertIsNone(self.view["devices"]["a"]["comparison"])

    def test_plan_after_control_returns(self):
        plans = {name: item["plan"] for name, item in self.service.trial_status("sun2")["devices"].items()}
        self.assertEqual(plans, {"a": "re_reference", "b": "continue"})

    def test_group_action_spread(self):
        turn1 = self.view["actions"]["turn1"]
        self.assertEqual(turn1["moved_actual"], {"a": 14, "b": 20})
        self.assertTrue(turn1["within_delta"])  # 6 秒，未超过同组动作必须完成的时间 10 秒

    def test_why_allowed(self):
        why = self.service.why_allowed("a")
        self.assertEqual((why["controller"], why["epoch"]), ("region", 3))
        self.assertTrue(any("释放" in reason for reason in why["reasons"]))
        self.assertTrue(any("优先" in reason for reason in why["reasons"]))

    def test_signoff(self):
        result = self.service.signoff("sun1")
        self.assertFalse(result["appropriate"])
        self.assertTrue(any("人工" in reason for reason in result["reasons"]))
        self.assertTrue(any("未完整" in reason for reason in result["reasons"]))


class HandoverRuleTest(unittest.TestCase):
    """交接规则：半组接管、失联、控制期终止与已执行的区别。"""

    def test_half_group_takeover_blocks_whole_group_claim(self):
        service = base_service()
        authority(service, ["a", "b"], epoch=1, until=90)
        service.apply({"received": 15, "source": "desk", "kind": "takeover",
                       "data": {"controller": "local", "devices": ["a"], "epoch": 2, "until": 40}})
        auth = service.authorize("region", ["a", "b"])
        self.assertFalse(auth["devices"]["a"]["allowed"])
        self.assertTrue(auth["devices"]["b"]["allowed"])
        self.assertFalse(auth["group_valid"])  # 接管了半组，不能声称全组有效

    def test_rogue_epoch_motion_flagged(self):
        service = base_service()
        authority(service, ["a"], epoch=1, until=90)
        service.apply({"received": 15, "source": "desk", "kind": "takeover",
                       "data": {"controller": "local", "devices": ["a"], "epoch": 2, "until": 40}})
        warnings = service.apply({"received": 20, "source": "a", "kind": "received",
                                  "data": {"action": "turnX", "epoch": 1}})
        self.assertTrue(warnings)
        self.assertEqual(service.devices["a"].motions["turnX"].authorized, False)

    def test_offline_controller_keeps_existing_but_no_new(self):
        service = base_service()
        authority(service, ["a"], epoch=1, until=90)
        service.apply({"received": 5, "source": "region", "kind": "offline", "data": {}})
        warnings = authority(service, ["a"], epoch=2, until=80, at=6)
        self.assertTrue(warnings)  # 失联期间不接受新的授权
        _, grant = service.controller_of("a")
        self.assertEqual(grant.epoch, 1)  # 已明确取得的适用权继续
        replay(service, [
            {"received": 7, "source": "a", "kind": "received", "data": {"action": "k1", "epoch": 1}},
            {"received": 9, "source": "a", "kind": "moved",
             "data": {"action": "k1", "epoch": 1, "angle": 30, "actual": 8}},
        ])
        self.assertEqual(service.devices["a"].angle, 30)  # 失联前收到的命令仍可能执行

    def test_terminated_epoch_distinguishes_execution(self):
        service = base_service()
        authority(service, ["a"], epoch=1, until=20)
        replay(service, [
            {"received": 5, "source": "a", "kind": "received", "data": {"action": "act1", "epoch": 1}},
            {"received": 25, "source": "a", "kind": "moved",
             "data": {"action": "act1", "epoch": 1, "angle": 30, "actual": 18}},
        ])
        self.assertEqual(service.devices["a"].angle, 30)  # 终止前已执行：如实记录
        warnings = service.apply({"received": 30, "source": "a", "kind": "received",
                                  "data": {"action": "act2", "epoch": 1}})
        self.assertTrue(warnings)  # 终止后的新收单：旧控制期不再适用
        self.assertEqual(service.devices["a"].motions["act2"].authorized, False)

    def test_group_unit_takeover_rejected(self):
        service = base_service()
        authority(service, ["c", "d"], epoch=1, until=90)
        warnings = service.apply({"received": 10, "source": "desk", "kind": "takeover",
                                  "data": {"controller": "local", "devices": ["c"], "epoch": 2, "until": 40}})
        self.assertTrue(warnings)  # control 组只能整组接管
        self.assertEqual(service.controller_of("c")[0], "region")
        service.apply({"received": 12, "source": "desk", "kind": "takeover",
                       "data": {"controller": "local", "devices": ["c", "d"], "epoch": 3, "until": 40}})
        self.assertEqual(service.controller_of("c")[0], "local")

    def test_delayed_attestation_does_not_rewrite_orientation(self):
        service = base_service()
        authority(service, ["a"], epoch=1, until=90)
        replay(service, [
            {"received": 11, "source": "a", "kind": "moved",
             "data": {"action": "old1", "epoch": 1, "angle": 30, "actual": 10}},
            {"received": 21, "source": "a", "kind": "moved",
             "data": {"action": "new1", "epoch": 1, "angle": 45, "actual": 20}},
            {"received": 30, "source": "a", "kind": "attested",
             "data": {"action": "old1", "epoch": 1, "angle": 30, "at": 15}},
        ])
        a = service.devices["a"]
        self.assertEqual((a.angle, a.angle_actual), (45, 20))  # 迟到的终态不改写此刻朝向
        self.assertEqual(a.angle_at(12), 30)                   # 但能说明上一轮曾移动


class ObservationRuleTest(unittest.TestCase):
    """观察规则：容差、移动中的百叶、探头移位、人工例外。"""

    def test_lux_tolerance_boundary(self):
        service = base_service()
        replay(service, [
            {"received": 10, "source": "p-a", "kind": "lux",
             "data": {"when": 10, "device": "a", "location": "A", "lux": 100}},
            {"received": 10, "source": "p-c", "kind": "lux",
             "data": {"when": 10, "device": "c", "location": "C", "lux": 118}},
            {"received": 20, "source": "p-a", "kind": "lux",
             "data": {"when": 20, "device": "a", "location": "A", "lux": 100}},
            {"received": 20, "source": "p-c", "kind": "lux",
             "data": {"when": 20, "device": "c", "location": "C", "lux": 119}},
        ])
        by_pair = {(item["when"], item["delta"]): item["ok"] for item in service.comparisons("a")}
        self.assertTrue(by_pair[(10, 18)])    # 容差 18：等于可以
        self.assertFalse(by_pair[(20, 19)])   # 超出不行

    def test_relocation_window_readings(self):
        service = base_service()
        service.apply({"received": 5, "source": "desk", "kind": "move_sensor",
                       "data": {"probe": "p-c", "from": "C", "to": "A", "actual": 4, "until": 8}})
        for when, location, expected in [(3, "C", True), (6, "A", False), (9, "A", True)]:
            service.apply({"received": 10 + when, "source": "p-c", "kind": "lux",
                           "data": {"when": when, "device": "c", "location": location, "lux": 500}})
        results = [service.reading_valid(r)[0] for r in service.readings]
        self.assertEqual(results, [True, False, True])  # 移位期间的读数不算

    def test_moving_blind_reading_cannot_end_trial(self):
        service = base_service()
        authority(service, ["a", "b", "c", "d"], epoch=1, until=100)
        service.apply({"received": 2, "source": "desk", "kind": "trial",
                       "data": {"id": "t1", "group": "hall", "target": 40, "from": 5, "until": 50}})
        replay(service, [
            {"received": 6, "source": "a", "kind": "received", "data": {"action": "k1", "epoch": 1}},
            {"received": 20, "source": "p-a", "kind": "lux",
             "data": {"when": 20, "device": "a", "location": "A", "lux": 500}},
            {"received": 20, "source": "p-c", "kind": "lux",
             "data": {"when": 20, "device": "c", "location": "C", "lux": 510}},
        ])
        self.assertEqual(service.comparisons("a"), [])  # a 已收单未回报：正在移动
        service.apply({"received": 30, "source": "a", "kind": "moved",
                       "data": {"action": "k1", "epoch": 1, "angle": 40, "actual": 8}})
        self.assertEqual(len(service.comparisons("a")), 1)  # 现场 8 秒已停稳，20 秒的读数可用

    def test_fragmented_group_is_not_complete(self):
        service = base_service()
        authority(service, ["a", "b", "c", "d"], epoch=1, until=100)
        service.apply({"received": 3, "source": "desk", "kind": "takeover",
                       "data": {"controller": "local", "devices": ["a"], "epoch": 2, "until": 80}})
        service.apply({"received": 4, "source": "desk", "kind": "trial",
                       "data": {"id": "t1", "group": "hall", "target": 40, "from": 5, "until": 50}})
        replay(service, [
            {"received": 6, "source": "b", "kind": "received", "data": {"action": "k1", "epoch": 1}},
            {"received": 9, "source": "b", "kind": "moved",
             "data": {"action": "k1", "epoch": 1, "angle": 40, "actual": 8}},
            {"received": 9, "source": "a", "kind": "moved",
             "data": {"action": "h1", "epoch": 2, "angle": 40, "actual": 8}},
            {"received": 20, "source": "p-a", "kind": "lux",
             "data": {"when": 20, "device": "a", "location": "A", "lux": 500}},
            {"received": 20, "source": "p-c", "kind": "lux",
             "data": {"when": 20, "device": "c", "location": "C", "lux": 510}},
            {"received": 21, "source": "p-b", "kind": "lux",
             "data": {"when": 21, "device": "b", "location": "B", "lux": 505}},
            {"received": 21, "source": "p-d", "kind": "lux",
             "data": {"when": 21, "device": "d", "location": "D", "lux": 520}},
        ])
        status = service.trial_status("t1")
        self.assertTrue(all(item["validated"] for item in status["devices"].values()))
        self.assertTrue(status["fragmented"])
        self.assertFalse(status["complete"])  # 未完整接管，不能误报成试验完成
        self.assertFalse(service.signoff("t1")["appropriate"])

    def test_complete_trial_can_be_signed_off(self):
        service = base_service()
        authority(service, ["a", "b", "c", "d"], epoch=1, until=100)
        service.apply({"received": 2, "source": "desk", "kind": "trial",
                       "data": {"id": "t1", "group": "hall", "target": 40, "from": 5, "until": 50}})
        replay(service, [
            {"received": 6, "source": "a", "kind": "received", "data": {"action": "k1", "epoch": 1}},
            {"received": 6, "source": "b", "kind": "received", "data": {"action": "k1", "epoch": 1}},
            {"received": 9, "source": "a", "kind": "moved",
             "data": {"action": "k1", "epoch": 1, "angle": 40, "actual": 8}},
            {"received": 10, "source": "b", "kind": "moved",
             "data": {"action": "k1", "epoch": 1, "angle": 40, "actual": 9}},
            {"received": 12, "source": "a", "kind": "attested",
             "data": {"action": "k1", "epoch": 1, "angle": 40, "at": 12}},
            {"received": 12, "source": "b", "kind": "attested",
             "data": {"action": "k1", "epoch": 1, "angle": 40, "at": 12}},
            {"received": 20, "source": "p-a", "kind": "lux",
             "data": {"when": 20, "device": "a", "location": "A", "lux": 500}},
            {"received": 20, "source": "p-c", "kind": "lux",
             "data": {"when": 20, "device": "c", "location": "C", "lux": 510}},
            {"received": 21, "source": "p-b", "kind": "lux",
             "data": {"when": 21, "device": "b", "location": "B", "lux": 505}},
            {"received": 21, "source": "p-d", "kind": "lux",
             "data": {"when": 21, "device": "d", "location": "D", "lux": 520}},
        ])
        status = service.trial_status("t1")
        self.assertTrue(status["complete"])
        self.assertEqual(status["status"], "complete")
        self.assertTrue(service.signoff("t1")["appropriate"])
        self.assertEqual(service.shift_view()["actions"]["k1"]["spread"], 1)


class ServerTest(unittest.TestCase):
    """本机端口：device_feed 复放 + 值班查询 + 反复提交。"""

    def test_replay_query_and_resubmit(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        server = subprocess.Popen([sys.executable, str(ROOT / "control_service.py"),
                                   "--port", str(port)], stderr=subprocess.DEVNULL)
        try:
            deadline = time.time() + 10
            while True:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=1):
                        break
                except OSError:
                    if time.time() > deadline:
                        raise
                    time.sleep(0.05)
            subprocess.run([sys.executable, str(ROOT / "device_feed.py"), str(EVENTS),
                            "--port", str(port)], check=True, timeout=15)
            with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
                reader = conn.makefile("r", encoding="utf-8")
                writer = conn.makefile("w", encoding="utf-8")

                def ask(obj):
                    writer.write(json.dumps(obj) + "\n")
                    writer.flush()
                    return json.loads(reader.readline())

                view = ask({"query": "shift_view"})
                self.assertEqual(view["devices"]["a"]["controller"], "region")
                self.assertFalse(view["trials"]["sun1"]["complete"])

                # 本地端反复提交：再次接管 a，区域端的全组动作不再整体有效
                ack = ask({"received": 60, "source": "desk", "kind": "takeover",
                           "data": {"controller": "local", "devices": ["a"], "epoch": 4, "until": 80}})
                self.assertTrue(ack["ok"])
                self.assertEqual(ask({"query": "why_allowed", "device": "a"})["controller"], "local")
                auth = ask({"query": "authorize", "controller": "region", "devices": ["a", "b"]})
                self.assertFalse(auth["group_valid"])

                # 释放后控制权回到区域端
                ask({"received": 70, "source": "local", "kind": "release",
                     "data": {"epoch": 4, "devices": ["a"]}})
                self.assertEqual(ask({"query": "why_allowed", "device": "a"})["controller"], "region")
        finally:
            server.terminate()
            server.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
