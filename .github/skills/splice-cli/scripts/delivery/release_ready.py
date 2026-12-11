"""Release-ready notifications and exact, human-authored release requests."""

from __future__ import annotations

import json
import re
from typing import Any

from delivery import ci
from delivery.common import BlockedError, Gh
from delivery.github import Settings

KEY = re.compile(r"^<!-- splice-release-ready (\{[^\n]+\}) -->$", re.M)


def identity(body: str) -> dict[str, Any] | None:
    found = KEY.findall(body)
    if len(found) != 1:
        return None
    try:
        value = json.loads(found[0])
    except ValueError:
        return None
    if (
        not isinstance(value, dict)
        or set(value) != {"version", "preview", "commit", "run"}
        or not isinstance(value["version"], str)
        or not isinstance(value["preview"], str)
        or not isinstance(value["commit"], str)
        or ci.RELEASE_TAG.fullmatch(value["version"]) is None
        or ci.PREVIEW_TAG.fullmatch(value["preview"]) is None
        or value["preview"].split("-preview.")[0] != value["version"]
        or re.fullmatch(r"[0-9a-f]{40}", value["commit"]) is None
        or type(value["run"]) is not int
        or value["run"] <= 0
    ):
        return None
    return value


def trusted(settings: Settings, author: str) -> bool:
    return author.lower() in {login.lower() for login in settings.trusted_authors}


def notification(issue: dict[str, Any]) -> dict[str, Any] | None:
    author = issue.get("user") or {}
    if "pull_request" in issue or author.get("login") != "github-actions[bot]" or author.get("type") != "Bot":
        return None
    return identity(issue.get("body") or "")


def candidate(subject: dict[str, Any]) -> dict[str, Any]:
    return {key: subject[key] for key in ("version", "preview", "commit", "run")}


def newest(github: Gh, config: ci.CiConfig, version: str) -> dict[str, Any]:
    tags = ci.version_tags(github)
    previews = sorted(
        (tag for tag in tags if tag["preview"] is not None and ci.version_name(tag["version"]) == version),
        key=lambda tag: tag["preview"],
        reverse=True,
    )
    for tag in previews:
        # A newer preview can have failed version or full-run checks; only qualifying previews supersede.
        try:
            subject = ci.promote_subject(github, config, tag["name"], tags)
        except BlockedError:
            continue
        if ci.preview_qualifies(github, config, subject):
            return candidate(subject)
    raise BlockedError(f"No preview qualifies yet for {version}")


def body(github: Gh, subject: dict[str, Any]) -> str:
    base = f"https://github.com/{github.repo}"
    return (
        f"<!-- splice-release-ready {json.dumps(subject, sort_keys=True)} -->\n"
        f"Release **{subject['version']}** is ready.\n\n"
        f"- Preview: [{subject['preview']}]({base}/releases/tag/{subject['preview']})\n"
        f"- Commit: [{subject['commit']}]({base}/commit/{subject['commit']})\n"
        f"- Full run: {ci.run_url(github, subject['run'])}\n\n"
        "A trusted human can release this preview by commenting exactly `/promote` "
        "(no surrounding text or whitespace).\n"
    )


def notify(github: Gh, config: ci.CiConfig, run_id: int) -> dict[str, Any]:
    run = github.api(f"repos/{github.repo}/actions/runs/{run_id}")
    if (
        not ci.full_subject(github, config, run, ci.FULL_EVENTS)
        or run.get("status") != "completed"
        or run.get("conclusion") != "success"
        or (validated := ci.FULL_TITLE.fullmatch(run.get("display_title", ""))) is None
    ):
        return {"state": "skipped", "reason": "Not a successful untargeted full run"}
    tags = ci.version_tags(github)
    tagged = [
        tag
        for tag in tags
        if tag["preview"] is not None
        and tag["commit"] == validated[1]
        and (recorded := ci.full_run_line(github).search(tag["message"])) is not None
        and int(recorded[1]) == run_id
    ]
    if not tagged:
        return {"state": "skipped", "reason": "This run tagged no preview"}
    subject = ci.qualified_subject(github, config, tagged[0]["name"])
    wanted = newest(github, config, subject["version"])
    issues = [
        issue
        for issue in ci._pages(github, f"repos/{github.repo}/issues?state=all")
        if (named := notification(issue)) is not None and named["version"] == wanted["version"]
    ]
    if len(issues) > 1:
        raise BlockedError(f"Multiple release-ready issues for {wanted['version']}")
    data = {"title": f"Release ready: {wanted['version']}", "body": body(github, wanted)}
    if issues:
        issue = issues[0]
        named = notification(issue)
        if named == wanted or issue["state"] != "open":
            return {"state": "unchanged", "issue": issue["number"]}
        # Reconciliation never downgrades even if an older event arrives after a newer notification.
        if int(named["preview"].split("-preview.")[1]) > int(wanted["preview"].split("-preview.")[1]):
            raise BlockedError("Release-ready issue names a newer preview than the qualifying candidate")
        github.api(f"repos/{github.repo}/issues/{issue['number']}", data, method="PATCH")
        return {"state": "updated", "issue": issue["number"]}
    created = github.api(f"repos/{github.repo}/issues", data)
    return {"state": "created", "issue": created["number"]}


def promote(
    github: Gh,
    config: ci.CiConfig,
    settings: Settings,
    event: dict[str, Any],
    run_id: int,
    *,
    publisher: Gh | None = None,
) -> dict[str, Any]:
    issue, comment = event.get("issue") or {}, event.get("comment") or {}
    bound = notification(issue)
    if (
        event.get("action") != "created"
        or comment.get("body") != "/promote"
        or issue.get("state") != "open"
        or not bound
    ):
        return {"state": "ignored"}
    path = f"repos/{github.repo}/issues/{int(issue['number'])}"
    author = comment["user"]["login"]

    def current() -> None:
        live = github.api(path)
        if live.get("state") != "open" or notification(live) != bound:
            raise BlockedError("Release-ready candidate changed; a new /promote comment is required")
        if newest(github, config, bound["version"]) != bound:
            raise BlockedError("Preview was superseded; a new /promote comment is required")

    try:
        if not trusted(settings, author) or comment["user"].get("type") == "Bot":
            raise BlockedError(f"Comment author {author} is not a trusted human release author")
        verified = candidate(ci.qualified_subject(github, config, bound["preview"]))
        if verified != bound:
            raise BlockedError("Issue preview identity does not match the tag's commit and recorded full run")
        current()
        result = ci.promote(publisher or github, config, bound["preview"], "minor", run_id, before_publish=current)
    except BlockedError as error:
        github.api(path + "/comments", {"body": f"Release refused: {ci.issue_text(str(error))}"})
        raise
    base = f"https://github.com/{github.repo}"
    github.api(
        path + "/comments",
        {
            "body": (
                f"Released {bound['preview']} ({bound['commit']}, full run {ci.run_url(github, bound['run'])}) "
                f"at the request of {ci.issue_text(author)}: {comment['html_url']}\n\n"
                f"Tag: {base}/tree/{result['version']}\nRelease: {result['url']}"
            )
        },
    )
    github.api(path, {"state": "closed", "state_reason": "completed"}, method="PATCH")
    return result
