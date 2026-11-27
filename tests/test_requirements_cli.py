"""Public JSON commands, plain Issue storage, and concise built-in help."""

from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO, TextIOWrapper
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from modern_requirements.cli import main, Requirements
from tests.requirements_fixtures import FakeGitHub, requirement


class RequirementsCliTests(unittest.TestCase):
    def setUp(self):
        self.github = FakeGitHub()
        self.service = Requirements(self.github)

    def cli(self, args, value=None):
        out, err = StringIO(), StringIO()
        input_bytes = json.dumps(value, ensure_ascii=False).encode("utf-8-sig")
        with (
            TextIOWrapper(BytesIO(input_bytes)) as stdin,
            patch("modern_requirements.cli.Requirements", return_value=self.service),
            patch("sys.stdin", stdin),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = main(args)
        return code, out.getvalue(), err.getvalue()

    def test_create_and_get_use_only_native_issue_identity(self):
        code, out, err = self.cli(
            ["create", "--input", "-", "--decision", "approved"],
            requirement(),
        )
        self.assertEqual((code, err), (0, ""))
        created = json.loads(out)
        self.assertEqual(created["number"], 1)
        self.assertNotIn("body", created)
        self.assertNotIn("requirement", created)
        self.assertFalse(
            {"request_id", "operation_id", "content_version", "metadata"}
            & created.keys()
        )
        expected_labels = {
            "✨ feature request",
            "requirement",
            "status:todo",
            "decision:approved",
        }
        self.assertEqual(set(created["labels"]), expected_labels)
        self.assertEqual(
            {label["name"] for label in self.github.issues[1]["labels"]},
            expected_labels,
        )
        self.assertNotIn("<!--", self.github.issues[1]["body"])

        code, out, err = self.cli(["get", "1"])
        self.assertEqual((code, err), (0, ""))
        fetched = json.loads(out)
        self.assertEqual(fetched["requirement"], requirement())
        self.assertNotIn("body", fetched)
        self.assertEqual(set(fetched["labels"]), expected_labels)

        code, out, err = self.cli(["list"])
        self.assertEqual((code, err), (0, ""))
        self.assertEqual([item["number"] for item in json.loads(out)["items"]], [1])

    def test_invalid_input_and_usage_never_write(self):
        for args, value in (
            (["create", "--input", "-", "--decision", "approved"], {}),
            (["create", "--input", "-"], requirement()),
            (["create", "--input", "-", "--decision", "unknown"], requirement()),
            (
                [
                    "create",
                    "--input",
                    "-",
                    "--registration-source",
                    "human",
                    "--decision",
                    "approved",
                ],
                requirement(),
            ),
            (["edit", "1", "--reason", "Revise."], None),
            (["edit", "1", "--approve", "--reason", "   "], None),
            (["get", "0"], None),
            (["create"], None),
            (["list", "--limit", "0"], None),
            (
                [
                    "transition",
                    "1",
                    "--from",
                    "doing",
                    "--to",
                    "done",
                    "--reason",
                    "Done.",
                ],
                None,
            ),
            (
                [
                    "transition",
                    "1",
                    "--from",
                    "doing",
                    "--to",
                    "done",
                    "--reason",
                    "Done.",
                    "--pr",
                    "10",
                    "--no-pr",
                ],
                None,
            ),
            (
                [
                    "transition",
                    "1",
                    "--from",
                    "todo",
                    "--to",
                    "cancelled",
                ],
                None,
            ),
        ):
            with self.subTest(args=args):
                code, out, err = self.cli(args, value)
                self.assertEqual((code, out), (2, ""))
                self.assertFalse(json.loads(err)["ok"])
        self.assertEqual(self.github.calls, [])

    def test_rejected_extra_identity_and_legacy_flags(self):
        for args in (
            [
                "create",
                "--input",
                "-",
                "--decision",
                "approved",
                "--request-id",
                "extra",
            ],
            ["edit", "1", "--input", "-", "--reason", "Revise.", "--if-version", "old"],
            [
                "transition",
                "1",
                "--from",
                "todo",
                "--to",
                "doing",
                "--session",
                "extra",
            ],
            [
                "transition",
                "1",
                "--from",
                "doing",
                "--to",
                "done",
                "--reason",
                "Done.",
                "--report",
                "report.json",
            ],
            [
                "transition",
                "1",
                "--from",
                "todo",
                "--to",
                "cancelled",
                "--reason",
                "Cancel.",
                "--confirmation",
                "confirmation.json",
            ],
        ):
            with self.subTest(args=args):
                code, out, err = self.cli(args, requirement())
                self.assertEqual((code, out), (2, ""))
                self.assertEqual(json.loads(err)["code"], "USAGE_ERROR")
        self.assertEqual(self.github.calls, [])

    def test_domain_error_is_json(self):
        code, out, err = self.cli(["get", "99"])
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(json.loads(err)["code"], "NOT_FOUND")

    def test_transition_claim_defer_and_done_via_cli(self):
        self.service.create(requirement(), decision="approved")
        self.github.pulls[10] = {
            "merged": True,
            "merged_at": "2026-11-16T00:00:00Z",
            "base": {"ref": "main", "repo": {"full_name": "web-infra-dev/modern.js"}},
        }
        # Defer and restore
        code, out, err = self.cli(
            [
                "transition",
                "1",
                "--from",
                "todo",
                "--to",
                "deferred",
                "--reason",
                "Schedule after next milestone.",
            ]
        )
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["status"], "deferred")
        code, out, err = self.cli(
            [
                "transition",
                "1",
                "--from",
                "deferred",
                "--to",
                "todo",
                "--reason",
                "Ready now.",
            ]
        )
        self.assertEqual((code, err), (0, ""))

        # Claim without --reason
        code, out, err = self.cli(
            ["transition", "1", "--from", "todo", "--to", "doing"]
        )
        self.assertEqual((code, err), (0, ""))
        claimed = json.loads(out)
        self.assertEqual(claimed["status"], "doing")
        self.assertNotIn("audit_url", claimed)

        # Complete with --pr
        code, out, err = self.cli(
            [
                "transition",
                "1",
                "--from",
                "doing",
                "--to",
                "done",
                "--reason",
                "Merged PR #10 and passed all checks.",
                "--pr",
                "10",
            ]
        )
        self.assertEqual((code, err), (0, ""))
        done = json.loads(out)
        self.assertEqual(done["status"], "done")
        self.assertTrue(done["audit_url"])
        self.assertIn("关联 PR：#10", self.github.comments[1][-1]["body"])

        # Reopen and cancel with --reason only
        code, out, err = self.cli(
            [
                "transition",
                "1",
                "--from",
                "done",
                "--to",
                "todo",
                "--reason",
                "Need follow-up validation.",
            ]
        )
        self.assertEqual((code, err), (0, ""))
        code, out, err = self.cli(
            [
                "transition",
                "1",
                "--from",
                "todo",
                "--to",
                "cancelled",
                "--reason",
                "Cancelled per user request.",
            ]
        )
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["status"], "cancelled")

    def test_file_create_list_and_complete_replacement_edit(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "requirement.json"
            source.write_text(json.dumps(requirement()), encoding="utf-8-sig")
            code, out, err = self.cli(
                ["create", "--input", str(source), "--decision", "approved"]
            )
            self.assertEqual((code, err), (0, ""))
            code, out, err = self.cli(
                ["list", "--status", "todo", "--query", "Document", "--limit", "10"]
            )
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(json.loads(out)["items"][0]["number"], 1)
            source.write_text(
                json.dumps({**requirement(), "title": "Document every input column"}),
                encoding="utf-8",
            )
            code, out, err = self.cli(
                ["edit", "1", "--input", str(source), "--reason", "Clarify the title."]
            )
            self.assertEqual((code, err), (0, ""))
            self.assertEqual(
                json.loads(out)["title"], "[Feature]: Document every input column"
            )

    def test_create_matches_modern_js_feature_template_and_preserves_readable_unicode(
        self,
    ):
        value = {
            **requirement(),
            "title": "Include both routes in conflict diagnostics",
            "problem": "路径冲突时没有显示文件名。",
            "expected_outcome": "List both files.\n\n```ts\nconst route = '/café'\n```",
        }
        code, out, err = self.cli(
            ["create", "--input", "-", "--decision", "approved"],
            value,
        )
        self.assertEqual((code, err), (0, ""))
        # Output JSON preserves Unicode directly (ensure_ascii=False).
        self.assertIn("✨ feature request", out)
        created = json.loads(out)
        self.assertEqual(created["title"], "[Feature]: " + value["title"])
        self.assertIn("✨ feature request", created["labels"])

        stored_body = self.github.issues[1]["body"]
        self.assertIn("## What problem does this feature solve?\n", stored_body)
        self.assertIn("## What does the proposed API look like?\n", stored_body)
        self.assertIn("> const route = '/café'\n", stored_body)

        code, out, err = self.cli(["get", "1"])
        self.assertEqual((code, err), (0, ""))
        self.assertIn("路径冲突时没有显示文件名。", out)
        self.assertEqual(json.loads(out)["requirement"]["problem"], value["problem"])

    def command_help(self, command=None):
        out, err = StringIO(), StringIO()
        with (
            redirect_stdout(out),
            redirect_stderr(err),
            self.assertRaises(SystemExit) as caught,
        ):
            main([*([command] if command else []), "--help"])
        self.assertEqual((caught.exception.code, err.getvalue()), (0, ""))
        return out.getvalue()

    def test_streamlined_help_documents_shared_and_command_contracts(self):
        root = self.command_help()
        for token in (
            "web-infra-dev/modern.js",
            "✨ feature request",
            "WRITE_OUTCOME_UNKNOWN",
            "stdout JSON",
            "stderr JSON",
            "modern-requirements list --help",
        ):
            self.assertIn(token, root)

        expected = {
            "create": ("--input", "--decision", "[Feature]:", "acceptance"),
            "get": ("--comment-limit", "--comment-cursor", "format_error"),
            "list": ("--status", "--decision", "--query", "--limit", "--cursor"),
            "edit": ("--input", "--approve", "--reason"),
            "transition": ("--from", "--to", "--reason", "--pr", "--no-pr", "deferred"),
        }
        for operation, tokens in expected.items():
            text = self.command_help(operation)
            for token in (*tokens, "modern-requirements --help"):
                self.assertIn(token, text, operation)
            self.assertNotIn("--registration-source", text, operation)
            self.assertNotIn("--report", text, operation)
            self.assertNotIn("--confirmation", text, operation)
        self.assertEqual(self.github.calls, [], "Help must not contact GitHub")

    def test_cursor_continuation_via_cli(self):
        number = self.service.create(requirement(), decision="approved")["number"]
        for index in range(11):
            self.github.request(
                "POST", f"/issues/{number}/comments", {"body": f"Discussion {index}"}
            )
        for _ in range(31):
            self.service.create(requirement(), decision="approved")

        # get comment pagination (default limit 10 -> 1 remaining)
        code, out, err = self.cli(["get", str(number)])
        self.assertEqual((code, err), (0, ""))
        page1 = json.loads(out)
        self.assertIsNotNone(page1["comment_cursor"])
        code, out, err = self.cli(
            ["get", str(number), "--comment-cursor", page1["comment_cursor"]]
        )
        self.assertEqual((code, err), (0, ""))
        page2 = json.loads(out)
        self.assertIsNone(page2["comment_cursor"])
        self.assertEqual(len(page2["comments"]), 1)

        # list pagination (default limit 30 -> 2 remaining)
        code, out, err = self.cli(["list", "--status", "todo", "--decision", "approved"])
        self.assertEqual((code, err), (0, ""))
        list1 = json.loads(out)
        self.assertIsNotNone(list1["cursor"])
        code, out, err = self.cli(
            [
                "list",
                "--status",
                "todo",
                "--decision",
                "approved",
                "--cursor",
                list1["cursor"],
            ]
        )
        self.assertEqual((code, err), (0, ""))
        list2 = json.loads(out)
        self.assertIsNone(list2["cursor"])
        self.assertEqual(len(list2["items"]), 2)

    def test_cli_collects_and_approves_an_idea_without_changing_its_identity(self):
        self.service.create(requirement(), decision="approved")
        idea = requirement()
        idea.pop("acceptance")
        code, out, err = self.cli(
            ["create", "--input", "-", "--decision", "pending"], idea
        )
        self.assertEqual((code, err), (0, ""))
        created = json.loads(out)
        self.assertEqual((created["number"], created["decision"]), (2, "pending"))
        self.assertEqual(self.service.get(2)["requirement"]["acceptance"], [])
        code, out, err = self.cli(["list", "--decision", "pending"])
        self.assertEqual((code, err), (0, ""))
        self.assertEqual([item["number"] for item in json.loads(out)["items"]], [2])
        code, out, err = self.cli(
            ["transition", "2", "--from", "todo", "--to", "doing"]
        )
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(json.loads(err)["code"], "STATE_CONFLICT")
        self.github.calls.clear()
        code, out, err = self.cli(
            [
                "edit",
                "2",
                "--input",
                "-",
                "--approve",
                "--reason",
                "The user decided to proceed.",
            ],
            requirement(),
        )
        self.assertEqual((code, err), (0, ""))
        approved = json.loads(out)
        self.assertEqual(
            (approved["number"], approved["decision"], approved["status"]),
            (2, "approved", "todo"),
        )
        self.assertNotIn("decision:pending", approved["labels"])
        self.assertNotIn("audit_url", approved)
        self.assertFalse(any(method == "POST" for method, _, _ in self.github.calls))

    def test_iterative_design_edits_then_approval_only_preserve_current_specification(
        self,
    ):
        idea = {**requirement(), "acceptance": []}
        self.service.create(idea, decision="pending")
        self.github.issues[1]["labels"].append({"name": "discussion"})
        self.github.request(
            "POST",
            "/issues/1/comments",
            {"body": "Existing discussion from a maintainer."},
        )
        refined = requirement()
        for include_optional_columns in (False, True):
            refined["expected_outcome"] = (
                "Document research columns in an Issue comment.\n\n"
                "## Confirmed basic design\n"
                + (
                    "Include required and optional columns."
                    if include_optional_columns
                    else "Include required columns."
                )
            )
            refined["acceptance"][0]["pass_condition"] = (
                "Every required and optional column has a name, type, and meaning."
                if include_optional_columns
                else "Every required column has a name, type, and meaning."
            )
            self.github.calls.clear()
            code, out, err = self.cli(["edit", "1", "--input", "-"], refined)
            self.assertEqual((code, err), (0, ""))
            edited = json.loads(out)
            self.assertEqual(edited["decision"], "pending")
            self.assertNotIn("audit_url", edited)
            self.assertEqual(self.service.get(1)["requirement"], refined)
            self.assertFalse(any(method == "POST" for method, _, _ in self.github.calls))
            code, out, err = self.cli(
                ["transition", "1", "--from", "todo", "--to", "doing"]
            )
            self.assertEqual(
                (code, out, json.loads(err)["code"]), (1, "", "STATE_CONFLICT")
            )
        saved_body = self.github.issues[1]["body"]
        self.github.calls.clear()
        code, out, err = self.cli(["edit", "1", "--approve"])
        self.assertEqual((code, err), (0, ""))
        approved = json.loads(out)
        self.assertEqual(
            (approved["number"], approved["decision"], approved["status"]),
            (1, "approved", "todo"),
        )
        self.assertEqual(self.github.issues[1]["body"], saved_body)
        payloads = [
            payload
            for method, path, payload in self.github.calls
            if method == "PATCH" and path == "/issues/1"
        ]
        self.assertEqual(len(payloads), 1)
        self.assertEqual(set(payloads[0]), {"labels"})
        self.assertEqual(
            set(payloads[0]["labels"]),
            {
                "✨ feature request",
                "requirement",
                "decision:approved",
                "status:todo",
                "discussion",
            },
        )
        self.assertNotIn("audit_url", approved)
        self.assertFalse(any(method == "POST" for method, _, _ in self.github.calls))

    def test_explicit_null_or_partial_replacement_is_not_approval_only(self):
        self.service.create(requirement(), decision="pending")
        before = self.service.get(1)
        for approve in ([], ["--approve"]):
            for value in (None, {"title": "Partial replacement"}):
                with self.subTest(approve=approve, value=value):
                    self.github.calls.clear()
                    code, out, err = self.cli(
                        ["edit", "1", "--input", "-", "--reason", "Revise.", *approve],
                        value,
                    )
                    self.assertEqual(
                        (code, out, json.loads(err)["code"]),
                        (2, "", "INVALID_REQUIREMENT"),
                    )
                    self.assertFalse(
                        any(method != "GET" for method, _, _ in self.github.calls)
                    )
                    self.assertEqual(self.service.get(1), before)

    def test_all_help_works_in_real_process_without_gh_or_database(self):
        env = {**os.environ, "PATH": "", "DB_PATH": "/missing"}
        for command in ("", "create", "list", "get", "edit", "transition"):
            args = [
                sys.executable,
                "-m",
                "modern_requirements.cli",
                *([command] if command else []),
                "--help",
            ]
            result = subprocess.run(
                args,
                cwd=Path(__file__).resolve().parents[1],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(result.stdout)
            self.assertEqual(result.stderr, "")
