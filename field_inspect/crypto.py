"""规范序列化与 SHA-256，供包部件、证据记录与状态快照共用。"""
from __future__ import annotations

import hashlib
import json
from typing import Any


def canonical(value: Any) -> bytes:
    """键排序、紧凑分隔的 UTF-8 字节；同一结构在设备与站点得到同一哈希。"""
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def sha256_hex(value: Any) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def hash_chain(previous: str, record: dict) -> str:
    """把一条记录接到上一条哈希之后，形成可校验的设备本地追加链。"""
    return sha256_hex({"previous": previous, "record": record})
