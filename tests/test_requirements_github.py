"""Repository binding, REST paging, readback retries, and transport failures."""

from copy import deepcopy
import json
import os
import subprocess
import unittest
from unittest.mock import patch

from modern_requirements.cli import (
    FEATURE_LABEL,
    GhGitHub,
    LABELS,
    REPOSITORY,
    RequirementError,
    Requirements,
)
from tests.requirements_fixtures import FakeGitHub, requirement


class RequirementsGitHubTests(unittest.TestCase):
    def setUp(self):
        self.github = FakeGitHub()
        self.service = Requirements(self.github)

    def test_transport_fixes_repository_host_and_preserves_literal_payload(self):
        value = {"body": "$(secret) `command`\nNew line"}
        with (
            patch.dict(
                os.environ, {"GH_REPO": "other/repo", "GH_HOST": "other.example"}
            ),
            patch("modern_requirements.cli.subprocess.run") as run,
        ):
            run.return_value = subprocess.CompletedProcess([], 0, '{"number":1}', "")
            self.assertEqual(
                GhGitHub().request("POST", "/issues", value), {"number": 1}
            )
        args, kwargs = run.call_args
        self.assertIn(f"repos/{REPOSITORY}/issues", args[0])
        self.assertEqual(args[0][args[0].index("--hostname") + 1], "github.com")
        self.assertEqual(json.loads(kwargs["input"]), value)
        self.assertNotIn("GH_REPO", kwargs["env"])
        self.assertNotIn("GH_HOST", kwargs["env"])
        self.assertEqual(kwargs["env"]["GH_PROMPT_DISABLED"], "1")
        self.assertEqual(kwargs["encoding"], "utf-8")
        self.assertNotIn("shell", kwargs)

    def test_uncertain_creation_preserves_cause_without_repeating_the_write(self):
        self.github.fail = lambda method, route: method == "POST" and route == "/issues"
        with self.assertRaises(RequirementError) as caught:
            self.service.create(requirement(), decision="approved")
        self.assertEqual(caught.exception.code, "WRITE_OUTCOME_UNKNOWN")
        self.assertEqual(caught.exception.details["cause"]["code"], "GITHUB_ERROR")
        self.assertEqual(len(self.github.issues), 1)
        self.assertEqual(
            sum(
                method == "POST" and route == "/issues"
                for method, route, _ in self.github.calls
            ),
            1,
        )
        self.assertEqual(self.service.list()["items"][0]["number"], 1)

    def test_only_fixed_labels_are_provisioned_and_permission_is_required(self):
        self.github.permissions = {"push": False}
        with self.assertRaises(RequirementError) as caught:
            self.service.create(requirement(), decision="approved")
        self.assertEqual(caught.exception.code, "GITHUB_PERMISSION")
        self.assertEqual(set(self.github.labels), {FEATURE_LABEL})
        self.assertFalse(self.github.issues)
        self.github.permissions["push"] = True
        self.service.create(requirement(), decision="approved")
        self.assertEqual(set(self.github.labels), {*LABELS, FEATURE_LABEL})

    def test_creation_does_not_report_success_when_a_required_label_is_missing(self):
        original = self.github.request

        def request(method, path, payload=None):
            result = original(method, path, payload)
            if method == "POST" and path == "/issues":
                issue = self.github.issues[result["number"]]
                issue["labels"] = [
                    label for label in issue["labels"] if label["name"] != missing_label
                ]
            return result

        self.github.request = request
        with patch("modern_requirements.cli.time.sleep") as sleep:
            for number, missing_label in enumerate(
                ("decision:approved", FEATURE_LABEL), 1
            ):
                with (
                    self.subTest(missing_label=missing_label),
                    self.assertRaises(RequirementError) as caught,
                ):
                    self.service.create(requirement(), decision="approved")
                self.assertEqual(caught.exception.code, "WRITE_OUTCOME_UNKNOWN")
                self.assertEqual(caught.exception.details["number"], number)
                self.assertEqual(
                    caught.exception.details["cause"]["code"], "STATE_CONFLICT"
                )
                self.assertEqual(len(self.github.issues), number)
            self.assertEqual(sleep.call_count, 4)

    def test_ensure_labels_syncs_managed_descriptions_without_modifying_feature_label(
        self,
    ):
        original_feature = deepcopy(self.github.labels[FEATURE_LABEL])
        self.github.labels["status:deferred"] = {
            "name": "status:deferred",
            "color": "d4c5f9",
            "description": "Outdated description",
        }
        self.service.create(requirement(), decision="pending")
        self.assertEqual(self.github.labels[FEATURE_LABEL], original_feature)
        self.assertEqual(
            self.github.labels["status:deferred"]["description"],
            LABELS["status:deferred"][1],
        )

    def test_missing_feature_label_is_reported_before_any_remote_write(self):
        self.github.labels.clear()
        with self.assertRaises(RequirementError) as caught:
            self.service.create(requirement(), decision="approved")
        self.assertEqual(caught.exception.code, "GITHUB_CONFIGURATION")
        self.assertTrue(all(method == "GET" for method, _, _ in self.github.calls))

    def test_edit_and_transition_without_write_access_never_post_a_comment(self):
        created = self.service.create(requirement(), decision="approved")
        self.github.permissions["push"] = False
        self.github.calls.clear()
        with self.assertRaises(RequirementError) as caught:
            self.service.edit(created["number"], requirement())
        self.assertEqual(caught.exception.code, "GITHUB_PERMISSION")
        self.assertTrue(all(method == "GET" for method, _, _ in self.github.calls))

        self.github.calls.clear()
        with self.assertRaises(RequirementError) as caught:
            self.service.transition(
                created["number"],
                from_status="todo",
                to_status="cancelled",
                reason="No longer needed.",
            )
        self.assertEqual(caught.exception.code, "GITHUB_PERMISSION")
        self.assertTrue(all(method == "GET" for method, _, _ in self.github.calls))
        self.assertEqual(self.github.comments.get(created["number"], []), [])

    def test_post_write_transient_readback_errors_recover_without_repeating_writes(
        self,
    ):
        original = self.github.request
        failures = [
            RequirementError("NOT_FOUND", "Propagation lag", http_status=404),
            RequirementError("GITHUB_ERROR", "Temporary gateway error", http_status=502),
        ]

        def request(method, path, payload=None):
            if method == "GET" and path == "/issues/1" and failures:
                raise failures.pop(0)
            return original(method, path, payload)

        self.github.request = request
        with patch("modern_requirements.cli.time.sleep") as sleep:
            created = self.service.create(requirement(), decision="approved")
        self.assertEqual(created["number"], 1)
        self.assertEqual(created["status"], "todo")
        self.assertEqual(
            sum(
                method == "POST" and route == "/issues"
                for method, route, _ in self.github.calls
            ),
            1,
        )
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.5, 1.5])

    def test_nonretryable_readback_error_fails_immediately_with_cause(self):
        original = self.github.request

        def request(method, path, payload=None):
            if method == "GET" and path == "/issues/1":
                raise RequirementError("GITHUB_ERROR", "Forbidden", http_status=403)
            return original(method, path, payload)

        self.github.request = request
        with (
            patch("modern_requirements.cli.time.sleep") as sleep,
            self.assertRaises(RequirementError) as caught,
        ):
            self.service.create(requirement(), decision="approved")
        self.assertEqual(caught.exception.code, "WRITE_OUTCOME_UNKNOWN")
        self.assertEqual(caught.exception.details["cause"]["http_status"], 403)
        self.assertEqual(sleep.call_count, 0)

    def test_successful_write_returns_summary_with_issue_only_readback(self):
        created = self.service.create(requirement(), decision="approved")
        self.assertEqual(
            set(created),
            {
                "number",
                "url",
                "title",
                "status",
                "state",
                "state_reason",
                "decision",
                "labels",
            },
        )
        self.assertFalse(
            any("/comments" in path for _, path, _ in self.github.calls)
        )

    def test_decision_filter_returns_matched_pages_and_keeps_legacy_approved_visible(
        self,
    ):
        self.service.create(requirement(), decision="pending")
        self.service.create(requirement(), decision="approved")
        self.service.create(requirement(), decision="approved")
        self.github.issues[2]["labels"] = [
            label
            for label in self.github.issues[2]["labels"]
            if not label["name"].startswith("decision:")
        ]
        first = self.service.list(decision="approved", limit=1)
        self.assertEqual(
            [(item["number"], item["decision"]) for item in first["items"]],
            [(2, "approved")],
        )
        self.assertIsNotNone(first["cursor"])
        second = self.service.list(decision="approved", limit=1, cursor=first["cursor"])
        self.assertEqual(
            [(item["number"], item["decision"]) for item in second["items"]],
            [(3, "approved")],
        )
        self.assertIsNone(second["cursor"])

        self.github.calls.clear()
        pending = self.service.list(decision="pending")
        self.assertEqual([item["number"] for item in pending["items"]], [1])
        self.assertTrue(
            all("decision%3Apending" in path for _, path, _ in self.github.calls)
        )
        with self.assertRaises(RequirementError) as caught:
            self.service.list(decision="pending", limit=1, cursor=first["cursor"])
        self.assertEqual(caught.exception.code, "INVALID_CURSOR")

    def test_list_pushes_filters_and_merges_open_and_pr_closed_doing_in_order(self):
        for idx in range(1, 5):
            self.service.create(
                {**requirement(), "title": f"Requirement {idx}"},
                decision="approved",
            )
        self.service.transition(2, from_status="todo", to_status="doing")
        self.github.issues[2].update(state="closed", state_reason="completed")
        self.service.transition(
            3, from_status="todo", to_status="deferred", reason="Defer for later."
        )
        self.service.transition(
            4, from_status="todo", to_status="cancelled", reason="Out of scope."
        )

        self.github.calls.clear()
        page1 = self.service.list(limit=1)
        self.assertEqual([item["number"] for item in page1["items"]], [1])
        self.assertIsNotNone(page1["cursor"])
        page2 = self.service.list(limit=1, cursor=page1["cursor"])
        self.assertEqual([item["number"] for item in page2["items"]], [2])
        self.assertEqual(page2["items"][0]["status"], "doing")
        self.assertEqual(page2["items"][0]["state"], "closed")
        self.assertIsNone(page2["cursor"])

        # Active queries should only fetch open issues and closed doing issues, never state=all.
        list_paths = [path for method, path, _ in self.github.calls if method == "GET"]
        self.assertTrue(any("state=open" in path for path in list_paths))
        self.assertTrue(
            any("state=closed" in path and "status%3Adoing" in path for path in list_paths)
        )
        self.assertFalse(any("state=all" in path for path in list_paths))

    def test_bounded_list_filters_membership_search_and_cursor(self):
        self.service.create(requirement(), decision="approved")
        self.service.create(
            {**requirement(), "title": "Another requirement"},
            decision="approved",
        )
        ordinary = deepcopy(self.github.issues[1])
        ordinary.update(
            number=3, title="Ordinary Issue", labels=[{"name": "status:todo"}]
        )
        self.github.issues[3] = ordinary
        first = self.service.list(query="Another", limit=1)
        self.assertEqual([item["number"] for item in first["items"]], [2])
        self.assertIsNone(first["cursor"])
        with self.assertRaises(RequirementError):
            self.service.list(query="Changed", limit=1, cursor="invalid")
        self.assertEqual(
            [item["number"] for item in self.service.list()["items"]], [1, 2]
        )
        with self.assertRaises(RequirementError) as caught:
            self.service.get(3)
        self.assertEqual(caught.exception.code, "NOT_A_REQUIREMENT")
        self.github.issues[1]["pull_request"] = {}
        with self.assertRaises(RequirementError) as caught:
            self.service.get(1)
        self.assertEqual(caught.exception.code, "NOT_A_REQUIREMENT")
        self.assertEqual(len(self.service.list()["items"]), 1)

    def test_get_omits_duplicate_body_and_paginates_comments_cleanly(self):
        self.service.create(requirement(), decision="approved")
        for idx in range(1, 12):
            self.github.request(
                "POST", "/issues/1/comments", {"body": f"Comment {idx}"}
            )
        # Valid initial page returns parsed requirement without duplicate raw body; default limit is 10.
        initial = self.service.get(1)
        self.assertEqual(initial["requirement"], requirement())
        self.assertNotIn("body", initial)
        self.assertEqual(len(initial["comments"]), 10)
        self.assertEqual(initial["comments"][0]["author"], "agent")
        self.assertIsNotNone(initial["comment_cursor"])

        # Continuation page omits requirement and body.
        second = self.service.get(1, comment_cursor=initial["comment_cursor"])
        self.assertNotIn("requirement", second)
        self.assertNotIn("body", second)
        self.assertEqual([c["body"] for c in second["comments"]], ["Comment 11"])
        self.assertIsNone(second["comment_cursor"])

        # Mismatched cursor fails with INVALID_CURSOR.
        with self.assertRaises(RequirementError) as caught:
            self.service.get(
                1, comment_limit=5, comment_cursor=initial["comment_cursor"]
            )
        self.assertEqual(caught.exception.code, "INVALID_CURSOR")

        # Malformed body preserves raw body and format_error on initial page.
        self.github.issues[1]["body"] += "\nManual text must survive\n"
        malformed = self.service.get(1, comment_limit=1)
        self.assertEqual(malformed["body"], self.github.issues[1]["body"])
        self.assertIsNone(malformed["requirement"])
        self.assertEqual(malformed["format_error"]["code"], "INVALID_FORMAT")

    def test_status_mismatch_is_explicit(self):
        self.service.create(requirement(), decision="approved")
        # Auto-close permits doing/completed only, not unclaimed or cancelled work.
        for status, reason in (
            ("todo", None),
            ("todo", "completed"),
            ("doing", "not_planned"),
        ):
            with self.subTest(status=status, reason=reason):
                issue = self.github.issues[1]
                issue.update(state="closed", state_reason=reason)
                issue["labels"] = [
                    label
                    for label in issue["labels"]
                    if not label["name"].startswith("status:")
                ]
                issue["labels"].append({"name": f"status:{status}"})
                with self.assertRaises(RequirementError) as caught:
                    self.service.get(1)
                self.assertEqual(caught.exception.code, "STATE_CONFLICT")
                item = self.service.list(status=status)["items"][0]
                self.assertEqual(item["status_error"]["code"], "STATE_CONFLICT")
