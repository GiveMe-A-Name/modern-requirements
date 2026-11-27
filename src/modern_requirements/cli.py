"""Submit and manage structured feature requests for Modern.js."""

from __future__ import annotations

import argparse
import base64
from collections.abc import Callable
import heapq
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any
from urllib.parse import quote
from urllib.parse import urlencode

REPOSITORY = "web-infra-dev/modern.js"
FEATURE_LABEL = "✨ feature request"
FEATURE_TITLE_PREFIX = "[Feature]:"
PROBLEM_HEADING = "## What problem does this feature solve?"
OUTCOME_HEADING = "## What does the proposed API look like?"
POOL_LABEL = "requirement"
DECISIONS = ("pending", "approved")
STATUSES = ("todo", "doing", "blocked", "deferred", "done", "cancelled")
LABELS = {
    POOL_LABEL: ("5319e7", "Agent requirement pool membership"),
    "decision:pending": ("fbca04", "Idea collected; no decision to proceed yet"),
    "decision:approved": ("0e8a16", "Human has decided to proceed"),
    **{
        f"status:{status}": (color, f"Requirement status: {status}")
        for status, color in zip(
            STATUSES,
            ("c5def5", "fbca04", "d93f0b", "d4c5f9", "0e8a16", "bfc4c9"),
            strict=True,
        )
    },
}
TRANSITIONS = {
    "todo": {"doing", "deferred", "cancelled"},
    "doing": {"blocked", "todo", "done", "cancelled"},
    "blocked": {"doing", "todo", "cancelled"},
    "deferred": {"todo"},
    "done": {"todo"},
    "cancelled": {"todo"},
}


class RequirementError(Exception):
    """A public error with stable code, exit status, and reconciliation details."""

    def __init__(self, code: str, message: str, *, exit_code: int = 1, **details: Any):
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code
        self.details = details

    def payload(self) -> dict:
        return {"ok": False, "code": self.code, "message": str(self), **self.details}


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _text(value: Any, field: str, code: str = "INVALID_REQUIREMENT") -> str:
    if not isinstance(value, str) or not value.strip():
        raise RequirementError(code, f"{field} must be a nonempty string", exit_code=2)
    return value.strip()


def validate_requirement(value: Any, *, decision: str = "approved") -> dict:
    """Check structure; the submitting agent checks meaning and English prose."""
    if decision not in DECISIONS:
        raise RequirementError("USAGE_ERROR", "Unknown decision", exit_code=2)
    required = {"title", "problem", "expected_outcome"}
    if decision == "approved":
        required.add("acceptance")
    if (
        not isinstance(value, dict)
        or not required <= value.keys()
        or value.keys() - required - {"source", "acceptance"}
    ):
        raise RequirementError(
            "INVALID_REQUIREMENT",
            "Expected title, problem, expected_outcome, optional source, and acceptance (required when approved)",
            exit_code=2,
        )
    result = {
        name: _text(value[name], name)
        for name in ("title", "problem", "expected_outcome")
    }
    if "\n" in result["title"] or "\r" in result["title"]:
        raise RequirementError(
            "INVALID_REQUIREMENT", "title must occupy one line", exit_code=2
        )
    acceptance = value.get("acceptance", [])
    if not isinstance(acceptance, list) or (decision == "approved" and not acceptance):
        raise RequirementError(
            "INVALID_REQUIREMENT",
            "acceptance must be a list, nonempty when approved",
            exit_code=2,
        )
    result["acceptance"] = []
    for item in acceptance:
        if not isinstance(item, dict) or set(item) != {
            "criterion",
            "verification",
            "pass_condition",
        }:
            raise RequirementError(
                "INVALID_REQUIREMENT",
                "Each acceptance item requires criterion, verification, and pass_condition only",
                exit_code=2,
            )
        result["acceptance"].append(
            {
                key: _text(item[key], key)
                for key in ("criterion", "verification", "pass_condition")
            }
        )
    if len({_json(item) for item in result["acceptance"]}) != len(result["acceptance"]):
        raise RequirementError(
            "INVALID_REQUIREMENT",
            "Duplicate acceptance items are ambiguous",
            exit_code=2,
        )
    if "source" in value:
        result["source"] = _text(value["source"], "source")
    return result


def _quote(value: str) -> str:
    return "\n".join("> " + line for line in value.split("\n"))


def _feature_title(title: str) -> str:
    title = _text(title.removeprefix(FEATURE_TITLE_PREFIX), "title")
    return f"{FEATURE_TITLE_PREFIX} {title}"


def render_body(requirement: dict) -> str:
    """Render human-readable Markdown without a hidden copy of business fields."""
    body = (
        f"{PROBLEM_HEADING}\n\n{_quote(requirement['problem'])}\n\n"
        f"{OUTCOME_HEADING}\n\n{_quote(requirement['expected_outcome'])}\n\n"
        "## Acceptance\n"
    )
    for item in requirement["acceptance"]:
        body += "\n### Condition\n"
        for key, heading in (
            ("criterion", "Criterion"),
            ("verification", "Verification"),
            ("pass_condition", "Pass condition"),
        ):
            body += f"\n#### {heading}\n\n{_quote(item[key])}\n"
    if "source" in requirement:
        body += f"\n## Source\n\n{_quote(requirement['source'])}\n"
    return body


def parse_body(title: str, body: str, *, decision: str = "approved") -> dict:
    content = body
    # Quoted fields cannot introduce section delimiters. Exact round-trip checking
    # ensures edits never discard unsupported manual text.
    blocks = re.findall(
        r"^(#{2,4} [^\n]+)\n\n((?:> [^\n]*\n?)+)", content, re.MULTILINE
    )
    fields = [
        (heading, "\n".join(line[2:] for line in text.rstrip("\n").split("\n")))
        for heading, text in blocks
    ]
    try:
        if [heading for heading, _ in fields[:2]] != [
            PROBLEM_HEADING,
            OUTCOME_HEADING,
        ]:
            raise ValueError("missing sections")
        value = {
            "title": title,
            "problem": fields[0][1],
            "expected_outcome": fields[1][1],
            "acceptance": [],
        }
        remainder = fields[2:]
        if remainder and remainder[-1][0] == "## Source":
            value["source"] = remainder.pop()[1]
        if len(remainder) % 3:
            raise ValueError("missing acceptance")
        for start in range(0, len(remainder), 3):
            group = remainder[start : start + 3]
            if [heading for heading, _ in group] != [
                "#### Criterion",
                "#### Verification",
                "#### Pass condition",
            ]:
                raise ValueError("invalid acceptance")
            value["acceptance"].append(
                dict(
                    zip(
                        ("criterion", "verification", "pass_condition"),
                        (text for _, text in group),
                        strict=True,
                    )
                )
            )
        value = validate_requirement(value, decision=decision)
        if render_body(value) != content:
            raise ValueError("unsupported text or formatting")
    except (ValueError, RequirementError) as error:
        raise RequirementError(
            "INVALID_FORMAT",
            "Body does not match the supported Markdown format; original body is preserved",
        ) from error
    return value


def issue_decision(issue: dict) -> str:
    """Unlabelled legacy requirements were approved under the original contract."""
    decisions = [
        label["name"].removeprefix("decision:")
        for label in issue.get("labels", [])
        if label["name"].startswith("decision:")
    ]
    if not decisions:
        return "approved"
    if len(decisions) != 1 or decisions[0] not in DECISIONS:
        raise RequirementError(
            "STATE_CONFLICT", "Requirement needs one supported decision label"
        )
    return decisions[0]


def issue_status(issue: dict) -> str:
    if "pull_request" in issue:
        raise RequirementError(
            "NOT_A_REQUIREMENT", "Pull requests are not requirements"
        )
    names = [label["name"] for label in issue.get("labels", [])]
    if POOL_LABEL not in names:
        raise RequirementError(
            "NOT_A_REQUIREMENT", "Issue lacks the requirement membership label"
        )
    statuses = [
        name.removeprefix("status:") for name in names if name.startswith("status:")
    ]
    if len(statuses) != 1 or statuses[0] not in STATUSES:
        raise RequirementError(
            "STATE_CONFLICT", "Requirement needs exactly one supported status label"
        )
    status = statuses[0]
    if issue_decision(issue) == "pending" and status not in (
        "todo",
        "deferred",
        "cancelled",
    ):
        raise RequirementError(
            "STATE_CONFLICT", "Pending ideas cannot be claimed, blocked, or completed"
        )
    expected_state = "closed" if status in ("done", "cancelled") else "open"
    expected_reason = {"done": "completed", "cancelled": "not_planned"}.get(status)
    # A merged closing PR may close the Issue before the agent records acceptance.
    # Keep it in doing until the ordinary completion check succeeds.
    if (
        status == "doing"
        and issue["state"] == "closed"
        and issue.get("state_reason") == "completed"
    ):
        return status
    if issue["state"] != expected_state or (
        expected_reason and issue.get("state_reason") != expected_reason
    ):
        raise RequirementError(
            "STATE_CONFLICT", "Status label and native GitHub state disagree"
        )
    return status


def _issue_summary(issue: dict) -> dict:
    return {
        "number": issue["number"],
        "url": issue["html_url"],
        "title": issue["title"],
        "status": issue_status(issue),
        "state": issue["state"],
        "state_reason": issue.get("state_reason"),
        "decision": issue_decision(issue),
        "labels": [label["name"] for label in issue["labels"]],
    }


def _cursor(context: dict, position: int | list[int]) -> str:
    return base64.urlsafe_b64encode(
        _json({"context": context, "position": position}).encode()
    ).decode()


def _position(cursor: str | None, context: dict, streams: int = 0) -> int | list[int]:
    if cursor is None:
        return [0] * streams if streams else 0
    try:
        value = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))
        position = value["position"]
        offsets = position if streams else [position]
        if (
            value["context"] != context
            or not isinstance(offsets, list)
            or len(offsets) != (streams or 1)
            or any(type(n) is not int or n < 0 for n in offsets)
        ):
            raise ValueError("cursor context differs")
        return position
    except (ValueError, TypeError, KeyError) as error:
        raise RequirementError(
            "INVALID_CURSOR",
            "Cursor must belong to the same command, Issue, filters, and limit",
            exit_code=2,
        ) from error


def _limit(limit: int) -> None:
    if type(limit) is not int or not 1 <= limit <= 100:
        raise RequirementError(
            "USAGE_ERROR", "limit must be between 1 and 100", exit_code=2
        )


class GhGitHub:
    """A direct gh api boundary with fixed repository and hostname."""

    def request(self, method: str, path: str, payload: dict | None = None) -> Any:
        command = [
            "gh",
            "api",
            "--hostname",
            "github.com",
            "--method",
            method,
            f"repos/{REPOSITORY}{path}",
            "-H",
            "Accept: application/vnd.github+json",
            "-H",
            "X-GitHub-Api-Version: 2022-11-28",
        ]
        if payload is not None:
            command += ["--input", "-"]
        env = dict(os.environ)
        env.pop("GH_REPO", None)
        env.pop("GH_HOST", None)
        env.pop("GH_DEBUG", None)
        env["GH_PROMPT_DISABLED"] = "1"
        try:
            result = subprocess.run(
                command,
                input=_json(payload) if payload is not None else None,
                capture_output=True,
                encoding="utf-8",
                timeout=30,
                env=env,
            )
        except subprocess.TimeoutExpired as error:
            raise RequirementError(
                "GITHUB_ERROR", "GitHub request timed out", uncertain=method != "GET"
            ) from error
        except OSError as error:
            raise RequirementError("GITHUB_ERROR", f"Cannot run gh: {error}") from error
        if result.returncode:
            match = re.search(r"\(HTTP (\d+)\)", result.stderr)
            http_status = int(match[1]) if match else None
            raise RequirementError(
                "NOT_FOUND" if http_status == 404 else "GITHUB_ERROR",
                result.stderr.strip() or "GitHub request failed",
                http_status=http_status,
                uncertain=method != "GET"
                and (http_status is None or http_status >= 500),
            )
        try:
            return json.loads(result.stdout)
        except ValueError as error:
            raise RequirementError(
                "GITHUB_ERROR",
                "GitHub returned invalid JSON",
                uncertain=method != "GET",
            ) from error


class Requirements:
    """Requirement operations with an injectable GitHub request boundary."""

    def __init__(self, github: Any = None):
        self.github = github if github is not None else GhGitHub()

    def _request(self, method: str, path: str, payload: dict | None = None) -> Any:
        return self.github.request(method, path, payload)

    def _all(self, path: str, *, offset: int = 0, **params: Any):
        page_index, skip = divmod(offset, 100)
        page = page_index + 1
        while True:
            values = self._request(
                "GET", path + "?" + urlencode({**params, "per_page": 100, "page": page})
            )
            yield from values[skip:]
            skip = 0
            if len(values) < 100:
                break
            page += 1

    def _require_write_access(self) -> None:
        repo = self._request("GET", "")
        permissions = repo.get("permissions", {})
        if not any(permissions.get(name) for name in ("push", "maintain", "admin")):
            raise RequirementError(
                "GITHUB_PERMISSION",
                "Push permission is required to create or update managed requirements",
            )

    def ensure_labels(self) -> dict:
        """Check the template label, add missing workflow labels, and sync descriptions."""
        self._require_write_access()
        existing = {label["name"]: label for label in self._all("/labels")}
        if FEATURE_LABEL not in existing:
            raise RequirementError(
                "GITHUB_CONFIGURATION",
                f"Modern.js is missing its {FEATURE_LABEL!r} label",
            )
        for name, (color, description) in LABELS.items():
            if name not in existing:
                self._request(
                    "POST",
                    "/labels",
                    {"name": name, "color": color, "description": description},
                )
            elif existing[name].get("description") != description:
                self._request(
                    "PATCH",
                    f"/labels/{quote(name, safe='')}",
                    {"description": description},
                )
        return {"labels": list(LABELS)}

    def _issue(self, number: int) -> dict:
        issue = self._request("GET", f"/issues/{number}")
        issue_status(issue)
        return issue

    def get(
        self, number: int, *, comment_limit: int = 10, comment_cursor: str | None = None
    ) -> dict:
        _limit(comment_limit)
        context = {"command": "comments", "number": number, "limit": comment_limit}
        position = _position(comment_cursor, context)
        issue = self._issue(number)
        result = _issue_summary(issue)
        if comment_cursor is None:
            body = issue.get("body") or ""
            try:
                result["requirement"] = parse_body(
                    issue["title"], body, decision=result["decision"]
                )
            except RequirementError as error:
                result.update(requirement=None, body=body, format_error=error.payload())
        comments = self._request(
            "GET",
            f"/issues/{number}/comments?"
            + urlencode({"per_page": comment_limit, "page": position + 1}),
        )
        result["comments"] = [
            {
                "id": comment["id"],
                "body": comment["body"],
                "author": comment["user"]["login"],
                "created_at": comment["created_at"],
                "updated_at": comment["updated_at"],
                "url": comment["html_url"],
            }
            for comment in comments
        ]
        result["comment_cursor"] = (
            _cursor(context, position + 1) if len(comments) == comment_limit else None
        )
        return result

    def list(
        self,
        *,
        status: str | None = None,
        decision: str | None = None,
        query: str = "",
        limit: int = 30,
        cursor: str | None = None,
    ) -> dict:
        """Return the oldest matching requirements first."""
        _limit(limit)
        if status is not None and status not in STATUSES:
            raise RequirementError("USAGE_ERROR", "Unknown status", exit_code=2)
        if decision is not None and decision not in DECISIONS:
            raise RequirementError("USAGE_ERROR", "Unknown decision", exit_code=2)
        context = {
            "command": "list",
            "status": status,
            "decision": decision,
            "query": query,
            "limit": limit,
        }
        filters = [("all", status)] if status else [("open", None)]
        if status is None and decision != "pending":
            filters.append(("closed", "doing"))
        offsets = _position(cursor, context, len(filters))

        def candidates(index, state, server_status):
            labels = [POOL_LABEL]
            if server_status:
                labels.append(f"status:{server_status}")
            if decision == "pending":
                labels.append("decision:pending")
            for issue in self._all(
                "/issues",
                offset=offsets[index],
                state=state,
                labels=",".join(labels),
                sort="created",
                direction="asc",
            ):
                yield index, issue

        streams = [candidates(i, *spec) for i, spec in enumerate(filters)]
        ordered = heapq.merge(
            *streams, key=lambda pair: (pair[1]["created_at"], pair[1]["number"])
        )
        items = []
        for index, issue in ordered:
            offsets[index] += 1
            if "pull_request" in issue or POOL_LABEL not in [
                label["name"] for label in issue.get("labels", [])
            ]:
                continue
            try:
                current = issue_status(issue)
                current_decision = issue_decision(issue)
            except RequirementError as error:
                item = {
                    "number": issue["number"],
                    "title": issue["title"],
                    "url": issue["html_url"],
                    "labels": [label["name"] for label in issue["labels"]],
                    "status_error": error.payload(),
                }
            else:
                if decision is not None and current_decision != decision:
                    continue
                if status is not None and current != status:
                    continue
                if status is None and current not in ("todo", "doing", "blocked"):
                    continue
                if (
                    query.casefold()
                    not in (
                        issue["title"] + "\n" + (issue.get("body") or "")
                    ).casefold()
                ):
                    continue
                item = {
                    "number": issue["number"],
                    "title": issue["title"],
                    "url": issue["html_url"],
                    "status": current,
                    "state": issue["state"],
                    "state_reason": issue.get("state_reason"),
                    "decision": current_decision,
                    "labels": [label["name"] for label in issue["labels"]],
                }
            if len(items) == limit:
                offsets[index] -= 1
                return {"items": items, "cursor": _cursor(context, offsets)}
            items.append(item)
        return {"items": items, "cursor": None}

    def _readback(self, number: int, verify: Callable[[dict], None]) -> dict:
        """Retry only read-only verification while a completed write becomes visible."""
        for attempt in range(3):
            try:
                issue = self._issue(number)
                result = _issue_summary(issue)
                verify({**result, "body": issue.get("body") or ""})
                return result
            except RequirementError as error:
                http_status = error.details.get("http_status")
                retryable = error.code in {
                    "NOT_FOUND",
                    "NOT_A_REQUIREMENT",
                    "STATE_CONFLICT",
                } or (
                    error.code == "GITHUB_ERROR"
                    and (http_status is None or http_status >= 500)
                )
                if not retryable or attempt == 2:
                    raise
                time.sleep(0.5 if attempt == 0 else 1.5)

    def create(self, value: Any, *, decision: str) -> dict:
        requirement = validate_requirement(value, decision=decision)
        requirement["title"] = _feature_title(requirement["title"])
        self.ensure_labels()
        body = render_body(requirement)
        decision_label = f"decision:{decision}"
        try:
            issue = self._request(
                "POST",
                "/issues",
                {
                    "title": requirement["title"],
                    "body": body,
                    "labels": [
                        FEATURE_LABEL,
                        POOL_LABEL,
                        "status:todo",
                        decision_label,
                    ],
                },
            )
        except RequirementError as error:
            if not error.details.get("uncertain"):
                raise
            raise RequirementError(
                "WRITE_OUTCOME_UNKNOWN",
                "Creation may have succeeded. List and inspect the pool before creating again; creation is not automatically retried.",
                cause=error.payload(),
            ) from error

        def verify(result: dict) -> None:
            if (
                result["status"] != "todo"
                or result["decision"] != decision
                or decision_label not in result["labels"]
                or FEATURE_LABEL not in result["labels"]
                or result["body"] != body
                or result["title"] != requirement["title"]
            ):
                raise RequirementError("STATE_CONFLICT", "Creation readback differs")

        try:
            result = self._readback(issue["number"], verify)
        except RequirementError as error:
            raise RequirementError(
                "WRITE_OUTCOME_UNKNOWN",
                "Issue was created but readback did not confirm it; inspect this Issue before retrying",
                number=issue.get("number"),
                url=issue.get("html_url"),
                cause=error.payload(),
            ) from error
        return result

    def _post_update_comment(self, number: int, body: str) -> str:
        try:
            comment = self._request(
                "POST", f"/issues/{number}/comments", {"body": body}
            )
        except RequirementError as error:
            if not error.details.get("uncertain"):
                raise
            raise RequirementError(
                "WRITE_OUTCOME_UNKNOWN",
                "The comment may have been saved. The Issue update was not attempted; inspect its comments before retrying",
                number=number,
                cause=error.payload(),
            ) from error
        return comment["html_url"]

    def _apply(
        self,
        issue: dict,
        requirement: dict | None,
        target: str,
        comment: str | None = None,
        *,
        approve: bool = False,
    ) -> dict:
        """Verify write access, save transition note when supplied, and confirm the update."""
        self._require_write_access()
        number = issue["number"]
        audit = {}
        if comment is not None:
            audit["audit_url"] = self._post_update_comment(number, comment)
        try:
            latest = self._issue(number)
        except RequirementError as error:
            raise RequirementError(
                "WRITE_FAILED",
                "Pre-update check failed; Issue update was not attempted",
                number=number,
                cause=error.payload(),
                **audit,
            ) from error
        if any(
            latest.get(key) != issue.get(key)
            for key in ("title", "body", "labels", "state", "state_reason")
        ):
            raise RequirementError(
                "CONTENT_CONFLICT",
                "Issue changed before the update; inspect it before retrying",
                number=number,
                **audit,
            )
        labels = [
            label["name"]
            for label in issue["labels"]
            if not label["name"].startswith("status:")
        ]
        if approve:
            labels = [label for label in labels if not label.startswith("decision:")]
            labels.append("decision:approved")
        # Approval of saved content only changes labels; do not incidentally
        # replace its title/body or send a lifecycle operation.
        payload = {"labels": [*labels, f"status:{target}"]}
        if requirement is not None:
            payload.update(
                title=requirement["title"],
                body=render_body(requirement),
                state="closed" if target in ("done", "cancelled") else "open",
                state_reason={"done": "completed", "cancelled": "not_planned"}.get(
                    target, "reopened"
                ),
            )
        try:
            self._request("PATCH", f"/issues/{number}", payload)
        except RequirementError as error:
            if not error.details.get("uncertain"):
                raise RequirementError(
                    "WRITE_FAILED",
                    "Issue update failed",
                    number=number,
                    cause=error.payload(),
                    **audit,
                ) from error

        def verify(result: dict) -> None:
            if (
                result["title"] != payload.get("title", issue["title"])
                or result["body"] != payload.get("body", issue["body"])
                or result["status"] != target
                or set(result["labels"]) != set(payload["labels"])
            ):
                raise RequirementError(
                    "STATE_CONFLICT", "Readback differs from the requested update"
                )

        try:
            result = self._readback(number, verify)
        except RequirementError as error:
            raise RequirementError(
                "WRITE_OUTCOME_UNKNOWN",
                "Issue update is not confirmed; inspect current state before retrying",
                number=number,
                cause=error.payload(),
                **audit,
            ) from error
        return {**result, **audit}

    def transition(
        self,
        number: int,
        *,
        from_status: str,
        to_status: str,
        reason: str | None = None,
        pull_requests: list[int] | None = None,
        no_pr: bool = False,
    ) -> dict:
        is_claim = from_status in ("todo", "blocked") and to_status == "doing"
        if reason is None and not is_claim:
            raise RequirementError(
                "USAGE_ERROR", "--reason is required for this transition", exit_code=2
            )
        if reason is not None:
            reason = _text(reason, "reason")
        if to_status == "done":
            if bool(pull_requests) == no_pr:
                raise RequirementError(
                    "USAGE_ERROR", "Specify --pr or --no-pr for done", exit_code=2
                )
            if pull_requests and any(
                type(n) is not int or n <= 0 for n in pull_requests
            ):
                raise RequirementError(
                    "INVALID_INPUT", "--pr requires positive integers", exit_code=2
                )
        elif pull_requests is not None or no_pr:
            raise RequirementError(
                "USAGE_ERROR", "--pr and --no-pr are only valid for done", exit_code=2
            )
        issue = self._issue(number)
        decision = issue_decision(issue)
        requirement = parse_body(
            issue["title"], issue.get("body") or "", decision=decision
        )
        current = issue_status(issue)
        if current != from_status:
            code = (
                "ALREADY_CLAIMED"
                if from_status == "todo"
                and to_status == "doing"
                and current in ("doing", "blocked")
                else "STATE_CONFLICT"
            )
            raise RequirementError(code, f"Expected {from_status}, found {current}")
        if to_status not in TRANSITIONS[current]:
            raise RequirementError(
                "STATE_CONFLICT", f"Cannot transition {current} to {to_status}"
            )
        if decision == "pending" and to_status not in ("todo", "deferred", "cancelled"):
            raise RequirementError(
                "STATE_CONFLICT",
                "Approve the idea and supply acceptance before claiming work",
            )
        if to_status == "deferred":
            self.ensure_labels()
        if is_claim:
            return self._apply(issue, requirement, to_status)
        title = "需求完成报告" if to_status == "done" else "需求状态更新"
        comment = (
            f"## {title}\n\n"
            f"状态流转：{current} → {to_status}\n\n"
            f"原因：{reason}\n"
        )
        if pull_requests:
            for pull_number in pull_requests:
                pull = self._request("GET", f"/pulls/{pull_number}")
                base = pull.get("base", {})
                if (
                    not pull.get("merged")
                    or not pull.get("merged_at")
                    or base.get("ref") != "main"
                    or base.get("repo", {}).get("full_name", "").casefold()
                    != REPOSITORY.casefold()
                ):
                    raise RequirementError(
                        "INVALID_INPUT",
                        f"PR #{pull_number} must be merged into this repository's main",
                    )
            comment += "\n关联 PR：" + ", ".join(f"#{n}" for n in pull_requests) + "\n"
        return self._apply(issue, requirement, to_status, comment)

    def edit(
        self,
        number: int,
        value: Any = ...,
        *,
        reason: str | None = None,
        approve: bool = False,
    ) -> dict:
        # Ellipsis distinguishes omitted input from explicit JSON null, which
        # must still fail the complete-replacement input contract.
        if value is ... and not approve:
            raise RequirementError(
                "USAGE_ERROR",
                "edit requires --input unless --approve is used",
                exit_code=2,
            )
        if reason is not None:
            _text(reason, "reason")
        issue = self._issue(number)
        decision = issue_decision(issue)
        current = issue_status(issue)
        if approve and (decision != "pending" or current != "todo"):
            raise RequirementError(
                "STATE_CONFLICT",
                "Approval requires a pending idea in todo; restore cancelled ideas first",
            )
        if value is ...:
            previous = parse_body(
                issue["title"], issue.get("body") or "", decision=decision
            )
            validate_requirement(previous, decision="approved")
            return self._apply(issue, None, current, approve=True)

        replacement = validate_requirement(
            value, decision="approved" if approve else decision
        )
        replacement["title"] = _feature_title(replacement["title"])
        previous = parse_body(
            issue["title"], issue.get("body") or "", decision=decision
        )
        substantive = any(
            previous[key] != replacement[key]
            for key in ("problem", "expected_outcome", "acceptance")
        )
        target = "todo" if current == "done" and substantive else current
        return self._apply(issue, replacement, target, approve=approve)


class JsonParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise RequirementError("USAGE_ERROR", message, exit_code=2)


_REQUIREMENT_HELP = """UTF-8 JSON: one-line title ([Feature]: prefix is added automatically), problem,
expected_outcome (proposed API / confirmed design), optional source.
Approved work needs acceptance items with criterion, verification, pass_condition;
pending ideas may omit acceptance."""

_PARENT_HELP = "Auth/write/error contracts: modern-requirements --help"


def build_parser() -> argparse.ArgumentParser:
    parser = JsonParser(
        prog="modern-requirements",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Requires authenticated gh for github.com/web-infra-dev/modern.js; writes need push access.
Issues use Modern.js feature request headings and the "✨ feature request" label.
Read latest Issue/comments before writes. Write commands internally verify saved title, body,
status, decision and labels via post-write Issue-only readback before returning success.
Success returns only the Issue summary (plus audit_url for a posted transition comment);
callers only need to confirm returned status/labels, not fetch the saved content again.
Only on WRITE_OUTCOME_UNKNOWN, reconcile via get/list before retrying; for creation, list matches first.
Exit 0: stdout JSON; errors: stdout empty, stderr JSON (ok=false,code,message + context), 2=usage / 1=domain/runtime.

Example: modern-requirements list --help""",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser(
        "create", help="Create a pending idea or approved requirement"
    )
    create.add_argument(
        "--input", required=True, help="Requirement JSON file, or - for stdin"
    )
    create.add_argument(
        "--decision",
        choices=DECISIONS,
        required=True,
        help="pending collects an idea; approved requires a human decision and complete acceptance",
    )
    get = commands.add_parser("get", help="Read a requirement and its comments")
    get.add_argument("number", type=int)
    get.add_argument(
        "--comment-limit",
        type=int,
        default=10,
        help="Comments per page, 1..100 (default: 10)",
    )
    get.add_argument(
        "--comment-cursor", help="Continue comments for the same Issue and limit"
    )
    listing = commands.add_parser("list", help="Find requirements in bounded pages")
    listing.add_argument(
        "--status", choices=STATUSES, help="Default: active requirements"
    )
    listing.add_argument(
        "--decision", choices=DECISIONS, help="Filter decision status; default: both"
    )
    listing.add_argument(
        "--query", default="", help="Case-insensitive substring in title or body"
    )
    listing.add_argument(
        "--limit",
        type=int,
        default=30,
        help="Maximum matched items per page, 1..100",
    )
    listing.add_argument("--cursor", help="Continue the same filters and limit")
    edit = commands.add_parser(
        "edit", help="Replace requirement fields or approve saved content"
    )
    edit.add_argument("number", type=int)
    edit.add_argument(
        "--input",
        help="Complete replacement JSON file, or - for stdin; required unless --approve",
    )
    edit.add_argument("--reason", help="Optional reason (not stored)")
    edit.add_argument(
        "--approve",
        action="store_true",
        help="Record human approval of a pending todo idea with complete acceptance",
    )
    transition = commands.add_parser(
        "transition", help="Claim, block, defer, release, finish, cancel, or reopen"
    )
    transition.add_argument("number", type=int)
    transition.add_argument(
        "--from", dest="from_status", choices=STATUSES, required=True
    )
    transition.add_argument("--to", dest="to_status", choices=STATUSES, required=True)
    transition.add_argument(
        "--reason",
        help="Concise reason, optional for claims and required for all other transitions",
    )
    completion = transition.add_mutually_exclusive_group()
    completion.add_argument(
        "--pr",
        type=int,
        action="append",
        metavar="NUMBER",
        help="Positive number of a PR merged into this repository's main (repeatable)",
    )
    completion.add_argument(
        "--no-pr", action="store_true", help="Finish without a pull request"
    )
    help_by_command = {
        "create": f"""{_REQUIREMENT_HELP}
Creates todo; confirm returned status/labels before claiming.

Example:
  modern-requirements create --input idea.json --decision pending""",
        "get": """Initial page returns structured requirement without duplicate body; unsupported bodies
return requirement=null, format_error and raw body. Cursor pages return only Issue summary,
comments and comment_cursor. Comments are oldest-first; follow comment_cursor until null.
PR-closed Issues may still have progress doing.

Example:
  modern-requirements get 123""",
        "list": """Active = todo/doing/blocked, including PR-closed doing Issues; oldest matches first.
Missing decision labels mean approved. Follow cursor until null; reconcile status_error.
Read candidates and discussion before claiming.

Example:
  modern-requirements list --status todo --decision approved""",
        "edit": f"""{_REQUIREMENT_HELP}
Input replaces the entire record; unsupported manual bodies cannot be overwritten.
Without input, --approve approves saved content; ordinary edits preserve decision.
Changing problem/outcome/acceptance on done work reopens it as todo.

Example:
  modern-requirements edit 123 --approve""",
        "transition": """Allowed transitions:
  todo -> doing, deferred, cancelled       doing -> blocked, todo, done, cancelled
  blocked -> doing, todo, cancelled        deferred, done or cancelled -> todo
Claims require approved work with acceptance; not atomic, start only after doing confirmed.
Blocked reserves work; block/release reasons need progress, obstacle and next action.
Other non-claim reasons are saved as concise comments ("需求完成报告" for done, "需求状态更新" otherwise).
Recheck acceptance/comments before done; done requires --pr or --no-pr (only valid for done);
confirm status:done and closed/completed.

Example:
  modern-requirements transition 123 --from todo --to doing""",
    }
    for name, command in commands.choices.items():
        command.formatter_class = argparse.RawDescriptionHelpFormatter
        command.epilog = f"{help_by_command[name]}\n\n{_PARENT_HELP}"
    return parser


def _input(path: str):
    try:
        text = (
            sys.stdin.buffer.read().decode("utf-8-sig")
            if path == "-"
            else Path(path).read_text(encoding="utf-8-sig")
        )
        return json.loads(text)
    except (OSError, ValueError) as error:
        raise RequirementError("INVALID_INPUT", str(error), exit_code=2) from error


def main(argv: list[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
        service = Requirements()
        if args.command == "create":
            result = service.create(_input(args.input), decision=args.decision)
        elif args.command == "list":
            result = service.list(
                status=args.status,
                decision=args.decision,
                query=args.query,
                limit=args.limit,
                cursor=args.cursor,
            )
        else:
            if args.number < 1:
                raise RequirementError(
                    "USAGE_ERROR", "number must be positive", exit_code=2
                )
            if args.command == "get":
                result = service.get(
                    args.number,
                    comment_limit=args.comment_limit,
                    comment_cursor=args.comment_cursor,
                )
            elif args.command == "edit":
                result = service.edit(
                    args.number,
                    _input(args.input) if args.input is not None else ...,
                    reason=args.reason,
                    approve=args.approve,
                )
            else:
                result = service.transition(
                    args.number,
                    from_status=args.from_status,
                    to_status=args.to_status,
                    reason=args.reason,
                    pull_requests=args.pr,
                    no_pr=args.no_pr,
                )
    except RequirementError as error:
        print(json.dumps(error.payload(), ensure_ascii=False), file=sys.stderr)
        return error.exit_code
    except Exception as error:
        print(
            json.dumps(
                {"ok": False, "code": "INTERNAL_ERROR", "message": str(error)},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 1
    print(json.dumps({"ok": True, **result}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
