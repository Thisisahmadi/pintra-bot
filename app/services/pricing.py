from __future__ import annotations

from dataclasses import dataclass

from app.db.models import CustomPlanConfig


@dataclass
class CustomPriceBreakdown:
    gb: int
    days: int
    gb_cost: int
    days_cost: int
    base_price: int
    total_tomans: int


class CustomPlanValidationError(ValueError):
    pass


def calculate_custom_plan_price(cfg: CustomPlanConfig, gb: int, days: int) -> CustomPriceBreakdown:
    if not cfg.enabled:
        raise CustomPlanValidationError("خرید پلن دلخواه در حال حاضر غیرفعال است.")
    if gb < cfg.min_gb or gb > cfg.max_gb:
        raise CustomPlanValidationError(
            f"حجم باید بین {cfg.min_gb} تا {cfg.max_gb} گیگابایت باشد."
        )
    if days < cfg.min_days or days > cfg.max_days:
        raise CustomPlanValidationError(
            f"مدت زمان باید بین {cfg.min_days} تا {cfg.max_days} روز باشد."
        )
    gb_cost = gb * cfg.price_per_gb
    days_cost = days * cfg.price_per_day
    total = cfg.base_price + gb_cost + days_cost
    return CustomPriceBreakdown(
        gb=gb,
        days=days,
        gb_cost=gb_cost,
        days_cost=days_cost,
        base_price=cfg.base_price,
        total_tomans=total,
    )
