"""站点侧配置与证据接续服务：按接收顺序复放全部消息并维护权威状态。

权威规则：
- 打包完成（offer）只登记新版，不改变任何工单，也不产生签收；
- 实际切换（loaded）必须通过内容/阶段/能力门禁，再按迁移计划处理在途工单；
- 仅文案变化且旧证据仍可对照时沿用并留痕，仪表代次或前置顺序变化必须重做；
- 区域禁用步骤按设备与工单资格生成人工替代位，人工批准才能关闭；
- 签收只由站点实际从终端核对到的现场证据推进，打包与迟到旧确认都不能推进。
"""
from __future__ import annotations

import json
from pathlib import Path

from .models import (
    EvidenceRecord,
    EvidenceVerdict,
    Offer,
    Package,
    PackageState,
    SiteConfig,
    StepState,
    StepStatus,
    WorkOrder,
    WorkStatus,
)
from .packages import plan_migration
from .storage import ContentStore
from .terminal import Terminal


class SiteService:
    def __init__(self, config: SiteConfig, state_dir: Path | None = None):
        self.config = config
        self.now = 0
        self.store = ContentStore(config.storage, config.assets)
        self.state_dir = state_dir
        self.terminals: dict[str, Terminal] = {}
        self.works: dict[str, WorkOrder] = {}
        self.offers: dict[str, Offer] = {}
        self.package_state: dict[str, str] = {}
        self.disabled_policies: list[dict] = []   # 区域临时禁用策略
        self.evidence: dict[str, EvidenceRecord] = {}
        self.receipts: set[str] = set()
        self.sign_decisions: list[dict] = []
        self.rejections: list[dict] = []
        self.events: list[dict] = []
        self.migrations: list[dict] = []
        # 回传队列：断网时证据在站点内排队，站点按 send_slots 个槽实际回传
        self.backhaul_queue: list[dict] = []
        self.delivery_log: list[dict] = []

    # ---- 构造与工单 -----------------------------------------------------
    def _terminal(self, source: str = "tablet") -> Terminal:
        if source not in self.terminals:
            self.terminals[source] = Terminal(
                source, self.store, self.config.packages,
                self.config.capabilities, self.state_dir
            )
        return self.terminals[source]

    def _new_steps(self, package: Package) -> dict[str, StepState]:
        return {sid: StepState(sid) for sid in package.steps}

    def handle_job(self, data: dict, at: int) -> WorkOrder:
        version = data["version"]
        package = self.config.packages[version]
        device_id = data["device"]
        work = WorkOrder(
            work_id=data["id"],
            device_id=device_id,
            region=data.get("region", self.config.region),
            applicable_version=version,
            active_version=version,
            opened_boot=None,
            steps=self._new_steps(package),
        )
        self.works[work.work_id] = work
        # 工单资格钉住其版本部件，停用通知不能夺走在途说明证据
        self.store.retain_for_work(work.work_id, package.parts)
        return work

    # ---- 包的下发、分段与启用 -------------------------------------------
    def handle_offer(self, data: dict, at: int) -> Offer:
        version = data["version"]
        offer = Offer(
            version=version,
            region=data.get("region", self.config.region),
            by=data["by"],
            offered_at=at,
            occupies_pending=bool(data.get("occupies_pending", False)),
        )
        self.offers[version] = offer
        self.package_state.setdefault(version, PackageState.OFFERED)
        return offer

    def handle_segment(self, data: dict, at: int, source: str) -> dict:
        terminal = self._terminal(source)
        entry = terminal.receive_segment(
            data["version"], data["part"], data["sha256"], data["boot"], at
        )
        if not entry["accepted"]:
            self.rejections.append({"at": at, "event": "segment", **entry})
        return entry

    def handle_loaded(self, data: dict, at: int, source: str) -> dict:
        terminal = self._terminal(source)
        version = data["version"]
        package = self.config.packages[version]
        historical = "at" in data  # 带现场时刻的迟到旧版声明
        if historical:
            return terminal.declare_historical_load(
                version, data["parts"], data["boot"], data["at"]
            )

        migrator = lambda old, new, ts: self._migrate_terminal_works(  # noqa: E731
            terminal, self.config.packages[old], self.config.packages[new], ts
        )
        result = terminal.load_version(version, data["parts"], data["boot"],
                                       at, migrator)
        if result["activated"]:
            self.package_state[version] = PackageState.ACTIVE
            offer = self.offers.get(version)
            if offer is not None:
                offer.loaded_at = at
            for ver, state in list(self.package_state.items()):
                if ver != version and state == PackageState.ACTIVE:
                    self.package_state[ver] = PackageState.RETIRED
        else:
            self.rejections.append({"at": at, "event": "loaded", **result})
        return result

    def _migrate_terminal_works(self, terminal: Terminal, old_pkg: Package,
                                new_pkg: Package, at: int) -> list[dict]:
        applied = []
        for work in self.works.values():
            if work.active_version != old_pkg.version:
                continue
            done_steps = {sid for sid, st in work.steps.items()
                          if st.status == StepStatus.DONE}
            plan = plan_migration(work.work_id, old_pkg, new_pkg, done_steps)
            old_evidence = {
                sid: list(work.steps[sid].evidence_ids)
                for sid in done_steps if sid in work.steps
            }
            new_states = self._new_steps(new_pkg)

            for sid in plan.reusable:
                new_states[sid].status = StepStatus.DONE
                new_states[sid].evidence_ids = old_evidence.get(sid, [])
                note = "旧证据可对照新版，沿用"
                if sid in plan.text_updated:
                    note = "仅说明文字变化，旧证据仍可对照，沿用并保留改动经过"
                new_states[sid].change_note = note
            for sid in plan.redo:
                new_states[sid].status = StepStatus.REDO
                # 保留旧证据引用：换版后它只能留痕并被后续新证据标记作废
                new_states[sid].evidence_ids = old_evidence.get(sid, [])
                new_states[sid].change_note = (
                    "仪表代次或前置顺序变化，旧操作作废，本段必须按新版重做"
                )
            for sid in plan.added:
                new_states[sid].change_note = "新版新增步骤"
            for sid in plan.removed:
                plan.notes.append(f"{sid}: 新版移除，旧证据仅留痕")

            # 该区域已禁用的步骤直接落人工替代位（按设备/工单资格）
            for policy in self.disabled_policies:
                if (policy["version"] == new_pkg.version
                        and policy["region"] == work.region
                        and policy["step"] in new_states
                        and new_states[policy["step"]].status
                        not in (StepStatus.DONE,)):
                    self._apply_placeholder(work, new_states[policy["step"]],
                                            policy, at)

            work.steps = new_states
            work.active_version = new_pkg.version
            work.applicable_version = new_pkg.version
            # 在途工单显式保留旧包部件，停用通知不能夺走原说明证据；
            # 工单签收后该保留才释放。证据载荷本身由 EvidenceVault 独立留档。
            self.store.retain_for_work(work.work_id, old_pkg.parts)
            self.store.retain_for_work(work.work_id, new_pkg.parts)
            record = {"at": at, **plan.to_dict()}
            self.migrations.append(record)
            applied.append(record)
        return applied

    # ---- 禁用与人工替代 -------------------------------------------------
    def _apply_placeholder(self, work: WorkOrder, state: StepState,
                           policy: dict, at: int) -> None:
        state.status = StepStatus.PLACEHOLDER
        state.change_note = (
            f"区域 {policy['region']} 自 {policy['from']} 临时禁用，"
            "保留人工替代位置，需班长人工批准"
        )

    def handle_disabled(self, data: dict, at: int) -> list[dict]:
        policy = {"version": data["version"], "step": data["step"],
                  "region": data["region"], "from": data["from"], "at": at}
        self.disabled_policies.append(policy)
        touched = []
        for work in self.works.values():
            if (work.active_version != policy["version"]
                    or work.region != policy["region"]):
                continue
            state = work.steps.get(policy["step"])
            if state and state.status != StepStatus.DONE:
                self._apply_placeholder(work, state, policy, at)
                touched.append({"work": work.work_id, "step": policy["step"],
                                "status": state.status})
        return touched

    def handle_manual(self, data: dict, at: int) -> dict:
        work = self.works.get(data["work"])
        if work is None:
            result = {"accepted": False, "reason": "未知工单", **data}
            self.rejections.append({"at": at, "event": "manual", **result})
            return result
        state = work.steps.get(data["step"])
        if state is None or state.status != StepStatus.PLACEHOLDER:
            result = {"accepted": False,
                      "reason": "仅人工替代位允许人工批准", **data}
            self.rejections.append({"at": at, "event": "manual", **result})
            return result
        state.status = StepStatus.DONE
        state.manual_approval = data["approval"]
        state.manual_at = data["at"]
        state.change_note = (state.change_note or "") + "；人工替代已批准"
        return {"accepted": True, "work": work.work_id,
                "step": data["step"], "approval": data["approval"]}

    # ---- 证据与回传 -----------------------------------------------------
    def handle_evidence(self, data: dict, at: int, source: str) -> dict:
        work = self.works.get(data["work"])
        terminal = self._terminal(source)
        if work is None:
            result = {"accepted": False, "reason": "未知工单", **data}
            self.rejections.append({"at": at, "event": "evidence", **result})
            return result
        step_id = data["step"]
        state = work.steps.get(step_id)
        if state is None:
            result = {"accepted": False, "reason": "未知步骤", **data}
            self.rejections.append({"at": at, "event": "evidence", **result})
            return result
        # 迟到的旧版确认不能推进已经改版的检查，但仍留档供接手技师追溯
        if data["version"] != work.active_version:
            active_pkg = self.config.packages[work.active_version]
            kind = (active_pkg.steps[step_id].evidence
                    if step_id in active_pkg.steps else "stale")
            record = EvidenceRecord(
                evidence_id=data["id"], work_id=work.work_id, step_id=step_id,
                version=data["version"], boot=data["boot"], at=data["at"],
                received_at=at, kind=kind,
                verdict=EvidenceVerdict.REJECTED,
                reject_reason=(
                    f"stale_version {data['version']} != active "
                    f"{work.active_version}，不能独立推进已改版检查"
                ),
            )
            terminal.vault.store(record)
            self.evidence[record.evidence_id] = record
            self.rejections.append({"at": at, "event": "evidence",
                                    "evidence_id": record.evidence_id,
                                    "reason": record.reject_reason})
            return {"accepted": False, "reason": record.reject_reason}

        record, gate = terminal.capture(
            work, step_id, data["at"], data["id"], data.get("instrument")
        )
        if record is None:
            self.rejections.append({"at": at, "event": "evidence", **gate})
            return gate
        record.received_at = at
        if record.verdict == EvidenceVerdict.ACCEPTED:
            if state.status == StepStatus.REDO and state.evidence_ids:
                for old_id in state.evidence_ids:
                    old = self.evidence.get(old_id)
                    if old:
                        old.verdict = EvidenceVerdict.SUPERSEDED
            state.evidence_ids = [record.evidence_id]
            state.status = StepStatus.DONE
            # 断网时先在站点内排队，不丢证据、不提前签收
            if not terminal.online:
                self.backhaul_queue.append(
                    {"evidence_id": record.evidence_id, "work": work.work_id,
                     "step": step_id, "queued_at": at}
                )
        else:
            self.rejections.append({"at": at, "event": "evidence",
                                    "evidence_id": record.evidence_id,
                                    "reason": record.reject_reason})
        self.evidence[record.evidence_id] = record
        self._pump_backhaul(at)
        return {"accepted": record.verdict == EvidenceVerdict.ACCEPTED,
                "evidence_id": record.evidence_id,
                "verdict": record.verdict, "reason": record.reject_reason}

    def _pump_backhaul(self, at: int) -> dict:
        """按站点给出的 send_slots 把排队证据实际回传；receipt 才是权威签收。

        站点回传能力（在线/槽位）只决定证据何时离开队列，绝不伪造现场证据。
        """
        terminal = next(iter(self.terminals.values()), None)
        online = terminal.online if terminal else True
        in_flight = sum(1 for item in self.delivery_log
                        if item.get("in_flight") and item["evidence_id"]
                        not in self.receipts)
        moved = []
        if online:
            while self.backhaul_queue and in_flight < self.config.send_slots:
                item = self.backhaul_queue.pop(0)
                in_flight += 1
                item = {**item, "sent_at": at, "in_flight": True}
                self.delivery_log.append(item)
                moved.append(item["evidence_id"])
        return {"online": online, "moved": moved,
                "queued": [item["evidence_id"] for item in self.backhaul_queue],
                "in_flight": in_flight}

    def handle_receipt(self, data: dict, at: int, source: str) -> dict:
        evidence_id = data["evidence"]
        record = self.evidence.get(evidence_id)
        if record is None:
            result = {"accepted": False, "reason": "未知证据", **data}
            self.rejections.append({"at": at, "event": "receipt", **result})
            return result
        record.delivered = True
        record.receipt_at = data["at"]
        self.receipts.add(evidence_id)
        for item in self.delivery_log:
            if item["evidence_id"] == evidence_id:
                item["in_flight"] = False
                item["receipt_at"] = data["at"]
        for terminal in self.terminals.values():
            if evidence_id in terminal.delivered or any(
                    item["evidence_id"] == evidence_id for item in terminal.outbox):
                terminal.mark_delivered(evidence_id, at)
        self._pump_backhaul(at)
        return {"accepted": True, "evidence_id": evidence_id}

    # ---- 签收评估 -------------------------------------------------------
    def _evaluate_sign(self, work: WorkOrder, at: int) -> dict:
        blockers = []
        for sid, state in work.steps.items():
            if state.status == StepStatus.DONE:
                continue
            if state.status == StepStatus.PLACEHOLDER:
                blockers.append(f"{sid}: 等待人工替代")
            elif state.status == StepStatus.REDO:
                blockers.append(f"{sid}: 换版后必须重做")
            else:
                blockers.append(f"{sid}: 检查未完成")
        for sid, state in work.steps.items():
            if state.status != StepStatus.DONE:
                continue
            for evidence_id in state.evidence_ids:
                record = self.evidence.get(evidence_id)
                if record and not record.delivered:
                    blockers.append(f"{sid}: 证据 {evidence_id} 尚未由站点核对签收")
        decision = {
            "at": at, "work": work.work_id,
            "want_version": work.applicable_version,
            "active_version": work.active_version,
            "signed": not blockers, "blockers": blockers,
        }
        self.sign_decisions.append(decision)
        if not blockers:
            work.status = WorkStatus.SIGNED
            work.signed_at = at
            work.last_blockers = []
            # 签收后释放该工单对新旧版部件的保留钉选
            for package in self.config.packages.values():
                self.store.release_work(work.work_id, package.parts)
        else:
            work.last_blockers = blockers
        return decision

    def handle_sign_request(self, data: dict, at: int) -> dict:
        work = self.works.get(data["work"])
        if work is None:
            decision = {"at": at, "work": data["work"], "signed": False,
                        "blockers": ["未知工单"]}
            self.sign_decisions.append(decision)
            return decision
        return self._evaluate_sign(work, at)

    # ---- 复放入口 -------------------------------------------------------
    def handle(self, event: dict) -> dict:
        at, kind, source, data = (event["received"], event["kind"],
                                  event["source"], event["data"])
        self.now = at
        self.events.append(event)
        if kind == "job":
            outcome = self.handle_job(data, at)
            result = {"id": outcome.work_id, "active_version": outcome.active_version}
        elif kind == "offer":
            outcome = self.handle_offer(data, at)
            result = outcome.to_dict()
        elif kind == "segment":
            result = self.handle_segment(data, at, source)
        elif kind == "loaded":
            result = self.handle_loaded(data, at, source)
        elif kind == "offline":
            terminal = self._terminal(source)
            terminal.set_link(False, at)
            result = {"online": False}
        elif kind == "online":
            terminal = self._terminal(source)
            terminal.set_link(True, at)
            result = self._pump_backhaul(at)
        elif kind == "reboot":
            terminal = self._terminal(source)
            result = terminal.reboot(data["boot"], data["loaded"],
                                     data["parts"], at)
        elif kind == "disabled":
            result = {"placeholders": self.handle_disabled(data, at)}
        elif kind == "manual":
            result = self.handle_manual(data, at)
        elif kind == "evidence":
            result = self.handle_evidence(data, at, source)
        elif kind == "receipt":
            result = self.handle_receipt(data, at, source)
        elif kind == "sign_request":
            result = self.handle_sign_request(data, at)
        else:
            result = {"accepted": False, "reason": f"未知消息类型:{kind}"}
            self.rejections.append({"at": at, "event": kind, **result})
        return {"received": at, "kind": kind, "source": source, "result": result}

    def replay(self, events: list[dict]) -> list[dict]:
        return [self.handle(event) for event in events]

    # ---- 看板与接手查询 -------------------------------------------------
    def _work_view(self, work: WorkOrder) -> dict:
        redo = [sid for sid, st in work.steps.items()
                if st.status == StepStatus.REDO]
        reusable = [sid for sid, st in work.steps.items()
                    if st.status == StepStatus.DONE and st.evidence_ids]
        return {
            "work_id": work.work_id,
            "device_id": work.device_id,
            "region": work.region,
            "applicable_version": work.applicable_version,
            "active_version": work.active_version,
            "status": work.status,
            "signed_at": work.signed_at,
            "redo_required": redo,
            "reusable_results": reusable,
            "last_blockers": work.last_blockers,
            "steps": [st.to_dict() for st in work.steps.values()],
        }

    def dashboard(self) -> dict:
        """班长看板：每台设备的版本、补做项、可沿用结果与站点回传能力。"""
        devices = {}
        for work in self.works.values():
            view = self._work_view(work)
            devices.setdefault(work.device_id, []).append(view)
        terminals = {
            tid: {
                "active_version": term.active_version,
                "boot": term.boot,
                "online": term.online,
                "backhaul": term.queue_snapshot(),
                "activation_failures": term.activation_failures,
            }
            for tid, term in self.terminals.items()
        }
        return {
            "now": self.now,
            "storage": self.store.snapshot(),
            "site_send_slots": self.config.send_slots,
            "backhaul": {
                "queued": [item["evidence_id"] for item in self.backhaul_queue],
                "delivery_log": self.delivery_log,
                "receipts": sorted(self.receipts),
            },
            "devices": devices,
            "terminals": terminals,
            "offers": [offer.to_dict() for offer in self.offers.values()],
            "package_state": self.package_state,
            "disabled_policies": self.disabled_policies,
            "evidence": [record.to_dict() for record in self.evidence.values()],
            "receipts": sorted(self.receipts),
            "sign_decisions": self.sign_decisions,
            "rejections": self.rejections,
            "migrations": self.migrations,
        }

    def handover(self, work_id: str) -> dict:
        work = self.works[work_id]
        terminal = next(iter(self.terminals.values()))
        view = terminal.handover(work)
        view["site_can_backhaul"] = terminal.online
        # 未签收 = 步骤未完成，或完成它的现场证据尚未由站点 receipt 核对
        unsigned = []
        for sid, st in work.steps.items():
            if st.status != StepStatus.DONE:
                unsigned.append(sid)
                continue
            if any(not self.evidence[eid].delivered
                   for eid in st.evidence_ids if eid in self.evidence):
                unsigned.append(sid)
        view["unsigned_steps"] = unsigned
        return view

    def save_state(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.dashboard(), ensure_ascii=False, indent=2),
                        encoding="utf-8")
