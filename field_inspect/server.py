"""运行服务：监听设备帧、推进站点状态，并提供班长看板与接手查询。

协议与 device_feed.py 对齐：每条消息为一行 UTF-8 JSON（换行分帧）。
- POST/送入设备帧：TCP 连接逐行发送事件；
- 班长看板、接手查询：HTTP GET /dashboard 与 /handover?work=R1；
- 班长提交下一项工单或步骤变更：HTTP POST /events，body 为 JSON 事件数组。
"""
from __future__ import annotations

import argparse
import json
import socketserver
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .replay import build_service


class SharedService:
    def __init__(self, inputs_dir: Path, state_dir: Path | None = None):
        self.lock = threading.Lock()
        self.service, self.events, self.part_report = build_service(
            inputs_dir, state_dir
        )
        # 启动即复放历史事件，使服务进入当前权威状态
        self.service.replay(self.events)

    def push(self, event: dict) -> dict:
        with self.lock:
            return self.service.handle(event)


def make_tcp_handler(shared: SharedService):
    class FrameHandler(socketserver.StreamRequestHandler):
        def handle(self):
            for raw in self.rfile:
                line = raw.strip()
                if not line:
                    continue
                event = json.loads(line.decode("utf-8"))
                shared.push(event)

    return FrameHandler


def make_http_handler(shared: SharedService):
    class HttpHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # 静默，保持联调输出干净
            return

        def _send(self, payload: dict, status: int = 200):
            body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parsed = urlparse(self.path)
            with shared.lock:
                if parsed.path == "/dashboard":
                    self._send(shared.service.dashboard())
                elif parsed.path == "/handover":
                    work_id = parse_qs(parsed.query).get("work", [""])[0]
                    if work_id not in shared.service.works:
                        self._send({"error": "unknown_work", "work": work_id}, 404)
                    else:
                        self._send(shared.service.handover(work_id))
                elif parsed.path == "/health":
                    self._send({"ok": True, "now": shared.service.now})
                else:
                    self._send({"error": "not_found"}, 404)

        def do_POST(self):
            parsed = urlparse(self.path)
            if parsed.path != "/events":
                self._send({"error": "not_found"}, 404)
                return
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            events = body if isinstance(body, list) else [body]
            outcomes = [shared.push(event) for event in events]
            self._send({"received": len(outcomes), "outcomes": outcomes})

    return HttpHandler


def serve(inputs_dir: Path, tcp_port: int, http_port: int,
          state_dir: Path | None = None) -> None:
    shared = SharedService(inputs_dir, state_dir)
    tcp_server = socketserver.ThreadingTCPServer(
        ("127.0.0.1", tcp_port), make_tcp_handler(shared)
    )
    http_server = ThreadingHTTPServer(
        ("127.0.0.1", http_port), make_http_handler(shared)
    )
    threading.Thread(target=tcp_server.serve_forever, daemon=True).start()
    threading.Thread(target=http_server.serve_forever, daemon=True).start()
    print(f"TCP 帧服务: 127.0.0.1:{tcp_port}")
    print(f"HTTP 看板:   http://127.0.0.1:{http_port}/dashboard")
    print(f"接手查询:    http://127.0.0.1:{http_port}/handover?work=R1")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        tcp_server.shutdown()
        http_server.shutdown()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="运行站点配置与证据接续服务")
    parser.add_argument("--inputs", type=Path, default=Path("inputs"))
    parser.add_argument("--tcp-port", type=int, default=9101)
    parser.add_argument("--http-port", type=int, default=9102)
    parser.add_argument("--state-dir", type=Path)
    args = parser.parse_args(argv)
    serve(args.inputs, args.tcp_port, args.http_port, args.state_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
