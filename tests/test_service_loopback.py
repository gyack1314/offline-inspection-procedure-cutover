"""运行服务联调：TCP 帧入口、HTTP 看板、班长提交与接手查询。"""
import json
import socket
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

from field_inspect.server import SharedService, make_http_handler, make_tcp_handler
from http.server import ThreadingHTTPServer
import socketserver

ROOT = Path(__file__).resolve().parents[1]
INPUTS = ROOT / "inputs"


def _get(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=10) as response:
        return json.loads(response.read().decode("utf-8"))


def _post(url: str, payload: dict) -> dict:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as response:
        return json.loads(response.read().decode("utf-8"))


class ServiceLoopbackTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        state_dir = Path(self.temp.name) / "state"
        self.shared = SharedService(INPUTS, state_dir)
        self.tcp = socketserver.ThreadingTCPServer(
            ("127.0.0.1", 0), make_tcp_handler(self.shared))
        self.http = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_http_handler(self.shared))
        threading.Thread(target=self.tcp.serve_forever, daemon=True).start()
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        time.sleep(0.05)
        self.base = f"http://127.0.0.1:{self.http.server_address[1]}"

    def tearDown(self):
        self.tcp.shutdown()
        self.http.shutdown()
        self.temp.cleanup()

    def test_dashboard_reflects_replayed_history(self):
        dashboard = _get(f"{self.base}/dashboard")
        self.assertEqual(dashboard["package_state"]["v2"], "active")
        self.assertEqual(dashboard["terminals"]["tablet"]["active_version"], "v2")
        self.assertIn("R1", dashboard["devices"]["A"][0]["work_id"])

    def test_tcp_frame_advances_state_like_feed(self):
        event = {"received": 100, "kind": "receipt", "source": "site",
                 "data": {"work": "R1", "evidence": "p1", "at": 99}}
        with socket.create_connection(self.tcp.server_address, timeout=5) as conn:
            conn.sendall((json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8"))
        deadline = time.time() + 5
        while time.time() < deadline:
            if "p1" in self.shared.service.receipts:
                break
            time.sleep(0.02)
        self.assertIn("p1", self.shared.service.receipts)

    def test_foreman_posts_new_work_and_sees_handover(self):
        event = {"received": 110, "kind": "job", "source": "desk",
                 "data": {"id": "R3", "device": "C", "version": "v2"}}
        result = _post(f"{self.base}/events", event)
        self.assertEqual(result["received"], 1)
        handover = _get(f"{self.base}/handover?work=R3")
        self.assertEqual(handover["work_id"], "R3")
        self.assertIn("S1", handover["unsigned_steps"])
        self.assertIn("payload", handover["evidence"][0]) if handover["evidence"] else None

    def test_handover_unknown_work_returns_404(self):
        import urllib.error
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            _get(f"{self.base}/handover?work=NOPE")
        self.assertEqual(ctx.exception.code, 404)

    def test_terminal_journal_persisted_to_state_dir(self):
        state_dir = Path(self.temp.name) / "state"
        journal = state_dir / "tablet.journal.jsonl"
        self.assertTrue(journal.exists())
        lines = [json.loads(line) for line in journal.read_text(
            encoding="utf-8").splitlines()]
        self.assertTrue(all("hash" in line and "record" in line for line in lines))
        snapshot = json.loads((state_dir / "tablet.state.json").read_text(
            encoding="utf-8"))
        self.assertEqual(snapshot["active_version"], "v2")


if __name__ == "__main__":
    unittest.main()
