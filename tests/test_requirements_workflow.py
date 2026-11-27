"""Issue-only lifecycle, PR verification, deferred status, and approval workflows."""

from copy import deepcopy
import unittest
from unittest.mock import patch

from modern_requirements.cli import LABELS, RequirementError, Requirements
from tests.requirements_fixtures import FakeGitHub, requirement


class RequirementWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.github = FakeGitHub()
        self.service = Requirements(self.github)
        self.detail = self.service.create(requirement(), decision="approved")

    def transition(self, source, target, **kwargs):
        return self.service.transition(
            1,
            from_status=source,
            to_status=target,
            **kwargs,
        )

    def edit(self, value, **kwargs):
        return self.service.edit(1, value, **kwargs)

    def test_doing_means_claimed_without_comments_and_block_release_preserve_labels(self):
        self.github.issues[1]["labels"].append({"name": "documentation"})
        claimed = self.transition("todo", "doing")
        self.assertEqual(claimed["status"], "doing")
        self.assertNotIn("audit_url", claimed)
        self.assertEqual(self.github.comments.get(1, []), [])

        with self.assertRaises(RequirementError) as caught:
            self.transition("todo", "doing")
        self.assertEqual(caught.exception.code, "ALREADY_CLAIMED")

        blocked = self.transition(
            "doing",
            "blocked",
            reason="Schema unavailable. Restore the reference, then compare columns.",
        )
        self.assertTrue(blocked["audit_url"])
        self.assertIn("## 需求状态更新", self.github.comments[1][0]["body"])
        self.assertIn("状态流转：doing → blocked", self.github.comments[1][0]["body"])

        resumed = self.transition("blocked", "doing")
        self.assertEqual(resumed["status"], "doing")
        self.assertNotIn("audit_url", resumed)
        self.assertEqual(len(self.github.comments[1]), 1)

        released = self.transition(
            "doing",
            "todo",
            reason="Draft is attached. Another agent can complete the comparison.",
        )
        self.assertEqual(released["status"], "todo")
        self.assertIn({"name": "documentation"}, self.github.issues[1]["labels"])
        self.assertNotIn("<!--", self.github.issues[1]["body"])
        self.assertEqual(len(self.github.comments[1]), 2)

    def test_defer_and_restore_preserve_decision_content_and_other_labels(self):
        self.github.labels.pop("status:deferred", None)
        self.github.issues[1]["labels"].append({"name": "documentation"})
        deferred = self.transition(
            "todo", "deferred", reason="Lower priority until next release."
        )
        self.assertEqual((deferred["status"], deferred["state"]), ("deferred", "open"))
        self.assertIn("status:deferred", self.github.labels)
        self.assertIn("documentation", deferred["labels"])
        self.assertEqual(self.service.list()["items"], [])
        self.assertEqual(
            [item["number"] for item in self.service.list(status="deferred")["items"]],
            [1],
        )

        # Deferred work must be restored to todo before claiming.
        with self.assertRaises(RequirementError) as caught:
            self.transition("deferred", "doing", reason="Try to claim directly.")
        self.assertEqual(caught.exception.code, "STATE_CONFLICT")
        with self.assertRaises(RequirementError) as caught:
            self.transition("todo", "doing")
        self.assertEqual(caught.exception.code, "STATE_CONFLICT")

        restored = self.transition(
            "deferred", "todo", reason="Ready to schedule in the current sprint."
        )
        self.assertEqual(
            (restored["status"], restored["decision"], restored["state"]),
            ("todo", "approved", "open"),
        )
        self.assertIn("documentation", restored["labels"])
        self.assertEqual(self.service.get(1)["requirement"], requirement())

    def test_github_closed_issue_stays_active_until_done_without_reopening(self):
        """A closing PR must not hide unfinished bookkeeping or block completion."""
        self.transition("todo", "doing")
        self.github.issues[1].update(state="closed", state_reason="completed")
        self.github.calls.clear()
        detail = self.service.get(1)
        self.assertEqual(
            (detail["status"], detail["state"], detail["state_reason"]),
            ("doing", "closed", "completed"),
        )
        active = self.service.list()["items"][0]
        self.assertEqual(
            (active["status"], active["state"], active["state_reason"]),
            ("doing", "closed", "completed"),
        )
        self.assertEqual(self.service.list(status="done")["items"], [])
        self.github.pulls[10] = {
            "merged": True,
            "merged_at": "2026-11-16T00:00:00Z",
            "base": {"ref": "main", "repo": {"full_name": "web-infra-dev/modern.js"}},
        }
        result = self.transition(
            "doing",
            "done",
            reason="Merged PR #10 and verified all acceptance conditions.",
            pull_requests=[10],
        )
        self.assertEqual(
            (result["status"], result["state"], result["state_reason"]),
            ("done", "closed", "completed"),
        )
        self.assertIn("status:done", result["labels"])
        self.assertEqual(self.service.list()["items"], [])
        comment_body = self.github.comments[1][-1]["body"]
        self.assertIn("## 需求完成报告", comment_body)
        self.assertIn("状态流转：doing → done", comment_body)
        self.assertIn("关联 PR：#10", comment_body)
        # Preserve GitHub's closure throughout reconciliation, not reopen/reclose.
        updates = [
            body
            for method, path, body in self.github.calls
            if method == "PATCH" and path == "/issues/1"
        ]
        self.assertTrue(updates)
        self.assertTrue(all(body["state"] == "closed" for body in updates))

    def test_completion_validates_every_pull_before_recording_delivery(self):
        self.transition("todo", "doing")
        self.github.issues[1].update(state="closed", state_reason="completed")
        self.github.pulls[10] = {
            "merged": True,
            "merged_at": "2026-11-16T00:00:00Z",
            "base": {"ref": "main", "repo": {"full_name": "web-infra-dev/modern.js"}},
        }
        for pull_id, bad_pull in (
            (
                11,
                {
                    "merged": False,
                    "merged_at": None,
                    "base": {
                        "ref": "main",
                        "repo": {"full_name": "web-infra-dev/modern.js"},
                    },
                },
            ),
            (
                12,
                {
                    "merged": True,
                    "merged_at": "2026-11-16T00:00:00Z",
                    "base": {
                        "ref": "develop",
                        "repo": {"full_name": "web-infra-dev/modern.js"},
                    },
                },
            ),
            (
                13,
                {
                    "merged": True,
                    "merged_at": "2026-11-16T00:00:00Z",
                    "base": {
                        "ref": "main",
                        "repo": {"full_name": "other/modern.js"},
                    },
                },
            ),
        ):
            self.github.pulls[pull_id] = bad_pull
            with self.subTest(pull_id=pull_id):
                comments_before = deepcopy(self.github.comments.get(1, []))
                with self.assertRaises(RequirementError) as caught:
                    self.transition(
                        "doing",
                        "done",
                        reason="Attempt finish with invalid PR.",
                        pull_requests=[10, pull_id],
                    )
                self.assertEqual(caught.exception.code, "INVALID_INPUT")
                self.assertEqual(self.github.comments.get(1, []), comments_before)
                self.assertEqual(self.service.get(1)["status"], "doing")
                self.assertEqual(self.github.issues[1]["state"], "closed")

        # Require exactly one of pull_requests or no_pr for done, and reject them elsewhere.
        for kwargs, code in (
            ({"reason": "Missing pr mode."}, "USAGE_ERROR"),
            ({"reason": "Both modes.", "pull_requests": [10], "no_pr": True}, "USAGE_ERROR"),
            ({"reason": "Non-positive PR.", "pull_requests": [0]}, "INVALID_INPUT"),
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(RequirementError) as caught:
                self.transition("doing", "done", **kwargs)
            self.assertEqual(caught.exception.code, code)

        with self.assertRaises(RequirementError) as caught:
            self.transition(
                "doing", "todo", reason="Release.", no_pr=True
            )
        self.assertEqual(caught.exception.code, "USAGE_ERROR")

    def test_failed_bookkeeping_after_github_closure_is_not_reported_as_done(self):
        """Saving a completion comment must not disguise a failed progress update."""
        self.transition("todo", "doing")
        self.github.issues[1].update(state="closed", state_reason="completed")
        original = self.github.request

        def request(method, path, payload=None):
            if method == "PATCH":
                raise RequirementError("GITHUB_ERROR", "Forbidden", http_status=403)
            return original(method, path, payload)

        self.github.request = request
        with self.assertRaises(RequirementError) as caught:
            self.transition(
                "doing",
                "done",
                reason="Verified all acceptance conditions.",
                no_pr=True,
            )
        self.assertEqual(caught.exception.code, "WRITE_FAILED")
        self.assertTrue(caught.exception.details["audit_url"])
        self.assertEqual(self.service.get(1)["status"], "doing")
        self.assertEqual(self.service.list()["items"][0]["state"], "closed")

    def test_cancel_and_restore_require_reason_and_preserve_content(self):
        with self.assertRaises(RequirementError) as caught:
            self.transition("todo", "cancelled")
        self.assertEqual(caught.exception.code, "USAGE_ERROR")
        self.transition(
            "todo", "cancelled", reason="User confirmed this requirement is obsolete."
        )
        self.assertEqual(self.github.issues[1]["state_reason"], "not_planned")
        with self.assertRaises(RequirementError) as caught:
            self.transition("cancelled", "todo")
        self.assertEqual(caught.exception.code, "USAGE_ERROR")
        restored = self.transition(
            "cancelled", "todo", reason="User asked to restore this requirement."
        )
        self.assertEqual(restored["status"], "todo")
        self.assertEqual(self.service.get(1)["requirement"], requirement())
        self.assertEqual(len(self.github.comments[1]), 2)

    def test_timeout_after_state_write_confirms_readback_without_replay(self):
        self.github.fail = lambda method, path: method == "PATCH"
        self.assertEqual(self.transition("todo", "doing")["status"], "doing")
        with self.assertRaises(RequirementError) as caught:
            self.transition("todo", "doing")
        self.assertEqual(caught.exception.code, "ALREADY_CLAIMED")
        self.assertEqual(self.github.comments.get(1, []), [])

    def test_saved_comment_does_not_mean_state_changed(self):
        original = self.github.request

        def request(method, path, payload=None):
            if method == "PATCH":
                raise RequirementError("GITHUB_ERROR", "Forbidden", http_status=403)
            return original(method, path, payload)

        self.github.request = request
        with self.assertRaises(RequirementError) as caught:
            self.transition("todo", "cancelled", reason="Cancel requirement.")
        self.assertEqual(caught.exception.code, "WRITE_FAILED")
        self.assertTrue(caught.exception.details["audit_url"])
        self.assertEqual(self.service.get(1)["status"], "todo")

    def test_mutations_reject_non_pool_issues(self):
        self.github.issues[1]["labels"] = [{"name": "status:todo"}]
        before = deepcopy(self.github.issues)
        for operation in (
            lambda: self.transition("todo", "doing"),
            lambda: self.edit(requirement()),
        ):
            with self.assertRaises(RequirementError) as caught:
                operation()
            self.assertEqual(caught.exception.code, "NOT_A_REQUIREMENT")
        self.assertEqual(self.github.issues, before)

    def test_done_edits_reopen_only_for_substantive_changes(self):
        self.transition("todo", "doing")
        self.transition(
            "doing", "done", reason="All acceptance conditions passed.", no_pr=True
        )
        self.github.issues[1]["labels"].append({"name": "documentation"})
        revised = {
            **requirement(),
            "title": "Corrected title",
            "source": "Corrected source",
        }
        self.assertEqual(self.edit(revised, reason="Fix typo.")["status"], "done")
        revised["expected_outcome"] += " Include optional columns."
        self.assertEqual(self.edit(revised)["status"], "todo")
        self.assertIn({"name": "documentation"}, self.github.issues[1]["labels"])
        self.transition("todo", "cancelled", reason="Cancel this work.")
        revised["problem"] = "The input reference is missing."
        self.assertEqual(self.edit(revised)["status"], "cancelled")

    def test_legacy_requirement_preserves_existing_labels_across_edits_and_claims(self):
        self.github.issues[1]["labels"] = [
            {"name": "requirement"},
            {"name": "status:todo"},
            {"name": "registration:human"},
        ]
        expected_labels = {"requirement", "status:todo", "registration:human"}
        self.assertEqual(set(self.service.get(1)["labels"]), expected_labels)
        self.assertEqual(self.service.get(1)["decision"], "approved")
        self.assertEqual(
            set(self.service.list()["items"][0]["labels"]), expected_labels
        )
        edited = self.edit({**requirement(), "title": "Clarified legacy requirement"})
        self.assertEqual(set(edited["labels"]), expected_labels)
        claimed = self.transition("todo", "doing")
        self.assertEqual(
            set(claimed["labels"]),
            {"requirement", "status:doing", "registration:human"},
        )

    def test_manual_amendment_is_readable_and_never_discarded(self):
        self.github.issues[1]["body"] += "\nManual note\n"
        original = self.github.issues[1]["body"]
        self.assertEqual(self.service.get(1)["body"], original)
        with self.assertRaises(RequirementError) as caught:
            self.edit(requirement())
        self.assertEqual(caught.exception.code, "INVALID_FORMAT")
        self.assertEqual(self.github.issues[1]["body"], original)

    def test_observed_change_during_comment_write_is_not_overwritten(self):
        original = self.github.request

        def request(method, path, payload=None):
            result = original(method, path, payload)
            if method == "POST" and path.endswith("/comments"):
                self.github.issues[1]["title"] = "Changed while writing the comment"
            return result

        self.github.request = request
        with self.assertRaises(RequirementError) as caught:
            self.transition("todo", "cancelled", reason="Cancel requirement.")
        self.assertEqual(caught.exception.code, "CONTENT_CONFLICT")
        self.assertTrue(caught.exception.details["audit_url"])
        self.assertEqual(self.service.get(1)["status"], "todo")


class PendingIdeaWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.github = FakeGitHub()
        self.service = Requirements(self.github)
        self.idea = requirement()
        self.idea.pop("acceptance")
        self.service.create(self.idea, decision="pending")

    def claim(self):
        return self.service.transition(1, from_status="todo", to_status="doing")

    def approve(self, value=...):
        return self.service.edit(1, value, approve=True)

    def test_adding_acceptance_does_not_approve_an_idea_or_make_it_claimable(self):
        for value in (self.idea, requirement()):
            with self.subTest(acceptance=value.get("acceptance")):
                edited = self.service.edit(1, value)
                self.assertEqual(
                    (edited["decision"], edited["status"]), ("pending", "todo")
                )
                before = deepcopy((self.github.issues, self.github.comments))
                with self.assertRaises(RequirementError) as caught:
                    self.claim()
                self.assertEqual(caught.exception.code, "STATE_CONFLICT")
                self.assertEqual((self.github.issues, self.github.comments), before)

    def test_pending_idea_can_be_deferred_and_restored(self):
        deferred = self.service.transition(
            1, from_status="todo", to_status="deferred", reason="Revisit later."
        )
        self.assertEqual(
            (deferred["decision"], deferred["status"], deferred["state"]),
            ("pending", "deferred", "open"),
        )
        with self.assertRaises(RequirementError) as caught:
            self.approve(requirement())
        self.assertEqual(caught.exception.code, "STATE_CONFLICT")
        restored = self.service.transition(
            1, from_status="deferred", to_status="todo", reason="Revisit now."
        )
        self.assertEqual(
            (restored["decision"], restored["status"]), ("pending", "todo")
        )

    def test_approval_requires_acceptance_and_preserves_the_issue_through_completion(
        self,
    ):
        before = deepcopy((self.github.issues, self.github.comments))
        for value in (self.idea, {**self.idea, "acceptance": []}):
            with (
                self.subTest(value=value),
                self.assertRaises(RequirementError) as caught,
            ):
                self.approve(value)
            self.assertEqual(caught.exception.code, "INVALID_REQUIREMENT")
            self.assertEqual((self.github.issues, self.github.comments), before)
        self.github.issues[1]["labels"].append({"name": "discussion"})
        approved = self.approve(requirement())
        self.assertEqual(
            (approved["number"], approved["decision"], approved["status"]),
            (1, "approved", "todo"),
        )
        self.assertEqual(
            set(approved["labels"]),
            {
                "✨ feature request",
                "requirement",
                "status:todo",
                "decision:approved",
                "discussion",
            },
        )
        self.assertNotIn("audit_url", approved)
        self.assertEqual(self.service.get(1)["requirement"], requirement())
        self.assertEqual(self.github.comments.get(1, []), [])
        self.assertEqual(self.claim()["status"], "doing")
        finished = self.service.transition(
            1,
            from_status="doing",
            to_status="done",
            reason="All acceptance conditions passed.",
            no_pr=True,
        )
        self.assertEqual(
            (finished["decision"], finished["status"]), ("approved", "done")
        )
        self.assertEqual(len(self.github.issues), 1)

    def test_approval_only_rejects_invalid_saved_content_and_states_without_writes(
        self,
    ):
        for scenario, code in (
            ("missing_acceptance", "INVALID_REQUIREMENT"),
            ("manual_body", "INVALID_FORMAT"),
            ("cancelled", "STATE_CONFLICT"),
            ("deferred", "STATE_CONFLICT"),
            ("already_approved", "STATE_CONFLICT"),
            ("conflicting_decisions", "STATE_CONFLICT"),
            ("pending_doing", "STATE_CONFLICT"),
        ):
            with self.subTest(scenario=scenario):
                github = FakeGitHub()
                service = Requirements(github)
                service.create(
                    self.idea if scenario == "missing_acceptance" else requirement(),
                    decision="pending",
                )
                issue = github.issues[1]
                if scenario == "manual_body":
                    issue["body"] += "\nManual note\n"
                elif scenario == "cancelled":
                    issue.update(state="closed", state_reason="not_planned")
                    issue["labels"] = [
                        {"name": "requirement"},
                        {"name": "decision:pending"},
                        {"name": "status:cancelled"},
                    ]
                elif scenario == "deferred":
                    issue["labels"] = [
                        {"name": "requirement"},
                        {"name": "decision:pending"},
                        {"name": "status:deferred"},
                    ]
                elif scenario == "already_approved":
                    issue["labels"] = [
                        {"name": "requirement"},
                        {"name": "decision:approved"},
                        {"name": "status:todo"},
                    ]
                elif scenario == "conflicting_decisions":
                    issue["labels"].append({"name": "decision:approved"})
                elif scenario == "pending_doing":
                    issue["labels"] = [
                        {"name": "requirement"},
                        {"name": "decision:pending"},
                        {"name": "status:doing"},
                    ]
                before = deepcopy((github.issues, github.comments))
                github.calls.clear()
                with self.assertRaises(RequirementError) as caught:
                    service.edit(1, approve=True)
                self.assertEqual(caught.exception.code, code)
                self.assertEqual((github.issues, github.comments), before)
                self.assertFalse(any(method != "GET" for method, _, _ in github.calls))

    def test_approval_only_conflicts_and_uncertain_writes_require_confirmed_readback(
        self,
    ):
        with patch("modern_requirements.cli.time.sleep"):
            for scenario, expected in (
                ("forbidden", "WRITE_FAILED"),
                ("uncertain_unchanged", "WRITE_OUTCOME_UNKNOWN"),
                ("readback_unavailable", "WRITE_OUTCOME_UNKNOWN"),
                ("changed_before_update", "CONTENT_CONFLICT"),
                ("uncertain_applied", None),
            ):
                with self.subTest(scenario=scenario):
                    github = FakeGitHub()
                    service = Requirements(github)
                    service.create(requirement(), decision="pending")
                    github.calls.clear()
                    original = github.request
                    patch_attempted = False

                    def request(method, path, payload=None):
                        nonlocal patch_attempted
                        if method == "PATCH" and path == "/issues/1":
                            patch_attempted = True
                            if scenario in ("forbidden", "uncertain_unchanged"):
                                raise RequirementError(
                                    "GITHUB_ERROR",
                                    "Update failed",
                                    uncertain=scenario == "uncertain_unchanged",
                                )
                        if (
                            scenario == "readback_unavailable"
                            and patch_attempted
                            and method == "GET"
                        ):
                            raise RequirementError(
                                "GITHUB_ERROR", "Readback unavailable"
                            )
                        result = original(method, path, payload)
                        if scenario == "changed_before_update" and (method, path) == (
                            "GET",
                            "",
                        ):
                            github.issues[1]["body"] += "\nHuman changed the design\n"
                        if scenario == "uncertain_applied" and method == "PATCH":
                            raise RequirementError(
                                "GITHUB_ERROR",
                                "Disconnected after update",
                                uncertain=True,
                            )
                        return result

                    github.request = request
                    if expected is None:
                        result = service.edit(1, approve=True)
                        self.assertEqual(
                            (result["decision"], result["status"]), ("approved", "todo")
                        )
                        self.assertNotIn("audit_url", result)
                    else:
                        with self.assertRaises(RequirementError) as caught:
                            service.edit(1, approve=True)
                        self.assertEqual(caught.exception.code, expected)
                        self.assertNotIn("audit_url", caught.exception.details)
                        if expected == "WRITE_OUTCOME_UNKNOWN":
                            self.assertIn("cause", caught.exception.details)
                        if scenario != "readback_unavailable":
                            self.assertIn(
                                {"name": "decision:pending"},
                                github.issues[1]["labels"],
                            )
                    self.assertEqual(github.comments.get(1, []), [])
                    self.assertFalse(
                        any(method == "POST" for method, _, _ in github.calls)
                    )
                    if scenario == "changed_before_update":
                        self.assertFalse(patch_attempted)
                        self.assertTrue(
                            github.issues[1]["body"].endswith(
                                "Human changed the design\n"
                            )
                        )

    def test_cancelled_idea_must_be_restored_before_approval(self):
        self.service.transition(
            1,
            from_status="todo",
            to_status="cancelled",
            reason="The user discarded this idea.",
        )
        before = deepcopy((self.github.issues, self.github.comments))
        with self.assertRaises(RequirementError) as caught:
            self.approve(requirement())
        self.assertEqual(caught.exception.code, "STATE_CONFLICT")
        self.assertEqual((self.github.issues, self.github.comments), before)
        restored = self.service.transition(
            1,
            from_status="cancelled",
            to_status="todo",
            reason="The user wants to reconsider the idea.",
        )
        self.assertEqual(
            (restored["decision"], restored["status"]), ("pending", "todo")
        )
        self.assertEqual(self.service.get(1)["requirement"]["acceptance"], [])

    def test_failed_approval_keeps_issue_pending_and_comment_free(self):
        original = self.github.request

        def request(method, path, payload=None):
            if method == "PATCH" and path == "/issues/1":
                raise RequirementError("GITHUB_ERROR", "Forbidden", http_status=403)
            return original(method, path, payload)

        self.github.request = request
        with self.assertRaises(RequirementError) as caught:
            self.approve(requirement())
        self.assertEqual(caught.exception.code, "WRITE_FAILED")
        self.assertEqual(self.github.comments.get(1, []), [])
        self.assertNotIn("audit_url", caught.exception.details)
        self.assertEqual(self.service.get(1)["decision"], "pending")
        with self.assertRaises(RequirementError):
            self.claim()
        self.assertIn("status:deferred", LABELS)
