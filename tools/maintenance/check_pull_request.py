"""Check a pull request's description and changelog entry against CONTRIBUTING.md."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.maintenance import check_docs, live_tests, release
from tools.maintenance.live_tests import REPOSITORY, api

GUIDE = f"https://github.com/{REPOSITORY}/blob/main/CONTRIBUTING.md#pull-requests"
LIVE_TESTS = f"https://github.com/{REPOSITORY}/blob/main/DEVELOPMENT.md#live-tests"
ACCEPT_LIVE_TESTS = (
    f"https://github.com/{REPOSITORY}/blob/main/DEVELOPMENT.md#accept-live-test-results"
)
EXEMPT = "guide-exempt"
MAINTAINERS = {"OWNER", "MEMBER", "COLLABORATOR"}
MAX_WORDS = 400
MISSING_ISSUE = "Link to the Narwhal issue for this change, such as #123."
# Title types for changes that affect Narwhal users.
USER_FACING = {"feat", "fix", "perf"}
TEMPLATE = check_docs.ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md"

TITLE = re.compile(r"(\w+)(!?)(?:\([^)]*\))?(!?):")
COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.S)
CONFIRMATION = re.compile(r"^\s*[-*] \[([ xX])\] I have read and followed the .*$", re.M)
COMMIT = re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b")
ISSUE = re.compile(
    rf"(?<![\w/&#.-])#(\d+)\b"
    rf"|(?<![\w/.-]){re.escape(REPOSITORY)}#(\d+)\b"
    rf"|github\.com/{re.escape(REPOSITORY)}/issues/(\d+)\b",
    re.I,
)
INTENT_WORDS = r"(?:clos(?:e|es|ed)|fix(?:es|ed)?|resolv(?:e|es|ed)|part of|refs?|relates to|issue)"
INTENT_ISSUE = re.compile(
    rf"\b{INTENT_WORDS}\b[\s:*]*(?:https?://github\.com/{re.escape(REPOSITORY)}/issues/"
    rf"|(?:{re.escape(REPOSITORY)})?#)(\d+)\b",
    re.I,
)


def sections(page: check_docs.Page) -> dict[str, str]:
    """Text below each level 2 heading, by heading in lower case."""
    found: dict[str, list[str]] = {}
    current: list[str] = []
    headings = {
        number for number, line in check_docs.prose_lines(page.body) if line.startswith("## ")
    }
    for number, line in enumerate(page.body.splitlines(), 1):
        if number in headings:
            current = found.setdefault(line[3:].strip().lower(), [])
        else:
            current.append(line)
    return {name: "\n".join(lines).strip() for name, lines in found.items()}


def written(body: str) -> str:
    """Description without the instructions from the template."""
    text = CONFIRMATION.sub("", COMMENT.sub("", body.replace("\r\n", "\n")))
    instructions = {line for line in TEMPLATE.read_text().splitlines() if line[:1] not in ("", "#")}
    return "\n".join(line for line in text.splitlines() if line.rstrip() not in instructions)


def description(text: str) -> check_docs.Page:
    """Pull request description as a documentation page."""
    return check_docs.Page(check_docs.ROOT / "description", "", text, 0)


def prose_text(text: str) -> str:
    """Written pull request description outside fenced code and inline code spans."""
    lines = [line for _, line in check_docs.prose_lines(text)]
    return check_docs.CODE_SPAN.sub(" ", "\n".join(lines))


def issue_numbers(body: str) -> list[int]:
    """Narwhal issue numbers linked in a pull request description, explicit links first."""
    prose = prose_text(written(body))
    found: list[int] = []
    for match in INTENT_ISSUE.finditer(prose):
        number = int(match[1])
        if number not in found:
            found.append(number)
    for match in ISSUE.finditer(prose):
        number = int(next(group for group in match.groups() if group is not None))
        if number not in found:
            found.append(number)
    return found


def assigned_open_issue(issue: dict[str, Any] | None, login: str) -> bool:
    """Whether an issue record is an open issue assigned to login."""
    if not issue or not login or "pull_request" in issue or issue.get("state") != "open":
        return False
    assignees = {
        (user.get("login") or "").lower()
        for user in issue.get("assignees") or []
        if isinstance(user, dict)
    }
    return login.lower() in assignees


def open_assigned_issues(login: str) -> list[int]:
    """Numbers of open Narwhal issues assigned to login."""
    if not login:
        return []
    assignee = quote(login, safe="")
    return sorted(
        {
            issue["number"]
            for page in live_tests.pages(f"issues?state=open&assignee={assignee}&per_page=100")
            if isinstance(page, list)
            for issue in page
            if isinstance(issue, dict)
            and isinstance(issue.get("number"), int)
            and assigned_open_issue(issue, login)
        }
    )


def earlier_open_pulls(number: int, login: str) -> list[int]:
    """Numbers of earlier open pull requests by login."""
    if not login:
        return []
    target = login.lower()
    return sorted(
        other["number"]
        for page in live_tests.pages("pulls?state=open&per_page=100")
        for other in page
        if isinstance(other.get("number"), int)
        and other["number"] < number
        and ((other.get("user") or {}).get("login") or "").lower() == target
    )


def open_pr_cap_problems(pull: dict[str, Any], login: str) -> Iterator[str]:
    """Messages when an external contributor exceeds one open pull request."""
    number = pull.get("number")
    if isinstance(number, int) and login and pull.get("author_association") not in MAINTAINERS:
        earlier = earlier_open_pulls(number, login)
        if earlier:
            yield (
                "External contributors may keep one open pull request at a time "
                f"(#{earlier[0]} is already open)."
            )


def gate_problems(pull: dict[str, Any]) -> Iterator[str]:
    """Messages for unappointed or excess external pull requests at gate time."""
    login = ((pull.get("user") or {}).get("login") or "").strip()
    if not open_assigned_issues(login):
        target = f"@{login}" if login else "you"
        yield (
            f"Wait for a maintainer to assign an open Narwhal issue to {target} before "
            "opening a pull request."
        )
    yield from open_pr_cap_problems(pull, login)


def contributor_problems(pull: dict[str, Any], body: str) -> Iterator[str]:
    """Messages for contributor assignment and concurrency rules that an external PR breaks."""
    login = ((pull.get("user") or {}).get("login") or "").strip()
    target = f"@{login}" if login else "you"
    assigned = open_assigned_issues(login)
    numbers = issue_numbers(body)
    if not assigned:
        if not numbers:
            yield "Link an open Narwhal issue assigned to you, such as #123."
        else:
            checked = ", ".join(f"#{num}" for num in numbers)
            yield (
                f"Wait for a maintainer to assign an open Narwhal issue to {target} before "
                f"opening a pull request (checked: {checked})."
            )
    elif not any(num in assigned for num in numbers):
        expected = ", ".join(f"#{num}" for num in assigned)
        if numbers:
            checked = ", ".join(f"#{num}" for num in numbers)
            yield (
                "Link your assigned open Narwhal issue in the description "
                f"(assigned to {target}: {expected}, found: {checked})."
            )
        else:
            yield (
                f"Link your assigned open Narwhal issue in the description, such as "
                f"Closes #{assigned[0]} (assigned to {target}: {expected})."
            )
    if len(assigned) > 1:
        expected = ", ".join(f"#{num}" for num in assigned)
        yield (
            "External contributors may hold one assigned open issue at a time "
            f"(assigned to {target}: {expected}). Ask a maintainer to unassign the other issue."
        )
    yield from open_pr_cap_problems(pull, login)


def gate_comment(login: str, reasons: Sequence[str]) -> str:
    """Comment posted when closing an external pull request that fails the contributor gate."""
    greeting = (
        f"Thanks for your interest in contributing to Narwhal, @{login}!"
        if login
        else "Thanks for your interest in contributing to Narwhal!"
    )
    bullets = "\n".join(f"- {reason}" for reason in reasons)
    return (
        f"{greeting}\n\n"
        "To keep reviews responsive, external pull requests must meet these requirements "
        "before opening:\n\n"
        f"{bullets}\n\n"
        "Comment on the issue you would like to work on with your planned approach. "
        "Once a maintainer assigns the issue to you, link it in the description "
        "(for example, `Closes #123`) and reply here so a maintainer can reopen it. "
        f"See the [contributing guide]({GUIDE})."
    )


def gate(number: int, pull: dict[str, Any]) -> int:
    """Close an open external pull request that fails contributor assignment or PR limits."""
    if pull.get("state", "open") != "open":
        print(f"Skipped #{number}: pull request is not open.")
        return 0
    if pull.get("author_association") in MAINTAINERS:
        print(f"Skipped #{number}: maintainer pull request.")
        return 0
    reasons = list(gate_problems(pull))
    if not reasons:
        print(f"Allowed #{number}.")
        return 0
    login = ((pull.get("user") or {}).get("login") or "").strip()
    comment = gate_comment(login, reasons)
    api(f"issues/{number}/comments", "--method", "POST", "-f", f"body={comment}")
    api(f"pulls/{number}", "--method", "PATCH", "-f", "state=closed")
    for reason in reasons:
        print(f"- {reason}")
    print(f"Closed #{number}.")
    return 0


def problems(
    title: str, body: str, files: Iterable[str], *, require_confirmation: bool = True
) -> Iterator[str]:
    """Messages for the contributing guide rules that a pull request breaks."""
    match = TITLE.match(title)
    kind = match[1] if match else ""
    breaking_title = bool(match and (match[2] or match[3]))
    user_facing = kind in USER_FACING or breaking_title
    confirmation = CONFIRMATION.search(COMMENT.sub("", body.replace("\r\n", "\n")))
    text = written(body)
    page = description(text)
    found = sections(page)

    for name in ("Change", "Checks", *(["Review context"] if kind == "fix" else [])):
        if not found.get(name.lower()):
            yield f'Fill in the "## {name}" section of the pull request template.'
    if require_confirmation and (confirmation is None or confirmation[1] == " "):
        yield "Read both guides, then tick the box to confirm that you followed them."
    lines = [line for _, line in check_docs.prose_lines(text)]
    prose = check_docs.CODE_SPAN.sub(" ", "\n".join(lines))
    if user_facing and not ISSUE.search(prose):
        yield MISSING_ISSUE
    count = check_docs.words(page)
    if count > MAX_WORDS:
        yield f"Shorten the description from {count} to {MAX_WORDS} words, excluding fenced code."
    for phrase in check_docs.FILLER.finditer(prose):
        yield f"Remove the filler phrase {' '.join(phrase[0].split())!r}."
    for line in lines:
        heading = check_docs.HEADING.match(line)
        if heading and check_docs.normalize(heading[1]) in check_docs.GENERIC_HEADINGS:
            yield f"Replace the generic heading {heading[1]!r}."
    names = set(files)
    prefix = f"{release.FRAGMENTS_DIR}/"
    allowed = ", ".join(sorted(release.FRAGMENT_TYPES))
    fragment_kinds: set[str] = set()
    for name in sorted(names):
        if not name.startswith(prefix):
            continue
        rel = name.removeprefix(prefix)
        if rel in release.FRAGMENT_IGNORE:
            continue
        fragment_kind = None if "/" in rel else release.fragment_type(rel)
        if fragment_kind is None:
            yield (f"Rename {name} to {prefix}<issue-or-slug>.<type>.md with type in: {allowed}.")
        else:
            fragment_kinds.add(fragment_kind)
    if user_facing and any(name.startswith("src/") for name in names) and not fragment_kinds:
        yield (
            f"Add a release note fragment under {prefix} "
            f"(for example, {prefix}<issue>.fixed.md). See {prefix}README.md."
        )
    if "breaking" in fragment_kinds and not breaking_title:
        yield (
            'Add "!" to the PR title (for example, "feat!:" or "fix!:") '
            "because this PR adds a .breaking.md fragment."
        )
    elif "added" in fragment_kinds and kind != "feat" and not breaking_title:
        yield 'Use a "feat:" PR title because this PR adds an .added.md fragment.'


def live_problems(
    body: str, tests: set[str], acceptance: str, *, head_sha: str = ""
) -> Iterator[str]:
    """Messages for live test results that are missing or not yet accepted."""
    if not tests:
        return
    names = ", ".join(f"`{name}`" for name in sorted(tests))
    results = sections(description(written(body))).get("live test results", "")
    if not COMMIT.search(results):
        yield (
            f"This PR requires live GPU tests ({names}). Add the test results and tested commit "
            f'SHA to the "## Live test results" section, or have a maintainer add '
            f"`{live_tests.WAIVED}`. See {LIVE_TESTS}"
        )
        return
    commit = f" ({head_sha[:9]})" if head_sha else ""
    if acceptance == "missing":
        yield (
            f"This PR requires live GPU tests ({names}), but the `{live_tests.PASSED}` label is "
            f"missing. Add `{live_tests.PASSED}` once the description lists passing results and "
            f"the tested commit SHA (or have a maintainer add `{live_tests.WAIVED}`). "
            f"See {ACCEPT_LIVE_TESTS}"
        )
    elif acceptance == "outdated":
        yield (
            f"`{live_tests.PASSED}` was added before the latest commit{commit} for {names}. "
            f"To approve the current head commit, remove and re-add `{live_tests.PASSED}`. "
            f"See {ACCEPT_LIVE_TESTS}"
        )
    elif acceptance == "force_pushed":
        yield (
            f"`{live_tests.PASSED}` was added before the latest force-push{commit} for {names}. "
            f"To approve the current head commit, remove and re-add `{live_tests.PASSED}`. "
            f"See {ACCEPT_LIVE_TESTS}"
        )
    elif acceptance == "no_run":
        yield (
            f"Cannot verify `{live_tests.PASSED}` for {names} because no `pull_request` workflow "
            f"run was found for the current head commit{commit}. Wait for CI to start on the "
            f"head commit, then remove and re-add `{live_tests.PASSED}`. See {ACCEPT_LIVE_TESTS}"
        )
    elif acceptance != "accepted":
        yield (
            f"The live test results for {names} require the `{live_tests.PASSED}` label. "
            f"See {ACCEPT_LIVE_TESTS}"
        )


def exemption(pull: dict[str, Any]) -> str | None:
    """Reason to skip a pull request, or None to check it."""
    if pull.get("merged"):
        return "it is already merged"
    if pull["user"]["type"] == "Bot":
        return "a bot opened it"
    if EXEMPT in {label["name"] for label in pull["labels"]}:
        return f"it has the {EXEMPT} label"
    return None


def offline(title: str, body_file: Path, files: list[str]) -> int:
    """Validate a pull request description without contacting GitHub."""
    body = body_file.read_text(encoding="utf-8")
    found = list(problems(title, body, files))
    tests = live_tests.needed(files)

    for line in found:
        print(f"- {line}")
    if tests:
        print(f"Required live-test labels: {', '.join(sorted(tests))}")
    return 1 if found else 0


def main() -> int:
    """Print each rule that the pull request breaks and return 1 if there are any."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--gate",
        action="store_true",
        help="close an open external pull request that lacks an assigned issue or exceeds PR caps",
    )
    parser.add_argument("--title", help="pull request title for offline validation")
    parser.add_argument("--body-file", type=Path, help="file containing the pull request body")
    files_group = parser.add_mutually_exclusive_group()
    files_group.add_argument("--files", nargs="+", help="changed file paths")
    files_group.add_argument("--base", help="base branch or commit for git diff")
    parser.add_argument("number", nargs="?", type=int, help="pull request number")
    args = parser.parse_args()
    offline_mode = (
        args.title is not None
        or args.body_file is not None
        or args.files is not None
        or args.base is not None
    )
    if offline_mode:
        if args.gate:
            parser.error("--gate cannot be used with offline validation")
        if args.title is None or args.body_file is None:
            parser.error("offline validation requires --title and --body-file")
        if args.files is None and args.base is None:
            parser.error("offline validation requires either --files or --base")

        if args.base is not None:
            try:
                result = subprocess.run(
                    ["git", "diff", "--name-only", f"{args.base}...HEAD"],
                    check=True,
                    capture_output=True,
                    text=True,
                )
            except (subprocess.CalledProcessError, FileNotFoundError) as error:
                parser.error(f"could not get changed files from git: {error}")
            changed_files = result.stdout.splitlines()
        else:
            changed_files = args.files

        try:
            return offline(args.title, args.body_file, changed_files)
        except OSError as error:
            parser.error(f"could not read pull request body file: {error}")

    if args.number is None:
        parser.error("provide a pull request number or use offline validation")

    number = args.number
    pull = api(f"pulls/{number}")
    reason = exemption(pull)
    if reason:
        print(f"Skipped #{number}: {reason}.")
        return 0
    if args.gate:
        return gate(number, pull)
    body = pull["body"] or ""
    files = live_tests.changed_files(number)
    require_confirmation = pull.get("author_association") not in MAINTAINERS
    found = list(
        problems(
            pull["title"],
            body,
            [file["filename"] for file in files],
            require_confirmation=require_confirmation,
        )
    )
    if require_confirmation:
        extra = list(contributor_problems(pull, body))
        if not issue_numbers(body):
            found = [item for item in found if item != MISSING_ISSUE]
        found += extra
    labels = {label["name"] for label in pull["labels"]}
    if live_tests.WAIVED not in labels:
        base_sha = pull.get("base", {}).get("sha", "")
        head_sha = pull.get("head", {}).get("sha", "")
        active = live_tests.runtime_paths(files, base_sha=base_sha, head_sha=head_sha)
        tests = live_tests.needed(active) | labels & live_tests.TESTS
        if tests:
            head_branch = pull.get("head", {}).get("ref", "")
            acceptance = (
                (
                    live_tests.acceptance_status(
                        number,
                        head_sha,
                        head_branch=head_branch,
                        base_sha=base_sha,
                        pr_paths=live_tests.paths(files),
                    )
                    if head_branch
                    else live_tests.acceptance_status(number, head_sha)
                )
                if live_tests.PASSED in labels
                else "missing"
            )
            found += live_problems(body, tests, acceptance, head_sha=head_sha)
    for line in found:
        print(f"- {line}")
    if found:
        print(f"Update #{number} to follow the contributing guide: {GUIDE}")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
