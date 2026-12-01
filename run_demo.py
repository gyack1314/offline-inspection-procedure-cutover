"""一键联调：复放合成包与巡检事件，打印换版与证据接续的关键结论。"""
from pathlib import Path

from field_inspect.config import verify_parts, load_site_config
from field_inspect.replay import build_service

ROOT = Path(__file__).resolve().parent


def main() -> int:
    inputs = ROOT / "inputs"
    service, events, part_report = build_service(inputs)
    service.replay(events)
    board = service.dashboard()

    print("== 部件哈希核对 ==")
    for asset_id, item in part_report.items():
        print(f"  {asset_id}: {'OK' if item['match'] else 'MISMATCH'}")

    print("\n== 换版迁移计划 ==")
    for plan in board["migrations"]:
        print(f"  {plan['work_id']}: {plan['from_version']} -> {plan['to_version']}")
        print(f"    沿用 {plan['reusable']} | 重做 {plan['redo']} | 新增 {plan['added']}")

    print("\n== 工单步骤状态 ==")
    for device, works in board["devices"].items():
        for work in works:
            print(f"  设备 {device} 工单 {work['work_id']} "
                  f"({work['active_version']}, {work['status']})")
            for step in work["steps"]:
                print(f"    {step['step_id']}: {step['status']} "
                      f"证据={step['evidence_ids']} 备注={step['change_note']}")

    print("\n== 站点回传 ==")
    print(f"  排队 {board['backhaul']['queued']} | receipt {board['receipts']}")

    print("\n== 签收评估 ==")
    for decision in board["sign_decisions"]:
        verdict = "可签收" if decision["signed"] else "阻断"
        print(f"  t={decision['at']} {decision['work']}: {verdict} {decision['blockers']}")

    print("\n== 存储 ==")
    store = board["storage"]
    print(f"  正式 {store['committed_used']}/{store['capacity']} "
          f"暂存 {store['staged_used']} 回收 {[e['asset_id'] for e in store['evictions']]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
