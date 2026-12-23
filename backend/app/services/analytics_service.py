"""Deterministic SQL/Python Business Analytics Engine (facts, never LLM guesses)."""

from __future__ import annotations

import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.platform import BusinessRecord, DataImportJob, Workspace
from app.schemas.operations import (
    AnalyticsSummaryOut,
    AnomalyOut,
    DailyTrendOut,
    DataCoverageOut,
    DataFreshnessOut,
    ForecastDayOut,
    ForecastSummaryOut,
    LowStockItemOut,
    MetricDefinitionOut,
    ProductPerformanceOut,
    ReorderSuggestionOut,
)


def get_metric_definitions(workspace: Workspace) -> list[MetricDefinitionOut]:
    """Return explicit metric definitions including currency, timezone, and returns/cancellations rules."""
    return [
        MetricDefinitionOut(
            key="gross_sales",
            name="Gross Sales",
            formula="SUM(total_amount) for records with status IN ('completed', 'pending', 'returned')",
            returns_treatment="Included before deducting returns_refunds_amount.",
            cancellations_treatment="Excluded from gross sales; tracked separately in cancelled_amount.",
            currency=workspace.currency,
            timezone=workspace.timezone,
        ),
        MetricDefinitionOut(
            key="net_sales",
            name="Net Sales",
            formula="gross_sales - returns_refunds_amount",
            returns_treatment="Deducted when include_returns=False (default); shown gross when include_returns=True.",
            cancellations_treatment="Excluded from net sales.",
            currency=workspace.currency,
            timezone=workspace.timezone,
        ),
        MetricDefinitionOut(
            key="average_order_value",
            name="Average Order Value (AOV)",
            formula="net_sales / completed_orders_count (0.00 if completed_orders_count == 0)",
            returns_treatment="Uses net_sales numerator and completed orders denominator.",
            cancellations_treatment="Cancelled orders excluded from both numerator and denominator.",
            currency=workspace.currency,
            timezone=workspace.timezone,
        ),
        MetricDefinitionOut(
            key="low_stock_items",
            name="Low-Stock Alerts",
            formula="Records where stock_quantity IS NOT NULL AND stock_quantity <= COALESCE(reorder_level, 10)",
            returns_treatment="Not applicable.",
            cancellations_treatment="Not applicable.",
            currency=workspace.currency,
            timezone=workspace.timezone,
        ),
    ]


def compute_workspace_analytics(
    db: Session,
    workspace: Workspace,
    *,
    start_date: date | None = None,
    end_date: date | None = None,
    include_returns: bool = False,
    include_cancelled: bool = False,
) -> AnalyticsSummaryOut:
    """Compute exact deterministic business metrics scoped strictly to workspace.id."""
    stmt = select(BusinessRecord).where(BusinessRecord.workspace_id == workspace.id)
    if start_date is not None:
        stmt = stmt.where(BusinessRecord.record_date >= start_date)
    if end_date is not None:
        stmt = stmt.where(BusinessRecord.record_date <= end_date)

    records = list(db.scalars(stmt).all())
    jobs = list(
        db.scalars(
            select(DataImportJob)
            .where(DataImportJob.workspace_id == workspace.id)
            .order_by(DataImportJob.created_at.desc())
        ).all()
    )

    completed_count = 0
    cancelled_count = 0
    returned_count = 0
    pending_count = 0

    gross_sales = Decimal("0.00")
    returns_amount = Decimal("0.00")
    cancelled_amount = Decimal("0.00")

    product_stats: dict[str, dict[str, Any]] = {}
    category_totals: dict[str, Decimal] = defaultdict(lambda: Decimal("0.00"))
    daily_totals: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"orders_count": 0, "net_sales": Decimal("0.00")}
    )
    low_stock_seen: dict[str, LowStockItemOut] = {}
    dated_values: list[date] = []

    for rec in records:
        if rec.record_date is not None:
            dated_values.append(rec.record_date)

        amt = Decimal(rec.total_amount or 0)
        status = (rec.status or "completed").lower()

        if status == "completed":
            completed_count += 1
            gross_sales += amt
        elif status == "pending":
            pending_count += 1
            gross_sales += amt
        elif status == "returned":
            returned_count += 1
            gross_sales += amt
            returns_amount += amt
        elif status == "cancelled":
            cancelled_count += 1
            cancelled_amount += amt
            if include_cancelled:
                gross_sales += amt

        # Stock alerts (check latest seen per external_id/sku)
        if rec.stock_quantity is not None:
            reorder = rec.reorder_level if rec.reorder_level is not None else 10
            if rec.stock_quantity <= reorder:
                key = rec.sku or rec.item_name or rec.external_id
                low_stock_seen[key] = LowStockItemOut(
                    external_id=rec.external_id,
                    item_name=rec.item_name or rec.external_id,
                    sku=rec.sku,
                    stock_quantity=rec.stock_quantity,
                    reorder_level=reorder,
                )

        # Product/category aggregation excludes cancelled unless include_cancelled
        if status == "cancelled" and not include_cancelled:
            continue

        net_contribution = amt
        if status == "returned" and not include_returns:
            net_contribution = Decimal("0.00")

        prod_key = rec.item_name or rec.sku or rec.external_id
        if prod_key not in product_stats:
            product_stats[prod_key] = {
                "item_name": prod_key,
                "sku": rec.sku,
                "units_sold": 0,
                "revenue": Decimal("0.00"),
                "stock_quantity": rec.stock_quantity,
            }
        if status != "returned":
            product_stats[prod_key]["units_sold"] += int(rec.quantity or 0)
        product_stats[prod_key]["revenue"] += net_contribution
        if rec.stock_quantity is not None:
            product_stats[prod_key]["stock_quantity"] = rec.stock_quantity

        cat_key = rec.category or "Uncategorized"
        category_totals[cat_key] += net_contribution

        if rec.record_date is not None:
            d_key = rec.record_date.isoformat()
            if status in {"completed", "pending"} or (
                status == "cancelled" and include_cancelled
            ):
                daily_totals[d_key]["orders_count"] += 1
            daily_totals[d_key]["net_sales"] += net_contribution

    net_sales = gross_sales if include_returns else (gross_sales - returns_amount)
    aov = (
        (net_sales / Decimal(completed_count)).quantize(Decimal("0.01"))
        if completed_count > 0
        else Decimal("0.00")
    )

    top_products = [
        ProductPerformanceOut(
            item_name=p["item_name"],
            sku=p["sku"],
            units_sold=p["units_sold"],
            revenue=float(p["revenue"].quantize(Decimal("0.01"))),
            stock_quantity=p["stock_quantity"],
        )
        for p in sorted(
            product_stats.values(),
            key=lambda item: (item["revenue"], item["units_sold"]),
            reverse=True,
        )[:5]
    ]

    daily_trends = [
        DailyTrendOut(
            date=d_key,
            orders_count=val["orders_count"],
            net_sales=float(val["net_sales"].quantize(Decimal("0.01"))),
        )
        for d_key, val in sorted(daily_totals.items())
    ]

    all_warnings: list[str] = []
    total_rejected_history = 0
    for j in jobs:
        total_rejected_history += int(j.rejected_rows or 0)
        for w in j.quality_warnings or []:
            if w not in all_warnings:
                all_warnings.append(w)

    if not records:
        all_warnings.append("No operational records imported yet for this workspace.")

    return AnalyticsSummaryOut(
        workspace_id=workspace.id,
        currency=workspace.currency,
        timezone=workspace.timezone,
        completed_orders_count=completed_count,
        cancelled_orders_count=cancelled_count,
        returned_orders_count=returned_count,
        pending_orders_count=pending_count,
        gross_sales=float(gross_sales.quantize(Decimal("0.01"))),
        returns_refunds_amount=float(returns_amount.quantize(Decimal("0.01"))),
        cancelled_amount=float(cancelled_amount.quantize(Decimal("0.01"))),
        net_sales=float(net_sales.quantize(Decimal("0.01"))),
        average_order_value=float(aov),
        top_products=top_products,
        category_breakdown={
            k: float(v.quantize(Decimal("0.01")))
            for k, v in sorted(category_totals.items())
        },
        low_stock_items=sorted(low_stock_seen.values(), key=lambda x: x.stock_quantity),
        daily_trends=daily_trends,
        data_freshness=DataFreshnessOut(
            latest_record_date=max(dated_values) if dated_values else None,
            latest_import_at=jobs[0].created_at if jobs else None,
            import_jobs_count=len(jobs),
        ),
        coverage=DataCoverageOut(
            min_record_date=min(dated_values) if dated_values else None,
            max_record_date=max(dated_values) if dated_values else None,
            total_records=len(records),
            total_rejected_rows_history=total_rejected_history,
            quality_warnings=all_warnings,
        ),
    )


def compute_forecast_and_anomalies(
    db: Session,
    workspace: Workspace,
    *,
    lookback_days: int = 60,
    forecast_days: int = 7,
) -> ForecastSummaryOut:
    """
    Deterministic day-of-week-weighted sales forecast, rolling-window z-score
    anomaly detection, and stockout-velocity reorder suggestions.

    Built entirely on top of compute_workspace_analytics()'s existing
    daily_trends / low_stock_items — no ML dependency, pure stdlib statistics,
    consistent with this engine's "deterministic facts, never LLM guesses" rule.
    """
    analytics = compute_workspace_analytics(db, workspace)
    series = analytics.daily_trends[-lookback_days:] if analytics.daily_trends else []

    forecast: list[ForecastDayOut] = []
    anomalies: list[AnomalyOut] = []

    if series:
        parsed = [(date.fromisoformat(d.date), d.net_sales) for d in series]
        by_weekday: dict[int, list[float]] = defaultdict(list)
        for day, net_sales in parsed:
            by_weekday[day.weekday()].append(net_sales)
        overall_mean = statistics.mean(v for _, v in parsed)

        last_date = parsed[-1][0]
        for offset in range(1, forecast_days + 1):
            target_date = last_date + timedelta(days=offset)
            same_weekday = by_weekday.get(target_date.weekday(), [])
            projected = (
                statistics.mean(same_weekday)
                if len(same_weekday) >= 2
                else overall_mean
            )
            forecast.append(
                ForecastDayOut(
                    date=target_date.isoformat(),
                    projected_net_sales=round(projected, 2),
                )
            )

        if len(parsed) >= 5:
            history = parsed[:-1]
            history_values = [v for _, v in history]
            mean = statistics.mean(history_values)
            stdev = statistics.pstdev(history_values)
            latest_date, latest_value = parsed[-1]
            # When history has zero variance, any deviation at all is anomalous
            # (a z-score would be undefined/infinite); otherwise use a 2-stdev band.
            is_anomaly = (
                abs(latest_value - mean) > 1e-9
                if stdev == 0
                else abs(latest_value - mean) > 2 * stdev
            )
            if is_anomaly:
                pct = ((latest_value - mean) / mean * 100) if mean else 0.0
                direction = "above" if latest_value > mean else "below"
                anomalies.append(
                    AnomalyOut(
                        date=latest_date.isoformat(),
                        net_sales=latest_value,
                        expected_mean=round(mean, 2),
                        deviation_note=(
                            f"{abs(round(pct))}% {direction} expected "
                            f"(based on trailing {len(history)}-day average)."
                        ),
                    )
                )

    # Reorder suggestions: sales velocity per SKU/item over the lookback window.
    velocity_stmt = select(BusinessRecord).where(
        BusinessRecord.workspace_id == workspace.id,
        BusinessRecord.status.in_(["completed", "pending"]),
    )
    if series:
        velocity_stmt = velocity_stmt.where(
            BusinessRecord.record_date >= date.fromisoformat(series[0].date)
        )
    velocity_records = list(db.scalars(velocity_stmt).all())

    units_by_item: dict[str, int] = defaultdict(int)
    for rec in velocity_records:
        key = rec.sku or rec.item_name or rec.external_id
        units_by_item[key] += int(rec.quantity or 0)

    window_days = max(1, len(series))
    reorder_suggestions: list[ReorderSuggestionOut] = []
    for item in analytics.low_stock_items:
        key = item.sku or item.item_name
        units_sold = units_by_item.get(key, 0)
        if units_sold <= 0:
            continue
        velocity = units_sold / window_days
        days_until_stockout = round(item.stock_quantity / velocity, 1)
        if days_until_stockout <= 7:
            reorder_suggestions.append(
                ReorderSuggestionOut(
                    item_name=item.item_name,
                    sku=item.sku,
                    stock_quantity=item.stock_quantity,
                    estimated_days_until_stockout=days_until_stockout,
                )
            )

    return ForecastSummaryOut(
        workspace_id=workspace.id,
        currency=workspace.currency,
        generated_at=datetime.now(timezone.utc),
        lookback_days=len(series),
        forecast=forecast,
        anomalies=anomalies,
        reorder_suggestions=reorder_suggestions,
    )
