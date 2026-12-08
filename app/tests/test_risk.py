"""Tests for the risk table, load rules, aggregation and ranking."""
from django.test import SimpleTestCase

from app.services import risk


class WindRiskTests(SimpleTestCase):
    def test_bands(self):
        cases = [
            (0.0, 'low'),
            (24.9, 'low'),
            (25.0, 'moderate'),
            (34.9, 'moderate'),
            (35.0, 'high'),
            (44.9, 'high'),
            (45.0, 'severe'),
            (54.9, 'severe'),
            (55.0, 'no_travel'),
            (90.0, 'no_travel'),
        ]
        for value, expected in cases:
            with self.subTest(wind=value):
                self.assertEqual(risk.classify_wind(value), expected)

    def test_missing_value_is_low(self):
        self.assertEqual(risk.classify_wind(None), 'low')


class RainRiskTests(SimpleTestCase):
    def test_bands(self):
        cases = [
            (0.0, 'low'),
            (0.09, 'low'),
            (0.10, 'moderate'),
            (0.24, 'moderate'),
            (0.25, 'high'),
            (0.49, 'high'),
            (0.50, 'severe'),
            (1.00, 'severe'),
            (1.01, 'no_travel'),
        ]
        for value, expected in cases:
            with self.subTest(rain=value):
                self.assertEqual(risk.classify_rain(value), expected)


class SnowRiskTests(SimpleTestCase):
    def test_bands(self):
        cases = [
            (0.0, 'low'),
            (0.49, 'low'),
            (0.50, 'moderate'),
            (0.99, 'moderate'),
            (1.00, 'high'),
            (1.99, 'high'),
            (2.00, 'severe'),
            (2.99, 'severe'),
            (3.00, 'severe'),
            (3.01, 'no_travel'),
        ]
        for value, expected in cases:
            with self.subTest(snow=value):
                self.assertEqual(risk.classify_snow(value), expected)


class LoadRuleTests(SimpleTestCase):
    def test_55_mph_is_no_travel_for_any_load(self):
        self.assertEqual(risk.wind_risk_for_load(55.0, 0)[0], 'no_travel')
        self.assertEqual(risk.wind_risk_for_load(62.0, 12_000)[0], 'no_travel')

    def test_45_to_54_mph_with_heavy_load(self):
        self.assertEqual(risk.wind_risk_for_load(50.0, 30_000)[0], 'severe')
        level, hazards, rule = risk.wind_risk_for_load(50.0, 30_001)
        self.assertEqual(level, 'no_travel')
        self.assertEqual(rule, 'wind_45_54_heavy_load')
        self.assertTrue(hazards)

    def test_35_to_44_mph_with_very_heavy_load(self):
        self.assertEqual(risk.wind_risk_for_load(40.0, 40_000)[0], 'high')
        level, hazards, rule = risk.wind_risk_for_load(40.0, 40_001)
        self.assertEqual(level, 'severe')
        self.assertEqual(rule, 'wind_35_44_very_heavy_load')
        self.assertTrue(hazards)

    def test_55_mph_rule_id(self):
        level, _hazards, rule = risk.wind_risk_for_load(58.0, 12_000)
        self.assertEqual(level, 'no_travel')
        self.assertEqual(rule, 'wind_55_any_load')

    def test_lighter_load_keeps_weather_table(self):
        level, _hazards, rule = risk.wind_risk_for_load(30.0, 80_000)
        self.assertEqual(level, 'moderate')
        self.assertIsNone(rule)


class CheckpointRiskTests(SimpleTestCase):
    def test_worst_condition_wins(self):
        verdict = risk.classify_checkpoint(
            wind_mph=10.0, rain_in_hr=0.60, snow_in_hr=0.0, load_lbs=20_000
        )
        self.assertEqual(verdict.risk, 'severe')
        self.assertEqual(verdict.conditions['rain'], 'severe')
        self.assertEqual(verdict.score, risk.RISK_SCORE['severe'])

    def test_load_escalation_is_reported(self):
        verdict = risk.classify_checkpoint(
            wind_mph=48.0, rain_in_hr=0.0, snow_in_hr=0.0, load_lbs=44_000
        )
        self.assertEqual(verdict.risk, 'no_travel')
        self.assertTrue(any('no travel' in hazard for hazard in verdict.hazards))

    def test_missing_weather_is_low(self):
        verdict = risk.classify_checkpoint(
            wind_mph=None, rain_in_hr=None, snow_in_hr=None, load_lbs=30_000
        )
        self.assertEqual(verdict.risk, 'low')

    def test_checkpoint_reports_wind_risk_and_rule(self):
        verdict = risk.classify_checkpoint(
            wind_mph=48.0, rain_in_hr=0.0, snow_in_hr=0.0, load_lbs=44_000
        )
        self.assertEqual(verdict.wind_risk, 'no_travel')
        self.assertEqual(verdict.load_rule, 'wind_45_54_heavy_load')
        self.assertEqual(verdict.as_dict()['load_rule'], 'wind_45_54_heavy_load')


class LoadRuleDescriptionTests(SimpleTestCase):
    def test_light_load_only_meets_the_any_load_rule(self):
        described = risk.describe_load_rules(20_000)
        rules = {rule['id']: rule for rule in described['rules']}
        self.assertTrue(rules['wind_55_any_load']['load_condition_met'])
        self.assertFalse(rules['wind_45_54_heavy_load']['load_condition_met'])
        self.assertFalse(rules['wind_35_44_very_heavy_load']['load_condition_met'])

    def test_heavy_load_meets_the_45_mph_rule(self):
        rules = {rule['id']: rule for rule in risk.describe_load_rules(36_000)['rules']}
        self.assertTrue(rules['wind_45_54_heavy_load']['load_condition_met'])
        self.assertFalse(rules['wind_35_44_very_heavy_load']['load_condition_met'])

    def test_very_heavy_load_meets_all_rules(self):
        rules = {rule['id']: rule for rule in risk.describe_load_rules(45_000)['rules']}
        self.assertTrue(all(rule['load_condition_met'] for rule in rules.values()))


class SummaryTests(SimpleTestCase):
    def test_mileage_weighted_aggregation(self):
        checkpoints = [
            {'mile': 0.0, 'risk': 'low', 'risk_score': 1, 'wind_mph': 10.0},
            {'mile': 50.0, 'risk': 'high', 'risk_score': 3, 'wind_mph': 40.0},
            {'mile': 90.0, 'risk': 'moderate', 'risk_score': 2, 'wind_mph': 30.0},
        ]
        summary = risk.summarize(checkpoints, total_miles=100.0, duration_hours=2.0)

        self.assertEqual(summary['miles_by_risk']['low'], 50.0)
        self.assertEqual(summary['miles_by_risk']['high'], 40.0)
        self.assertEqual(summary['miles_by_risk']['moderate'], 10.0)
        self.assertEqual(summary['worst_risk'], 'high')
        self.assertEqual(summary['high_miles'], 40.0)
        self.assertEqual(summary['average_risk_score'], 1.9)
        self.assertEqual(summary['max_wind_mph'], 40.0)

    def test_single_checkpoint_covers_the_whole_route(self):
        summary = risk.summarize(
            [{'mile': 0.0, 'risk': 'severe', 'risk_score': 4, 'wind_mph': 47.0}],
            total_miles=12.0,
            duration_hours=0.25,
        )
        self.assertEqual(summary['severe_miles'], 12.0)


class RankingTests(SimpleTestCase):
    @staticmethod
    def _summary(severe=0.0, high=0.0, no_travel=0.0, average=1.0):
        return {
            'severe_miles': severe,
            'high_miles': high,
            'no_travel_miles': no_travel,
            'average_risk_score': average,
        }

    def test_severe_miles_dominate(self):
        safer = risk.ranking_key(self._summary(severe=0, high=400, average=2.5), 20.0, 1000.0)
        risky = risk.ranking_key(self._summary(severe=5, high=0, average=1.0), 10.0, 900.0)
        self.assertLess(safer, risky)

    def test_no_travel_ranks_worse_than_severe(self):
        no_travel = risk.ranking_key(self._summary(severe=0, no_travel=1), 10.0, 900.0)
        severe = risk.ranking_key(self._summary(severe=1, no_travel=0), 10.0, 900.0)
        self.assertLess(severe, no_travel)

    def test_high_miles_then_average_then_time(self):
        self.assertLess(
            risk.ranking_key(self._summary(high=10, average=2.0), 30.0, 900.0),
            risk.ranking_key(self._summary(high=20, average=1.0), 10.0, 900.0),
        )
        self.assertLess(
            risk.ranking_key(self._summary(high=10, average=1.5), 30.0, 900.0),
            risk.ranking_key(self._summary(high=10, average=2.5), 10.0, 900.0),
        )
        self.assertLess(
            risk.ranking_key(self._summary(high=10, average=1.5), 10.0, 900.0),
            risk.ranking_key(self._summary(high=10, average=1.5), 12.0, 900.0),
        )


class LoadRuleSummaryTests(SimpleTestCase):
    def test_load_rule_hits_are_counted_per_route(self):
        checkpoints = [
            {
                'mile': 0.0,
                'risk': 'no_travel',
                'risk_score': 5,
                'wind_mph': 47.0,
                'load_rule': 'wind_45_54_heavy_load',
            },
            {
                'mile': 50.0,
                'risk': 'low',
                'risk_score': 1,
                'wind_mph': 10.0,
                'load_rule': None,
            },
        ]
        summary = risk.summarize(checkpoints, total_miles=100.0, duration_hours=2.0)
        self.assertEqual(summary['load_rule_hits'], {'wind_45_54_heavy_load': 1})
        self.assertEqual(summary['escalated_checkpoints'], 1)

    def test_no_rules_hit_on_calm_weather(self):
        summary = risk.summarize(
            [{'mile': 0.0, 'risk': 'low', 'risk_score': 1, 'wind_mph': 12.0, 'load_rule': None}],
            total_miles=100.0,
            duration_hours=2.0,
        )
        self.assertEqual(summary['load_rule_hits'], {})
        self.assertEqual(summary['escalated_checkpoints'], 0)
