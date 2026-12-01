"""站点资料与合成部件的加载、哈希核对。"""
from __future__ import annotations

import json
from pathlib import Path

from .crypto import sha256_text
from .models import SiteConfig


def load_site_config(path: Path) -> SiteConfig:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return SiteConfig.load(raw)


def load_events(path: Path) -> list[dict]:
    events = []
    with path.open(encoding="utf-8") as handle:
        for line, record in enumerate(handle, 1):
            record = record.strip()
            if not record:
                continue
            obj = json.loads(record)
            if not isinstance(obj, dict):
                raise ValueError(f"第 {line} 行不是设备消息")
            events.append(obj)
    return events


def verify_parts(parts_path: Path, config: SiteConfig) -> dict:
    """用 package-parts.json 的 UTF-8 文本核对站点登记的部件 SHA-256。"""
    raw = json.loads(parts_path.read_text(encoding="utf-8"))
    report = {}
    for asset_id, text in raw.items():
        asset = config.assets.get(asset_id)
        actual = sha256_text(text)
        report[asset_id] = {
            "registered": asset.sha256 if asset else None,
            "actual": actual,
            "match": bool(asset and asset.sha256 == actual),
        }
    return report
