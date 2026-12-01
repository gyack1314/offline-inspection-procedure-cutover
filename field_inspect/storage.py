"""共享内容存储与证据留档。

- 相同图片/部件按内容哈希只存一份，多个包共用块数。
- 正在使用的旧任务会钉住其版本所需部件，停用通知不能驱逐它。
- 超过站点容量时进入站点暂存，原子换版时再按钉选结果回收。
- 证据载荷与包部件分开保存，旧包部件被回收后原证据仍可被接手技师查看。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .crypto import sha256_hex, sha256_text
from .models import Asset, EvidenceRecord


@dataclass
class StoredPart:
    asset_id: str
    digest: str
    blocks: int
    verified: bool
    staged: bool = False          # 站点暂存（容量不足时）
    pinned_by: set[str] = field(default_factory=set)


class ContentStore:
    def __init__(self, capacity: int, assets: dict[str, Asset]):
        self.capacity = capacity
        self.assets = assets
        self.parts: dict[str, StoredPart] = {}
        self.evictions: list[dict] = []

    # ---- 记账 ----------------------------------------------------------
    def committed_used(self) -> int:
        return sum(p.blocks for p in self.parts.values() if not p.staged)

    def staged_used(self) -> int:
        return sum(p.blocks for p in self.parts.values() if p.staged)

    def snapshot(self) -> dict:
        return {
            "capacity": self.capacity,
            "committed_used": self.committed_used(),
            "staged_used": self.staged_used(),
            "parts": [
                {
                    "asset_id": p.asset_id,
                    "sha256": p.digest,
                    "blocks": p.blocks,
                    "verified": p.verified,
                    "staged": p.staged,
                    "pinned_by": sorted(p.pinned_by),
                }
                for p in sorted(self.parts.values(), key=lambda x: x.asset_id)
            ],
            "evictions": self.evictions,
        }

    # ---- 部件接收 ------------------------------------------------------
    def verify_digest(self, asset_id: str, digest: str) -> bool:
        asset = self.assets.get(asset_id)
        return asset is not None and asset.sha256 == digest

    def admit_segment(self, asset_id: str, digest: str) -> dict:
        """接收一个带哈希的部件；哈希不符直接拒收，容量不足先入暂存。"""
        if not self.verify_digest(asset_id, digest):
            return {"accepted": False, "staged": False,
                    "reason": "sha256 核对不符"}
        if asset_id in self.parts:
            part = self.parts[asset_id]
            part.verified = True
            return {"accepted": True, "staged": part.staged, "dedup": True}
        asset = self.assets[asset_id]
        fits = self.committed_used() + asset.blocks <= self.capacity
        part = StoredPart(asset_id, digest, asset.blocks, True, staged=not fits)
        self.parts[asset_id] = part
        return {"accepted": True, "staged": not fits, "dedup": False}

    def prime_loaded(self, part_ids: list[str]) -> list[dict]:
        """登记随 loaded 声明已在设备上核对过的部件（首版基线）。"""
        results = []
        for asset_id in part_ids:
            asset = self.assets[asset_id]
            if asset_id in self.parts:
                self.parts[asset_id].verified = True
                results.append({"asset_id": asset_id, "dedup": True,
                                "staged": self.parts[asset_id].staged})
                continue
            fits = self.committed_used() + asset.blocks <= self.capacity
            part = StoredPart(asset_id, asset.sha256, asset.blocks,
                              verified=True, staged=not fits)
            self.parts[asset_id] = part
            results.append({"asset_id": asset_id, "dedup": False,
                            "staged": not fits})
        return results

    # ---- 钉选与回收 ----------------------------------------------------
    def pin(self, version: str, part_ids: list[str]) -> None:
        for asset_id in part_ids:
            if asset_id in self.parts:
                self.parts[asset_id].pinned_by.add(version)

    def unpin(self, version: str) -> None:
        for part in self.parts.values():
            part.pinned_by.discard(version)

    def activate_version(self, version: str, part_ids: list[str],
                         retired_version: str | None) -> dict:
        """原子换版：先钉新版、解除旧版钉选，再回收无钉部件并提升暂存。"""
        self.pin(version, part_ids)
        if retired_version:
            self.unpin(retired_version)

        promoted, evicted = [], []
        # 先回收没有任何任务/版本钉选的旧部件，为新版暂存部件腾出容量。
        # 只要还有暂存部件装不进正式区，就继续回收无钉部件。
        def _staged_fits() -> bool:
            return all(
                self.committed_used() + p.blocks <= self.capacity
                for p in self.parts.values() if p.staged
            )

        for part in sorted(self.parts.values(),
                           key=lambda x: (x.staged, -x.blocks, x.asset_id)):
            if part.pinned_by or part.staged:
                continue
            if _staged_fits():
                break
            evicted.append(part.asset_id)
            record = {"asset_id": part.asset_id, "sha256": part.digest,
                      "blocks": part.blocks, "reason": "unpinned_reclaim",
                      "retired_version": retired_version}
            self.evictions.append(record)
            del self.parts[part.asset_id]

        # 再把暂存部件提升到正式存储
        for part in sorted(self.parts.values(), key=lambda x: x.asset_id):
            if part.staged and self.committed_used() + part.blocks <= self.capacity:
                part.staged = False
                promoted.append(part.asset_id)

        return {"promoted": promoted, "evicted": evicted,
                "committed_used": self.committed_used(),
                "staged_used": self.staged_used()}

    def retain_for_work(self, work_id: str, part_ids: list[str]) -> None:
        """进行中的工单直接钉住其可读说明所需部件。"""
        for asset_id in part_ids:
            if asset_id in self.parts:
                self.parts[asset_id].pinned_by.add(f"work:{work_id}")

    def release_work(self, work_id: str, part_ids: list[str]) -> None:
        for asset_id in part_ids:
            if asset_id in self.parts:
                self.parts[asset_id].pinned_by.discard(f"work:{work_id}")


class EvidenceVault:
    """证据载荷独立存档：含可检视载荷与规范哈希，重启后仍可核对。"""

    def __init__(self) -> None:
        self._payloads: dict[str, dict] = {}

    def store(self, record: EvidenceRecord, payload: dict | None = None) -> str:
        payload = payload or self.synthetic_payload(record)
        digest = sha256_hex(payload)
        record.digest = digest
        self._payloads[record.evidence_id] = {
            "evidence_id": record.evidence_id,
            "work_id": record.work_id,
            "step_id": record.step_id,
            "version": record.version,
            "digest": digest,
            "payload": payload,
        }
        return digest

    @staticmethod
    def synthetic_payload(record: EvidenceRecord) -> dict:
        """合成证据载荷：照片/读数的可检视占位内容，记录现场时刻与仪表。"""
        body = {
            "kind": record.kind,
            "at": record.at,
            "boot": record.boot,
            "note": f"synthetic {record.kind} for {record.work_id}/{record.step_id}",
        }
        if record.instrument:
            body["instrument"] = record.instrument
            body["reading_digest"] = sha256_text(
                f"{record.work_id}|{record.step_id}|{record.instrument}|{record.at}"
            )
        else:
            body["image_digest"] = sha256_text(
                f"{record.work_id}|{record.step_id}|photo|{record.at}"
            )
        return body

    def get(self, evidence_id: str) -> dict | None:
        return self._payloads.get(evidence_id)

    def for_work(self, work_id: str) -> list[dict]:
        return [item for item in self._payloads.values() if item["work_id"] == work_id]
