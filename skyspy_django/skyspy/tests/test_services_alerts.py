"""
Tests for the AlertService.

Tests rule evaluation, condition matching, operator comparisons,
complex conditions (AND/OR), cooldowns, and notifications.
"""

from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth.models import User
from django.db import DatabaseError, transaction
from django.test import TestCase
from django.utils import timezone

from skyspy.models import AlertHistory, AlertRule, NotificationConfig, NotificationLog
from skyspy.services.alert_cooldowns import cooldown_manager
from skyspy.services.alert_rule_cache import CompiledRule
from skyspy.services.alerts import AlertService


def create_compiled_rule(rule: AlertRule) -> CompiledRule:
    """Create a CompiledRule from an AlertRule model instance."""
    return CompiledRule(
        id=rule.id,
        name=rule.name,
        rule_type=rule.rule_type,
        operator=rule.operator,
        value=rule.value,
        conditions=rule.conditions,
        priority=rule.priority,
        cooldown_seconds=rule.cooldown_minutes * 60 if rule.cooldown_minutes else 300,
        api_url=rule.api_url,
        owner_id=rule.owner_id if hasattr(rule, "owner_id") else None,
        visibility=getattr(rule, "visibility", "private"),
        is_system=getattr(rule, "is_system", False),
        starts_at=rule.starts_at,
        expires_at=rule.expires_at,
    )


class AlertServiceOperatorTests(TestCase):
    """Unit tests for value comparison operators."""

    def setUp(self):
        """Set up test fixtures."""
        self.service = AlertService()

    # =========================================================================
    # Equality Operators
    # =========================================================================

    def test_compare_eq_string_match(self):
        """Test equals operator with matching strings."""
        result = self.service._compare_values("ABC123", "eq", "ABC123")
        self.assertTrue(result)

    def test_compare_eq_string_no_match(self):
        """Test equals operator with non-matching strings."""
        result = self.service._compare_values("ABC123", "eq", "DEF456")
        self.assertFalse(result)

    def test_compare_eq_case_insensitive(self):
        """Test that equals operator is case insensitive."""
        result = self.service._compare_values("abc123", "eq", "ABC123")
        self.assertTrue(result)

    def test_compare_neq_different_values(self):
        """Test not equals operator with different values."""
        result = self.service._compare_values("ABC123", "neq", "DEF456")
        self.assertTrue(result)

    def test_compare_neq_same_values(self):
        """Test not equals operator with same values."""
        result = self.service._compare_values("ABC123", "neq", "ABC123")
        self.assertFalse(result)

    # =========================================================================
    # Numeric Operators
    # =========================================================================

    def test_compare_lt_less_than(self):
        """Test less than operator with smaller value."""
        result = self.service._compare_values(100, "lt", "200")
        self.assertTrue(result)

    def test_compare_lt_equal(self):
        """Test less than operator with equal values."""
        result = self.service._compare_values(100, "lt", "100")
        self.assertFalse(result)

    def test_compare_lt_greater(self):
        """Test less than operator with greater value."""
        result = self.service._compare_values(300, "lt", "200")
        self.assertFalse(result)

    def test_compare_le_less_than(self):
        """Test less than or equal with smaller value."""
        result = self.service._compare_values(100, "le", "200")
        self.assertTrue(result)

    def test_compare_le_equal(self):
        """Test less than or equal with equal values."""
        result = self.service._compare_values(100, "le", "100")
        self.assertTrue(result)

    def test_compare_le_greater(self):
        """Test less than or equal with greater value."""
        result = self.service._compare_values(300, "le", "200")
        self.assertFalse(result)

    def test_compare_gt_greater_than(self):
        """Test greater than operator with larger value."""
        result = self.service._compare_values(300, "gt", "200")
        self.assertTrue(result)

    def test_compare_gt_equal(self):
        """Test greater than operator with equal values."""
        result = self.service._compare_values(200, "gt", "200")
        self.assertFalse(result)

    def test_compare_gt_less(self):
        """Test greater than operator with smaller value."""
        result = self.service._compare_values(100, "gt", "200")
        self.assertFalse(result)

    def test_compare_ge_greater_than(self):
        """Test greater than or equal with larger value."""
        result = self.service._compare_values(300, "ge", "200")
        self.assertTrue(result)

    def test_compare_ge_equal(self):
        """Test greater than or equal with equal values."""
        result = self.service._compare_values(200, "ge", "200")
        self.assertTrue(result)

    def test_compare_ge_less(self):
        """Test greater than or equal with smaller value."""
        result = self.service._compare_values(100, "ge", "200")
        self.assertFalse(result)

    # =========================================================================
    # String Pattern Operators
    # =========================================================================

    def test_compare_contains_match(self):
        """Test contains operator with matching substring."""
        result = self.service._compare_values("UNITED123", "contains", "TED")
        self.assertTrue(result)

    def test_compare_contains_no_match(self):
        """Test contains operator with non-matching substring."""
        result = self.service._compare_values("DELTA456", "contains", "TED")
        self.assertFalse(result)

    def test_compare_contains_case_insensitive(self):
        """Test that contains operator is case insensitive."""
        result = self.service._compare_values("United123", "contains", "ted")
        self.assertTrue(result)

    def test_compare_startswith_match(self):
        """Test startswith operator with matching prefix."""
        result = self.service._compare_values("UAL123", "startswith", "UAL")
        self.assertTrue(result)

    def test_compare_startswith_no_match(self):
        """Test startswith operator with non-matching prefix."""
        result = self.service._compare_values("DAL456", "startswith", "UAL")
        self.assertFalse(result)

    def test_compare_endswith_match(self):
        """Test endswith operator with matching suffix."""
        result = self.service._compare_values("UAL123", "endswith", "123")
        self.assertTrue(result)

    def test_compare_endswith_no_match(self):
        """Test endswith operator with non-matching suffix."""
        result = self.service._compare_values("UAL456", "endswith", "123")
        self.assertFalse(result)

    # =========================================================================
    # Regex Operator
    # =========================================================================

    def test_compare_regex_match(self):
        """Test regex operator with matching pattern."""
        result = self.service._compare_values("UAL123", "regex", r"UAL\d+")
        self.assertTrue(result)

    def test_compare_regex_no_match(self):
        """Test regex operator with non-matching pattern."""
        result = self.service._compare_values("DELTA", "regex", r"UAL\d+")
        self.assertFalse(result)

    def test_compare_regex_case_insensitive(self):
        """Test that regex operator is case insensitive."""
        result = self.service._compare_values("ual123", "regex", r"UAL\d+")
        self.assertTrue(result)

    # =========================================================================
    # Error Handling
    # =========================================================================

    def test_compare_invalid_operator(self):
        """Test that invalid operator returns False."""
        result = self.service._compare_values("ABC", "invalid_op", "ABC")
        self.assertFalse(result)

    def test_compare_numeric_with_non_numeric_string(self):
        """Test numeric comparison with non-numeric string."""
        result = self.service._compare_values("not_a_number", "gt", "100")
        self.assertFalse(result)

    def test_compare_none_value(self):
        """Test comparison with None value returns False."""
        result = self.service._compare_values(None, "eq", "ABC")
        self.assertFalse(result)


class AlertServiceFieldMappingTests(TestCase):
    """Tests for aircraft value field mapping."""

    def setUp(self):
        """Set up test fixtures."""
        self.service = AlertService()

    def test_get_icao_value(self):
        """Test extracting ICAO hex from aircraft."""
        aircraft = {"hex": "ABC123"}
        value = self.service._get_aircraft_value(aircraft, "icao")
        self.assertEqual(value, "ABC123")

    def test_get_callsign_value(self):
        """Test extracting callsign from aircraft."""
        aircraft = {"flight": "UAL456"}
        value = self.service._get_aircraft_value(aircraft, "callsign")
        self.assertEqual(value, "UAL456")

    def test_get_squawk_value(self):
        """Test extracting squawk from aircraft."""
        aircraft = {"squawk": "7700"}
        value = self.service._get_aircraft_value(aircraft, "squawk")
        self.assertEqual(value, "7700")

    def test_get_altitude_value(self):
        """Test extracting altitude from aircraft."""
        aircraft = {"alt": 35000}
        value = self.service._get_aircraft_value(aircraft, "altitude")
        self.assertEqual(value, 35000)

    def test_get_distance_value(self):
        """Test extracting distance from aircraft."""
        aircraft = {"distance_nm": 5.5}
        value = self.service._get_aircraft_value(aircraft, "distance")
        self.assertEqual(value, 5.5)

    def test_get_speed_value(self):
        """Test extracting ground speed from aircraft."""
        aircraft = {"gs": 450}
        value = self.service._get_aircraft_value(aircraft, "speed")
        self.assertEqual(value, 450)

    def test_get_vertical_rate_value(self):
        """Test extracting vertical rate from aircraft."""
        aircraft = {"vr": -2000}
        value = self.service._get_aircraft_value(aircraft, "vertical_rate")
        self.assertEqual(value, -2000)

    def test_get_type_value(self):
        """Test extracting aircraft type from aircraft."""
        # The TYPE_MAPPING maps 'type' to 't' (ADS-B field name)
        aircraft = {"t": "B738"}
        value = self.service._get_aircraft_value(aircraft, "type")
        self.assertEqual(value, "B738")

    def test_get_category_value(self):
        """Test extracting category from aircraft."""
        aircraft = {"category": "A3"}
        value = self.service._get_aircraft_value(aircraft, "category")
        self.assertEqual(value, "A3")

    def test_get_military_value(self):
        """Test extracting military flag from aircraft."""
        aircraft = {"military": True}
        value = self.service._get_aircraft_value(aircraft, "military")
        self.assertTrue(value)

    def test_get_unknown_field_returns_none(self):
        """Test that unknown field type returns None."""
        aircraft = {"hex": "ABC123"}
        value = self.service._get_aircraft_value(aircraft, "unknown_field")
        self.assertIsNone(value)

    def test_get_missing_field_returns_none(self):
        """Test that missing field returns None."""
        aircraft = {"hex": "ABC123"}
        value = self.service._get_aircraft_value(aircraft, "altitude")
        self.assertIsNone(value)


class AlertServiceSimpleConditionTests(TestCase):
    """Tests for simple condition evaluation."""

    def setUp(self):
        """Set up test fixtures."""
        self.service = AlertService()

    def test_simple_condition_icao_match(self):
        """Test simple condition matching ICAO hex."""
        aircraft = {"hex": "ABC123"}
        result = self.service._evaluate_simple_condition(aircraft, "icao", "eq", "ABC123")
        self.assertTrue(result)

    def test_simple_condition_callsign_startswith(self):
        """Test simple condition with callsign prefix."""
        aircraft = {"flight": "UAL456"}
        result = self.service._evaluate_simple_condition(aircraft, "callsign", "startswith", "UAL")
        self.assertTrue(result)

    def test_simple_condition_altitude_above(self):
        """Test simple condition with altitude threshold."""
        aircraft = {"alt": 40000}
        result = self.service._evaluate_simple_condition(aircraft, "altitude", "gt", "35000")
        self.assertTrue(result)

    def test_simple_condition_squawk_emergency(self):
        """Test simple condition for emergency squawk."""
        aircraft = {"squawk": "7700"}
        result = self.service._evaluate_simple_condition(aircraft, "squawk", "eq", "7700")
        self.assertTrue(result)

    def test_simple_condition_missing_value_returns_false(self):
        """Test that missing aircraft value returns False."""
        aircraft = {"hex": "ABC123"}  # No altitude
        result = self.service._evaluate_simple_condition(aircraft, "altitude", "gt", "10000")
        self.assertFalse(result)


class AlertServiceClassFilterTests(TestCase):
    """Tests for the computed 'class' rule type (role bucket filter)."""

    def setUp(self):
        self.service = AlertService()

    def test_classify_military(self):
        self.assertEqual(self.service._classify_aircraft({"military": True}), "military")
        # dbFlags bit 0 also flags military
        self.assertEqual(self.service._classify_aircraft({"dbFlags": 1}), "military")

    def test_classify_police_by_callsign(self):
        # LAPD callsign pattern -> Police Aviation -> police class
        self.assertEqual(self.service._classify_aircraft({"flight": "LAPD01"}), "police")

    def test_classify_fire_by_callsign(self):
        self.assertEqual(self.service._classify_aircraft({"flight": "TANKER910"}), "fire")

    def test_classify_fire_by_owner(self):
        ac = {"flight": "N123FD", "ownOp": "LOS ANGELES CITY FIRE DEPT"}
        self.assertEqual(self.service._classify_aircraft(ac), "fire")

    def test_atf_firearms_not_misclassified_as_fire(self):
        # "Firearms" in the ATF description must NOT match the word-safe fire regex;
        # ATF is federal law enforcement -> police class.
        self.assertEqual(self.service._classify_aircraft({"flight": "ATF12"}), "police")

    def test_classify_general_aviation(self):
        # Light aircraft emitter category, no military/LE -> ga
        self.assertEqual(self.service._classify_aircraft({"category": "A1"}), "ga")

    def test_classify_commercial_default(self):
        # Airliner callsign, large emitter category, nothing else -> commercial
        ac = {"flight": "UAL123", "category": "A5"}
        self.assertEqual(self.service._classify_aircraft(ac), "commercial")

    def test_class_condition_matches_via_eq(self):
        result = self.service._evaluate_simple_condition({"military": True}, "class", "eq", "military")
        self.assertTrue(result)

    def test_class_condition_multiselect_regex(self):
        # Frontend 'in list' multiselect compiles to an anchored regex.
        import re

        pattern = re.compile(r"^(military|police|fire)$", re.IGNORECASE)
        police = {"flight": "LAPD01"}
        commercial = {"flight": "UAL123", "category": "A5"}
        self.assertTrue(
            self.service._evaluate_simple_condition(
                police, "class", "regex", r"^(military|police|fire)$", compiled_regex=pattern
            )
        )
        self.assertFalse(
            self.service._evaluate_simple_condition(
                commercial, "class", "regex", r"^(military|police|fire)$", compiled_regex=pattern
            )
        )


class AlertServiceAirframeSummaryTests(TestCase):
    """Tests for the derived airframe summary attached to alert payloads."""

    def test_summary_le_and_operator(self):
        ac = {
            "hex": "a1b2c3",
            "flight": "CBP123",  # Customs & Border Protection callsign
            "ownOp": "US CUSTOMS",
            "manufacturer": "Cessna",
            "model": "208",
            "dbFlags": 1,
        }
        summary = AlertService._build_airframe_summary(ac)
        self.assertEqual(summary["operator"], "US CUSTOMS")
        self.assertEqual(summary["manufacturer"], "Cessna")
        self.assertTrue(summary["military"])
        self.assertTrue(summary["law_enforcement"])
        self.assertEqual(summary["law_enforcement_category"], "Federal Law Enforcement")

    def test_summary_civil_aircraft(self):
        summary = AlertService._build_airframe_summary({"hex": "abc123", "flight": "UAL456"})
        self.assertFalse(summary["law_enforcement"])
        self.assertFalse(summary["military"])
        self.assertIsNone(summary["law_enforcement_description"])


class AlertServiceComplexConditionTests(TestCase):
    """Tests for complex AND/OR condition evaluation."""

    def setUp(self):
        """Set up test fixtures."""
        self.service = AlertService()

    def test_complex_conditions_and_all_true(self):
        """Test AND logic with all conditions true."""
        aircraft = {
            "hex": "ABC123",
            "flight": "UAL456",
            "alt": 40000,
        }
        conditions = {
            "logic": "AND",
            "groups": [
                {
                    "logic": "AND",
                    "conditions": [
                        {"type": "icao", "operator": "eq", "value": "ABC123"},
                        {"type": "altitude", "operator": "gt", "value": "30000"},
                    ],
                }
            ],
        }
        result = self.service._evaluate_complex_conditions(aircraft, conditions)
        self.assertTrue(result)

    def test_complex_conditions_and_one_false(self):
        """Test AND logic with one condition false."""
        aircraft = {
            "hex": "ABC123",
            "alt": 20000,  # Below threshold
        }
        conditions = {
            "logic": "AND",
            "groups": [
                {
                    "logic": "AND",
                    "conditions": [
                        {"type": "icao", "operator": "eq", "value": "ABC123"},
                        {"type": "altitude", "operator": "gt", "value": "30000"},
                    ],
                }
            ],
        }
        result = self.service._evaluate_complex_conditions(aircraft, conditions)
        self.assertFalse(result)

    def test_complex_conditions_or_one_true(self):
        """Test OR logic with one condition true."""
        aircraft = {
            "hex": "DEF456",  # Not matching
            "squawk": "7700",  # Matching
        }
        conditions = {
            "logic": "OR",
            "groups": [
                {
                    "logic": "OR",
                    "conditions": [
                        {"type": "icao", "operator": "eq", "value": "ABC123"},
                        {"type": "squawk", "operator": "eq", "value": "7700"},
                    ],
                }
            ],
        }
        result = self.service._evaluate_complex_conditions(aircraft, conditions)
        self.assertTrue(result)

    def test_complex_conditions_or_all_false(self):
        """Test OR logic with all conditions false."""
        aircraft = {
            "hex": "DEF456",
            "squawk": "1200",
        }
        conditions = {
            "logic": "OR",
            "groups": [
                {
                    "logic": "OR",
                    "conditions": [
                        {"type": "icao", "operator": "eq", "value": "ABC123"},
                        {"type": "squawk", "operator": "eq", "value": "7700"},
                    ],
                }
            ],
        }
        result = self.service._evaluate_complex_conditions(aircraft, conditions)
        self.assertFalse(result)

    def test_complex_conditions_multiple_groups(self):
        """Test multiple condition groups with top-level AND."""
        aircraft = {
            "hex": "ABC123",
            "flight": "UAL456",
            "alt": 40000,
            "gs": 500,
        }
        conditions = {
            "logic": "AND",
            "groups": [
                {
                    "logic": "OR",
                    "conditions": [
                        {"type": "icao", "operator": "eq", "value": "ABC123"},
                        {"type": "icao", "operator": "eq", "value": "DEF456"},
                    ],
                },
                {
                    "logic": "AND",
                    "conditions": [
                        {"type": "altitude", "operator": "gt", "value": "30000"},
                        {"type": "speed", "operator": "gt", "value": "400"},
                    ],
                },
            ],
        }
        result = self.service._evaluate_complex_conditions(aircraft, conditions)
        self.assertTrue(result)

    def test_complex_conditions_empty_groups(self):
        """Empty groups must NOT match (default-deny), else a malformed rule
        becomes a catch-all matching every aircraft."""
        aircraft = {"hex": "ABC123"}
        conditions = {"logic": "AND", "groups": []}
        result = self.service._evaluate_complex_conditions(aircraft, conditions)
        self.assertFalse(result)

    def test_complex_conditions_empty_conditions_in_group(self):
        """An empty condition group must NOT match (default-deny)."""
        aircraft = {"hex": "ABC123"}
        conditions = {"logic": "AND", "groups": [{"logic": "AND", "conditions": []}]}
        result = self.service._evaluate_complex_conditions(aircraft, conditions)
        self.assertFalse(result)

    def test_complex_conditions_default_and_logic(self):
        """Test that missing logic defaults to AND."""
        aircraft = {
            "hex": "ABC123",
            "alt": 40000,
        }
        conditions = {
            # No 'logic' key - should default to AND
            "groups": [
                {
                    # No 'logic' key - should default to AND
                    "conditions": [
                        {"type": "icao", "operator": "eq", "value": "ABC123"},
                        {"type": "altitude", "operator": "gt", "value": "30000"},
                    ]
                }
            ]
        }
        result = self.service._evaluate_complex_conditions(aircraft, conditions)
        self.assertTrue(result)


class AlertServiceRuleEvaluationTests(TestCase):
    """Tests for full rule evaluation."""

    def setUp(self):
        """Set up test fixtures."""
        self.service = AlertService()
        # Clear cooldowns
        self.service._legacy_cooldowns = {}

    def tearDown(self):
        """Clean up after tests."""
        AlertRule.objects.all().delete()
        AlertHistory.objects.all().delete()

    def test_check_rule_simple_match(self):
        """Test checking a simple rule that matches."""
        db_rule = AlertRule.objects.create(
            name="Test ICAO Rule",
            rule_type="icao",
            operator="eq",
            value="ABC123",
        )
        rule = create_compiled_rule(db_rule)
        aircraft = {"hex": "ABC123", "flight": "UAL456"}

        result = self.service._check_rule(rule, aircraft)

        self.assertTrue(result)

    def test_check_rule_simple_no_match(self):
        """Test checking a simple rule that does not match."""
        db_rule = AlertRule.objects.create(
            name="Test ICAO Rule",
            rule_type="icao",
            operator="eq",
            value="ABC123",
        )
        rule = create_compiled_rule(db_rule)
        aircraft = {"hex": "DEF456", "flight": "DAL789"}

        result = self.service._check_rule(rule, aircraft)

        self.assertFalse(result)

    def test_check_rule_with_complex_conditions(self):
        """Test checking a rule with complex conditions."""
        db_rule = AlertRule.objects.create(
            name="Complex Rule",
            conditions={
                "logic": "AND",
                "groups": [
                    {
                        "logic": "AND",
                        "conditions": [
                            {"type": "callsign", "operator": "startswith", "value": "UAL"},
                            {"type": "altitude", "operator": "gt", "value": "30000"},
                        ],
                    }
                ],
            },
        )
        rule = create_compiled_rule(db_rule)
        aircraft = {"hex": "ABC123", "flight": "UAL456", "alt": 40000}

        result = self.service._check_rule(rule, aircraft)

        self.assertTrue(result)

    def test_check_rule_both_simple_and_complex(self):
        """Test rule with both simple and complex conditions (AND)."""
        db_rule = AlertRule.objects.create(
            name="Combined Rule",
            rule_type="icao",
            operator="eq",
            value="ABC123",
            conditions={
                "logic": "AND",
                "groups": [
                    {
                        "logic": "AND",
                        "conditions": [
                            {"type": "altitude", "operator": "gt", "value": "30000"},
                        ],
                    }
                ],
            },
        )
        rule = create_compiled_rule(db_rule)
        # Aircraft matches ICAO but not altitude
        aircraft = {"hex": "ABC123", "alt": 20000}

        result = self.service._check_rule(rule, aircraft)

        # Should fail because complex condition fails
        self.assertFalse(result)


class AlertServiceTriggerTests(TestCase):
    """Tests for alert triggering and storage."""

    def setUp(self):
        """Set up test fixtures."""
        from skyspy.services.alert_cooldowns import cooldown_manager

        # Clear any cooldowns from previous tests
        cooldown_manager.clear_all()
        self.service = AlertService()
        self.service._legacy_cooldowns = {}

    def tearDown(self):
        """Clean up after tests."""
        from skyspy.services.alert_cooldowns import cooldown_manager

        # Clear cooldowns to prevent interference with other tests
        cooldown_manager.clear_all()
        AlertRule.objects.all().delete()
        AlertHistory.objects.all().delete()
        NotificationLog.objects.all().delete()

    @patch("skyspy.services.alerts.broadcast_alert_triggered")
    def test_trigger_alert_stores_history(self, mock_sync_emit):
        """Test that triggered alerts are stored in history."""
        mock_sync_emit.return_value = True

        db_rule = AlertRule.objects.create(
            name="Test Rule",
            rule_type="icao",
            operator="eq",
            value="ABC123",
            priority="warning",
        )
        rule = create_compiled_rule(db_rule)
        aircraft = {"hex": "ABC123", "flight": "UAL456", "alt": 35000}

        alert_data = self.service._trigger_alert(rule, aircraft)

        self.assertIsNotNone(alert_data)
        self.assertEqual(AlertHistory.objects.count(), 1)

        history = AlertHistory.objects.first()
        self.assertEqual(history.rule_id, rule.id)
        self.assertEqual(history.rule_name, "Test Rule")
        self.assertEqual(history.icao_hex, "ABC123")
        self.assertEqual(history.callsign, "UAL456")
        self.assertEqual(history.priority, "warning")

    @patch("skyspy.services.alerts.transaction")
    @patch("skyspy.services.alerts.broadcast_alert_triggered")
    def test_trigger_alert_broadcasts_to_channel(self, mock_sync_emit, mock_transaction):
        """Test that triggered alerts are broadcast via Socket.IO."""
        mock_sync_emit.return_value = True
        # Make on_commit execute callback immediately for testing
        mock_transaction.on_commit = lambda func: func()
        mock_transaction.atomic = transaction.atomic  # Keep atomic working

        db_rule = AlertRule.objects.create(
            name="Broadcast Test",
            rule_type="icao",
            operator="eq",
            value="ABC123",
        )
        rule = create_compiled_rule(db_rule)
        aircraft = {"hex": "ABC123", "flight": "UAL456"}

        self.service._trigger_alert(rule, aircraft)

        # Verify Socket.IO broadcast was called
        mock_sync_emit.assert_called()

    def test_trigger_alert_cooldown(self):
        """Test that alerts respect cooldown period."""
        db_rule = AlertRule.objects.create(
            name="Cooldown Test",
            rule_type="icao",
            operator="eq",
            value="ABC123",
        )
        rule = create_compiled_rule(db_rule)
        aircraft = {"hex": "ABC123", "flight": "UAL456"}

        with patch("skyspy.services.alerts.broadcast_alert_triggered") as mock_sync_emit:
            mock_sync_emit.return_value = True

            # First trigger should succeed
            alert1 = self.service._trigger_alert(rule, aircraft)
            self.assertIsNotNone(alert1)

            # Second trigger should be blocked by cooldown
            alert2 = self.service._trigger_alert(rule, aircraft)
            self.assertIsNone(alert2)

            # Only one history record
            self.assertEqual(AlertHistory.objects.count(), 1)

    def test_trigger_alert_different_aircraft_no_cooldown(self):
        """Test that different aircraft don't share cooldown."""
        db_rule = AlertRule.objects.create(
            name="Multi Aircraft Test",
            rule_type="callsign",
            operator="startswith",
            value="UAL",
        )
        rule = create_compiled_rule(db_rule)

        with patch("skyspy.services.alerts.broadcast_alert_triggered") as mock_sync_emit:
            mock_sync_emit.return_value = True

            # First aircraft
            aircraft1 = {"hex": "ABC123", "flight": "UAL456"}
            alert1 = self.service._trigger_alert(rule, aircraft1)
            self.assertIsNotNone(alert1)

            # Different aircraft (different ICAO)
            aircraft2 = {"hex": "DEF789", "flight": "UAL789"}
            alert2 = self.service._trigger_alert(rule, aircraft2)
            self.assertIsNotNone(alert2)

            # Two history records
            self.assertEqual(AlertHistory.objects.count(), 2)


class AlertServiceSuppressionAndAttributionTests(TestCase):
    """Suppression windows and alert-history owner attribution."""

    def setUp(self):
        cooldown_manager.clear_all()
        self.service = AlertService()
        self.service._legacy_cooldowns = {}

    def tearDown(self):
        cooldown_manager.clear_all()
        AlertHistory.objects.all().delete()
        AlertRule.objects.all().delete()
        User.objects.all().delete()

    @patch("skyspy.services.alerts.broadcast_alert_triggered")
    def test_active_suppression_window_blocks_trigger(self, mock_sync_emit):
        mock_sync_emit.return_value = True
        db_rule = AlertRule.objects.create(
            name="Suppressed",
            rule_type="icao",
            operator="eq",
            value="ABC123",
            # No day => every day; 00:00-23:59 => always within window.
            suppression_windows=[{"start": "00:00", "end": "23:59"}],
        )
        rule = CompiledRule.from_db_rule(db_rule)

        result = self.service._trigger_alert(rule, {"hex": "ABC123", "flight": "X"})

        assert result is None
        assert AlertHistory.objects.count() == 0

    @patch("skyspy.services.alerts.broadcast_alert_triggered")
    def test_no_suppression_window_allows_trigger(self, mock_sync_emit):
        mock_sync_emit.return_value = True
        db_rule = AlertRule.objects.create(
            name="Not Suppressed",
            rule_type="icao",
            operator="eq",
            value="ABC123",
            suppression_windows=[],
        )
        rule = CompiledRule.from_db_rule(db_rule)

        result = self.service._trigger_alert(rule, {"hex": "ABC123", "flight": "X"})

        assert result is not None
        assert AlertHistory.objects.count() == 1

    @patch("skyspy.services.alerts.broadcast_alert_triggered")
    def test_history_attributed_to_rule_owner(self, mock_sync_emit):
        mock_sync_emit.return_value = True
        owner = User.objects.create(username="rule-owner")
        db_rule = AlertRule.objects.create(
            name="Owned",
            rule_type="icao",
            operator="eq",
            value="ABC123",
            owner=owner,
        )
        rule = CompiledRule.from_db_rule(db_rule)

        self.service._trigger_alert(rule, {"hex": "ABC123", "flight": "X"})

        history = AlertHistory.objects.get()
        assert history.user_id == owner.id


class AlertServiceCheckAlertsTests(TestCase):
    """Integration tests for the full check_alerts workflow."""

    def setUp(self):
        """Set up test fixtures."""
        from skyspy.services.alert_cooldowns import cooldown_manager

        # Clear any cooldowns from previous tests
        cooldown_manager.clear_all()
        self.service = AlertService()
        self.service._cooldowns = {}

    def tearDown(self):
        """Clean up after tests."""
        from skyspy.services.alert_cooldowns import cooldown_manager

        # Clear cooldowns to prevent interference with other tests
        cooldown_manager.clear_all()
        AlertRule.objects.all().delete()
        AlertHistory.objects.all().delete()

    @patch("skyspy.services.alerts.broadcast_alert_triggered")
    def test_check_alerts_matches_enabled_rules(self, mock_sync_emit):
        """Test that check_alerts only evaluates enabled rules."""
        mock_sync_emit.return_value = True

        # Create enabled rule
        AlertRule.objects.create(
            name="Enabled Rule",
            rule_type="icao",
            operator="eq",
            value="ABC123",
            enabled=True,
        )

        # Create disabled rule
        AlertRule.objects.create(
            name="Disabled Rule",
            rule_type="icao",
            operator="eq",
            value="ABC123",
            enabled=False,
        )

        aircraft_list = [{"hex": "ABC123", "flight": "UAL456"}]

        triggered = self.service.check_alerts(aircraft_list)

        # Only enabled rule should trigger
        self.assertEqual(len(triggered), 1)
        self.assertEqual(triggered[0]["rule_name"], "Enabled Rule")

    @patch("skyspy.services.alerts.broadcast_alert_triggered")
    def test_check_alerts_respects_schedule(self, mock_sync_emit):
        """Test that check_alerts respects starts_at and expires_at."""
        mock_sync_emit.return_value = True

        now = timezone.now()

        # Create rule that hasn't started yet
        AlertRule.objects.create(
            name="Future Rule",
            rule_type="icao",
            operator="eq",
            value="ABC123",
            enabled=True,
            starts_at=now + timedelta(hours=1),
        )

        # Create expired rule
        AlertRule.objects.create(
            name="Expired Rule",
            rule_type="icao",
            operator="eq",
            value="ABC123",
            enabled=True,
            expires_at=now - timedelta(hours=1),
        )

        # Create active rule
        AlertRule.objects.create(
            name="Active Rule",
            rule_type="icao",
            operator="eq",
            value="ABC123",
            enabled=True,
            starts_at=now - timedelta(hours=1),
            expires_at=now + timedelta(hours=1),
        )

        aircraft_list = [{"hex": "ABC123", "flight": "UAL456"}]

        triggered = self.service.check_alerts(aircraft_list)

        # Only active rule should trigger
        self.assertEqual(len(triggered), 1)
        self.assertEqual(triggered[0]["rule_name"], "Active Rule")

    @patch("skyspy.services.alerts.broadcast_alert_triggered")
    def test_check_alerts_multiple_aircraft(self, mock_sync_emit):
        """Test check_alerts with multiple aircraft."""
        mock_sync_emit.return_value = True

        AlertRule.objects.create(
            name="UAL Watch",
            rule_type="callsign",
            operator="startswith",
            value="UAL",
            enabled=True,
        )

        aircraft_list = [
            {"hex": "ABC123", "flight": "UAL456"},
            {"hex": "DEF789", "flight": "DAL789"},
            {"hex": "GHI012", "flight": "UAL012"},
        ]

        triggered = self.service.check_alerts(aircraft_list)

        # Two UAL flights should trigger
        self.assertEqual(len(triggered), 2)

    @patch("skyspy.services.alerts.broadcast_alert_triggered")
    def test_check_alerts_multiple_rules(self, mock_sync_emit):
        """Test check_alerts with multiple rules matching same aircraft."""
        mock_sync_emit.return_value = True

        AlertRule.objects.create(
            name="ICAO Watch",
            rule_type="icao",
            operator="eq",
            value="ABC123",
            enabled=True,
        )

        AlertRule.objects.create(
            name="Callsign Watch",
            rule_type="callsign",
            operator="startswith",
            value="UAL",
            enabled=True,
        )

        aircraft_list = [{"hex": "ABC123", "flight": "UAL456"}]

        triggered = self.service.check_alerts(aircraft_list)

        # Both rules should trigger
        self.assertEqual(len(triggered), 2)


class AlertServiceNotificationTests(TestCase):
    """Tests for notification functionality."""

    def setUp(self):
        """Set up test fixtures."""
        self.service = AlertService()

    def tearDown(self):
        """Clean up after tests."""
        NotificationConfig.objects.all().delete()
        NotificationLog.objects.all().delete()

    def test_send_notification_disabled_config(self):
        """Test that notifications are skipped when disabled."""
        config = NotificationConfig.get_config()
        config.enabled = False
        config.save()

        alert_data = {
            "rule_name": "Test Alert",
            "message": "Test message",
            "priority": "info",
            "icao": "ABC123",
        }

        # Should not raise
        self.service._send_notification(alert_data)

        # No notification logged
        self.assertEqual(NotificationLog.objects.count(), 0)

    def test_send_notification_empty_urls(self):
        """Test that notifications are skipped with no URLs configured."""
        config = NotificationConfig.get_config()
        config.enabled = True
        config.apprise_urls = ""
        config.save()

        alert_data = {
            "rule_name": "Test Alert",
            "message": "Test message",
            "priority": "info",
            "icao": "ABC123",
        }

        # Should not raise
        self.service._send_notification(alert_data)

        # No notification logged
        self.assertEqual(NotificationLog.objects.count(), 0)

    @patch("apprise.Apprise")
    @patch("apprise.NotifyType")
    def test_send_notification_apprise_called(self, mock_notify_type, mock_apprise_class):
        """Test that Apprise is called when configured."""
        config = NotificationConfig.get_config()
        config.enabled = True
        config.apprise_urls = "tgram://bot_token/chat_id"
        config.save()

        mock_apobj = MagicMock()
        mock_apprise_class.return_value = mock_apobj
        mock_notify_type.INFO = "info"
        mock_notify_type.WARNING = "warning"
        mock_notify_type.FAILURE = "failure"

        alert_data = {
            "rule_name": "Test Alert",
            "message": "Test message",
            "priority": "info",
            "icao": "ABC123",
        }

        self.service._send_notification(alert_data)

        # Verify Apprise was configured and called
        mock_apobj.add.assert_called_once()
        mock_apobj.notify.assert_called_once()

        # Notification should be logged
        self.assertEqual(NotificationLog.objects.count(), 1)


class AlertServiceWebhookTests(TestCase):
    """Tests for webhook functionality."""

    def setUp(self):
        """Set up test fixtures."""
        self.service = AlertService()

    @patch("skyspy.tasks.notifications.send_webhook_task")
    def test_call_webhook_queues_task(self, mock_task):
        """Test that webhook call queues an async task."""
        from skyspy.services.alert_rule_cache import CompiledRule

        mock_rule = CompiledRule(
            id=1,
            name="Test Rule",
            rule_type="icao",
            operator="eq",
            value="ABC123",
            conditions=None,
            priority="info",
            cooldown_seconds=300,
            api_url="https://example.com/webhook",
            owner_id=None,
            visibility="private",
            is_system=False,
            starts_at=None,
            expires_at=None,
        )

        data = {"rule_name": "Test", "message": "Test message"}

        self.service._call_webhook("https://example.com/webhook", data, mock_rule)

        mock_task.delay.assert_called_once_with(
            url="https://example.com/webhook",
            data=data,
            timeout=10.0,
            rule_id=1,
            rule_name="Test Rule",
        )

    @patch("skyspy.tasks.notifications.send_webhook_task")
    def test_call_webhook_failure_does_not_raise(self, mock_task):
        """Test that task queue failures are logged but don't raise."""
        from skyspy.services.alert_rule_cache import CompiledRule

        # _call_webhook catches (ConnectionError, OSError, RuntimeError)
        mock_task.delay.side_effect = ConnectionError("Redis connection failed")

        mock_rule = CompiledRule(
            id=1,
            name="Test Rule",
            rule_type="icao",
            operator="eq",
            value="ABC123",
            conditions=None,
            priority="info",
            cooldown_seconds=300,
            api_url="https://example.com/webhook",
            owner_id=None,
            visibility="private",
            is_system=False,
            starts_at=None,
            expires_at=None,
        )

        data = {"rule_name": "Test", "message": "Test message"}

        # Should not raise
        self.service._call_webhook("https://example.com/webhook", data, mock_rule)


@pytest.mark.django_db
class AlertServiceWebhookRoutingTests:
    """A raw http(s) webhook URL must POST JSON (send_webhook_task), not go
    through Apprise (which cannot deliver a bare http URL), and must fire only
    once even when configured in two places."""

    def _alert(self):
        return {
            "rule_id": 7,
            "rule_name": "Webhook Rule",
            "message": "msg",
            "priority": "info",
            "icao": "ABC123",
        }

    def test_plain_http_webhook_posts_json_not_apprise(self):
        service = AlertService()
        with (
            patch("skyspy.tasks.notifications.send_webhook_task") as mock_webhook,
            patch("skyspy.tasks.notifications.send_notification_task") as mock_apprise,
        ):
            service._send_notification(self._alert(), None, webhook_url="http://example.com/webhook/abc")

        # Delivered as a JSON POST with the alert payload, not via Apprise.
        mock_webhook.delay.assert_called_once()
        assert mock_webhook.delay.call_args.kwargs["url"] == "http://example.com/webhook/abc"
        assert mock_webhook.delay.call_args.kwargs["data"]["rule_name"] == "Webhook Rule"
        mock_apprise.delay.assert_not_called()

    def test_webhook_deduped_across_api_url_and_global(self):
        config = NotificationConfig.get_config()
        config.enabled = True
        config.apprise_urls = "http://example.com/webhook/abc"
        config.save()
        try:
            service = AlertService()
            with patch("skyspy.tasks.notifications.send_webhook_task") as mock_webhook:
                service._send_notification(self._alert(), None, webhook_url="http://example.com/webhook/abc")
            # Same URL as api_url and global config -> exactly one delivery.
            assert mock_webhook.delay.call_count == 1
        finally:
            NotificationConfig.objects.all().delete()

    def test_apprise_service_url_still_uses_apprise(self):
        service = AlertService()
        with (
            patch("skyspy.tasks.notifications.send_webhook_task") as mock_webhook,
            patch("skyspy.tasks.notifications.send_notification_task") as mock_apprise,
        ):
            service._send_notification(self._alert(), None, webhook_url="discord://token/id")

        mock_apprise.delay.assert_called_once()
        mock_webhook.delay.assert_not_called()


class AlertServiceEdgeCaseTests(TestCase):
    """Edge case tests for AlertService."""

    def setUp(self):
        """Set up test fixtures."""
        self.service = AlertService()
        self.service._cooldowns = {}

    def tearDown(self):
        """Clean up after tests."""
        AlertRule.objects.all().delete()
        AlertHistory.objects.all().delete()

    def test_check_alerts_empty_aircraft_list(self):
        """Test check_alerts with empty aircraft list."""
        AlertRule.objects.create(
            name="Test Rule",
            rule_type="icao",
            operator="eq",
            value="ABC123",
            enabled=True,
        )

        triggered = self.service.check_alerts([])

        self.assertEqual(triggered, [])

    def test_check_alerts_no_rules(self):
        """Test check_alerts with no rules defined."""
        aircraft_list = [{"hex": "ABC123", "flight": "UAL456"}]

        triggered = self.service.check_alerts(aircraft_list)

        self.assertEqual(triggered, [])

    def test_rule_without_simple_or_complex_conditions(self):
        """Test rule with neither simple nor complex conditions."""
        rule = AlertRule.objects.create(
            name="Empty Rule",
            enabled=True,
        )
        aircraft = {"hex": "ABC123"}

        # A rule with no usable condition must match NOTHING (it used to match
        # every aircraft and flood history/notifications).
        result = self.service._check_rule(rule, aircraft)

        self.assertFalse(result)

    def test_aircraft_without_hex(self):
        """Test handling of aircraft without ICAO hex."""
        AlertRule.objects.create(
            name="Test Rule",
            rule_type="callsign",
            operator="startswith",
            value="UAL",
            enabled=True,
        )

        aircraft_list = [{"flight": "UAL456"}]  # No hex

        with patch("skyspy.services.alerts.broadcast_alert_triggered") as mock_sync_emit:
            mock_sync_emit.return_value = True

            triggered = self.service.check_alerts(aircraft_list)

            # Should NOT trigger because ICAO hex is required for cooldown tracking
            self.assertEqual(len(triggered), 0)


# ---------------------------------------------------------------------------
# Regression tests (pytest-style)
# ---------------------------------------------------------------------------


def _make_compiled_rule(rule_id, name, **overrides):
    """Build a CompiledRule with sensible defaults for regression tests."""
    kwargs = {
        "id": rule_id,
        "name": name,
        "rule_type": None,
        "operator": "eq",
        "value": None,
        "conditions": None,
        "priority": "info",
        "cooldown_seconds": 300,
        "api_url": None,
        "owner_id": None,
        "visibility": "private",
        "is_system": False,
        "starts_at": None,
        "expires_at": None,
    }
    kwargs.update(overrides)
    return CompiledRule(**kwargs)


class TestCompareValuesNoneRuleValue:
    """Regression: a None rule value must not crash evaluation (AttributeError)."""

    def test_emergency_condition_with_none_value_returns_false(self):
        service = AlertService()
        assert service._compare_values("7700", "eq", None, rule_type="emergency") is False

    def test_military_condition_with_none_value_returns_false(self):
        service = AlertService()
        assert service._compare_values(True, "eq", None, rule_type="military") is False

    def test_string_operator_with_none_value_returns_false(self):
        service = AlertService()
        assert service._compare_values("UAL123", "contains", None) is False


@pytest.mark.django_db
class TestBadRuleIsolation:
    """Regression: one malformed rule must not abort the whole alert cycle."""

    def test_check_alerts_survives_valueless_emergency_condition(self):
        """A complex rule with {"type": "emergency"} and no value used to raise
        AttributeError out of check_alerts, killing every rule in the cycle."""
        AlertRule.objects.create(
            name="Broken Emergency",
            conditions={"logic": "AND", "groups": [{"logic": "AND", "conditions": [{"type": "emergency"}]}]},
            enabled=True,
        )
        AlertRule.objects.create(name="Good ICAO", rule_type="icao", operator="eq", value="ABC123", enabled=True)

        service = AlertService()
        with patch("skyspy.services.alerts.broadcast_alert_triggered"):
            triggered = service.check_alerts([{"hex": "ABC123", "squawk": "7700", "flight": "TEST1"}])

        assert [t["rule_name"] for t in triggered] == ["Good ICAO"]

    def test_full_iteration_isolates_bad_rule(self):
        """The full-iteration fallback must skip a rule whose evaluation raises
        instead of propagating and dropping every remaining rule."""
        good_db = AlertRule.objects.create(
            name="Good Rule", rule_type="icao", operator="eq", value="ABC123", enabled=True
        )
        good = CompiledRule.from_db_rule(good_db)
        # Conditions list contains a non-dict entry: cond.get() raises AttributeError
        bad = _make_compiled_rule(
            good_db.id + 1000,
            "Bad Rule",
            conditions={"logic": "AND", "groups": [{"logic": "AND", "conditions": ["not-a-dict"]}]},
        )
        service = AlertService()
        timer = MagicMock()

        with (
            patch.object(service, "_get_rules_from_db", return_value=[bad, good]),
            patch("skyspy.services.alerts.broadcast_alert_triggered"),
        ):
            triggered = service._check_alerts_full_iteration(
                [{"hex": "ABC123", "flight": "TEST2"}], timezone.now(), timer
            )

        assert [t["rule_name"] for t in triggered] == ["Good Rule"]


class TestAltitudeZeroRegression:
    """Regression: a legitimate 0 ft altitude must not be dropped by a falsy `or`."""

    def test_get_aircraft_value_alt_zero(self):
        service = AlertService()
        assert service._get_aircraft_value({"alt": 0}, "altitude") == 0

    def test_get_aircraft_value_alt_zero_with_null_baro(self):
        service = AlertService()
        assert service._get_aircraft_value({"alt": 0, "alt_baro": None}, "altitude") == 0

    def test_get_aircraft_value_falls_back_to_alt_baro(self):
        service = AlertService()
        assert service._get_aircraft_value({"alt": None, "alt_baro": 500}, "altitude") == 500

    def test_altitude_rule_matches_zero_altitude(self):
        service = AlertService()
        assert service._evaluate_simple_condition({"alt": 0}, "altitude", "lt", "100") is True


@pytest.mark.django_db
class TestPerChannelNotificationStatus:
    """Delivery is deferred to Celery (send_notification_task) so slow
    notification endpoints never stall the polling hot path; each channel
    must be enqueued individually (the task owns per-channel logging)."""

    def test_each_channel_enqueued_individually(self):
        config = NotificationConfig.get_config()
        config.enabled = True
        config.apprise_urls = "json://good.example.com;json://bad.example.com"
        config.save()

        alert_data = {"rule_name": "Test Alert", "message": "msg", "priority": "info", "icao": "ABC123"}

        with patch("skyspy.tasks.notifications.send_notification_task") as mock_task:
            AlertService()._send_notification(alert_data)

        urls = [c.kwargs["channel_url"] for c in mock_task.delay.call_args_list]
        assert urls == ["json://good.example.com", "json://bad.example.com"]
        # Body is rendered from the default "alert" NotificationTemplate (seeded
        # in migration 0004) and must be identical across every channel.
        bodies = {c.kwargs["body"] for c in mock_task.delay.call_args_list}
        assert len(bodies) == 1
        rendered_body = bodies.pop()
        assert "Test Alert" in rendered_body  # {rule_name} substituted
        for c in mock_task.delay.call_args_list:
            assert c.kwargs["event_type"] == "alert"


@pytest.mark.django_db
class TestPerChannelNotificationIsolation:
    """Regression: one channel's failure (e.g. a broker error enqueueing its
    delivery task) must not skip delivery to the remaining channels."""

    def test_enqueue_error_on_first_channel_does_not_skip_remaining(self):
        config = NotificationConfig.get_config()
        config.enabled = True
        config.apprise_urls = "json://one.example.com;json://two.example.com"
        config.save()

        alert_data = {"rule_name": "Test Alert", "message": "msg", "priority": "info", "icao": "ABC123"}

        with patch("skyspy.tasks.notifications.send_notification_task") as mock_task:
            mock_task.delay.side_effect = [RuntimeError("broker down"), None]
            AlertService()._send_notification(alert_data)

        # The second channel must still be enqueued even though the first raised.
        assert mock_task.delay.call_count == 2
        assert mock_task.delay.call_args_list[1].kwargs["channel_url"] == "json://two.example.com"


@pytest.mark.django_db
class TestCooldownClearedOnPersistFailure:
    """Regression: a DB failure while persisting a triggered alert must roll
    back the just-set cooldown, or the alert is silently suppressed (no
    history row, no broadcast, no notification) for the whole cooldown
    window."""

    def setup_method(self):
        cooldown_manager.clear_all()

    def teardown_method(self):
        cooldown_manager.clear_all()

    def test_persist_failure_clears_cooldown_so_next_cycle_can_retry(self):
        db_rule = AlertRule.objects.create(
            name="Persist Fail", rule_type="icao", operator="eq", value="ABC123", enabled=True
        )
        rule = create_compiled_rule(db_rule)
        aircraft = {"hex": "ABC123", "flight": "TEST1"}
        service = AlertService()

        with (
            patch("skyspy.services.alerts.broadcast_alert_triggered"),
            patch.object(AlertHistory.objects, "create", side_effect=DatabaseError("db down")),
            pytest.raises(DatabaseError),
        ):
            service._trigger_alert(rule, aircraft)

        assert AlertHistory.objects.count() == 0

        # The next evaluation cycle must be able to retry: the cooldown set
        # before the failed persist must have been cleared.
        with patch("skyspy.services.alerts.broadcast_alert_triggered"):
            alert = service._trigger_alert(rule, aircraft)

        assert alert is not None
        assert AlertHistory.objects.count() == 1

    def test_db_error_on_one_rule_does_not_abort_whole_cycle(self):
        """A transient DB fault while persisting one alert must skip only that
        rule; other rules in the same check_alerts() cycle must still fire.

        Regression: _trigger_alert re-raises DatabaseError (after clearing its
        cooldown), but the per-rule isolation except clauses did not list
        DatabaseError, so the whole cycle aborted and every not-yet-evaluated
        rule's alert was silently dropped."""
        AlertRule.objects.create(name="Bad", rule_type="icao", operator="eq", value="AAA111", enabled=True)
        AlertRule.objects.create(name="Good", rule_type="icao", operator="eq", value="BBB222", enabled=True)
        aircraft_list = [
            {"hex": "AAA111", "flight": "BAD1"},
            {"hex": "BBB222", "flight": "GOOD1"},
        ]
        service = AlertService()

        real_create = AlertHistory.objects.create

        def create_side_effect(*args, **kwargs):
            if kwargs.get("icao_hex") == "AAA111" or kwargs.get("icao") == "AAA111":
                raise DatabaseError("db down")
            return real_create(*args, **kwargs)

        with (
            patch("skyspy.services.alerts.broadcast_alert_triggered"),
            patch.object(AlertHistory.objects, "create", side_effect=create_side_effect),
        ):
            triggered = service.check_alerts(aircraft_list)

        # The good rule still fired despite the bad rule's DB error.
        assert any(a.get("icao") == "BBB222" or a.get("icao_hex") == "BBB222" for a in triggered)
        assert AlertHistory.objects.filter(icao_hex="BBB222").exists()


class TurbulenceRuleTests(TestCase):
    """Turbulence rule_type evaluation + cache overlay."""

    def setUp(self):
        self.service = AlertService()

    def test_turbulence_level_ranks(self):
        assert self.service._get_aircraft_value({"turbulence_level": "severe"}, "turbulence_level") == 3
        assert self.service._get_aircraft_value({"turbulence_level": "moderate"}, "turbulence_level") == 2
        # Absent -> None (rule then can't match, no false trigger).
        assert self.service._get_aircraft_value({}, "turbulence_level") is None

    def test_turbulence_level_ge_compare(self):
        # Aircraft at "severe" (rank 3) satisfies ">= moderate".
        assert self.service._evaluate_simple_condition(
            {"turbulence_level": "severe"}, "turbulence_level", "ge", "moderate"
        )
        # Aircraft at "light" (rank 1) does not.
        assert not self.service._evaluate_simple_condition(
            {"turbulence_level": "light"}, "turbulence_level", "ge", "moderate"
        )

    def test_turbulence_score_gt_compare(self):
        assert self.service._evaluate_simple_condition({"turbulence_score": 80}, "turbulence_score", "gt", "50")
        assert not self.service._evaluate_simple_condition({"turbulence_score": 30}, "turbulence_score", "gt", "50")

    def test_overlay_turbulence_stamps_from_cache(self):
        from django.core.cache import cache

        from skyspy.tasks.turbulence import CACHE_KEY_BY_HEX

        cache.set(CACHE_KEY_BY_HEX, {"ABC123": {"score": 72, "level": "severe"}})
        aircraft = [{"hex": "abc123"}, {"hex": "zzz999"}]
        self.service._overlay_turbulence(aircraft)
        assert aircraft[0]["turbulence_level"] == "severe"
        assert aircraft[0]["turbulence_score"] == 72
        # Un-flagged aircraft is left untouched.
        assert "turbulence_level" not in aircraft[1]
        cache.delete(CACHE_KEY_BY_HEX)


# =============================================================================
# Audit regression tests (pytest-style)
# =============================================================================


def _fake_db_rule(**overrides):
    """Minimal stand-in for an AlertRule row (no DB) for CompiledRule.from_db_rule."""
    from types import SimpleNamespace

    base = {
        "id": 1,
        "name": "r",
        "rule_type": None,
        "operator": "eq",
        "value": None,
        "conditions": None,
        "priority": "info",
        "cooldown_minutes": 5,
        "api_url": None,
        "owner_id": None,
        "visibility": "private",
        "is_system": False,
        "starts_at": None,
        "expires_at": None,
        "suppression_windows": [],
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _conditions(top_logic, *groups):
    return {"logic": top_logic, "groups": [{"logic": logic, "conditions": conds} for logic, conds in groups]}


_MIL = {"type": "military", "operator": "eq", "value": "true"}
_SQK = {"type": "squawk", "operator": "eq", "value": "7700"}
_DIST = {"type": "distance", "operator": "lt", "value": "5"}
_ALT = {"type": "altitude", "operator": "gt", "value": "30000"}


class TestRuleWithoutUsableCondition:
    """An empty / blank rule must never match (it used to match every aircraft)."""

    def test_rule_with_no_type_value_or_conditions_never_matches(self):
        service = AlertService()
        rule = service._create_temp_rule({"name": "empty"})
        assert service._check_rule(rule, {"hex": "ABC123", "flight": "UAL1"}) is False

    @pytest.mark.parametrize("value", [None, "", "   "])
    def test_rule_with_type_but_blank_value_never_matches(self, value):
        service = AlertService()
        rule = service._create_temp_rule({"name": "blank", "type": "military", "value": value})
        assert service._check_rule(rule, {"hex": "ABC123", "military": True}) is False

    @pytest.mark.parametrize("operator", ["contains", "startswith", "endswith", "eq", "regex"])
    def test_blank_valued_condition_never_matches(self, operator):
        service = AlertService()
        assert service._compare_values("UAL123", operator, "") is False
        assert service._compare_values("UAL123", operator, "  ") is False

    def test_blank_valued_complex_condition_never_matches(self):
        service = AlertService()
        conditions = _conditions("AND", ("AND", [{"type": "callsign", "operator": "contains", "value": ""}]))
        rule = service._create_temp_rule({"name": "blank-complex", "conditions": conditions})
        assert service._check_rule(rule, {"hex": "ABC123", "flight": "UAL123"}) is False

    def test_numeric_json_condition_value_does_not_raise(self):
        """A JSON number as a condition value used to raise AttributeError (.upper on int)."""
        service = AlertService()
        assert service._compare_values("A35000", "contains", 35000) is True
        assert service._compare_values(40000, "gt", 35000) is True

    def test_valid_rule_still_matches(self):
        service = AlertService()
        rule = service._create_temp_rule({"name": "ok", "type": "icao", "value": "ABC123"})
        assert service._check_rule(rule, {"hex": "ABC123"}) is True
        assert service._check_rule(rule, {"hex": "DEF456"}) is False


class TestOperatorAliases:
    """`ne` and `in` are accepted by the API and must actually evaluate."""

    def test_ne_is_alias_of_neq(self):
        service = AlertService()
        assert service._compare_values("DAL456", "ne", "UAL123") is True
        assert service._compare_values("ual123", "ne", "UAL123") is False

    def test_in_matches_comma_separated_list(self):
        service = AlertService()
        assert service._compare_values("7600", "in", "7500, 7600,7700") is True
        assert service._compare_values("1200", "in", "7500,7600,7700") is False
        assert service._compare_values("fire", "in", "GA,Fire") is True

    def test_in_with_numeric_aircraft_value(self):
        service = AlertService()
        assert service._compare_values(35000, "in", "30000,35000") is True


class TestNumericEquality:
    """eq/neq compare numerically for numeric aircraft values only."""

    def test_float_aircraft_value_equals_integer_rule_value(self):
        service = AlertService()
        assert service._compare_values(5.0, "eq", "5") is True
        assert service._compare_values(35000.0, "eq", "35000") is True
        assert service._compare_values(5.0, "neq", "5") is False
        assert service._compare_values(5.5, "eq", "5") is False

    def test_string_fields_never_compare_numerically(self):
        """Hex codes that parse as floats (0E1234 == 0.0) must stay distinct."""
        service = AlertService()
        assert service._compare_values("0E1234", "eq", "0E5678") is False
        assert service._compare_values("0421", "eq", "421") is False
        assert service._compare_values("7700", "eq", "7700") is True

    def test_bool_is_not_treated_as_number(self):
        service = AlertService()
        assert service._compare_values(True, "eq", "1") is False


class TestConditionHintsRespectOrLogic:
    """Pre-filter hints are hard requirements, so OR branches must not set them."""

    def test_or_between_groups_sets_no_military_hint(self):
        rule = CompiledRule.from_db_rule(_fake_db_rule(conditions=_conditions("OR", ("AND", [_MIL]), ("AND", [_SQK]))))
        assert rule.requires_military is False
        # The civilian 7700 must get past the pre-filter and match.
        civilian = {"hex": "ABC123", "squawk": "7700", "military": False}
        assert rule.can_match(civilian) is True
        assert AlertService()._check_rule(rule, civilian) is True

    def test_or_inside_group_sets_no_position_hint(self):
        rule = CompiledRule.from_db_rule(
            _fake_db_rule(
                conditions=_conditions(
                    "AND", ("OR", [_DIST, {"type": "callsign", "operator": "startswith", "value": "N"}])
                )
            )
        )
        assert rule.requires_position is False
        assert rule.can_match({"hex": "ABC123", "flight": "N123AB"}) is True

    def test_and_logic_still_sets_hints(self):
        rule = CompiledRule.from_db_rule(
            _fake_db_rule(conditions=_conditions("AND", ("AND", [_MIL, _ALT]), ("AND", [_DIST])))
        )
        assert rule.requires_military is True
        assert rule.requires_altitude is True
        assert rule.requires_position is True

    def test_hint_required_by_every_or_branch_is_kept(self):
        rule = CompiledRule.from_db_rule(
            _fake_db_rule(conditions=_conditions("OR", ("AND", [_MIL, _ALT]), ("AND", [_MIL, _SQK])))
        )
        assert rule.requires_military is True
        assert rule.requires_altitude is False

    def test_vertical_rate_does_not_require_ground_speed(self):
        simple = CompiledRule.from_db_rule(_fake_db_rule(rule_type="vertical_rate", operator="lt", value="-3000"))
        assert simple.requires_speed is False
        # Aircraft reporting a vertical rate but no ground speed must be evaluated.
        aircraft = {"hex": "ABC123", "vr": -4000}
        assert simple.can_match(aircraft) is True
        assert AlertService()._check_rule(simple, aircraft) is True

        complex_rule = CompiledRule.from_db_rule(
            _fake_db_rule(
                conditions=_conditions("AND", ("AND", [{"type": "vertical_rate", "operator": "lt", "value": "-3000"}]))
            )
        )
        assert complex_rule.requires_speed is False


class TestRuleCacheFreshness:
    """Cache must not stay stale forever, nor re-query when there are no rules."""

    @staticmethod
    def _cache_without_redis():
        from skyspy.services.alert_rule_cache import AlertRuleCache

        cache = AlertRuleCache()
        cache._redis = False
        cache._redis_retry_at = float("inf")
        return cache

    def test_max_age_forces_refresh_even_when_version_matches(self):
        import time

        cache = self._cache_without_redis()
        cache._loaded = True
        cache._local_version = "v1"
        cache._local_refreshed_at = time.time()
        assert cache._needs_refresh("v1") is False

        cache._local_refreshed_at = time.time() - (cache.MAX_AGE + 1)
        assert cache._needs_refresh("v1") is True
        assert cache._is_expired() is True

    def test_invalidate_marks_cache_unloaded(self):
        cache = self._cache_without_redis()
        cache._loaded = True
        cache.invalidate()
        assert cache._loaded is False
        assert cache._needs_refresh(cache._NO_VERSION_SENTINEL) is True

    @pytest.mark.django_db
    def test_zero_rules_does_not_requery_per_aircraft(self, django_assert_num_queries):
        AlertRule.objects.all().delete()
        cache = self._cache_without_redis()

        assert cache.get_rules_for_aircraft({"hex": "ABC123"}) == []
        assert cache._loaded is True
        with django_assert_num_queries(0):
            for i in range(5):
                assert cache.get_rules_for_aircraft({"hex": f"ABC{i:03d}"}) == []

    def test_redis_bootstrap_is_retried_after_backoff(self):
        import time

        from skyspy.services.alert_rule_cache import AlertRuleCache

        cache = AlertRuleCache()
        cache._redis = False
        cache._redis_retry_at = time.time() + 1000
        fake_module = MagicMock()
        with patch.dict("sys.modules", {"redis": fake_module}):
            assert cache.redis is None  # still backing off: no reconnect attempt
            fake_module.from_url.assert_not_called()

            cache._redis_retry_at = 0.0
            assert cache.redis is fake_module.from_url.return_value


class TestCooldownFallback:
    """In-memory (Redis-down) cooldown behaviour."""

    def test_long_cooldown_survives_cleanup(self):
        from skyspy.services.alert_cooldowns import LRUCooldownCache, _CooldownEntry

        cache = LRUCooldownCache()
        now = timezone.now()
        # 6h cooldown triggered 45 minutes ago: still active, must be kept.
        cache.set((1, "ABC123"), _CooldownEntry(now - timedelta(minutes=45), 6 * 3600))
        # 5-minute cooldown triggered 45 minutes ago: expired, may be purged.
        cache.set((2, "ABC123"), _CooldownEntry(now - timedelta(minutes=45), 300))

        cache._last_cleanup = 0.0
        cache.set((3, "ABC123"), _CooldownEntry(now, 300))  # triggers cleanup

        assert cache.get((1, "ABC123")) is not None
        assert cache.get((2, "ABC123")) is None
        assert cache.get((3, "ABC123")) is not None

    def test_zero_cooldown_is_clamped_for_redis(self):
        """SETEX rejects TTL 0; a 0 cooldown must not fall through to fire every cycle."""
        from skyspy.services.alert_cooldowns import DistributedCooldownManager

        manager = DistributedCooldownManager()
        manager._redis = MagicMock()
        script = MagicMock(return_value=[1, None])
        manager._lua_script = script

        can_trigger, _ = manager.check_and_set(7, "abc123", 0)

        assert can_trigger is True
        assert script.call_args.kwargs["args"][1] == 1

    def test_redis_bootstrap_is_retried_after_backoff(self):
        import time

        from skyspy.services.alert_cooldowns import DistributedCooldownManager

        manager = DistributedCooldownManager()
        manager._redis = False
        manager._redis_retry_at = time.time() + 1000
        fake_module = MagicMock()
        with patch.dict("sys.modules", {"redis": fake_module}):
            assert manager.redis is None
            fake_module.from_url.assert_not_called()

            manager._redis_retry_at = 0.0
            assert manager.redis is fake_module.from_url.return_value


class TestSuppressionWindows:
    """Overnight windows belong to the day they START on."""

    # 2026-12-05 is a Saturday, 2026-12-06 a Sunday.
    WINDOW = [{"day": "saturday", "start": "22:00", "end": "08:00"}]

    @staticmethod
    def _at(day, hour, minute=0):
        from datetime import datetime

        return datetime(2026, 12, day, hour, minute)

    def test_overnight_window_covers_next_morning(self):
        from skyspy.models.alerts import evaluate_suppression_windows

        assert evaluate_suppression_windows(self.WINDOW, now=self._at(5, 23)) is True  # Sat 23:00
        assert evaluate_suppression_windows(self.WINDOW, now=self._at(6, 2)) is True  # Sun 02:00

    def test_overnight_window_does_not_cover_same_day_morning(self):
        from skyspy.models.alerts import evaluate_suppression_windows

        assert evaluate_suppression_windows(self.WINDOW, now=self._at(5, 2)) is False  # Sat 02:00
        assert evaluate_suppression_windows(self.WINDOW, now=self._at(6, 23)) is False  # Sun 23:00
        assert evaluate_suppression_windows(self.WINDOW, now=self._at(5, 12)) is False  # Sat noon

    def test_overnight_window_without_day_applies_every_day(self):
        from skyspy.models.alerts import evaluate_suppression_windows

        window = [{"start": "22:00", "end": "08:00"}]
        assert evaluate_suppression_windows(window, now=self._at(7, 3)) is True
        assert evaluate_suppression_windows(window, now=self._at(7, 12)) is False

    def test_same_day_window(self):
        from skyspy.models.alerts import evaluate_suppression_windows

        window = [{"day": "saturday", "start": "09:00", "end": "17:00"}]
        assert evaluate_suppression_windows(window, now=self._at(5, 10)) is True
        assert evaluate_suppression_windows(window, now=self._at(6, 10)) is False

    def test_malformed_window_does_not_disable_the_others(self):
        from skyspy.models.alerts import evaluate_suppression_windows

        windows = [
            {"day": None, "start": None, "end": None},
            "garbage",
            {"day": None, "start": "09:00", "end": "17:00"},
        ]
        assert evaluate_suppression_windows(windows, now=self._at(5, 10)) is True


class TestAlertRuleSerializerValidation:
    """The API must reject rules the evaluator can never (or always) fire."""

    def test_create_rejects_rule_without_condition(self):
        from skyspy.serializers.alerts import AlertRuleCreateSerializer

        assert not AlertRuleCreateSerializer(data={"name": "empty"}).is_valid()
        assert not AlertRuleCreateSerializer(data={"name": "no value", "type": "military"}).is_valid()

    def test_create_accepts_simple_and_complex_rules(self):
        from skyspy.serializers.alerts import AlertRuleCreateSerializer

        assert AlertRuleCreateSerializer(data={"name": "ok", "type": "squawk", "value": "7700"}).is_valid()
        complex_data = {"name": "ok2", "conditions": _conditions("OR", ("AND", [_MIL]), ("AND", [_SQK]))}
        assert AlertRuleCreateSerializer(data=complex_data).is_valid()

    def test_zero_cooldown_rejected(self):
        from skyspy.serializers.alerts import AlertRuleCreateSerializer, AlertRuleUpdateSerializer

        data = {"name": "ok", "type": "squawk", "value": "7700", "cooldown_minutes": 0}
        serializer = AlertRuleCreateSerializer(data=data)
        assert not serializer.is_valid()
        assert "cooldown_minutes" in serializer.errors
        assert not AlertRuleUpdateSerializer(data={"cooldown_minutes": 0}, partial=True).is_valid()

    def test_update_cannot_strip_the_only_condition(self):
        from skyspy.serializers.alerts import AlertRuleUpdateSerializer

        instance = _fake_db_rule(rule_type="squawk", value="7700", conditions=None)
        assert not AlertRuleUpdateSerializer(instance, data={"value": None}, partial=True).is_valid()
        # Unrelated edits to a healthy rule stay valid.
        assert AlertRuleUpdateSerializer(instance, data={"enabled": False}, partial=True).is_valid()


@pytest.mark.django_db
class TestOwnerNotificationPreferences:
    """Rule-owner preferences (min priority, quiet hours) gate the rule's channels."""

    @staticmethod
    def _setup(**pref_kwargs):
        from types import SimpleNamespace

        from skyspy.models.notifications import NotificationChannel, UserNotificationPreference

        user = User.objects.create_user(username="pref_owner", password="x")
        channel = NotificationChannel.objects.create(
            name="Owner Discord", channel_type="discord", apprise_url="discord://id/token"
        )
        other = NotificationChannel.objects.create(
            name="No Pref", channel_type="discord", apprise_url="discord://id2/token2"
        )
        UserNotificationPreference.objects.create(user=user, channel=channel, **pref_kwargs)
        return SimpleNamespace(owner_id=user.id), channel, other

    def test_min_priority_mutes_lower_priority_alerts(self):
        rule, channel, other = self._setup(min_priority="critical")
        ids = [channel.id, other.id]

        assert AlertService._owner_muted_channel_ids(rule, ids, "info") == {channel.id}
        assert AlertService._owner_muted_channel_ids(rule, ids, "critical") == set()

    def test_quiet_hours_mute_non_critical_but_never_critical(self):
        from datetime import time as dtime

        # 00:00-23:59 == always inside quiet hours; critical overrides (model default).
        rule, channel, other = self._setup(quiet_hours_start=dtime(0, 0), quiet_hours_end=dtime(23, 59, 59))
        ids = [channel.id, other.id]

        assert AlertService._owner_muted_channel_ids(rule, ids, "warning") == {channel.id}
        assert AlertService._owner_muted_channel_ids(rule, ids, "critical") == set()

    def test_channel_without_preference_row_is_unaffected(self):
        rule, _channel, other = self._setup(min_priority="critical")

        assert AlertService._owner_muted_channel_ids(rule, [other.id], "info") == set()

    def test_rule_without_owner_is_unaffected(self):
        from types import SimpleNamespace

        _rule, channel, _other = self._setup(min_priority="critical")

        assert AlertService._owner_muted_channel_ids(SimpleNamespace(owner_id=None), [channel.id], "info") == set()

    def test_send_notification_skips_muted_owner_channel(self):
        rule_ns, channel, other = self._setup(min_priority="critical")
        NotificationConfig.objects.update_or_create(pk=1, defaults={"enabled": False, "apprise_urls": ""})
        db_rule = AlertRule.objects.create(
            name="Owner rule",
            rule_type="squawk",
            value="7700",
            owner_id=rule_ns.owner_id,
            use_global_notifications=False,
        )
        db_rule.notification_channels.set([channel, other])
        alert_data = {"rule_id": db_rule.id, "rule_name": db_rule.name, "priority": "info", "message": "m"}

        with patch("skyspy.tasks.notifications.send_notification_task") as mock_task:
            AlertService()._send_notification(alert_data, db_rule)

        urls = [call.kwargs["channel_url"] for call in mock_task.delay.call_args_list]
        assert urls == [other.apprise_url]
