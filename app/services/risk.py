"""Weather risk classification and truck load rules.

The thresholds below mirror the assessment specification exactly. Boundaries
are inclusive on the lower end of every band, e.g. a 25.0 mph wind is
"moderate" while 24.9 mph is "low"; the two "no travel" rain/snow bands are
strictly greater-than because the spec says ``> 1.00`` and ``> 3.0``.
``tests/test_risk.py`` pins every boundary.

Risk levels are ordered from best to worst:

    none < low < moderate < high < severe < no_travel
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence

RISK_LEVELS: tuple[str, ...] = ('none', 'low', 'moderate', 'high', 'severe', 'no_travel')
RISK_LABELS: dict[str, str] = {
    'none': 'No data',
    'low': 'Low',
    'moderate': 'Moderate',
    'high': 'High',
    'severe': 'Severe',
    'no_travel': 'No travel',
}
RISK_SCORE: dict[str, int] = {
    'none': 0,
    'low': 1,
    'moderate': 2,
    'high': 3,
    'severe': 4,
    'no_travel': 5,
}

# (minimum value, level) pairs, evaluated top to bottom.
WIND_BANDS: tuple[tuple[float, str], ...] = (
    (55.0, 'no_travel'),
    (45.0, 'severe'),
    (35.0, 'high'),
    (25.0, 'moderate'),
)
RAIN_BANDS: tuple[tuple[float, str], ...] = (
    (0.50, 'severe'),
    (0.25, 'high'),
    (0.10, 'moderate'),
)
SNOW_BANDS: tuple[tuple[float, str], ...] = (
    (2.0, 'severe'),
    (1.0, 'high'),
    (0.5, 'moderate'),
)
RAIN_NO_TRAVEL_IN_HR = 1.00  # strictly greater than this is no-travel
SNOW_NO_TRAVEL_IN_HR = 3.00  # strictly greater than this is no-travel

# Load rules from the specification.
HEAVY_LOAD_NO_TRAVEL_LBS = 30_000
HEAVY_LOAD_SEVERE_LBS = 40_000


def _band_level(value: float, bands: Sequence[tuple[float, str]], default: str = 'low') -> str:
    for minimum, level in bands:
        if value >= minimum:
            return level
    return default


def classify_wind(mph: float | None) -> str:
    """Classify sustained wind speed in mph."""
    return _band_level(_as_number(mph), WIND_BANDS)


def classify_rain(inches_per_hour: float | None) -> str:
    """Classify rain rate in in/hr (rain + showers)."""
    value = _as_number(inches_per_hour)
    if value > RAIN_NO_TRAVEL_IN_HR:
        return 'no_travel'
    return _band_level(value, RAIN_BANDS)


def classify_snow(inches_per_hour: float | None) -> str:
    """Classify snowfall rate in in/hr."""
    value = _as_number(inches_per_hour)
    if value > SNOW_NO_TRAVEL_IN_HR:
        return 'no_travel'
    return _band_level(value, SNOW_BANDS)


def worst_level(*levels: str) -> str:
    """Return the most severe level of ``levels``."""
    worst = 'none'
    for level in levels:
        if RISK_SCORE.get(level, 0) > RISK_SCORE.get(worst, 0):
            worst = level
    return worst


LOAD_RULE_DEFINITIONS: tuple[dict, ...] = (
    {
        'id': 'wind_55_any_load',
        'description': 'Wind ≥ 55 mph → no travel for any load',
        'result': 'no_travel',
    },
    {
        'id': 'wind_45_54_heavy_load',
        'description': 'Wind 45–54 mph with load > 30,000 lb → no travel',
        'result': 'no_travel',
    },
    {
        'id': 'wind_35_44_very_heavy_load',
        'description': 'Wind 35–44 mph with load > 40,000 lb → severe',
        'result': 'severe',
    },
)


def describe_load_rules(load_lbs: float) -> dict:
    """Describe the load rules and whether their load condition is met."""
    return {
        'load_lbs': round(load_lbs, 1),
        'heavy_load_lbs': HEAVY_LOAD_NO_TRAVEL_LBS,
        'very_heavy_load_lbs': HEAVY_LOAD_SEVERE_LBS,
        'rules': [
            {
                'id': 'wind_55_any_load',
                'description': 'Wind ≥ 55 mph → no travel for any load',
                'result': 'no_travel',
                'load_condition_met': True,
            },
            {
                'id': 'wind_45_54_heavy_load',
                'description': 'Wind 45–54 mph with load > 30,000 lb → no travel',
                'result': 'no_travel',
                'load_condition_met': load_lbs > HEAVY_LOAD_NO_TRAVEL_LBS,
            },
            {
                'id': 'wind_35_44_very_heavy_load',
                'description': 'Wind 35–44 mph with load > 40,000 lb → severe',
                'result': 'severe',
                'load_condition_met': load_lbs > HEAVY_LOAD_SEVERE_LBS,
            },
        ],
    }


def wind_risk_for_load(wind_mph: float, load_lbs: float) -> tuple[str, list[str], str | None]:
    """Apply the load rules on top of the wind band.

    Returns the effective wind risk, human readable hazard notes and the id of
    the load rule that escalated the band (``None`` when no rule applied).
    """
    base = classify_wind(wind_mph)
    if wind_mph >= 55:
        return (
            'no_travel',
            [f'Wind {wind_mph:.0f} mph ≥ 55 mph: no travel for any load'],
            'wind_55_any_load',
        )
    if wind_mph >= 45 and load_lbs > HEAVY_LOAD_NO_TRAVEL_LBS:
        return (
            'no_travel',
            [f'Wind {wind_mph:.0f} mph with {load_lbs:,.0f} lb load (>30,000 lb): no travel'],
            'wind_45_54_heavy_load',
        )
    if wind_mph >= 35 and load_lbs > HEAVY_LOAD_SEVERE_LBS:
        return (
            'severe',
            [f'Wind {wind_mph:.0f} mph with {load_lbs:,.0f} lb load (>40,000 lb): severe'],
            'wind_35_44_very_heavy_load',
        )
    return base, [], None


@dataclass(frozen=True)
class CheckpointRisk:
    """Risk verdict for a single checkpoint."""

    risk: str
    score: int
    wind_risk: str
    conditions: dict[str, str]
    hazards: tuple[str, ...]
    load_rule: str | None = None

    def as_dict(self) -> dict:
        return {
            'risk': self.risk,
            'risk_score': self.score,
            'wind_risk': self.wind_risk,
            'conditions': self.conditions,
            'hazards': list(self.hazards),
            'load_rule': self.load_rule,
        }


def classify_checkpoint(
    *,
    wind_mph: float | None,
    rain_in_hr: float | None,
    snow_in_hr: float | None,
    load_lbs: float,
) -> CheckpointRisk:
    """Classify a checkpoint using the weather table plus the load rules."""
    wind_value = _as_number(wind_mph)
    rain_value = _as_number(rain_in_hr)
    snow_value = _as_number(snow_in_hr)

    wind_risk, hazards, load_rule = wind_risk_for_load(wind_value, load_lbs)
    rain_risk = classify_rain(rain_value)
    snow_risk = classify_snow(snow_value)

    if RISK_SCORE[rain_risk] >= RISK_SCORE['high']:
        hazards.append(f'Rain {rain_value:.2f} in/hr ({RISK_LABELS[rain_risk].lower()})')
    if RISK_SCORE[snow_risk] >= RISK_SCORE['high']:
        hazards.append(f'Snow {snow_value:.2f} in/hr ({RISK_LABELS[snow_risk].lower()})')

    overall = worst_level(wind_risk, rain_risk, snow_risk)
    return CheckpointRisk(
        risk=overall,
        score=RISK_SCORE[overall],
        wind_risk=wind_risk,
        conditions={'wind': wind_risk, 'rain': rain_risk, 'snow': snow_risk},
        hazards=tuple(hazards),
        load_rule=load_rule,
    )


def summarize(checkpoints: Iterable[dict], total_miles: float, duration_hours: float) -> dict:
    """Aggregate checkpoint risk into mileage weighted route statistics.

    Each checkpoint owns the segment running from its mile marker to the next
    checkpoint, which is how "severe miles" are derived.
    """
    ordered = sorted(checkpoints, key=lambda item: item['mile'])
    miles_by_risk = {level: 0.0 for level in RISK_LEVELS}
    score_miles = 0.0
    max_wind = 0.0
    max_rain = 0.0
    max_snow = 0.0
    load_rule_hits: dict[str, int] = {}

    for index, checkpoint in enumerate(ordered):
        if index + 1 < len(ordered):
            segment_end = ordered[index + 1]['mile']
        else:
            segment_end = max(total_miles, checkpoint['mile'])
        segment_miles = max(segment_end - checkpoint['mile'], 0.0)
        miles_by_risk[checkpoint['risk']] += segment_miles
        score_miles += segment_miles * checkpoint['risk_score']
        max_wind = max(max_wind, checkpoint.get('wind_mph') or 0.0)
        max_rain = max(max_rain, checkpoint.get('rain_in_hr') or 0.0)
        max_snow = max(max_snow, checkpoint.get('snow_in_hr') or 0.0)
        rule_id = checkpoint.get('load_rule')
        if rule_id:
            load_rule_hits[rule_id] = load_rule_hits.get(rule_id, 0) + 1

    measured_miles = sum(miles_by_risk.values())
    if measured_miles <= 0 and ordered:
        # Degenerate route (single checkpoint): attribute all miles to it.
        risk = ordered[0]['risk']
        miles_by_risk[risk] = float(total_miles)
        measured_miles = float(total_miles)
        score_miles = measured_miles * RISK_SCORE[risk]

    average_score = score_miles / measured_miles if measured_miles else 0.0
    worst = 'none'
    for level, miles in miles_by_risk.items():
        if miles > 0 and RISK_SCORE[level] > RISK_SCORE[worst]:
            worst = level

    return {
        'miles_by_risk': {level: round(miles, 1) for level, miles in miles_by_risk.items()},
        'severe_miles': round(miles_by_risk['severe'], 1),
        'high_miles': round(miles_by_risk['high'], 1),
        'no_travel_miles': round(miles_by_risk['no_travel'], 1),
        'worst_risk': worst,
        'average_risk_score': round(average_score, 2),
        'max_wind_mph': round(max_wind, 1),
        'max_rain_in_hr': round(max_rain, 2),
        'max_snow_in_hr': round(max_snow, 2),
        'load_rule_hits': load_rule_hits,
        'escalated_checkpoints': sum(load_rule_hits.values()),
        'checkpoint_count': len(ordered),
        'distance_miles': round(total_miles, 1),
        'duration_hours': round(duration_hours, 2),
    }


def ranking_key(summary: dict, duration_hours: float, distance_miles: float) -> tuple:
    """Recommendation sort key implementing the specification's priority.

    1. fewest severe miles (no-travel miles count as severe *or worse* because
       travel is prohibited there); ties prefer fewer no-travel miles,
    2. fewest high miles,
    3. lowest mileage weighted average risk,
    4. shortest travel time (distance breaks the final tie).
    """
    severe_or_worse = summary['severe_miles'] + summary['no_travel_miles']
    return (
        severe_or_worse,
        summary['no_travel_miles'],
        summary['high_miles'],
        summary['average_risk_score'],
        duration_hours,
        distance_miles,
    )


def _as_number(value: float | None) -> float:
    if value is None:
        return 0.0
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if number != number:  # NaN
        return 0.0
    return number
