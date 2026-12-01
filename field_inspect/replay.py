"""复放引擎入口：加载站点资料，顺序复放事件，输出权威状态。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from .config import load_events, load_site_config, verify_parts
from .site import SiteService

ROOT = Path(__file__).resolve().parents[1]


def build_service(inputs_dir: Path | None = None,
                  state_dir: Path | None = None) -> tuple[SiteService, list[dict], dict]:
    inputs_dir = inputs_dir or ROOT / "inputs"
    config = load_site_config(inputs_dir / "site.json")
    events = load_events(inputs_dir / "events.jsonl")
    part_report = verify_parts(inputs_dir / "package-parts.json", config)
    service = SiteService(config, state_dir=state_dir)
    return service, events, part_report


def run(inputs_dir: Path | None = None,
        state_dir: Path | None = None) -> tuple[SiteService, list[dict]]:
    service, events, part_report = build_service(inputs_dir, state_dir)
    outcomes = service.replay(events)
    return service, outcomes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="复放设备消息并输出站点权威状态")
    parser.add_argument("--inputs", type=Path, default=ROOT / "inputs",
                        help="site.json / events.jsonl / package-parts.json 目录")
    parser.add_argument("--state-dir", type=Path,
                        help="设备端追加日志与状态快照目录")
    parser.add_argument("--out", type=Path, help="把完整看板 JSON 写入该文件")
    parser.add_argument("--handover", help="输出指定工单的接手查询视图")
    args = parser.parse_args(argv)

    service, events, part_report = build_service(args.inputs, args.state_dir)
    outcomes = service.replay(events)

    summary = {
        "part_hash_report": part_report,
        "event_outcomes": outcomes,
        "dashboard": service.dashboard(),
    }
    if args.handover:
        summary["handover"] = service.handover(args.handover)
    text = json.dumps(summary, ensure_ascii=False, indent=2)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
