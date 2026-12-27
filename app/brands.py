from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import BrandConfigModel


@dataclass
class BrandPolicy:
    brand: str = "default"
    tone: str = "friendly"  # friendly | formal | concise
    allowed_actions: list[str] = field(
        default_factory=lambda: ["reattempt", "address_update", "prepaid", "rto"]
    )
    languages: list[str] = field(default_factory=lambda: ["en", "hinglish", "hi", "ta"])
    max_reminders: int = 1
    allow_voice_fallback: bool = True
    escalation_sla_minutes: int = 120
    signature: str = "Dellivery Care"

    def to_dict(self) -> dict[str, Any]:
        return {
            "brand": self.brand,
            "tone": self.tone,
            "allowed_actions": self.allowed_actions,
            "languages": self.languages,
            "max_reminders": self.max_reminders,
            "allow_voice_fallback": self.allow_voice_fallback,
            "escalation_sla_minutes": self.escalation_sla_minutes,
            "signature": self.signature,
        }


def seed_brand_configs(db: Session) -> None:
    """Seed brand configs from config/brands.json if not already present."""
    path = Path(get_settings().BRANDS_CONFIG_PATH)
    if not path.exists():
        return
    data = json.loads(path.read_text(encoding="utf-8"))
    for brand_name, cfg in data.items():
        existing = db.get(BrandConfigModel, brand_name)
        if existing is None:
            db.add(
                BrandConfigModel(
                    brand=brand_name,
                    tone=cfg.get("tone", "friendly"),
                    allowed_actions_json=json.dumps(
                        cfg.get("allowed_actions", ["reattempt", "address_update", "prepaid", "rto"])
                    ),
                    languages_json=json.dumps(cfg.get("languages", ["en", "hinglish", "hi", "ta"])),
                    max_reminders=int(cfg.get("max_reminders", 1)),
                    allow_voice_fallback=bool(cfg.get("allow_voice_fallback", True)),
                    escalation_sla_minutes=int(cfg.get("escalation_sla_minutes", 120)),
                    signature=cfg.get("signature", brand_name if brand_name != "default" else "Dellivery Care"),
                )
            )
    db.commit()


def _row_to_policy(row: BrandConfigModel) -> BrandPolicy:
    return BrandPolicy(
        brand=row.brand,
        tone=row.tone,
        allowed_actions=json.loads(row.allowed_actions_json or "[]"),
        languages=json.loads(row.languages_json or "[]"),
        max_reminders=row.max_reminders,
        allow_voice_fallback=row.allow_voice_fallback,
        escalation_sla_minutes=row.escalation_sla_minutes,
        signature=row.signature,
    )


def get_brand_policy(db: Session, brand: str | None) -> BrandPolicy:
    if brand:
        row = db.get(BrandConfigModel, brand)
        if row:
            return _row_to_policy(row)
    default_row = db.get(BrandConfigModel, "default")
    if default_row:
        policy = _row_to_policy(default_row)
        if brand:
            policy.brand = brand
        return policy
    return BrandPolicy(brand=brand or "default")


def list_brand_policies(db: Session) -> list[dict[str, Any]]:
    rows = db.query(BrandConfigModel).order_by(BrandConfigModel.brand.asc()).all()
    return [_row_to_policy(r).to_dict() for r in rows]


def upsert_brand_policy(db: Session, brand: str, updates: dict[str, Any]) -> dict[str, Any]:
    row = db.get(BrandConfigModel, brand)
    if row is None:
        row = BrandConfigModel(brand=brand)
        db.add(row)
    if "tone" in updates and updates["tone"] in ("friendly", "formal", "concise"):
        row.tone = updates["tone"]
    if "allowed_actions" in updates and isinstance(updates["allowed_actions"], list):
        valid = {"reattempt", "address_update", "prepaid", "rto"}
        row.allowed_actions_json = json.dumps([a for a in updates["allowed_actions"] if a in valid])
    if "languages" in updates and isinstance(updates["languages"], list):
        valid_l = {"en", "hinglish", "hi", "ta"}
        row.languages_json = json.dumps([l for l in updates["languages"] if l in valid_l])
    if "max_reminders" in updates:
        row.max_reminders = max(0, min(2, int(updates["max_reminders"])))
    if "allow_voice_fallback" in updates:
        row.allow_voice_fallback = bool(updates["allow_voice_fallback"])
    if "escalation_sla_minutes" in updates:
        row.escalation_sla_minutes = max(15, min(1440, int(updates["escalation_sla_minutes"])))
    if "signature" in updates and updates["signature"]:
        row.signature = str(updates["signature"])[:120]
    db.commit()
    db.refresh(row)
    return _row_to_policy(row).to_dict()
