"""Tests for datapi.handoff — the datapi -> SelfHeal remediation spec."""

import json
import unittest

from datapi.diff import ChangeType, FieldChange, SchemaDiff, Severity
from datapi.handoff import build_remediation_handoff


def _diff(changes, breaking=True):
    return SchemaDiff(
        old_resource="widgets",
        new_resource="widgets",
        changes=changes,
        has_breaking_changes=breaking,
    )


def _change(field="note", ctype=ChangeType.FIELD_REMOVED, sev=Severity.BREAKING):
    return FieldChange(
        field_name=field,
        change_type=ctype,
        severity=sev,
        description=f"{field} changed",
        old_value="str",
        new_value=None,
    )


class TestBuildRemediationHandoff(unittest.TestCase):
    def test_breaking_diff_produces_full_spec(self):
        diff = _diff([_change()])
        spec = build_remediation_handoff(
            diff,
            contract_name="acme/widgets",
            repo="acme/widgets-api",
            head_sha="abc123",
            affected_files=["app/client.py", "web/hooks.ts"],
            patch_count=2,
            pull_request={"number": 7, "url": "https://example/pr/7"},
        )
        self.assertEqual(spec["spec_version"], "1.0")
        self.assertEqual(spec["kind"], "schema-drift-remediation")
        self.assertEqual(spec["contract"]["name"], "acme/widgets")
        self.assertEqual(spec["contract"]["repo"], "acme/widgets-api")
        self.assertEqual(spec["contract"]["head_sha"], "abc123")
        self.assertEqual(spec["contract"]["resource"], "widgets")

        self.assertTrue(spec["summary"]["has_breaking_changes"])
        self.assertEqual(spec["summary"]["breaking"], 1)
        self.assertEqual(spec["summary"]["total_changes"], 1)
        self.assertEqual(spec["summary"]["change_types"], {"FIELD_REMOVED": 1})

        change = spec["changes"][0]
        self.assertEqual(change["field"], "note")
        self.assertEqual(change["change_type"], "FIELD_REMOVED")
        self.assertEqual(change["severity"], "BREAKING")
        self.assertEqual(change["old_value"], "str")
        self.assertNotIn("new_value", change)  # None values omitted

        self.assertEqual(spec["consumers"]["affected_files"], ["app/client.py", "web/hooks.ts"])
        self.assertEqual(spec["consumers"]["patch_count"], 2)
        self.assertEqual(spec["remediation"]["pull_request"]["number"], 7)
        self.assertIn("triage-breaking-changes", spec["remediation"]["recommended_actions"])

        # Product boundary is explicit in the spec.
        self.assertEqual(spec["boundary"]["detected_by"], "datapi")
        self.assertIn("runtime-remediation", spec["boundary"]["delegates"])
        self.assertNotIn("runtime-remediation", spec["boundary"]["owns"])

    def test_non_breaking_diff_recommends_monitoring(self):
        diff = _diff(
            [_change("extra", ChangeType.FIELD_ADDED, Severity.NON_BREAKING)],
            breaking=False,
        )
        spec = build_remediation_handoff(diff)
        self.assertFalse(spec["summary"]["has_breaking_changes"])
        self.assertEqual(spec["remediation"]["recommended_actions"], ["monitor", "no-remediation-required"])

    def test_empty_diff_is_noop(self):
        spec = build_remediation_handoff(_diff([], breaking=False))
        self.assertEqual(spec["changes"], [])
        self.assertEqual(spec["summary"]["total_changes"], 0)
        self.assertEqual(spec["remediation"]["recommended_actions"], ["no-op"])
        self.assertIsNone(spec["contract"]["name"])

    def test_enum_change_types_serialized_as_strings(self):
        diff = _diff([_change("price", ChangeType.TYPE_CHANGED)])
        spec = build_remediation_handoff(diff)
        self.assertEqual(spec["changes"][0]["change_type"], "TYPE_CHANGED")
        self.assertEqual(spec["changes"][0]["severity"], "BREAKING")

    def test_output_is_json_serializable(self):
        spec = build_remediation_handoff(
            _diff([_change()]), affected_files=["a.py"], patch_count=1
        )
        json.dumps(spec)  # must not raise


if __name__ == "__main__":
    unittest.main()
