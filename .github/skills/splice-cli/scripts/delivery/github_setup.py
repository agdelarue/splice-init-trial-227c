"""Prepare GitHub for SPLICE: agent labels, a Project with the six delivery lanes, a default-branch ruleset
requiring the CI gate, and Dependabot alerts for dependency upkeep. Every subcommand previews unless --apply."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from pathlib import Path
from typing import Any

from delivery import common as splice_common

CONFIG = splice_common.CONFIG_PATH
LANES = (
    ("Draft", "GRAY", "Details or approval unresolved"),
    ("Approved", "BLUE", "Defined, approved and selected"),
    ("Working", "YELLOW", "Owning Delivery Lead executing; no PR yet"),
    ("Input needed", "RED", "Genuine human wait or blocker"),
    ("Merging", "PURPLE", "PR open: CI, repair, merge"),
    ("Done", "GREEN", "Outcome and required gates verified"),
)
# Config key: (default name, color, description).
LABELS = {
    "intake": ("agent-intake", "ededed", "New work contract awaiting Factory Assistant intake"),
    "ready": ("agent-ready", "0e8a16", "Approved and selected for agent delivery"),
    "taken": ("agent-taken", "fbca04", "Reserved: a Delivery Lead was or is being started"),
    "queued": ("queued-for-ci", "1d76db", "Proven PR in the delivery queue; only the queue step adds or removes it"),
    "fullFailure": ("ci-full-failure", "b60205", "Full CI failed on the default branch; contract for the fix"),
    "runnerFailure": (
        "ci-runner-failure",
        "d93f0b",
        "Self-hosted CI runners offline; a notification for the Factory Assistant, not a contract",
    ),
    "dependencies": ("dependencies", "0366d6", "Dependency security or upgrade work"),
    "security": ("security", "b60205", "Security fix with a handling deadline"),
    "learningsDigest": (
        "learnings-digest",
        "fbca04",
        "Closure-learnings notification for Factory Assistant triage; not a contract",
    ),
    "learningsCollected": (
        "learnings-collected",
        "c5def5",
        "Closure learnings already aggregated into a learnings digest",
    ),
    "upgrade": ("splice-upgrade", "5319e7", "SPLICE upgrade contract: dispatched only when the factory is idle, alone"),
}
# Project fields a Lead's usage record mirrors, with or without execution profiles: (name, data type).
PROFILE_FIELDS = (
    ("Tier", "SINGLE_SELECT"),
    ("Model", "TEXT"),
    ("Budget", "NUMBER"),
    ("AI credits used", "NUMBER"),
    ("Agent-min", "NUMBER"),
    ("Elapsed min", "NUMBER"),
    ("Resource coverage", "SINGLE_SELECT"),
)
# The usage record's coverage (complete or partial), as the lifecycle writes it to the Project.
COVERAGE_OPTIONS = ("Complete", "Partial")
RULESET_NAME = "splice default branch"
GITHUB_ACTIONS_APP_ID = 15368


class SetupError(RuntimeError):
    """GitHub could not be prepared safely."""


def gh(*args: str, data: dict[str, Any] | None = None, cwd: Path | None = None) -> Any:
    result = subprocess.run(
        ["gh", *args],
        input=json.dumps(data) if data is not None else None,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode:
        raise SetupError(f"gh {' '.join(args[:2])} failed: {(result.stderr or result.stdout).strip()}")
    return json.loads(result.stdout) if result.stdout.strip() else {}


def graphql(query: str, **variables: Any) -> dict[str, Any]:
    response = gh("api", "graphql", "--input", "-", data={"query": query, "variables": variables})
    if response.get("errors"):
        raise SetupError(f"GraphQL errors: {response['errors']}")
    return dict(response["data"])


def repo_of(target: Path) -> str:
    return str(gh("repo", "view", "--json", "nameWithOwner", cwd=target)["nameWithOwner"])


def load_config(target: Path) -> dict[str, Any]:
    path = target / CONFIG
    if not path.is_file():
        raise SetupError(f"{CONFIG} is missing; install SPLICE with /splice-init first")
    config = dict(json.loads(path.read_text(encoding="utf-8")))
    splice_common.check_pin(config, target)
    return config


def labels(target: Path, *, apply: bool, config: dict[str, Any] | None = None) -> int:
    repo = repo_of(target)
    names = (load_config(target) if config is None else config).get("labels", {})
    existing = {
        label["name"]: label
        for page in gh("api", f"repos/{repo}/labels?per_page=100", "--paginate", "--slurp")
        for label in page
    }
    for key, (default, color, description) in LABELS.items():
        name = names.get(key, default)
        found = existing.get(name)
        desired = {"color": color, "description": description}
        changes = {
            key: {"current": found.get(key), "proposed": value}
            for key, value in desired.items()
            if found is not None and (found.get(key) or "").lower() != value.lower()
        }
        # Descriptions are case-sensitive; hexadecimal colors are not.
        if found is not None and (found.get("description") or "") != description:
            changes["description"] = {"current": found.get("description"), "proposed": description}
        action = "create" if found is None else "update" if changes else "unchanged"
        if apply and action != "unchanged":
            gh("label", "create", name, "--repo", repo, "--color", color, "--description", description, "--force")
        print(
            json.dumps(
                {
                    "label": name,
                    "action": action,
                    "applied": apply and action != "unchanged",
                    **({"changes": changes} if changes else {}),
                    **({"proposed": desired} if found is None else {}),
                }
            )
        )
    return 0


def alerts_enabled(repo: str) -> bool:
    result = subprocess.run(
        ["gh", "api", f"repos/{repo}/vulnerability-alerts", "--include"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    statuses = re.findall(r"(?m)^HTTP/\S+\s+(\d+)", result.stdout)
    status = int(statuses[-1]) if statuses else None
    if status == 204 and result.returncode == 0:
        return True
    if status == 404:
        return False
    raise SetupError(f"cannot read Dependabot alerts: {(result.stderr or result.stdout).strip()}")


def alerts(target: Path, *, apply: bool) -> int:
    """Dependency upkeep detection: Dependabot alerts on, its automatic fix PRs off (fixes arrive as contracts)."""
    repo = repo_of(target)
    enabled = alerts_enabled(repo)
    fixes = gh("api", f"repos/{repo}/automated-security-fixes")["enabled"]
    if not isinstance(fixes, bool):
        raise SetupError("automated-security-fixes returned no boolean enabled setting")
    if apply and not enabled:
        gh("api", f"repos/{repo}/vulnerability-alerts", "--method", "PUT")
    if apply and fixes:
        gh("api", f"repos/{repo}/automated-security-fixes", "--method", "DELETE")
    print(
        json.dumps(
            {
                "dependabotAlerts": {
                    "current": enabled,
                    "proposed": True,
                    "action": "unchanged" if enabled else "enable",
                },
                "automatedSecurityFixes": {
                    "current": fixes,
                    "proposed": False,
                    "action": "disable" if fixes else "unchanged",
                },
                "applied": apply and (not enabled or fixes),
            }
        )
    )
    return 0


OWNER = """query($login:String!){repositoryOwner(login:$login){__typename id}}"""
FIELDS = """id number url title field(name:"Status"){... on ProjectV2SingleSelectField{id options{id name}}}
fields(first:100){nodes{... on ProjectV2FieldCommon{id name dataType} ... on ProjectV2SingleSelectField{
options{id name color description}}}
pageInfo{hasNextPage}}"""


def migrate_tier_field(project_id: str, field: dict[str, Any], *, apply: bool) -> dict[str, Any]:
    """Rename options in place so their IDs and item selections survive; coalesce an existing canonical option."""
    from delivery.contract import TIER_ALIASES, canonical_tier

    if field.get("name") != "Tier" or field.get("dataType") != "SINGLE_SELECT":
        return field
    options = field["options"]
    aliases = [option for option in options if option["name"] in TIER_ALIASES]
    if not aliases:
        return field
    by_name = {option["name"]: option for option in options}
    targets = {option["id"]: by_name.get(canonical_tier(option["name"]), option)["id"] for option in aliases}
    proposed = [
        {**option, "name": canonical_tier(option["name"])}
        for option in options
        if targets.get(option["id"], option["id"]) == option["id"]
    ]
    selections = []
    cursor = None
    while True:
        node = graphql(
            """query($project:ID!,$cursor:String){node(id:$project){... on ProjectV2{
            items(first:100,after:$cursor){nodes{id fieldValueByName(name:"Tier"){
            ... on ProjectV2ItemFieldSingleSelectValue{optionId name}}}
            pageInfo{hasNextPage endCursor}}}}}""",
            project=project_id,
            cursor=cursor,
        )["node"]
        if node is None:
            raise SetupError("Project Tier selections are unreadable")
        page = node["items"]
        for item in page["nodes"]:
            value = item.get("fieldValueByName")
            if value and value["optionId"] in targets:
                selections.append(
                    {
                        "item": item["id"],
                        "from": value["name"],
                        "to": canonical_tier(value["name"]),
                        "option": targets[value["optionId"]],
                        "previous_option": value["optionId"],
                    }
                )
        if not page["pageInfo"]["hasNextPage"]:
            break
        cursor = page["pageInfo"]["endCursor"]
        if not cursor:
            raise SetupError("Project Tier item pagination returned no cursor")
    print(
        json.dumps(
            {"field": "Tier", "action": "migrate", "options": proposed, "selections": selections, "applied": False}
        )
    )
    if not apply:
        return {**field, "options": proposed}
    for selection in selections:
        if selection["option"] != selection["previous_option"]:
            saved = graphql(
                """mutation($project:ID!,$item:ID!,$field:ID!,$option:String!){
                updateProjectV2ItemFieldValue(input:{projectId:$project,itemId:$item,fieldId:$field,
                value:{singleSelectOptionId:$option}}){projectV2Item{id fieldValueByName(name:"Tier"){
                ... on ProjectV2ItemFieldSingleSelectValue{optionId}}}}}""",
                project=project_id,
                item=selection["item"],
                field=field["id"],
                option=selection["option"],
            )
            item = saved["updateProjectV2ItemFieldValue"]["projectV2Item"]
            if not item or (item.get("fieldValueByName") or {}).get("optionId") != selection["option"]:
                raise SetupError(f"Project Tier selection readback mismatch for {selection['item']}")
    graphql(
        """mutation($field:ID!,$options:[ProjectV2SingleSelectFieldOptionInput!]){
        updateProjectV2Field(input:{fieldId:$field,singleSelectOptions:$options}){
        projectV2Field{... on ProjectV2SingleSelectField{id}}}}""",
        field=field["id"],
        options=[{key: option[key] for key in ("id", "name", "color", "description")} for option in proposed],
    )
    saved = graphql(
        """query($field:ID!){node(id:$field){... on ProjectV2SingleSelectField{
        options{id name color description}}}}""",
        field=field["id"],
    )["node"]
    if not saved or saved["options"] != proposed:
        raise SetupError("Project Tier options readback mismatch")
    print(json.dumps({"field": "Tier", "action": "migrated", "applied": True}))
    return {**field, "options": proposed}


def migrate_project_tiers(config: dict[str, Any], *, apply: bool) -> None:
    project = config.get("project")
    if not isinstance(project, dict) or not project.get("id"):
        return
    node = graphql(
        """query($project:ID!){node(id:$project){... on ProjectV2{
        field(name:"Tier"){... on ProjectV2SingleSelectField{id name dataType options{id name color description}}}
        }}}""",
        project=project["id"],
    )["node"]
    if node is None:
        raise SetupError("configured Project is unavailable for Tier migration")
    if node.get("field"):
        migrate_tier_field(project["id"], node["field"], apply=apply)


def profile_fields(config: dict[str, Any]) -> list[dict[str, Any]]:
    """The Project fields the usage record mirrors, with single-select options: the configured tiers, else the
    default tiers routine, standard and critical."""
    from delivery.contract import DEFAULT_TIERS, canonical_profiles

    profiles = config.get("executionProfiles")
    try:
        canonical = canonical_profiles(profiles)
        tiers = canonical["tiers"] if canonical is not None else DEFAULT_TIERS
    except ValueError as error:
        raise SetupError(str(error)) from error
    options = {"Tier": [str(name) for name in tiers], "Resource coverage": list(COVERAGE_OPTIONS)}
    return [
        {"name": name, "dataType": kind, **({"options": options[name]} if name in options else {})}
        for name, kind in PROFILE_FIELDS
    ]


def usage_field_status(config: dict[str, Any]) -> tuple[bool, str]:
    """doctor's `usage-fields`: the configured Project has every usage field with its type and options."""
    project = config.get("project")
    if not isinstance(project, dict) or not project.get("id"):
        return False, "no Project configured (see the project check)"
    query = """query($project:ID!){node(id:$project){... on ProjectV2{fields(first:100){nodes{
      ... on ProjectV2FieldCommon{name dataType} ... on ProjectV2SingleSelectField{options{name}}}
      pageInfo{hasNextPage}}}}}"""
    try:
        plan = plan_fields(profile_fields(config), existing_fields(graphql(query, project=project["id"])["node"] or {}))
    except (SetupError, KeyError, TypeError) as error:
        return False, f"the Project's fields are unreadable: {error}"
    problems = [
        f"{item['name']} is missing" if item["action"] == "create" else f"{item['name']} {item['note']}"
        for item in plan
        if item["action"] != "unchanged"
    ]
    if problems:
        return False, "; ".join(
            problems
        ) + " (usage records skip them; github-setup project --apply creates missing ones)"
    return True, "every usage field is present"


def plan_fields(wanted: list[dict[str, Any]], existing: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What to do for each wanted field given the Project's fields: create it, keep it, or report a mismatch (never
    changed here: replacing options or a type would clear values already set)."""
    current = {str(field["name"]): field for field in existing if field.get("name")}
    plan = []
    for field in wanted:
        found = current.get(field["name"])
        if found is None:
            plan.append({**field, "action": "create"})
        elif found.get("dataType") != field["dataType"]:
            note = f"is {found.get('dataType')}, not {field['dataType']}; values of this field are skipped"
            plan.append({"name": field["name"], "action": "mismatch", "note": note})
        elif missing := [
            name for name in field.get("options", []) if name not in {o["name"] for o in found["options"]}
        ]:
            note = f"lacks options {', '.join(missing)}; add them in the Project settings"
            plan.append({"name": field["name"], "action": "mismatch", "note": note})
        else:
            plan.append({"name": field["name"], "action": "unchanged"})
    return plan


def ensure_fields(project_id: str, plan: list[dict[str, Any]], *, apply: bool) -> None:
    """Create the planned missing fields (with --apply) and print one line per field."""
    for item in plan:
        if apply and item["action"] == "create":
            options = [{"name": name, "color": "GRAY", "description": ""} for name in item.get("options", [])]
            graphql(
                """mutation($project:ID!,$name:String!,$type:ProjectV2CustomFieldType!,
                $options:[ProjectV2SingleSelectFieldOptionInput!]){createProjectV2Field(input:{projectId:$project,
                dataType:$type,name:$name,singleSelectOptions:$options}){
                projectV2Field{... on ProjectV2FieldCommon{id}}}}""",
                project=project_id,
                name=item["name"],
                type=item["dataType"],
                options=options or None,
            )
        shown = {key: value for key, value in item.items() if key in {"name", "action", "note", "options"}}
        print(json.dumps({"field": shown.pop("name"), **shown, "applied": apply and item["action"] == "create"}))


def _project(login: str, kind: str, number: int) -> dict[str, Any]:
    root = "user" if kind == "User" else "organization"
    data = graphql(
        f"query($login:String!,$number:Int!){{{root}(login:$login){{projectV2(number:$number){{{FIELDS}}}}}}}",
        login=login,
        number=number,
    )
    project = (data.get(root) or {}).get("projectV2")
    if project is None:
        raise SetupError(f"Project {number} not found for {login}")
    return dict(project)


def existing_fields(project: dict[str, Any]) -> list[dict[str, Any]]:
    fields = project.get("fields") or {"nodes": [], "pageInfo": {"hasNextPage": False}}
    if fields["pageInfo"]["hasNextPage"]:
        raise SetupError("The Project has more than 100 fields; its fields cannot be checked")
    return [{**node, "options": node.get("options") or []} for node in fields["nodes"] if node.get("name")]


def status_board(view: dict[str, Any], status_id: str) -> bool:
    return view["layout"] == "BOARD_LAYOUT" and [field["id"] for field in view["verticalGroupByFields"]["nodes"]] == [
        status_id
    ]


def has_status_board(project_id: str, status_id: str) -> bool:
    cursor = None
    while True:
        node = graphql(
            """query($project:ID!,$cursor:String){node(id:$project){... on ProjectV2{
            views(first:100,after:$cursor){nodes{id name layout
            verticalGroupByFields(first:100){nodes{... on ProjectV2FieldCommon{id name}}}}
            pageInfo{hasNextPage endCursor}}}}}""",
            project=project_id,
            cursor=cursor,
        )["node"]
        if node is None:
            raise SetupError("the configured Project is unavailable")
        views = node["views"]
        if any(status_board(view, status_id) for view in views["nodes"]):
            return True
        if not views["pageInfo"]["hasNextPage"]:
            return False
        cursor = views["pageInfo"]["endCursor"]
        if not cursor:
            raise SetupError("Project views pagination returned no cursor")


def auto_add_subissues_guidance(project: dict[str, Any], *, setup: bool = False) -> dict[str, str] | None:
    url = project.get("url", "")
    cursor = None
    note = ""
    try:
        while True:
            current = graphql(
                """query($project:ID!,$cursor:String){node(id:$project){... on ProjectV2{url
                workflows(first:100,after:$cursor){nodes{name enabled number}
                pageInfo{hasNextPage endCursor}}}}}""",
                project=project["id"],
                cursor=cursor,
            )["node"]
            url = current["url"]
            workflows = current["workflows"]
            workflow = next(
                (item for item in workflows["nodes"] if item["name"] == "Auto-add sub-issues to project"), None
            )
            if workflow is not None:
                if workflow["enabled"] is False:
                    return None
                if workflow["enabled"] is not True:
                    raise SetupError("workflow enabled state is unreadable")
                number = workflow.get("number")
                url += f"/workflows/{number}" if type(number) is int else "/workflows"
                break
            if not workflows["pageInfo"]["hasNextPage"]:
                return None
            cursor = workflows["pageInfo"]["endCursor"]
            if not cursor:
                raise SetupError("Project workflows pagination returned no cursor")
    except (SetupError, KeyError, TypeError, json.JSONDecodeError, subprocess.TimeoutExpired) as error:
        # Workflow visibility is advisory, never a readiness check.
        if not setup:
            return None
        url += "/workflows"
        note = f"Workflow state unreadable ({error}); check it manually. "
    return {
        "recommendation": "auto-add-sub-issues",
        "detail": note + 'In the Project\'s Workflows settings, turn off "Auto-add sub-issues to project": '
        f"it creates cards that aren't contracts, outside the delivery lanes. {url}",
    }


def ensure_board(current: dict[str, Any], login: str, kind: str, *, apply: bool) -> None:
    found = has_status_board(current["id"], current["field"]["id"])
    print(
        json.dumps(
            {
                "view": "Board",
                "layout": "board",
                "columns": "Status",
                "action": "unchanged" if found else "create",
                "applied": False,
            }
        )
    )
    if found or not apply:
        return
    scope = "users" if kind == "User" else "orgs"
    endpoint = f"{scope}/{login}/projectsV2/{current['number']}"
    fields = [
        field
        for page in gh(
            "api", f"{endpoint}/fields?per_page=100", "--paginate", "--slurp", "-H", "X-GitHub-Api-Version: 2026-03-10"
        )
        for field in page
        if field["name"] == "Status"
        and field["data_type"] == "single_select"
        and field.get("node_id") == current["field"]["id"]
    ]
    if len(fields) != 1 or type(fields[0]["id"]) is not int:
        raise SetupError("cannot identify the Project's numeric Status field ID")
    made = gh(
        "api",
        f"{endpoint}/views",
        "--method",
        "POST",
        "--input",
        "-",
        "-H",
        "X-GitHub-Api-Version: 2026-03-10",
        data={"name": "Board", "layout": "board", "vertical_group_by": [fields[0]["id"]]},
    )
    saved = graphql(
        """query($view:ID!){node(id:$view){... on ProjectV2View{
        id name layout verticalGroupByFields(first:100){nodes{... on ProjectV2FieldCommon{id name}}}}}}""",
        view=made["node_id"],
    )["node"]
    if not saved or saved["name"] != "Board" or not status_board(saved, current["field"]["id"]):
        raise SetupError("Board readback does not match board layout and Status columns")
    print(json.dumps({"view": "Board", "action": "created", "applied": True}))


def project_status(config: dict[str, Any]) -> tuple[bool, str]:
    recorded = config.get("project")
    if not isinstance(recorded, dict) or not recorded.get("id") or not (recorded.get("statusField") or {}).get("id"):
        return False, "not configured (lanes unavailable); preview github-setup project"
    try:
        current = graphql(
            """query($project:ID!){node(id:$project){... on ProjectV2{id title number url
            field(name:"Status"){... on ProjectV2SingleSelectField{id options{id name}}}}}}""",
            project=recorded["id"],
        )["node"]
        if not current:
            raise SetupError("configured Project is unavailable")
        identity = f"{current['title']} (#{current['number']}) {current['url']}"
        wanted = [lane for lane, _, _ in LANES]
        field = current.get("field") or {}
        options = field.get("options") or []
        names = [option["name"] for option in options]
        configured = recorded["statusField"].get("options") or {}
        if (
            names != wanted
            or field.get("id") != recorded["statusField"]["id"]
            or any(configured.get(option["name"]) != option["id"] for option in options)
        ):
            return (
                False,
                f"{identity}: differing Status options {names}; expected {wanted}; "
                "use the explicit upgrade migration for earlier SPLICE lanes; "
                "use github-setup project --new without a number to create a new SPLICE Project",
            )
        leftovers = [name for name in configured if name not in wanted]
        leftover_note = (
            f"; ignored leftover configuration keys: {', '.join(leftovers)}; "
            "remove through an ordinary cleanup contract in the normal delivery queue"
            if leftovers
            else ""
        )
        if not has_status_board(recorded["id"], recorded["statusField"]["id"]):
            return False, f"{identity}: no Board view grouped by Status; preview github-setup project"
        return True, identity + leftover_note
    except (SetupError, KeyError, TypeError) as error:
        return False, f"Project unreadable: {error}; preview github-setup project"


def project(
    target: Path,
    *,
    apply: bool,
    number: int | None,
    title: str | None,
    new: bool = False,
    config: dict[str, Any] | None = None,
) -> int:
    repo = repo_of(target)
    title = title if title is not None else f"SPLICE - {repo.rsplit('/', 1)[-1]}"
    login = repo.split("/", 1)[0]
    owner = graphql(OWNER, login=login)["repositoryOwner"]
    repository_id = gh("api", f"repos/{repo}")["node_id"]
    created = False
    settings = load_config(target) if config is None else config
    recorded = settings.get("project")
    maintaining = (
        not new
        and isinstance(recorded, dict)
        and bool(recorded.get("number"))
        and (number is None or number == int(recorded["number"]))
    )
    wanted_fields = profile_fields(settings)
    if number is None and isinstance(recorded, dict) and recorded.get("number"):
        if new:
            print(json.dumps({"project": recorded.get("url"), "action": "replace-recorded", "applied": apply}))
        else:
            number = int(recorded["number"])
            login = recorded.get("owner") or login
            owner = graphql(OWNER, login=login)["repositoryOwner"]
    if number is None:
        if not apply:
            print(json.dumps({"project": title, "action": "create", "owner": login, "applied": False}))
            print(json.dumps({"statusOptions": [lane for lane, _, _ in LANES], "action": "set", "applied": False}))
            ensure_fields("", plan_fields(wanted_fields, []), apply=False)
            print(
                json.dumps(
                    {"view": "Board", "layout": "board", "columns": "Status", "action": "create", "applied": False}
                )
            )
            return 0
        made = graphql(
            """mutation($owner:ID!,$title:String!,$repo:ID!){createProjectV2(input:{ownerId:$owner,title:$title,
            repositoryId:$repo}){projectV2{number}}}""",
            owner=owner["id"],
            title=title,
            repo=repository_id,
        )
        number = int(made["createProjectV2"]["projectV2"]["number"])
        created = True
    current = _project(login, owner["__typename"], number)
    field = current.get("field")
    names = [option["name"] for option in (field or {}).get("options", [])]
    wanted = [lane for lane, _, _ in LANES]
    reinstall = not created and not maintaining
    if reinstall:
        field_plan = plan_fields(wanted_fields, existing_fields(current))
        if not field or names != wanted or any(item["action"] != "unchanged" for item in field_plan):
            raise SetupError(
                "The numbered Project must already have exactly SPLICE's six lanes and required fields; "
                "omit the Project number to create a new SPLICE Project"
            )
        if not has_status_board(current["id"], field["id"]):
            raise SetupError(
                "The numbered Project must already have a Board grouped by Status; "
                "omit the Project number to create a new SPLICE Project"
            )
    elif not field or (not created and names != wanted):
        raise SetupError(
            "The configured Project must have exactly SPLICE's six Status lanes; "
            "use the explicit upgrade migration for earlier SPLICE lanes"
        )
    if created:
        if names != wanted:
            graphql(
                """mutation($field:ID!,$options:[ProjectV2SingleSelectFieldOptionInput!]){updateProjectV2Field(
                input:{fieldId:$field,singleSelectOptions:$options}){
                projectV2Field{... on ProjectV2SingleSelectField{id}}}}""",
                field=field["id"],
                options=[{"name": lane, "color": color, "description": text} for lane, color, text in LANES],
            )
            current = _project(login, owner["__typename"], number)
    print(
        json.dumps(
            {
                "project": current["url"],
                "name": current["title"],
                "number": current["number"],
                "action": "created" if created else "use",
                "applied": apply,
            }
        )
    )
    current_fields = existing_fields(current)
    usage_fields = (
        current_fields
        if reinstall
        else [migrate_tier_field(current["id"], usage_field, apply=apply) for usage_field in current_fields]
    )
    migrated_fields = {
        before["name"] for before, after in zip(current_fields, usage_fields, strict=True) if before != after
    }
    field_plan = [
        item
        for item in plan_fields(wanted_fields, usage_fields)
        if item["name"] not in migrated_fields or item["action"] != "unchanged"
    ]
    if not apply:
        print(
            json.dumps({"statusOptions": wanted, "action": "set" if names != wanted else "unchanged", "applied": False})
        )
        ensure_fields(current["id"], field_plan, apply=False)
        if not reinstall:
            ensure_board(current, login, owner["__typename"], apply=False)
        return 0
    if maintaining:
        graphql(
            """mutation($project:ID!,$repo:ID!){linkProjectV2ToRepository(input:{projectId:$project,repositoryId:$repo})
            {repository{id}}}""",
            project=current["id"],
            repo=repository_id,
        )
    options = {option["name"]: option["id"] for option in current["field"]["options"]}
    if [name for name in options] != wanted:
        raise SetupError(f"Status options readback mismatch: {list(options)}")
    config = load_config(target)
    config["project"] = {
        "owner": login,
        "number": number,
        "id": current["id"],
        "url": current["url"],
        "statusField": {"id": current["field"]["id"], "options": options},
    }
    (target / CONFIG).write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"config": str(CONFIG), "action": "project recorded", "applied": True}))
    ensure_fields(current["id"], field_plan, apply=True)
    if not reinstall:
        ensure_board(current, login, owner["__typename"], apply=True)
    if not reinstall or has_status_board(current["id"], current["field"]["id"]):
        guidance = auto_add_subissues_guidance(current, setup=True)
        if guidance is not None:
            print(json.dumps(guidance))
    return 0


def splice_rules(gate: str) -> list[dict[str, Any]]:
    """The default-branch rules SPLICE relies on: no deletion or force push, PRs merged by squash, the gate required."""
    return [
        {"type": "deletion"},
        {"type": "non_fast_forward"},
        {
            "type": "pull_request",
            "parameters": {
                "required_approving_review_count": 0,
                "dismiss_stale_reviews_on_push": False,
                "require_code_owner_review": False,
                "require_last_push_approval": False,
                "required_review_thread_resolution": False,
                "allowed_merge_methods": ["squash"],
            },
        },
        {
            "type": "required_status_checks",
            "parameters": {
                "strict_required_status_checks_policy": True,
                "required_status_checks": [{"context": gate, "integration_id": GITHUB_ACTIONS_APP_ID}],
            },
        },
    ]


def adopted(existing: dict[str, Any], gate: str) -> tuple[dict[str, Any], list[str]]:
    """An existing ruleset requiring exactly the gate: its required checks are replaced, its other rules kept, and
    SPLICE's rules it lacks added. Returns the body to PUT and the rule types added."""
    wanted = splice_rules(gate)
    rules, added = [], []
    for rule in existing.get("rules") or []:
        if rule.get("type") == "required_status_checks":
            parameters = {**(rule.get("parameters") or {}), **wanted[-1]["parameters"]}
            rule = {"type": "required_status_checks", "parameters": parameters}
        rules.append(rule)
    present = {rule.get("type") for rule in rules}
    for rule in wanted:
        if rule["type"] not in present:
            rules.append(rule)
            added.append(str(rule["type"]))
    keys = ("name", "target", "enforcement", "conditions", "bypass_actors")
    return {**{key: existing[key] for key in keys if key in existing}, "rules": rules}, added


TAG_RULESET_NAME = "splice release tags"


def tag_ruleset_body() -> dict[str, Any]:
    """Release and preview tags (`v*`) are created once and never moved or deleted; creating them stays allowed, so
    preview tagging and promote keep working."""
    return {
        "name": TAG_RULESET_NAME,
        "target": "tag",
        "enforcement": "active",
        "conditions": {"ref_name": {"include": ["refs/tags/v*"], "exclude": []}},
        "rules": [{"type": "update"}, {"type": "deletion"}],
    }


def release_protection(target: Path, repo: str, *, apply: bool) -> None:
    """For a repository holding SPLICE's source: the `v*` tag ruleset and GitHub immutable releases, created or
    updated in place."""
    rulesets = [item for item in gh("api", f"repos/{repo}/rulesets") if item.get("name") == TAG_RULESET_NAME]
    action = "update" if rulesets else "create"
    if apply:
        if rulesets:
            gh(
                "api",
                f"repos/{repo}/rulesets/{rulesets[0]['id']}",
                "--method",
                "PUT",
                "--input",
                "-",
                data=tag_ruleset_body(),
            )
        else:
            gh("api", f"repos/{repo}/rulesets", "--method", "POST", "--input", "-", data=tag_ruleset_body())
    print(
        json.dumps(
            {
                "ruleset": TAG_RULESET_NAME,
                "tags": "v*",
                "refuses": ["update", "deletion"],
                "action": action,
                "applied": apply,
            }
        )
    )
    enabled = bool(gh("api", f"repos/{repo}/immutable-releases").get("enabled"))
    if apply and not enabled:
        gh("api", f"repos/{repo}/immutable-releases", "--method", "PUT")
    print(
        json.dumps(
            {
                "immutableReleases": "enable",
                "action": "unchanged" if enabled else "enable",
                "applied": apply and not enabled,
            }
        )
    )


def release_tag_status(target: Path, repo: str) -> tuple[bool, str]:
    """doctor's `release-tags` for a repository holding SPLICE's source: the tag ruleset refuses updating and deleting
    `v*` tags, and immutable releases are on."""
    problems = []
    found = [item for item in gh("api", f"repos/{repo}/rulesets") if item.get("name") == TAG_RULESET_NAME]
    detail = gh("api", f"repos/{repo}/rulesets/{found[0]['id']}") if found else {}
    rules = {rule.get("type") for rule in detail.get("rules") or []}
    includes = ((detail.get("conditions") or {}).get("ref_name") or {}).get("include") or []
    if (
        not found
        or detail.get("target") != "tag"
        or detail.get("enforcement") != "active"
        or "refs/tags/v*" not in includes
        or not {"update", "deletion"} <= rules
        or "creation" in rules
    ):
        problems.append(f"no active `{TAG_RULESET_NAME}` ruleset refusing update and deletion of v* tags")
    if not gh("api", f"repos/{repo}/immutable-releases").get("enabled"):
        problems.append("immutable releases are off")
    if problems:
        return False, "; ".join(problems) + " (splice.py github-setup ruleset previews the fix)"
    return True, "v* tags cannot be moved or deleted; releases are immutable"


def gate_workflow_present(target: Path, config: dict[str, Any], branch: str) -> None:
    """Requiring the gate before the default branch runs it would block every merge, the one wiring it included: the
    PR workflow calling SPLICE's gate must be on origin/<default branch> first."""
    workflow = str((config.get("ci") or {}).get("workflow") or splice_common.DEFAULTS["ci"]["workflow"])
    shown = subprocess.run(
        ["git", "-C", str(target), "show", f"origin/{branch}:{workflow}"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    from delivery.kit import splice_calls

    if shown.returncode or not any(match["file"] == "splice-gate.yml" for match in splice_calls(shown.stdout)):
        raise SetupError(
            f"origin/{branch} has no {workflow} calling SPLICE's gate yet: merge the workflow wiring first (fetch "
            "origin if it already merged), then require the gate"
        )


def ruleset(target: Path, *, apply: bool) -> int:
    """Require exactly the gate on the default branch. An existing repository ruleset that requires status checks is
    updated in place (never a second ruleset): its required checks become the gate. Otherwise SPLICE's ruleset is
    created or updated. Organization rulesets and classic branch protection are reported, never changed here."""
    from delivery import wiring

    repo = repo_of(target)
    config = load_config(target)
    gate = config.get("ci", {}).get("gateJob", splice_common.DEFAULTS["ci"]["gateJob"])
    branch = str(config.get("defaultBranch") or splice_common.DEFAULTS["defaultBranch"])
    gate_workflow_present(target, config, branch)
    try:
        found = wiring.required_checks(repo, branch, cwd=target)
    except wiring.RulesetPlanUnavailable as error:
        print(json.dumps({"ruleset": RULESET_NAME, "warning": True, "detail": str(error), "applied": False}))
        return 0
    if found is None:
        raise SetupError(wiring.required_check(gate, found)[1])
    for other in found["rulesets"]:
        if other["source"] != "Repository" and set(other["contexts"]) != {gate}:
            note = "an organization ruleset: ask an organization admin to require only the gate"
            print(json.dumps({"ruleset": other["id"], "requires": other["contexts"], "action": "report", "note": note}))
    if set(found["classic"]) - {gate}:
        note = "classic branch protection: remove these required checks in the repository's branch settings"
        print(json.dumps({"protection": branch, "requires": found["classic"], "action": "report", "note": note}))
    owned = [other for other in found["rulesets"] if other["source"] == "Repository"]
    if owned:
        for other in owned:
            current = gh("api", f"repos/{repo}/rulesets/{other['id']}")
            body, added = adopted(current, gate)
            changed = set(other["contexts"]) != {gate} or bool(added)
            if apply and changed:
                gh("api", f"repos/{repo}/rulesets/{other['id']}", "--method", "PUT", "--input", "-", data=body)
            record = {
                "ruleset": current.get("name", other["id"]),
                "requiredCheck": gate,
                "was": other["contexts"],
                "added": added,
                "action": "update" if changed else "unchanged",
                "applied": apply and changed,
            }
            print(json.dumps(record))
        if splice_common.splice_source(target):
            release_protection(target, repo, apply=apply)
        return 0
    body = {
        "name": RULESET_NAME,
        "target": "branch",
        "enforcement": "active",
        "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
        "rules": splice_rules(gate),
    }
    existing = [item for item in gh("api", f"repos/{repo}/rulesets") if item.get("name") == RULESET_NAME]
    action = "update" if existing else "create"
    if apply:
        if existing:
            gh("api", f"repos/{repo}/rulesets/{existing[0]['id']}", "--method", "PUT", "--input", "-", data=body)
        else:
            gh("api", f"repos/{repo}/rulesets", "--method", "POST", "--input", "-", data=body)
    print(json.dumps({"ruleset": RULESET_NAME, "requiredCheck": gate, "action": action, "applied": apply}))
    if splice_common.splice_source(target):
        release_protection(target, repo, apply=apply)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="splice.py github-setup", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("labels", "project", "ruleset", "alerts"):
        command = sub.add_parser(name)
        command.add_argument("--target", type=Path, default=Path.cwd())
        command.add_argument("--apply", action="store_true")
        if name in {"labels", "project"}:
            command.add_argument("--proposed-config", help="Installation configuration JSON, for previews only")
        if name == "project":
            command.add_argument("--number", type=int, help="Reinstall onto an unchanged SPLICE-shaped Project")
            command.add_argument("--title")
            command.add_argument("--new", action="store_true", help="Create a new Project even if one is recorded")
    args = parser.parse_args(argv)
    try:
        target = args.target.resolve()
        # Refuses a missing configuration or a SPLICE version other than the repository's pin before any GitHub call.
        config = None
        if proposed := getattr(args, "proposed_config", None):
            if args.apply or (target / CONFIG).exists():
                raise SetupError("--proposed-config is only for a preview before installation")
            config = json.loads(proposed)
            if not isinstance(config, dict) or config.get("schemaVersion") != 1:
                raise SetupError("--proposed-config must be a schemaVersion 1 configuration object")
        else:
            load_config(target)
        if args.command == "labels":
            return labels(target, apply=args.apply, config=config)
        if args.command == "project":
            return project(
                target,
                apply=args.apply,
                number=args.number,
                title=args.title,
                new=args.new,
                config=config,
            )
        if args.command == "alerts":
            return alerts(target, apply=args.apply)
        return ruleset(target, apply=args.apply)
    except (SetupError, splice_common.BlockedError, OSError, ValueError, KeyError) as error:
        print(json.dumps({"error": str(error)}))
        return 2
