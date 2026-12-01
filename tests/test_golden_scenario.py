"""用固定输入验证完整换版与证据接续故事线。"""
import json
import unittest
from pathlib import Path

from field_inspect.config import load_events, load_site_config, verify_parts
from field_inspect.models import StepStatus, WorkStatus
from field_inspect.replay import run

ROOT = Path(__file__).resolve().parents[1]
INPUTS = ROOT / "inputs"


class GoldenScenarioTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.service, cls.outcomes = run(INPUTS)
        cls.dashboard = cls.service.dashboard()

    def test_part_hashes_all_match(self):
        config = load_site_config(INPUTS / "site.json")
        report = verify_parts(INPUTS / "package-parts.json", config)
        self.assertTrue(all(item["match"] for item in report.values()))

    def test_offer_does_not_move_any_work(self):
        # t8 打包完成只登记 offer，工单版本与状态不变
        offer_outcome = next(o for o in self.outcomes if o["kind"] == "offer")
        self.assertEqual(offer_outcome["result"]["version"], "v2")
        work = self.service.works["R1"]
        self.assertEqual(work.active_version, "v2")  # 直到 t30 loaded 才切换
        # 任何时刻都不存在由 offer 直接产生的签收
        self.assertTrue(all(
            e["kind"] != "offer" or e["result"].get("loaded_at") is None
            for e in self.outcomes))

    def test_migration_plan_classifies_each_step(self):
        migration = self.dashboard["migrations"][0]
        self.assertEqual(migration["from_version"], "v1")
        self.assertEqual(migration["to_version"], "v2")
        self.assertEqual(migration["reusable"], ["S1"])
        self.assertEqual(migration["text_updated"], ["S1"])
        self.assertEqual(migration["redo"], ["S2"])
        self.assertEqual(migration["added"], ["S3"])
        notes = " ".join(migration["notes"])
        self.assertIn("instrument_changed", notes)
        self.assertIn("order_changed", notes)

    def test_text_only_change_keeps_original_evidence(self):
        s1 = self.service.works["R1"].steps["S1"]
        self.assertEqual(s1.status, StepStatus.DONE)
        self.assertEqual(s1.evidence_ids, ["p1"])
        self.assertIn("仅说明文字变化", s1.change_note)
        self.assertEqual(self.service.evidence["p1"].version, "v1")

    def test_instrument_and_order_change_forces_redo_without_backdating(self):
        s2 = self.service.works["R1"].steps["S2"]
        self.assertEqual(s2.status, StepStatus.DONE)       # t52 用新版重做完成
        self.assertEqual(s2.evidence_ids, ["e3"])
        self.assertIn("必须按新版重做", s2.change_note)
        self.assertEqual(self.service.evidence["e2"].verdict, "superseded")
        self.assertEqual(self.service.evidence["e3"].version, "v2")
        self.assertEqual(self.service.evidence["e3"].receipt_at, 55)
        self.assertTrue(self.service.evidence["e3"].delivered)

    def test_disabled_step_becomes_manual_placeholder_by_eligibility(self):
        r1_s3 = self.service.works["R1"].steps["S3"]
        self.assertEqual(r1_s3.status, StepStatus.DONE)
        self.assertEqual(r1_s3.manual_approval, "hand-check")
        r2_s3 = self.service.works["R2"].steps["S3"]
        self.assertEqual(r2_s3.status, StepStatus.PLACEHOLDER)
        # 只有同区域、同版本且未完成的工单被放人工位
        self.assertNotIn("S3", [s for s in self.service.works["R2"].steps
                                if self.service.works["R2"].steps[s].status
                                == StepStatus.DONE])

    def test_late_old_load_notice_does_not_change_active_version(self):
        terminal = self.service.terminals["tablet"]
        late = [j for j in terminal.journal
                if j["record"]["type"] == "late_load_notice"]
        self.assertEqual(len(late), 1)
        self.assertEqual(late[0]["record"]["version"], "v1")
        self.assertEqual(late[0]["record"]["ignored_for_active_version"], "v2")
        self.assertEqual(terminal.active_version, "v2")

    def test_reboot_reports_loaded_version_and_stage(self):
        terminal = self.service.terminals["tablet"]
        boot = terminal.shadow.boots[-1]
        self.assertEqual(boot["boot"], 4)
        self.assertEqual(boot["loaded"], "v1")
        self.assertEqual(boot["parts"], ["a", "b", "c"])
        # 重启声明打开过 v1，但权威活动版本不被回退，仍等待 v2 门禁切换
        self.assertEqual(terminal.active_version, "v2")

    def test_storage_dedup_and_pins_protect_old_work(self):
        store = self.dashboard["storage"]
        parts = {p["asset_id"]: p for p in store["parts"]}
        # 两包共用图片 a 只存一份
        self.assertIn("a", parts)
        self.assertEqual(parts["a"]["pinned_by"].count("v2"), 1)
        # 旧任务仍在使用的 b 不能因停用/换版被回收
        self.assertIn("b", parts)
        self.assertTrue(any(pin.startswith("work:R1") for pin in parts["b"]["pinned_by"]))
        # 容量 18：正式区不超限，d 进入站点暂存
        self.assertLessEqual(store["committed_used"], store["capacity"])
        self.assertEqual(parts["d"]["staged"], True)

    def test_offline_evidence_queued_and_only_receipt_signs(self):
        backhaul = self.dashboard["backhaul"]
        # e2 断网采集，恢复后按 1 个发送槽进入在途，receipt 只确认了 e3
        self.assertEqual(backhaul["receipts"], ["e3"])
        in_flight = [d for d in backhaul["delivery_log"] if d["in_flight"]]
        self.assertEqual([d["evidence_id"] for d in in_flight], ["e2"])
        # p1 在线采集但站点从未给 receipt，因此仍不算核对签收
        self.assertFalse(self.service.evidence["p1"].delivered)

    def test_sign_requests_block_then_only_verified_evidence_advances(self):
        first, second = self.dashboard["sign_decisions"]
        self.assertFalse(first["signed"])
        self.assertIn("S2: 换版后必须重做", first["blockers"])
        self.assertIn("S3: 等待人工替代", first["blockers"])
        self.assertFalse(second["signed"])
        self.assertEqual(second["blockers"],
                         ["S1: 证据 p1 尚未由站点核对签收"])
        self.assertEqual(self.service.works["R1"].status, WorkStatus.OPEN)

    def test_handover_shows_original_evidence_and_unsigned_steps(self):
        view = self.service.handover("R1")
        evidence_ids = {item["evidence_id"] for item in view["evidence"]}
        self.assertEqual(evidence_ids, {"p1", "e2", "e3"})
        # 可检视载荷存在且带哈希，接手技师能查原设备证据
        for item in view["evidence"]:
            self.assertTrue(item["digest"])
            self.assertIn("payload", item)
        self.assertIn("S1", view["unsigned_steps"])
        self.assertEqual(view["active_version"], "v2")

    def test_event_count_and_order_preserved(self):
        raw = load_events(INPUTS / "events.jsonl")
        self.assertEqual(len(raw), len(self.outcomes))
        self.assertEqual([e["received"] for e in raw],
                         [o["received"] for o in self.outcomes])


if __name__ == "__main__":
    unittest.main()
