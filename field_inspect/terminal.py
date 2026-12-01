"""设备端离线巡检终端。

职责：
- 分段接收步骤包部件，按 SHA-256 核对，相同内容共用存储；
- 只有内容、阶段（前置）、适用能力三个门禁都成立才允许实际切换版本；
- 现场证据带开机代号与现场时刻写入追加链，断网时进入本地回传队列；
- 重启后向站点声明打开过的版本与阶段，旧版迟到确认不能推进已改版检查；
- 为接手技师提供原设备证据与未签收检查的完整查询。
"""
from __future__ import annotations

import json
from pathlib import Path

from .crypto import hash_chain
from .models import (
    DeviceShadow,
    EvidenceRecord,
    EvidenceVerdict,
    Package,
    StepStatus,
)
from .packages import evaluate_activation, prerequisites_open
from .storage import ContentStore, EvidenceVault


class Terminal:
    def __init__(self, device_id: str, store: ContentStore,
                 packages: dict[str, Package], capabilities: set[str] | None = None,
                 state_dir: Path | None = None):
        self.device_id = device_id
        self.store = store
        self.packages = packages
        self.capabilities = capabilities
        self.vault = EvidenceVault()
        self.shadow = DeviceShadow(device_id, "east")
        self.active_version: str | None = None
        self.verified_parts: set[str] = set()
        self.boot: int | None = None
        self.online = True
        self.journal: list[dict] = []
        self._chain_head = "GENESIS"
        self.outbox: list[dict] = []          # 断网排队、等待站点回传
        self.delivered: set[str] = set()
        self.state_dir = state_dir
        self.activation_failures: list[dict] = []

    # ---- 持久化 ---------------------------------------------------------
    def _append_journal(self, event: dict) -> str:
        head = hash_chain(self._chain_head, event)
        entry = {"seq": len(self.journal) + 1, "hash": head, "record": event}
        self.journal.append(entry)
        self._chain_head = head
        if self.state_dir is not None:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            with (self.state_dir / f"{self.device_id}.journal.jsonl").open(
                    "a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
            self._write_snapshot()
        return head

    def _write_snapshot(self) -> None:
        if self.state_dir is None:
            return
        snapshot = {
            "device_id": self.device_id,
            "boot": self.boot,
            "active_version": self.active_version,
            "verified_parts": sorted(self.verified_parts),
            "online": self.online,
            "outbox_ids": [item["evidence_id"] for item in self.outbox],
            "delivered": sorted(self.delivered),
            "chain_head": self._chain_head,
        }
        target = self.state_dir / f"{self.device_id}.state.json"
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        tmp.replace(target)

    # ---- 开机与连接 -----------------------------------------------------
    def reboot(self, boot: int, loaded_version: str | None,
               parts: list[str], at: int) -> dict:
        self.boot = boot
        self.online = True
        # 重启只声明打开过的版本与阶段，不改变权威活动版本、不触发迁移；
        # 真正的版本切换仍由后续 loaded 门禁决定。
        for result in self.store.prime_loaded(parts):
            if result["asset_id"] not in self.verified_parts:
                self.verified_parts.add(result["asset_id"])
        self.shadow.boots.append(
            {"boot": boot, "loaded": loaded_version, "parts": list(parts), "at": at}
        )
        self._append_journal(
            {"type": "reboot", "boot": boot, "loaded": loaded_version,
             "parts": list(parts), "at": at}
        )
        return self.shadow.boots[-1]

    def set_link(self, online: bool, at: int) -> None:
        self.online = online
        self._append_journal({"type": "link", "online": online, "at": at})

    # ---- 包部件接收与实际切换 -------------------------------------------
    def receive_segment(self, version: str, asset_id: str, digest: str,
                        boot: int, at: int) -> dict:
        result = self.store.admit_segment(asset_id, digest)
        entry = {"type": "segment", "version": version, "asset_id": asset_id,
                 "sha256": digest, "boot": boot, "at": at, **result}
        if result["accepted"]:
            self.verified_parts.add(asset_id)
        self._append_journal(entry)
        return entry

    def load_version(self, version: str, parts: list[str], boot: int,
                     at: int, migrator) -> dict:
        """loaded = 实际启用。三门禁不满足时拒绝切换并保留现场状态。

        设备发出 loaded 即表示所列部件已在本地按哈希核对过，这里把它们登记为
        已验证内容；分段（segment）走独立的 SHA-256 硬校验，能力门禁独立检查。
        """
        package = self.packages[version]
        # 首个 loaded 是设备对已安装基线包的可信声明，直接登记为已验证；
        # 之后切换的包只能凭此前分段核对通过（或基线已登记）的部件通过内容门禁。
        if self.active_version is None:
            self.store.prime_loaded(parts)
            self.verified_parts |= set(parts)
        unverified = [p for p in parts if p not in self.verified_parts]
        gate = evaluate_activation(package, set(parts), self.capabilities)
        gate["missing_parts"] = sorted(set(gate["missing_parts"] + unverified))
        gate["ready"] = not gate["missing_parts"] and not gate["missing_capabilities"]

        if not gate["ready"]:
            failure = {"at": at, "version": version, **gate}
            self.activation_failures.append(failure)
            self._append_journal({"type": "activation_rejected", **failure})
            return {"activated": False, **gate}

        previous = self.active_version
        migration = None
        if previous is not None and previous != version:
            migration = migrator(previous, version, at)
        self.store.prime_loaded(parts)
        self.verified_parts |= set(parts)
        swap = self.store.activate_version(version, package.parts, previous)
        self.active_version = version
        self.shadow.loaded.append(
            {"version": version, "parts": list(parts), "boot": boot, "at": at}
        )
        self._append_journal(
            {"type": "loaded", "version": version, "parts": list(parts),
             "boot": boot, "at": at, "previous": previous,
             "migration": migration, "store": swap}
        )
        return {"activated": True, "previous": previous,
                "migration": migration, "store": swap, **gate}

    def declare_historical_load(self, version: str, parts: list[str],
                                boot: int, at: int) -> dict:
        """迟到的旧版 loaded 声明：只留痕，不能改变当前版本或推进检查。"""
        entry = {"type": "late_load_notice", "version": version,
                 "parts": list(parts), "boot": boot, "at": at,
                 "ignored_for_active_version": self.active_version}
        self._append_journal(entry)
        return entry

    # ---- 现场证据 -------------------------------------------------------
    def capture(self, work, step_id: str, at: int, evidence_id: str,
                instrument: str | None) -> tuple[EvidenceRecord | None, dict]:
        """现场采集：校验版本、阶段前置、证据种类与仪表代次后写入证据链。"""
        package = self.packages[work.active_version]
        step = package.steps.get(step_id)
        state = work.steps.get(step_id)
        if step is None or state is None:
            return None, {"accepted": False, "reason": "未知步骤"}
        if state.status in (StepStatus.PLACEHOLDER,):
            return None, {"accepted": False,
                          "reason": "步骤已被区域禁用，仅接受人工替代"}
        open_or_done = {sid for sid, st in work.steps.items()
                        if st.status in (StepStatus.OPEN, StepStatus.DONE,
                                         StepStatus.PLACEHOLDER)}
        missing_prereq = prerequisites_open(package, step_id, open_or_done)
        if missing_prereq:
            return None, {"accepted": False, "reason": "阶段前置未满足",
                          "missing_prerequisites": missing_prereq}

        record = EvidenceRecord(
            evidence_id=evidence_id,
            work_id=work.work_id,
            step_id=step_id,
            version=work.active_version,
            boot=self.boot or 0,
            at=at,
            received_at=at,
            kind=step.evidence,
            instrument=instrument,
        )
        if instrument is not None and instrument != step.input:
            record.verdict = EvidenceVerdict.REJECTED
            record.reject_reason = (
                f"仪表代次 {instrument} 与要求的 {step.input} 不符"
            )
        self.vault.store(record)
        self._append_journal(
            {"type": "evidence", "evidence_id": evidence_id, "work": work.work_id,
             "step": step_id, "version": record.version, "boot": record.boot,
             "at": at, "verdict": record.verdict,
             "reason": record.reject_reason, "digest": record.digest}
        )
        if record.verdict == EvidenceVerdict.ACCEPTED and not self.online:
            # 仅断网时进入设备本地回传队列；在线时站点可直接核对
            self.outbox.append({"evidence_id": evidence_id, "work": work.work_id,
                                "step": step_id, "version": record.version,
                                "at": at, "digest": record.digest})
        return record, {"accepted": record.verdict == EvidenceVerdict.ACCEPTED,
                        "reason": record.reject_reason}

    # ---- 回传队列 -------------------------------------------------------
    def queue_snapshot(self) -> dict:
        return {"online": self.online, "send_slots_note": "站点统一调度槽位",
                "queued": list(self.outbox),
                "delivered": sorted(self.delivered)}

    def mark_delivered(self, evidence_id: str, at: int) -> None:
        self.outbox = [item for item in self.outbox
                       if item["evidence_id"] != evidence_id]
        self.delivered.add(evidence_id)
        self._append_journal(
            {"type": "delivery", "evidence_id": evidence_id, "at": at}
        )

    # ---- 接手查询 -------------------------------------------------------
    def handover(self, work) -> dict:
        return {
            "device_id": self.device_id,
            "active_version": self.active_version,
            "boot": self.boot,
            "online": self.online,
            "work_id": work.work_id,
            "steps": [state.to_dict() for state in work.steps.values()],
            "evidence": self.vault.for_work(work.work_id),
            "unsigned_steps": [
                sid for sid, state in work.steps.items()
                if state.status not in (StepStatus.DONE,)
            ],
            "pending_backhaul": [item["evidence_id"] for item in self.outbox],
        }
