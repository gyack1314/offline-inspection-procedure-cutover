"""领域模型：步骤包、工单、步骤状态与证据记录。

状态枚举使用字符串常量，方便直接落入 JSON 状态文件。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Optional


# ---- 步骤状态 -----------------------------------------------------------
class StepStatus:
    OPEN = "open"                # 待检查
    DONE = "done"                # 已由核对通过的证据或人工替代完成
    REDO = "redo"                # 换版后必须重做
    PLACEHOLDER = "placeholder"  # 区域临时禁用，等待人工替代
    BLOCKED = "blocked"          # 前置未满足，终端不能开工
    SUPERSEDED = "superseded"    # 旧证据被新版作废，仅保留留痕


class WorkStatus:
    OPEN = "open"
    SIGNED = "signed"


class EvidenceVerdict:
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"


class PackageState:
    OFFERED = "offered"
    ACTIVE = "active"
    RETIRED = "retired"


# ---- 步骤与包 -----------------------------------------------------------
@dataclass
class Step:
    step_id: str
    input: str                       # 允许的输入/仪表代次，文案另计
    after: list[str]
    evidence: str                    # photo / reading / proof 等证据种类
    text: Optional[str] = None       # 说明文字，缺省表示无独立文案

    @classmethod
    def from_dict(cls, step_id: str, data: dict) -> "Step":
        return cls(
            step_id=step_id,
            input=data["input"],
            after=list(data.get("after", [])),
            evidence=data["evidence"],
            text=data.get("text"),
        )


@dataclass
class Package:
    version: str
    parts: list[str]
    steps: dict[str, Step]

    @classmethod
    def from_dict(cls, version: str, data: dict) -> "Package":
        return cls(
            version=version,
            parts=list(data["parts"]),
            steps={sid: Step.from_dict(sid, body) for sid, body in data["steps"].items()},
        )

    def required_inputs(self) -> set[str]:
        return {step.input for step in self.steps.values()}


@dataclass
class Asset:
    asset_id: str
    blocks: int
    sha256: str


@dataclass
class SiteConfig:
    storage: int
    send_slots: int
    assets: dict[str, Asset]
    packages: dict[str, Package]
    region: str = "east"
    capabilities: Optional[set[str]] = None  # 设备适用能力（仪表代次），缺省视为全部支持

    @classmethod
    def load(cls, raw: dict) -> "SiteConfig":
        index = raw.get("asset_index", {})
        return cls(
            storage=raw["storage"],
            send_slots=raw["send_slots"],
            assets={
                aid: Asset(aid, blocks, index.get(aid, {}).get("sha256", ""))
                for aid, blocks in raw["assets"].items()
            },
            packages={
                ver: Package.from_dict(ver, body) for ver, body in raw["packages"].items()
            },
            region=raw.get("region", "east"),
            capabilities=set(raw["capabilities"]) if raw.get("capabilities") else None,
        )


# ---- 运行期记录 ---------------------------------------------------------
@dataclass
class EvidenceRecord:
    evidence_id: str
    work_id: str
    step_id: str
    version: str
    boot: int
    at: int                          # 现场时刻，可能早于系统接收时刻
    received_at: int
    kind: str                        # 与步骤 evidence 种类对应
    instrument: Optional[str] = None
    digest: str = ""
    verdict: str = EvidenceVerdict.ACCEPTED
    delivered: bool = False
    receipt_at: Optional[int] = None
    reject_reason: Optional[str] = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class StepState:
    step_id: str
    status: str = StepStatus.OPEN
    evidence_ids: list[str] = field(default_factory=list)
    manual_approval: Optional[str] = None
    manual_at: Optional[int] = None
    change_note: Optional[str] = None  # 换版留痕：沿用 / 重做原因

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class WorkOrder:
    work_id: str
    device_id: str
    region: str
    applicable_version: str
    active_version: str
    opened_boot: Optional[int]
    steps: dict[str, StepState]
    status: str = WorkStatus.OPEN
    signed_at: Optional[int] = None
    last_blockers: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Offer:
    version: str
    region: str
    by: int
    offered_at: int
    occupies_pending: bool = False   # 紧急下发是否占用旧工单等待交付的回传槽
    loaded_at: Optional[int] = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class DeviceShadow:
    device_id: str
    region: str
    boots: list[dict] = field(default_factory=list)          # 每次开机声明的版与阶段
    loaded: list[dict] = field(default_factory=list)         # 实际启用历史
    link_online: bool = True

    def to_dict(self) -> dict:
        return asdict(self)
