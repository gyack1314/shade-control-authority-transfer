"""检查消息复放的格式、本地传输和接收顺序。"""
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest

from device_feed import frames


ROOT = Path(__file__).resolve().parents[1]
INPUT = ROOT / "inputs" / "events.jsonl"


class DeviceFeedTest(unittest.TestCase):
    def test_sources_and_stdout(self):
        config = json.loads((INPUT.parent / "site.json").read_text(encoding="utf-8"))
        self.assertTrue(config)
        expected = list(frames(INPUT))
        self.assertGreater(len({json.loads(line)["source"] for line in expected}), 2)
        run = subprocess.run([sys.executable, str(ROOT / "device_feed.py"), str(INPUT)],
                             capture_output=True, check=True)
        self.assertEqual(run.stdout.splitlines(), b"".join(expected).splitlines())

    def test_reject_inverted_order(self):
        a, *_, b = list(frames(INPUT))
        with tempfile.TemporaryDirectory() as temp:
            damaged = Path(temp) / "events.jsonl"
            damaged.write_bytes(b + a)
            with self.assertRaisesRegex(ValueError, "第 2 行"):
                list(frames(damaged))

    def test_loopback(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(10)
            with subprocess.Popen([sys.executable, str(ROOT / "device_feed.py"), str(INPUT),
                                   "--port", str(listener.getsockname()[1])]) as feeder:
                client, _ = listener.accept()
                with client, client.makefile("rb") as source:
                    client.settimeout(10)
                    actual = list(source)
                self.assertEqual(feeder.wait(timeout=10), 0)
        self.assertEqual(actual, list(frames(INPUT)))
