"""合成步骤包与巡检事件构造器，供联调自定义场景使用。

生成的场景可直接落盘为 site.json / events.jsonl / package-parts.json，
也可以在内存中交给 SiteService.replay，便于测试门禁与接续边界。
"""
from __future__ import annotations

import json
from pathlib import Path

from .crypto import sha256_text


class ScenarioBuilder:
    def __init__(self, storage: int = 20, send_slots: int = 1):
        self.storage = storage
        self.send_slots = send_slots
        self.parts: dict[str, str] = {}
        self.packages: dict[str, dict] = {}
        self.events: list[dict] = []
        self._clock = 0
        self._seq = 0

    def _tick(self) -> int:
        self._clock += 1
        return self._clock

    def add_part(self, asset_id: str, text: str, blocks: int) -> "ScenarioBuilder":
        self.parts[asset_id] = {"text": text, "blocks": blocks}
        return self

    def add_package(self, version: str, parts: list[str],
                    steps: dict[str, dict]) -> "ScenarioBuilder":
        self.packages[version] = {"parts": parts, "steps": steps}
        return self

    def event(self, kind: str, source: str, data: dict,
              received: int | None = None) -> dict:
        record = {
            "received": received if received is not None else self._tick(),
            "kind": kind,
            "source": source,
            "data": data,
        }
        self.events.append(record)
        return record

    # ---- 常用场景糖 -----------------------------------------------------
    def job(self, work_id: str, device: str, version: str) -> dict:
        return self.event("job", "desk",
                          {"id": work_id, "device": device, "version": version})

    def loaded(self, version: str, parts: list[str], boot: int,
               at: int | None = None) -> dict:
        return self.event("loaded", "tablet",
                          {"version": version, "parts": parts, "boot": boot,
                           **({"at": at} if at is not None else {})})

    def segments(self, version: str, part_ids: list[str], boot: int) -> None:
        for asset_id in part_ids:
            self.event("segment", "tablet",
                       {"version": version, "part": asset_id, "boot": boot,
                        "sha256": sha256_text(self.parts[asset_id]["text"])})

    def evidence(self, work: str, step: str, version: str, boot: int,
                 evidence_id: str, at: int, instrument: str | None = None) -> dict:
        data = {"work": work, "step": step, "version": version, "boot": boot,
                "id": evidence_id, "at": at}
        if instrument:
            data["instrument"] = instrument
        return self.event("evidence", "tablet", data)

    def offer(self, version: str, region: str, by: int,
              occupies_pending: bool = False) -> dict:
        return self.event("offer", "desk",
                          {"version": version, "region": region, "by": by,
                           "occupies_pending": occupies_pending})

    def disabled(self, version: str, step: str, region: str, start: int) -> dict:
        return self.event("disabled", "desk",
                          {"version": version, "step": step,
                           "region": region, "from": start})

    def sign_request(self, work: str) -> dict:
        return self.event("sign_request", "desk",
                          {"work": work, "want": "latest"})

    # ---- 落盘 -----------------------------------------------------------
    def build_site(self) -> dict:
        return {
            "storage": self.storage,
            "send_slots": self.send_slots,
            "assets": {aid: body["blocks"] for aid, body in self.parts.items()},
            "packages": self.packages,
            "asset_index": {
                aid: {"sha256": sha256_text(body["text"])}
                for aid, body in self.parts.items()
            },
        }

    def write(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "site.json").write_text(
            json.dumps(self.build_site(), ensure_ascii=False, indent=2),
            encoding="utf-8")
        (directory / "package-parts.json").write_text(
            json.dumps({aid: body["text"] for aid, body in self.parts.items()},
                       ensure_ascii=False, indent=2),
            encoding="utf-8")
        with (directory / "events.jsonl").open("w", encoding="utf-8") as handle:
            for event in self.events:
                handle.write(json.dumps(event, ensure_ascii=False) + "\n")
