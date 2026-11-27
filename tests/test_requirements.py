"""Plain Issue content, decision, and status contracts."""

import unittest

from modern_requirements.cli import (
    RequirementError,
    issue_decision,
    issue_status,
    parse_body,
    render_body,
    validate_requirement,
)
from tests.requirements_fixtures import requirement


class RequirementContractTests(unittest.TestCase):
    def test_plain_markdown_roundtrip_keeps_multiline_and_headings(self):
        value = requirement()
        value["problem"] = (
            "First line\n\n## This is content\n`$(command)` 中文 source name"
        )
        body = render_body(value)
        self.assertEqual(parse_body(value["title"], body), value)
        self.assertNotIn("<!--", body)
        for suffix in (
            "\nManual note\n",
            "\n<!-- requirement-pool:v1 eyJzY2hlbWEiOjF9 -->\n",
        ):
            with self.subTest(suffix=suffix), self.assertRaises(RequirementError):
                parse_body(value["title"], body + suffix)

    def test_required_fields_and_no_extra_identifiers_or_questions(self):
        for change in (
            {"problem": ""},
            {"acceptance": []},
            {"questions": []},
            {"request_id": "extra"},
            {"acceptance": [{**requirement()["acceptance"][0], "id": "AC-1"}]},
        ):
            with self.subTest(change=change), self.assertRaises(RequirementError):
                validate_requirement({**requirement(), **change})

    def test_pending_ideas_roundtrip_without_acceptance_but_approved_work_requires_it(
        self,
    ):
        for source in (None, "Current conversation"):
            for acceptance in (None, []):
                with self.subTest(source=source, acceptance=acceptance):
                    value = requirement()
                    value.pop("source")
                    value.pop("acceptance")
                    if source is not None:
                        value["source"] = source
                    if acceptance is not None:
                        value["acceptance"] = acceptance
                    pending = validate_requirement(value, decision="pending")
                    self.assertEqual(pending, {**value, "acceptance": []})
                    self.assertEqual(
                        parse_body(
                            pending["title"], render_body(pending), decision="pending"
                        ),
                        pending,
                    )
                    with self.assertRaises(RequirementError):
                        validate_requirement(value, decision="approved")
                    with self.assertRaises(RequirementError):
                        parse_body(
                            pending["title"], render_body(pending), decision="approved"
                        )

    def test_pending_acceptance_when_supplied_must_still_be_well_formed(self):
        for change in (
            {"acceptance": None},
            {"acceptance": [{"criterion": "Incomplete criterion"}]},
            {"problem": ""},
        ):
            with self.subTest(change=change), self.assertRaises(RequirementError):
                validate_requirement({**requirement(), **change}, decision="pending")
        self.assertEqual(
            validate_requirement(requirement(), decision="pending"), requirement()
        )

    def test_decision_labels_do_not_guess_between_conflicting_or_unknown_values(self):
        self.assertEqual(issue_decision({"labels": []}), "approved")
        for names in (
            ["decision:pending", "decision:approved"],
            ["decision:unrecognized"],
        ):
            with (
                self.subTest(names=names),
                self.assertRaises(RequirementError) as caught,
            ):
                issue_decision({"labels": [{"name": name} for name in names]})
            self.assertEqual(caught.exception.code, "STATE_CONFLICT")

    def test_deferred_status_allows_open_pending_and_approved_but_rejects_closed(self):
        for decision in ("pending", "approved"):
            issue = {
                "state": "open",
                "state_reason": None,
                "labels": [
                    {"name": "requirement"},
                    {"name": f"decision:{decision}"},
                    {"name": "status:deferred"},
                ],
            }
            self.assertEqual(issue_status(issue), "deferred")
        closed_deferred = {
            "state": "closed",
            "state_reason": "completed",
            "labels": [
                {"name": "requirement"},
                {"name": "decision:approved"},
                {"name": "status:deferred"},
            ],
        }
        with self.assertRaises(RequirementError) as caught:
            issue_status(closed_deferred)
        self.assertEqual(caught.exception.code, "STATE_CONFLICT")
