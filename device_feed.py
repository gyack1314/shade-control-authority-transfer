"""按原接收顺序转发合成设备消息。"""
import argparse
import json
from pathlib import Path
import socket
import sys


def frames(path):
    previous = -1
    with path.open(encoding="utf-8") as source:
        for line, record in enumerate(source, 1):
            obj = json.loads(record)
            if not isinstance(obj, dict):
                raise ValueError(f"第 {line} 行不是设备消息")
            now = obj.get("received")
            if (type(now) is not int or now < previous or not isinstance(obj.get("data"), dict)
                    or not all(isinstance(obj.get(key), str) and obj[key] for key in ("source", "kind"))):
                raise ValueError(f"第 {line} 行的时间或格式无效")
            previous = now
            yield record.rstrip("\n").encode("utf-8") + b"\n"


def main():
    parser = argparse.ArgumentParser(description="复放本机合成设备数据")
    parser.add_argument("path", type=Path)
    parser.add_argument("--port", type=int, help="本机监听端口")
    args = parser.parse_args()
    if args.port is None:
        for frame in frames(args.path):
            sys.stdout.buffer.write(frame)
    else:
        with socket.create_connection(("127.0.0.1", args.port), timeout=5) as target:
            for frame in frames(args.path):
                target.sendall(frame)


if __name__ == "__main__":
    main()
