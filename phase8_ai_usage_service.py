# phase8_ai_usage_service.py
# ---------------------------------------------------------------------------
# Phase 8 — AI Usage / Cost Tracking Service
# ---------------------------------------------------------------------------

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from models import AppSetting

DEFAULT_BUDGET_USD = 200.0

# Rough per-1K-token pricing — adjust to match your actual AI provider
# USD per 1K tokens. BUG FIX: "gpt-6-luna" was listed 4 times with different
# prices (only the last, 5x too high, was used). GPT-6 list prices per 1M:
# Luna $0.10 in / $0.50 out, Sol $2 / $10, Astra $10 / $50.
MODEL_PRICING = {
    "gpt-6-luna": {"input": 0.0001, "output": 0.0005},
    "gpt-6-sol": {"input": 0.002, "output": 0.010},
    "gpt-6-astra": {"input": 0.010, "output": 0.050},
    "claude-sonnet-4-6": {"input": 0.003, "output": 0.015},
}
DEFAULT_PRICING = {"input": 0.005, "output": 0.015}

async def set_budget_threshold(db: AsyncSession, budget_usd: float, updated_by: str | None = None) -> float:
    """Create or update the ai_budget_usd row in app_settings."""
    result = await db.execute(select(AppSetting).where(AppSetting.key == "ai_budget_usd"))
    setting = result.scalars().first()
    if setting:
        setting.value = str(budget_usd)
        setting.updated_by = updated_by
    else:
        db.add(AppSetting(key="ai_budget_usd", value=str(budget_usd), updated_by=updated_by))
    await db.commit()
    return budget_usd

async def get_budget_threshold(db: AsyncSession) -> float:
    """Fetch the AI budget threshold from app_settings, falling back to default."""
    result = await db.execute(select(AppSetting).where(AppSetting.key == "ai_budget_usd"))
    setting = result.scalars().first()
    if setting:
        try:
            return float(setting.value)
        except (TypeError, ValueError):
            pass
    return DEFAULT_BUDGET_USD


def estimate_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    """Estimate USD cost for an AI call based on model + token counts."""
    pricing = MODEL_PRICING.get(model, DEFAULT_PRICING)
    cost = (input_tokens / 1000.0) * pricing["input"] + (output_tokens / 1000.0) * pricing["output"]
    return round(cost, 6)

async def log_ai_usage(
    db: AsyncSession,
    purpose: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    entity_type: str | None = None,
    entity_id: str | None = None,
    consultant_id: str | None = None,
    consultant_name: str | None = None,
    requirement_id: str | None = None,
):
    """Insert a real AI usage log row for tracking/cost reporting."""
    from models import AIUsageLog
    cost = estimate_cost(model, input_tokens, output_tokens)
    db.add(AIUsageLog(
        purpose=purpose,
        model=model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        estimated_cost=cost,
        entity_type=entity_type,
        entity_id=entity_id,
        consultant_id=consultant_id,
        consultant_name=consultant_name,
        requirement_id=requirement_id,
    ))
    await db.commit()
    return cost

async def save_openai_rate_limits(db: AsyncSession, limits: dict):
    """Save OpenAI rate limit headers to AppSettings in a single batch query."""
    keys_to_save = [
        "tokens-limit", "tokens-remaining", "tokens-reset",
        "requests-limit", "requests-remaining", "requests-reset"
    ]
    updates = {
        f"openai_ratelimit_{key}": str(limits[key])
        for key in keys_to_save
        if limits.get(key) is not None
    }
    if not updates:
        return
    result = await db.execute(
        select(AppSetting).where(AppSetting.key.in_(list(updates.keys())))
    )
    existing = {s.key: s for s in result.scalars().all()}
    for full_key, val in updates.items():
        if full_key in existing:
            existing[full_key].value = val
        else:
            db.add(AppSetting(key=full_key, value=val))
    await db.commit()