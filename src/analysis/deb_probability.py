"""DEB normal-distribution probability engine (primary).

Serves Polymarket integer-degree bucket markets (e.g. "highest temperature in
Shanghai on Aug 1": buckets 31C-or-below / 32 / ... / 41C-or-higher, resolved to
whole degrees Celsius).

Distribution model (validated in data/deb_polymarket_buckets_report.json):
    mu = deb_prediction + bias(lead)
    sigma = max(sigma(lead), 0.5)
    P(T == tau) = Phi((tau + 0.5 - mu) / sigma) - Phi((tau - 0.5 - mu) / sigma)

`lead` = days from forecast publication to settlement date, stratified into
{0, 1, 2} where 2 means "2+ days". bias(lead)/sigma(lead) are pooled across
cities (53-city residual pool), trained walk-forward without leakage.

The payload shape keeps the legacy probability contract so downstream
consumers (web/analysis_service.py probabilities block) work unchanged.
"""

from __future__ import annotations

import math
import statistics
from typing import Any, Dict, List, Optional, Union

from src.database.runtime_state import (
    DebNormalResidualStatsRepository,
    RuntimeStateDB,
)

# Lead strata keys. Anything >= 2 days ahead collapses to "2".
LEAD_2PLUS = 2
_LEAD_KEYS = (0, 1, 2)

# Floor for sigma to avoid overconfident degenerate distributions.
MIN_SIGMA = 0.5

# Number of highest-probability buckets exposed in `probabilities`.
TOP_BUCKETS = 4

# Temperature-stratum edges (Celsius, on the *forecast* value). The 33-36C band
# showed a warm bias (PIT mean 0.554) in calibration analysis, so bias is
# stratified by the predicted temperature in addition to lead.
TEMP_BUCKET_KEYS = ("<=32", "33-36", ">=37")

# James-Stein shrinkage strength for city / temperature-bucket bias adjustments:
# adj = (n / (n + k)) * (group_median - lead_median). Small groups shrink to 0.
BIAS_SHRINK_K = 5.0

# Recency weighting for the city bias: residuals within this many days of the
# latest settled date are exponentially weighted (RECENT_BIAS_DECAY ** days_ago)
# so the bias tracks regime shifts instead of lagging them. Cities without
# recent samples fall back to their full-history median.
RECENT_BIAS_WINDOW_DAYS = 14
RECENT_BIAS_DECAY = 0.9

# Minimum group samples before a city / temperature-bucket bias adjustment is
# emitted (below this the adjustment is treated as noise). 30 was chosen after
# calibration testing: at 10 the >=37C stratum (n=17-27 per lead) emitted a
# -1.5C adjustment driven by a few failed "forecast hot, actual cool" records,
# which broke >=37C PIT (mean 0.51 -> 0.71). Raising the bar to 30 drops those
# small unreliable groups while keeping the well-sampled <=32C / 33-36C strata.
MIN_ADJUST_SAMPLES = 30
MIN_SIGMA_SAMPLES = 15


# Celsius -> Fahrenheit, matching settlement rounding to whole degrees.
def _c_to_f(value: float) -> float:
    return value * 9.0 / 5.0 + 32.0


def _sf(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _lead_key(lead: Any) -> int:
    """Map raw lead (days) to a stratum key in {0, 1, 2}."""
    try:
        raw = max(0, int(round(float(lead))))
    except (TypeError, ValueError):
        raw = 1
    return min(raw, LEAD_2PLUS)


def _normal_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _bucket_probability(mu: float, sigma: float, tau: float) -> float:
    """P(T == tau) for an integer-degree bucket [tau-0.5, tau+0.5)."""
    return _normal_cdf((tau + 0.5 - mu) / sigma) - _normal_cdf((tau - 0.5 - mu) / sigma)


def _nearest_available(
    values: Dict[str, Any], lead_key: int, *, prefer_higher: bool
) -> Optional[float]:
    """Resolve a per-lead stat for a stratum that has no trained value.

    When lead ``lead_key`` is missing (too few samples to train), fall back to
    the nearest stratum. Uncertainty grows with lead, so the pooled sigma must
    come from a stratum at least as far out — borrowing lead 1 for lead 2 keeps
    D+2 from looking sharper than D+1. Bias does not have that monotonic
    constraint, so it takes the genuinely nearest stratum.
    """
    key = str(lead_key)
    if prefer_higher:
        # Furthest-out first: sigma must not shrink as the horizon grows, so a
        # missing stratum borrows from a stratum at least as far out before
        # falling back to a nearer one.
        order = [key] + [str(lk) for lk in _LEAD_KEYS if lk > lead_key]
        order += [str(lk) for lk in sorted(_LEAD_KEYS) if lk < lead_key]
    else:
        # Genuinely nearest first: bias has no monotonic constraint.
        order = [key] + [
            str(lk)
            for lk in sorted(
                (lk for lk in _LEAD_KEYS if lk != lead_key),
                key=lambda lk: abs(lk - lead_key),
            )
        ]
    for lk in order:
        value = _sf(values.get(lk))
        if value is not None:
            return value
    return None


def _bias_for_lead(stats: Optional[Dict[str, Any]], lead_key: int) -> float:
    if not stats:
        return 0.0
    value = _nearest_available(
        stats.get("lead_biases") or {}, lead_key, prefer_higher=False
    )
    return value if value is not None else 0.0


def _sigma_for_lead(
    stats: Optional[Dict[str, Any]], lead_key: int, temp_key: Optional[str] = None
) -> float:
    if not stats:
        return 2.5
    sigmas = stats.get("lead_sigmas") or {}
    # Prefer a stratum at least as far out as the requested lead: the pooled
    # sigma is a floor for the temperature-stratum sigma below, so borrowing a
    # nearer (smaller) sigma would make a longer forecast look sharper than a
    # nearer one. Falls back to the nearest lower lead only when no higher
    # stratum was trained at all.
    pooled = _nearest_available(sigmas, lead_key, prefer_higher=True)
    pooled = pooled if pooled is not None else 2.5
    # Temperature-stratum sigma (per lead) wins when available: hot-day
    # residual pools are much tighter than the pooled lead pool, and using the
    # pooled sigma made >=37C PIT std collapse to ~0.19 (over-confident).
    if temp_key:
        temp_sigmas = stats.get("temp_sigmas") or {}
        # Try the current lead first, then progressively further-out leads
        # (same monotonicity rule as the pooled sigma), before nearer ones.
        # This fixes the lead=0 high-temp inversion where lead_0's >=37 pool
        # has only 4 samples (fallback to 1.263 was smaller than lead_1's
        # 2.024, i.e. more confident nearer settlement).
        for lk in (
            [str(lead_key)]
            + [str(x) for x in _LEAD_KEYS if x > lead_key]
            + [str(x) for x in sorted(_LEAD_KEYS) if x < lead_key]
        ):
            lead_temp = temp_sigmas.get(lk) or {}
            value = _sf(lead_temp.get(temp_key))
            if value is not None:
                # Floor: temp-stratum sigma must not be below pooled sigma,
                # otherwise a 22-sample 33-36 group (0.778) would be more
                # confident than the 304-sample <=32 group (1.626) on the
                # same lead — the same inversion shifted to another bucket.
                return max(value, pooled, MIN_SIGMA)
    value = _nearest_available(sigmas, lead_key, prefer_higher=True)
    return max(value if value is not None else 2.5, MIN_SIGMA)


def _temp_bucket_key(value_c: Optional[float]) -> Optional[str]:
    """Map a Celsius forecast value to a temperature stratum key."""
    v = _sf(value_c)
    if v is None:
        return None
    if v <= 32.0:
        return "<=32"
    if v <= 36.0:
        return "33-36"
    return ">=37"


def _robust_sigma(values: List[float]) -> float:
    """MAD-based robust scale estimate, floored at MIN_SIGMA.

    Calibration analysis (data/deb_normal_calibration_report.json) showed pstdev
    over-disperses sigma (PIT std 0.218 vs ideal 0.289, i.e. under-confident
    distributions), so the scale is estimated from the median absolute deviation
    instead of the raw standard deviation, which is less sensitive to tail noise.

    The MAD constant 1.4826 assumes a Gaussian residual pool; real residuals are
    heavy-tailed (failed-forecast records), so a 1.05 inflation factor is applied.
    Verified by scripts/test_sigma_scale.py: scale=1.05 improves all metrics
    (chi2 57.6 -> 56.9, PIT std 0.300 -> 0.295, cov90 0.817 -> 0.824) while
    scale >= 1.10 degrades uniformity (chi2 climbs back toward 60+).
    """
    med = statistics.median(values)
    mad = statistics.median([abs(v - med) for v in values])
    if mad <= 0.0:
        # Degenerate pool (all identical residuals, or a single outlier among
        # identical values): fall back to the floor instead of pstdev, which a
        # lone outlier would blow up.
        return MIN_SIGMA
    return max(1.4826 * 1.05 * mad, MIN_SIGMA)


def _bias_adjustment(
    stats: Optional[Dict[str, Any]],
    lead_key: int,
    city: Optional[str],
    temp_key: Optional[str],
) -> float:
    """Sum of city-level and temperature-stratum bias adjustments (0 when absent).

    Each adjustment is a James-Stein shrunk deviation from the lead-global bias,
    trained in `train_deb_lead_stats` and stored as {"<lead>": {"<city|bucket>": adj}}.
    """
    if not stats:
        return 0.0
    adj = 0.0
    city_biases = stats.get("city_biases") or {}
    lead_city_map = city_biases.get(str(lead_key)) or {}
    if city:
        v = _sf(lead_city_map.get(str(city).strip().lower()))
        if v is not None:
            adj += v
    temp_biases = stats.get("temp_biases") or {}
    lead_temp_map = temp_biases.get(str(lead_key)) or {}
    if temp_key:
        v = _sf(lead_temp_map.get(temp_key))
        if v is not None:
            adj += v
    return adj


def _load_deb_normal_stats(
    db: Optional[RuntimeStateDB] = None,
) -> Optional[Dict[str, Any]]:
    """Load lead-stratified residual stats; None when not trained yet."""
    try:
        return DebNormalResidualStatsRepository(db).load_stats()
    except Exception:
        return None


def _build_deb_normal_probability_payload(
    deb_prediction: Optional[float],
    lead: Any,
    temp_symbol: str,
    stats: Optional[Dict[str, Any]] = None,
    *,
    is_fahrenheit_city: bool = False,
    settlement_round: bool = True,
    city: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Build the {engine, mu, probabilities, probabilities_all} probability payload.

    All internal math is Celsius. For Fahrenheit cities the buckets are converted
    to whole Fahrenheit degrees before emission (matching the NOAA METAR
    whole-degree settlement resolution).

    `city` enables lead-stratified city bias adjustments (James-Stein shrunk),
    and the temperature stratum is derived from the *forecast* value so the
    33-36C warm-bias correction applies where it was measured.

    Returns None when stats are missing or deb_prediction is unusable (caller then
    falls through to the legacy Gaussian branch).
    """
    deb_c = _sf(deb_prediction)
    if deb_c is None:
        return None
    stats = stats or _load_deb_normal_stats()
    if not stats:
        return None
    lead_key = _lead_key(lead)
    bias = _bias_for_lead(stats, lead_key)
    temp_key = _temp_bucket_key(deb_c)
    bias += _bias_adjustment(stats, lead_key, city, temp_key)
    sigma = _sigma_for_lead(stats, lead_key, temp_key)
    mu_c = deb_c + bias

    mu_out = mu_c if not is_fahrenheit_city else _c_to_f(mu_c)
    if is_fahrenheit_city:
        sigma_f = sigma * 9.0 / 5.0
        lo_f = int(math.floor(mu_out - 4.0 * sigma_f))
        hi_f = int(math.ceil(mu_out + 4.0 * sigma_f))
        probabilities_all = [
            {
                "value": tau_f,
                "range": f"[{tau_f - 0.5}~{tau_f + 0.5})",
                "probability": prob,
            }
            for tau_f in range(lo_f, hi_f + 1)
            if (prob := round(_bucket_probability(mu_out, sigma_f, tau_f), 4)) > 0.0
        ]
    else:
        # Celsius bucket range covering mu +- 4 sigma.
        lo = int(math.floor(mu_c - 4.0 * sigma))
        hi = int(math.ceil(mu_c + 4.0 * sigma))
        probabilities_all = [
            {
                "value": tau,
                "range": f"[{tau - 0.5}~{tau + 0.5})",
                "probability": prob,
            }
            for tau in range(lo, hi + 1)
            if (prob := round(_bucket_probability(mu_c, sigma, tau), 4)) > 0.0
        ]

    probabilities = sorted(
        probabilities_all,
        key=lambda item: _sf(item.get("probability")) or 0,
        reverse=True,
    )[:TOP_BUCKETS]

    return {
        "engine": "deb_normal",
        "mu": round(mu_out, 2),
        "probabilities": probabilities,
        "probabilities_all": probabilities_all,
        "lead": lead_key,
    }


def _walk_forward_deb_residuals(
    daily_records: Dict[str, Dict[str, Dict[str, Any]]],
    *,
    min_history_days: int = 2,
    lead_by_cd: Optional[Dict[tuple[str, str], int]] = None,
    earliest_pred_by_cd: Optional[Dict[tuple[str, str], float]] = None,
) -> List[Dict[str, Any]]:
    """Walk-forward no-leakage residual rows: (lead, residual_c).

    `residual_c = actual_high_c - raw_deb_c` where `raw_deb_c` is the DEB blend
    recomputed using ONLY history strictly before the target date (same logic as
    `_build_training_rows` in deb_ml_calibration.py, minus the LightGBM step).

    `lead` and the earliest-snapshot prediction are injected by the caller
    (training_settlement_worker) so this function stays pure: it never touches
    the runtime DB. Missing entries fall back to lead=1 and to the stored
    deb_prediction respectively.
    """
    from src.analysis.deb_algorithm import calculate_dynamic_weight_components
    from src.data_collection.city_registry import CITY_REGISTRY

    f_cities = {
        str(c).strip().lower()
        for c, m in (CITY_REGISTRY or {}).items()
        if m.get("use_fahrenheit")
    }

    def _to_c(value: Any, city: str) -> Optional[float]:
        v = _sf(value)
        if v is None:
            return None
        return (v - 32.0) * 5.0 / 9.0 if city in f_cities else v

    # Earliest snapshot timestamp per (city, date) for lead computation, and
    # earliest deb_prediction per (city, date) for train/serve alignment:
    # daily_records_store is upserted on every analysis call, so its
    # deb_prediction is the *last* snapshot of the day (23h). Inference
    # happens at 00-08h (first snapshot). Using the last snapshot makes
    # training 1.6x too optimistic (MAE 1.37 vs 2.19, sigma 1.17 vs 1.95).
    lead_by_cd = dict(lead_by_cd or {})
    earliest_pred_by_cd = dict(earliest_pred_by_cd or {})

    rows: List[Dict[str, Any]] = []
    for city, by_date in (daily_records or {}).items():
        if not isinstance(by_date, dict):
            continue
        history: Dict[str, Dict[str, Any]] = {}
        for target_date in sorted(by_date.keys()):
            record = by_date[target_date]
            if not isinstance(record, dict):
                continue
            actual = _sf(record.get("actual_high"))
            forecasts = record.get("forecasts")
            if actual is None or not isinstance(forecasts, dict) or not forecasts:
                history[target_date] = record
                continue
            # Preferred prediction basis: the *first* intraday snapshot of
            # this (city, date) — what the user actually saw in the morning
            # (00-08h). Falls back to the stored last-snapshot deb_prediction
            # (what training used before) and then to a walk-forward recompute.
            pred_c: Optional[float] = None
            key = (str(city).strip().lower(), str(target_date)[:10])
            earliest = earliest_pred_by_cd.get(key)
            if earliest is not None:
                pred_c = _to_c(earliest, str(city).strip().lower())
            if pred_c is None:
                stored = _sf(record.get("deb_prediction"))
                if stored is not None:
                    pred_c = _to_c(stored, str(city).strip().lower())
            if pred_c is None:
                components = calculate_dynamic_weight_components(
                    city,
                    forecasts,
                    history_data={city: history},
                )
                raw = components.get("prediction")
                if (
                    raw is not None
                    and int(components.get("days_used") or 0) >= min_history_days
                ):
                    pred_c = _to_c(raw, str(city).strip().lower())
            if pred_c is not None:
                actual_c = _to_c(actual, str(city).strip().lower())
                if actual_c is not None:
                    lead = lead_by_cd.get(
                        (str(city).strip().lower(), str(target_date)[:10]), 1
                    )
                    rows.append(
                        {
                            "city": str(city).strip().lower(),
                            "target_date": str(target_date)[:10],
                            "lead": lead,
                            "raw_c": pred_c,
                            "residual_c": actual_c - pred_c,
                        }
                    )
            history[target_date] = record
    return rows


def train_deb_lead_stats(
    daily_records: Dict[str, Dict[str, Dict[str, Any]]],
    *,
    min_samples: int = 20,
    lead_by_cd: Optional[Dict[tuple[str, str], int]] = None,
    earliest_pred_by_cd: Optional[Dict[tuple[str, str], float]] = None,
) -> Dict[str, Any]:
    """Train lead-stratified residual stats from settled history (no leakage).

    Returns:
        {
            "lead_biases": {"0": .., "1": .., "2": ..},
            "lead_sigmas": {"0": .., "1": .., "2": ..},
            "city_biases": {"<lead>": {"<city>": adj, ...}, ...},
            "temp_biases": {"<lead>": {"<=32|33-36|>=37": adj, ...}, ...},
            "samples": total,
            "window_days": span of target dates,
            "trained": bool,
        }

    `city_biases`/`temp_biases` are James-Stein shrunk deviations from the
    lead-global bias: adj = (n / (n + k)) * (group_median - lead_median), so
    small-sample groups contribute nothing and large-sample groups (e.g. Seoul
    +2.8C, 33-36C warm band) correct the lead bias.
    """
    rows = _walk_forward_deb_residuals(
        daily_records,
        lead_by_cd=lead_by_cd,
        earliest_pred_by_cd=earliest_pred_by_cd,
    )
    by_lead: Dict[int, List[float]] = {}
    by_lead_city: Dict[tuple[int, str], Dict[str, List[float]]] = {}
    by_lead_temp: Dict[tuple[int, str], List[float]] = {}
    # Baseline date for recency weighting: the latest settled target date.
    latest_date: Optional[str] = None
    for row in rows:
        lead_key = _lead_key(row["lead"])
        by_lead.setdefault(lead_key, []).append(row["residual_c"])
        city = str(row.get("city") or "").strip().lower()
        if city:
            by_lead_city.setdefault((lead_key, city), {"recent": [], "all": []})[
                "all"
            ].append(row["residual_c"])
            if latest_date is None or str(row.get("target_date") or "") > latest_date:
                latest_date = str(row.get("target_date") or "")[:10]
        temp_key = _temp_bucket_key(row.get("raw_c"))
        if temp_key:
            by_lead_temp.setdefault((lead_key, temp_key), []).append(row["residual_c"])

    # Recency-weighted residuals for the city bias: weather regimes shift over
    # weeks, so a full-history median bias lags (China 7月 high-bias episode:
    # model over-predicted convective-cooled highs, then under-predicted the
    # August reheat). Weight the recent window exponentially and fall back to
    # the full history only when the city has no recent settled samples.
    if latest_date:
        from datetime import datetime

        latest_dt = None
        try:
            latest_dt = datetime.strptime(latest_date, "%Y-%m-%d")
        except Exception:
            latest_dt = None
        if latest_dt is not None:
            for row in rows:
                try:
                    target_dt = datetime.strptime(
                        str(row.get("target_date") or "")[:10], "%Y-%m-%d"
                    )
                except Exception:
                    continue
                days_ago = (latest_dt - target_dt).days
                if days_ago < 0 or days_ago > RECENT_BIAS_WINDOW_DAYS:
                    continue
                city = str(row.get("city") or "").strip().lower()
                if not city:
                    continue
                lead_key = _lead_key(row["lead"])
                entry = by_lead_city.get((lead_key, city))
                if entry is not None:
                    entry["recent"].append(
                        (row["residual_c"], RECENT_BIAS_DECAY**days_ago)
                    )

    lead_biases: Dict[str, float] = {}
    lead_sigmas: Dict[str, float] = {}
    total_samples = 0
    for lead_key in _LEAD_KEYS:
        resid = by_lead.get(lead_key, [])
        if len(resid) < min_samples:
            continue
        lead_biases[str(lead_key)] = round(statistics.median(resid), 3)
        lead_sigmas[str(lead_key)] = round(_robust_sigma(resid), 3)
        total_samples += len(resid)

    if not lead_biases:
        return {
            "trained": False,
            "reason": "insufficient_lead_samples",
            "samples": len(rows),
        }

    def _weighted_median(pairs: List[tuple[float, float]]) -> Optional[float]:
        if not pairs:
            return None
        ordered = sorted(pairs, key=lambda item: item[0])
        total = sum(weight for _value, weight in ordered)
        if total <= 0:
            return None
        acc = 0.0
        for value, weight in ordered:
            acc += weight
            if acc >= total / 2.0:
                return value
        return ordered[-1][0]

    def _shrunk_adjustment(
        group: Union[Dict[str, List[float]], List[float]], lead_bias: float
    ) -> float:
        if isinstance(group, dict):
            all_resid = group.get("all") or []
            recent = group.get("recent") or []
        else:
            all_resid = list(group)
            recent = []
        if len(all_resid) < MIN_ADJUST_SAMPLES:
            return 0.0
        group_median = (
            _weighted_median(recent)
            if recent
            else (statistics.median(all_resid) if all_resid else None)
        )
        if group_median is None:
            return 0.0
        sample_count = len(recent) if recent else len(all_resid)
        shrink = sample_count / (sample_count + BIAS_SHRINK_K)
        return shrink * (group_median - lead_bias)

    city_biases: Dict[str, Dict[str, float]] = {}
    for (lead_key, city), group in sorted(by_lead_city.items()):
        lead_bias = _sf(lead_biases.get(str(lead_key)))
        if lead_bias is None:
            continue
        adj = _shrunk_adjustment(group, lead_bias)
        if abs(adj) >= 0.05:  # skip negligible adjustments
            city_biases.setdefault(str(lead_key), {})[city] = round(adj, 3)

    temp_biases: Dict[str, Dict[str, float]] = {}
    temp_sigmas: Dict[str, Dict[str, float]] = {}
    for (lead_key, temp_key), resid in sorted(by_lead_temp.items()):
        lead_bias = _sf(lead_biases.get(str(lead_key)))
        if lead_bias is None:
            continue
        adj = _shrunk_adjustment(resid, lead_bias)
        if abs(adj) >= 0.05:
            temp_biases.setdefault(str(lead_key), {})[temp_key] = round(adj, 3)
        # Per-temperature-stratum sigma: hot-day residual pools are much
        # tighter than the pooled lead pool (>=37C PIT std ~0.19 with the
        # pooled sigma). Emit a stratum sigma only when the group is
        # well-sampled; otherwise inference falls back to the lead sigma.
        if len(resid) >= MIN_SIGMA_SAMPLES:
            temp_sigmas.setdefault(str(lead_key), {})[temp_key] = round(
                _robust_sigma(resid), 3
            )

    dates = [row["target_date"] for row in rows]
    span_days = 0
    if dates:
        from datetime import datetime

        try:
            span_days = (
                datetime.strptime(max(dates), "%Y-%m-%d")
                - datetime.strptime(min(dates), "%Y-%m-%d")
            ).days + 1
        except Exception:
            span_days = 0

    return {
        "trained": True,
        "lead_biases": lead_biases,
        "lead_sigmas": lead_sigmas,
        "city_biases": city_biases,
        "temp_biases": temp_biases,
        "temp_sigmas": temp_sigmas,
        "samples": total_samples,
        "window_days": span_days,
        "per_lead_samples": {str(k): len(v) for k, v in by_lead.items()},
    }
