"""用合成包构造边界场景，验证门禁与接续规则的否定路径。"""
import tempfile
import unittest
from pathlib import Path

from field_inspect.config import load_events, load_site_config
from field_inspect.crypto import sha256_text
from field_inspect.models import StepStatus
from field_inspect.site import SiteService
from field_inspect.synthetic import ScenarioBuilder


def replay_builder(builder: ScenarioBuilder,
                   capabilities: set[str] | None = None) -> SiteService:
    with tempfile.TemporaryDirectory() as temp:
        directory = Path(temp)
        builder.write(directory)
        config = load_site_config(directory / "site.json")
        config.capabilities = capabilities
        events = load_events(directory / "events.jsonl")
        service = SiteService(config)
        service.replay(events)
        return service


def two_version_builder() -> ScenarioBuilder:
    builder = ScenarioBuilder(storage=30, send_slots=1)
    builder.add_part("a", "共享图片\n", blocks=4)
    builder.add_part("b", "旧说明\n", blocks=4)
    builder.add_part("c", "新说明\n", blocks=4)
    builder.add_package("v1", ["a", "b"], {
        "S1": {"input": "calA", "after": [], "evidence": "reading"},
    })
    builder.add_package("v2", ["a", "c"], {
        "S1": {"input": "calB", "after": [], "evidence": "reading"},
    })
    return builder


class ActivationGateTest(unittest.TestCase):
    def test_capability_gate_blocks_activation(self):
        builder = two_version_builder()
        builder.job("W1", "A", "v1")
        builder.loaded("v1", ["a", "b"], boot=1)
        builder.offer("v2", "east", by=100)
        builder.segments("v2", ["c"], boot=1)
        builder.loaded("v2", ["a", "c"], boot=1)
        service = replay_builder(builder, capabilities={"calA"})
        terminal = service.terminals["tablet"]
        self.assertEqual(terminal.active_version, "v1")
        failure = terminal.activation_failures[-1]
        self.assertEqual(failure["missing_capabilities"], ["calB"])
        self.assertFalse(service.works["W1"].active_version == "v2")

    def test_missing_part_blocks_activation(self):
        builder = two_version_builder()
        builder.job("W1", "A", "v1")
        builder.loaded("v1", ["a", "b"], boot=1)
        builder.offer("v2", "east", by=100)
        # 只收到 c，loaded 却声称 a+c 齐备：内容门禁仍以包定义为准
        builder.loaded("v2", ["a", "c"], boot=1)
        service = replay_builder(builder)
        self.assertEqual(service.terminals["tablet"].active_version, "v1")

    def test_bad_segment_digest_is_rejected(self):
        builder = two_version_builder()
        builder.event("segment", "tablet",
                      {"version": "v2", "part": "c", "boot": 1,
                       "sha256": "deadbeef"})
        service = replay_builder(builder)
        self.assertTrue(any(
            item.get("reason") == "sha256 核对不符"
            for item in service.rejections))
        self.assertNotIn("c", service.terminals["tablet"].verified_parts)


class EvidenceIntegrityTest(unittest.TestCase):
    def test_wrong_instrument_generation_rejected(self):
        builder = two_version_builder()
        builder.job("W1", "A", "v1")
        builder.loaded("v1", ["a", "b"], boot=1)
        builder.evidence("W1", "S1", "v1", 1, "ev1", at=5,
                         instrument="calB")  # v1 只允许 calA
        service = replay_builder(builder)
        record = service.evidence["ev1"]
        self.assertEqual(record.verdict, "rejected")
        self.assertIn("仪表代次", record.reject_reason)
        self.assertEqual(service.works["W1"].steps["S1"].status,
                         StepStatus.OPEN)

    def test_stale_version_confirmation_cannot_advance(self):
        builder = two_version_builder()
        builder.job("W1", "A", "v1")
        builder.loaded("v1", ["a", "b"], boot=1)
        builder.evidence("W1", "S1", "v1", 1, "old1", at=5)
        builder.offer("v2", "east", by=100)
        builder.segments("v2", ["c"], boot=1)
        builder.loaded("v2", ["a", "c"], boot=2)
        # 换版后迟到的 v1 确认
        builder.evidence("W1", "S1", "v1", 2, "late1", at=20)
        service = replay_builder(builder)
        self.assertEqual(service.evidence["late1"].verdict, "rejected")
        self.assertIn("stale_version", service.evidence["late1"].reject_reason)
        self.assertEqual(service.works["W1"].active_version, "v2")
        # 迟到确认仍进入证据留档，接手技师可追溯，但不会推进检查
        handover = service.handover("W1")
        self.assertIn("late1",
                      {item["evidence_id"] for item in handover["evidence"]})
        self.assertIn("S1", handover["unsigned_steps"])

    def test_redo_step_cannot_be_backdated(self):
        builder = two_version_builder()
        builder.job("W1", "A", "v1")
        builder.loaded("v1", ["a", "b"], boot=1)
        builder.evidence("W1", "S1", "v1", 1, "old1", at=5)
        builder.offer("v2", "east", by=100)
        builder.segments("v2", ["c"], boot=1)
        builder.loaded("v2", ["a", "c"], boot=2)
        service = replay_builder(builder)
        state = service.works["W1"].steps["S1"]
        self.assertEqual(state.status, StepStatus.REDO)
        self.assertEqual(state.evidence_ids, ["old1"])  # 旧证据留痕
        self.assertEqual(service.evidence["old1"].verdict, "accepted")
        # 用新版重做，现场时刻必须是新的；旧证据随后标记作废
        builder.evidence("W1", "S1", "v2", 2, "new1", at=30,
                         instrument="calB")
        service2 = replay_builder(builder)
        self.assertEqual(service2.evidence["old1"].verdict, "superseded")
        self.assertEqual(service2.evidence["new1"].at, 30)


class DisabledStepTest(unittest.TestCase):
    def test_manual_approval_only_closes_placeholder(self):
        builder = two_version_builder()
        builder.job("W1", "A", "v1")
        builder.loaded("v1", ["a", "b"], boot=1)
        builder.offer("v2", "east", by=100)
        builder.segments("v2", ["c"], boot=1)
        builder.loaded("v2", ["a", "c"], boot=2)
        builder.disabled("v2", "S1", "east", start=25)
        service = replay_builder(builder)
        self.assertEqual(
            service.works["W1"].steps["S1"].status, StepStatus.PLACEHOLDER)
        # 禁用步骤不接受现场证据
        builder.evidence("W1", "S1", "v2", 2, "evx", at=28)
        service = replay_builder(builder)
        self.assertTrue(any(
            item.get("reason") == "步骤已被区域禁用，仅接受人工替代"
            for item in service.rejections))
        # 只有人工批准能关闭占位
        builder.event("manual", "desk",
                      {"work": "W1", "step": "S1",
                       "approval": "hand-check", "at": 29})
        service2 = replay_builder(builder)
        self.assertEqual(
            service2.works["W1"].steps["S1"].status, StepStatus.DONE)
        self.assertEqual(
            service2.works["W1"].steps["S1"].manual_approval, "hand-check")

    def test_other_region_not_affected_by_disable(self):
        builder = two_version_builder()
        builder.event("job", "desk",
                      {"id": "W1", "device": "A", "version": "v1",
                       "region": "west"})
        builder.loaded("v1", ["a", "b"], boot=1)
        builder.offer("v2", "west", by=100)
        builder.segments("v2", ["c"], boot=1)
        builder.loaded("v2", ["a", "c"], boot=2)
        builder.disabled("v2", "S1", "east", start=25)  # 工单在 west
        service = replay_builder(builder)
        self.assertEqual(
            service.works["W1"].steps["S1"].status, StepStatus.OPEN)


class StorageTest(unittest.TestCase):
    def test_staged_part_promoted_and_unpinned_reclaimed(self):
        # 容量只够两份：先激活 v1（无在途工单钉选），再切 v2，
        # 旧专属 b 没有任何工单/版本钉选，被回收后 c 从暂存提升。
        builder = ScenarioBuilder(storage=8, send_slots=1)
        builder.add_part("a", "共享\n", blocks=4)
        builder.add_part("b", "旧\n", blocks=4)
        builder.add_part("c", "新\n", blocks=4)
        builder.add_package("v1", ["a", "b"], {
            "S1": {"input": "calA", "after": [], "evidence": "reading"}})
        builder.add_package("v2", ["a", "c"], {
            "S1": {"input": "calA", "after": [], "evidence": "reading",
                   "text": "新文案"}})
        builder.loaded("v1", ["a", "b"], boot=1)
        builder.offer("v2", "east", by=100)
        builder.segments("v2", ["c"], boot=1)
        builder.loaded("v2", ["a", "c"], boot=2)
        service = replay_builder(builder)
        store = service.dashboard()["storage"]
        ids = {p["asset_id"]: p for p in store["parts"]}
        self.assertIn("c", ids)
        self.assertFalse(ids["c"]["staged"])
        self.assertNotIn("b", ids)  # 无任何钉选，被回收
        self.assertEqual(store["evictions"][0]["asset_id"], "b")

    def test_pinned_old_part_survives_disable_notice(self):
        builder = two_version_builder()
        builder.job("W1", "A", "v1")
        builder.loaded("v1", ["a", "b"], boot=1)
        builder.evidence("W1", "S1", "v1", 1, "old1", at=5)
        builder.offer("v2", "east", by=100)
        builder.segments("v2", ["c"], boot=1)
        builder.loaded("v2", ["a", "c"], boot=2)
        # 一条停用通知不能移除在途工单仍需对照的旧部件
        builder.disabled("v2", "S1", "east", start=25)
        service = replay_builder(builder)
        ids = {p["asset_id"]: p for p in service.dashboard()["storage"]["parts"]}
        self.assertIn("b", ids)
        self.assertIn("work:W1", ids["b"]["pinned_by"])


class UnopenedWorkTest(unittest.TestCase):
    def test_unopened_work_takes_new_package_directly(self):
        builder = two_version_builder()
        builder.offer("v2", "east", by=100)
        builder.segments("v2", ["c"], boot=1)
        builder.loaded("v2", ["a", "c"], boot=1)
        builder.job("W9", "B", "v2")
        service = replay_builder(builder)
        work = service.works["W9"]
        self.assertEqual(work.active_version, "v2")
        self.assertEqual(work.opened_boot, None)
        self.assertTrue(all(
            st.status == StepStatus.OPEN for st in work.steps.values()))


class EmergencyDispatchTest(unittest.TestCase):
    def test_offer_declares_whether_it_occupies_pending_backhaul(self):
        builder = two_version_builder()
        builder.job("W1", "A", "v1")
        builder.loaded("v1", ["a", "b"], boot=1)
        builder.event("offline", "tablet", {})
        builder.evidence("W1", "S1", "v1", 1, "ev1", at=10)
        # 紧急下发显式声明是否占用旧工单等待交付的回传结果
        builder.event("offer", "desk",
                      {"version": "v2", "region": "east", "by": 80,
                       "occupies_pending": True})
        service = replay_builder(builder)
        offer = service.dashboard()["offers"][0]
        self.assertTrue(offer["occupies_pending"])
        # 旧证据仍在站点回传队列，紧急包没有把它从队列抹掉
        self.assertEqual(service.dashboard()["backhaul"]["queued"], ["ev1"])
        # 打包完成本身不推进任何签收
        self.assertEqual(service.works["W1"].active_version, "v1")
        self.assertEqual(service.dashboard()["sign_decisions"], [])

    def test_offer_without_occupation_flag_defaults_false(self):
        builder = two_version_builder()
        builder.offer("v2", "east", by=100)
        service = replay_builder(builder)
        self.assertFalse(service.dashboard()["offers"][0]["occupies_pending"])


if __name__ == "__main__":
    unittest.main()
