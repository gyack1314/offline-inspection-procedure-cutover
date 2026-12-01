"""步骤包比对、换版迁移计划与启用门禁。

文案（Step.text）只影响说明；步骤语义由 input、after、evidence 定义，
因此仪表代次、前置顺序、证据种类变化都会强制相关步骤重做。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .models import Package, Step


# ---- 变化分类 -----------------------------------------------------------
TEXT_ONLY = "text_only"
REMOVED = "removed"
ADDED = "added"
INSTRUMENT_CHANGED = "instrument_changed"
ORDER_CHANGED = "order_changed"
EVIDENCE_CHANGED = "evidence_changed"
SEMANTIC_SAME = "semantic_same"

# 任一命中就必须重做该步骤（以及依赖它的后续步骤）
HARD_CHANGES = frozenset(
    {INSTRUMENT_CHANGED, ORDER_CHANGED, EVIDENCE_CHANGED}
)


def diff_step(old: Step | None, new: Step | None) -> list[str]:
    """返回两个版本间该步骤的变化类别；文案变化与语义变化分别列出。"""
    if old is None and new is not None:
        return [ADDED]
    if old is not None and new is None:
        return [REMOVED]
    assert old is not None and new is not None
    changes: list[str] = []
    if old.text != new.text:
        changes.append(TEXT_ONLY)
    if old.input != new.input:
        changes.append(INSTRUMENT_CHANGED)
    if old.after != new.after:
        changes.append(ORDER_CHANGED)
    if old.evidence != new.evidence:
        changes.append(EVIDENCE_CHANGED)
    if not changes:
        changes.append(SEMANTIC_SAME)
    return changes


@dataclass
class MigrationPlan:
    work_id: str
    from_version: str
    to_version: str
    reusable: list[str] = field(default_factory=list)      # 可沿用旧证据
    redo: list[str] = field(default_factory=list)          # 必须重做的步骤
    added: list[str] = field(default_factory=list)         # 新版新增步骤
    removed: list[str] = field(default_factory=list)       # 新版移除的步骤
    text_updated: list[str] = field(default_factory=list)  # 仅文案更新
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "work_id": self.work_id,
            "from_version": self.from_version,
            "to_version": self.to_version,
            "reusable": self.reusable,
            "redo": self.redo,
            "added": self.added,
            "removed": self.removed,
            "text_updated": self.text_updated,
            "notes": self.notes,
        }


def _downstream_steps(package: Package, roots: set[str]) -> set[str]:
    """前置被重做的步骤，其后续步骤也要重做（顺序前置变化的传播）。"""
    affected = set(roots)
    changed = True
    while changed:
        changed = False
        for step in package.steps.values():
            if step.step_id in affected:
                continue
            if any(dep in affected for dep in step.after):
                affected.add(step.step_id)
                changed = True
    return affected


def plan_migration(work_id: str, old_pkg: Package, new_pkg: Package,
                   done_steps: set[str]) -> MigrationPlan:
    """按已完成步骤集合计算迁移计划；未开始的步骤不产生沿用/重做结论。"""
    plan = MigrationPlan(work_id, old_pkg.version, new_pkg.version)
    hard_roots: set[str] = set()

    for step_id, new_step in new_pkg.steps.items():
        old_step = old_pkg.steps.get(step_id)
        changes = diff_step(old_step, new_step)
        if ADDED in changes:
            plan.added.append(step_id)
            continue
        hard = [c for c in changes if c in HARD_CHANGES]
        if hard:
            plan.notes.append(
                f"{step_id}: " + "、".join(hard) + "，旧操作不能按新版回填"
            )
            if step_id in done_steps:
                hard_roots.add(step_id)
        if TEXT_ONLY in changes and step_id in done_steps and not hard:
            plan.text_updated.append(step_id)

    for step_id in old_pkg.steps:
        if step_id not in new_pkg.steps:
            plan.removed.append(step_id)

    hard_roots |= _downstream_steps(new_pkg, hard_roots)
    for step_id in sorted(done_steps):
        if step_id not in new_pkg.steps:
            continue
        if step_id in hard_roots:
            plan.redo.append(step_id)
        else:
            plan.reusable.append(step_id)

    plan.notes.append("迁移只重放已发生的现场证据，禁止用新版开工表伪造旧操作")
    return plan


# ---- 启用门禁：内容、阶段、适用能力 --------------------------------------
def prerequisites_open(package: Package, step_id: str,
                       open_or_done: set[str]) -> list[str]:
    """返回未满足的前置步骤；空列表表示阶段成立，可以开工。"""
    step = package.steps[step_id]
    return [dep for dep in step.after if dep not in open_or_done]


def content_readiness(package: Package, verified_parts: set[str]) -> list[str]:
    """内容门禁：包内每个部件都必须在本地核对到。"""
    return [part for part in package.parts if part not in verified_parts]


def capability_readiness(package: Package,
                         capabilities: set[str] | None) -> list[str]:
    """能力门禁：新版要求的仪表代次必须在设备适用能力内。"""
    if capabilities is None:
        return []
    return sorted(package.required_inputs() - capabilities)


def evaluate_activation(package: Package, verified_parts: set[str],
                        capabilities: set[str] | None) -> dict:
    missing_parts = content_readiness(package, verified_parts)
    missing_capabilities = capability_readiness(package, capabilities)
    return {
        "version": package.version,
        "ready": not missing_parts and not missing_capabilities,
        "missing_parts": missing_parts,
        "missing_capabilities": missing_capabilities,
    }
