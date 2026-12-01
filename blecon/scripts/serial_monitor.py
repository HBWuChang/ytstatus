#!/usr/bin/env python3
"""读取 BTLock Keyboard 的 USB 串口事件，可选定时 PING。

用法:
  python3 scripts/serial_monitor.py --port /dev/cu.usbmodem21201
  python3 scripts/serial_monitor.py --port ... --ping
"""

import argparse
import time

import serial


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", required=True)
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--ping", action="store_true", help="每 10 秒发送 PING")
    args = parser.parse_args()

    with serial.Serial(args.port, args.baud, timeout=0.5) as port:
        print(f"opened {args.port}")
        last_ping = time.time()

        while True:
            line = port.readline()
            if line:
                print(line.decode("utf-8", "replace").rstrip())

            if args.ping and time.time() - last_ping >= 10:
                port.write(b"PING\n")
                last_ping = time.time()


if __name__ == "__main__":
    main()
