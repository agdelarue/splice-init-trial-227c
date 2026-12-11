"""Explicit, preview-bound upgrades of SPLICE's own lanes; never used by ordinary record or lane readers."""

from __future__ import annotations

import hashlib
import json
import re
from typing import TYPE_CHECKING, Any

from delivery import common, github_setup

# These are write-migration inputs, not aliases accepted by any reader.
UPGRADE_LANES = dict(
    zip(("Not ready", "Ready", "Running", "Needs input", "Merging", "Completed"), common.LANES, strict=True)
)
if TYPE_CHECKING:
    from delivery.lifecycle import Context
# The record schema currently defines only these two lane-valued paths. Quoted reports and extension payloads
# are not records and must not be recursively text-replaced.
RECORD_LANE_PATHS = frozenset({("from",), ("to",)})
MARKER = "<!-- splice-delivery:v1 -->"


def record_edit(body: str, *, issue: int | None = None) -> tuple[str, set[str]]:
    """Replace only schema-defined JSON string value spans, preserving every other byte."""
    match = re.fullmatch(re.escape(MARKER) + r"\n```json\n(.*)\n```\n?", body, re.DOTALL)
    if match is None:
        raise github_setup.SetupError("malformed marked delivery record in migration")
    text = match[1]
    decoder = json.JSONDecoder()
    changes: list[tuple[int, int, str]] = []
    sources: set[str] = set()

    def whitespace(pos: int) -> int:
        while pos < len(text) and text[pos].isspace():
            pos += 1
        return pos

    def value(pos: int, path: tuple[str, ...]) -> int:
        pos = whitespace(pos)
        if text[pos] == "{":
            pos = whitespace(pos + 1)
            keys: set[str] = set()
            while text[pos] != "}":
                key, end = decoder.raw_decode(text, pos)
                if not isinstance(key, str) or key in keys:
                    raise ValueError("duplicate or invalid record key")
                keys.add(key)
                pos = whitespace(end)
                if text[pos] != ":":
                    raise ValueError("missing colon")
                pos = whitespace(value(pos + 1, (*path, key)))
                if text[pos] != ",":
                    break
                pos = whitespace(pos + 1)
            if text[pos] != "}":
                raise ValueError("unclosed object")
            return pos + 1
        if text[pos] == "[":
            pos = whitespace(pos + 1)
            while text[pos] != "]":
                pos = whitespace(value(pos, (*path, "[]")))
                if text[pos] != ",":
                    break
                pos = whitespace(pos + 1)
            if text[pos] != "]":
                raise ValueError("unclosed array")
            return pos + 1
        item, end = decoder.raw_decode(text, pos)
        if path in RECORD_LANE_PATHS:
            if not isinstance(item, str) or item not in UPGRADE_LANES and item not in common.LANES:
                raise ValueError(f"unmapped lane at {'.'.join(path)}")
            target = UPGRADE_LANES.get(item, item)
            if item != target:
                sources.add(item)
                changes.append((pos, end, json.dumps(target)))
        return end

    try:
        if whitespace(value(0, ())) != len(text):
            raise ValueError("trailing record data")
        for start, end, replacement in reversed(changes):
            text = text[:start] + replacement + text[end:]
        # Migration is the only reader allowed to see source names. Validate the prospective current record,
        # never accept malformed history as authority to write.
        from delivery.lifecycle import check_record

        data = json.loads(text)
        check_record(data, issue if issue is not None else data["issue"])
    except (ValueError, KeyError, TypeError, IndexError) as error:
        raise github_setup.SetupError(f"delivery record cannot be migrated: {error}") from error
    return body[: match.start(1)] + text + body[match.end(1) :], sources


def repository_records(repo: str, config: dict[str, Any]) -> list[dict[str, Any]]:
    trusted = config.get("delivery", {}).get("trustedAuthors") or [repo.split("/")[0]]
    records = []
    for page in github_setup.gh("api", f"repos/{repo}/issues?state=all&per_page=100", "--paginate", "--slurp"):
        for issue in page:
            if "pull_request" in issue:
                continue
            comments = [
                comment
                for batch in github_setup.gh(
                    "api", f"repos/{repo}/issues/{issue['number']}/comments?per_page=100", "--paginate", "--slurp"
                )
                for comment in batch
                if comment["body"].startswith(MARKER) and comment["user"]["login"] in trusted
            ]
            for comment in sorted(comments, key=lambda item: item["id"]):
                records.append({"issue": issue["number"], **comment})
    return records


def project_cards(project_id: str) -> list[dict[str, Any]]:
    cards = []
    cursor = None
    while True:
        node = github_setup.graphql(
            """query($project:ID!,$cursor:String){node(id:$project){... on ProjectV2{
            items(first:100,after:$cursor,archivedStates:[ARCHIVED,NOT_ARCHIVED]){
            nodes{id content{... on Issue{number repository{nameWithOwner}}}
            fieldValueByName(name:"Status"){... on ProjectV2ItemFieldSingleSelectValue{optionId name}}}
            pageInfo{hasNextPage endCursor}}}}}""",
            project=project_id,
            cursor=cursor,
        )["node"]
        if node is None:
            raise github_setup.SetupError("Project cards unavailable for lane migration")
        page = node["items"]
        cards.extend(page["nodes"])
        if not page["pageInfo"]["hasNextPage"]:
            return cards
        cursor = page["pageInfo"]["endCursor"]
        if not cursor:
            raise github_setup.SetupError("Project card pagination returned no cursor")


def preview(project: dict[str, Any], repo: str, config: dict[str, Any]) -> dict[str, Any]:
    options = project["field"]["options"]
    resolved = {**{name: name for name in common.LANES}, **UPGRADE_LANES}
    if any(option["name"] not in resolved for option in options):
        raise github_setup.SetupError("lane upgrades accept only SPLICE's own current or earlier lanes")
    cards = project_cards(project["id"])
    records = repository_records(repo, config)
    edits = []
    counts = dict.fromkeys(resolved, 0)
    for comment in records:
        updated, sources = record_edit(comment["body"], issue=comment["issue"])
        if sources:
            for source in sources:
                if source in counts:
                    counts[source] += 1
            edits.append(
                {
                    "id": comment["id"],
                    "issue": comment["issue"],
                    "url": comment["html_url"],
                    "before": comment["body"],
                    "after": updated,
                }
            )
    by_name = {option["name"]: option for option in options}
    lanes = [
        {
            "source": name,
            "target": target,
            "option": by_name.get(name, {}).get("id"),
            "cards": sum(
                1
                for card in cards
                if (card.get("fieldValueByName") or {}).get("optionId") == by_name.get(name, {}).get("id")
            ),
            "comments": counts[name],
        }
        for name, target in resolved.items()
    ]
    state = {
        "project": project["id"],
        "field": project["field"],
        "mapping": resolved,
        "cards": cards,
        "records": records,
    }
    confirmation = "sha256:" + hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
    return {
        "project": project["id"],
        "repository": repo,
        "lanes": lanes,
        "affected_comments": len(edits),
        "confirmation": confirmation,
        "cards": cards,
        "records": records,
        "edits": edits,
    }


def public_preview(plan: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in plan.items() if key not in {"cards", "records", "edits"}}


def require_idle(plan: dict[str, Any], repo: str, *, except_issue: int | None = None) -> None:
    active = set()
    mapping = {lane["source"]: lane["target"] for lane in plan["lanes"]}
    for card in plan["cards"]:
        content = card.get("content") or {}
        if (content.get("repository") or {}).get("nameWithOwner") != repo:
            continue
        lane = (card.get("fieldValueByName") or {}).get("name")
        # Reading the source vocabulary is confined to this explicit migration precondition.
        target = mapping.get(lane, lane)
        if target in {"Working", "Input needed", "Merging"}:
            active.add(content["number"])
    histories: dict[int, list[dict[str, Any]]] = {}
    for comment in plan["records"]:
        match = re.fullmatch(re.escape(MARKER) + r"\n```json\n(.*)\n```\n?", comment["body"], re.DOTALL)
        if match is None:
            raise github_setup.SetupError("activity precondition unreadable: malformed delivery record")
        data = json.loads(match[1])
        histories.setdefault(comment["issue"], []).append(data)
    for number, history in histories.items():
        reservation = False
        for record in history:
            if record["kind"] in {"shelve", "acceptance", "acknowledgement"}:
                reservation = False
            elif record["kind"] == "dispatch" and record["dispatch"]["phase"] == "reservation":
                reservation = True
        if reservation:
            active.add(number)
        target = history[-1]["to"]
        if mapping.get(target, target) in {"Working", "Input needed", "Merging"}:
            active.add(number)
    active.discard(except_issue)
    if active:
        raise github_setup.SetupError("upgrade-not-idle: active issues " + ", ".join(f"#{n}" for n in sorted(active)))


def apply(plan: dict[str, Any], project: dict[str, Any]) -> dict[str, str]:
    """The caller has checked context, complete preview confirmation and inactivity before the first write."""
    field = project["field"]
    mapping = {lane["source"]: lane["target"] for lane in plan["lanes"]}
    options = field["options"]
    targets: dict[str, dict[str, Any]] = {}
    for target in common.LANES:
        candidates = [option for option in options if mapping[option["name"]] == target]
        if candidates:
            chosen = next((option for option in candidates if option["name"] == target), candidates[0])
            targets[target] = {**chosen, "name": target}

    def save_options(values: list[dict[str, Any]]) -> list[dict[str, Any]]:
        saved = github_setup.graphql(
            """mutation($field:ID!,$options:[ProjectV2SingleSelectFieldOptionInput!]){
            updateProjectV2Field(input:{fieldId:$field,singleSelectOptions:$options}){
            projectV2Field{... on ProjectV2SingleSelectField{id options{id name color description}}}}}""",
            field=field["id"],
            options=[
                {key: option[key] for key in ("id", "name", "color", "description") if key in option}
                for option in values
            ],
        )["updateProjectV2Field"]["projectV2Field"]["options"]
        for option in values:
            if option.get("id") and not any(
                item["id"] == option["id"] and item["name"] == option["name"] for item in saved
            ):
                raise github_setup.SetupError("Status option migration readback mismatch")
        return saved

    wanted = [targets.get(name, {"name": name, "color": "GRAY", "description": ""}) for name in common.LANES]
    changed = [(option["id"], option["name"]) for option in options] != [
        (option.get("id"), option["name"]) for option in wanted
    ]
    if changed:
        # A target with source cards always has a surviving source option. Move merged selections before a
        # single option is removed or renamed, so even cyclic renames need no temporary options or cleared values.
        target_ids = {name: option["id"] for name, option in targets.items()}
        source_targets = {option["id"]: target_ids[mapping[option["name"]]] for option in options}
        if any(
            card.get("fieldValueByName") is not None and card["fieldValueByName"]["optionId"] not in source_targets
            for card in plan["cards"]
        ):
            raise github_setup.SetupError("unknown card Status option; migration cannot preserve its selection")
        for card in plan["cards"]:
            selected = card.get("fieldValueByName")
            if selected is None:
                continue
            source_id = selected["optionId"]
            if source_id not in source_targets:
                raise github_setup.SetupError(f"unknown card Status option {source_id}")
            target_id = source_targets[source_id]
            if target_id != source_id:
                github_setup.graphql(
                    """mutation($project:ID!,$item:ID!,$field:ID!,$option:String!){
                    updateProjectV2ItemFieldValue(input:{projectId:$project,itemId:$item,fieldId:$field,
                    value:{singleSelectOptionId:$option}}){projectV2Item{id}}}""",
                    project=project["id"],
                    item=card["id"],
                    field=field["id"],
                    option=target_id,
                )
        observed = {card["id"]: card.get("fieldValueByName") for card in project_cards(project["id"])}
        for card in plan["cards"]:
            selected = card.get("fieldValueByName")
            if selected and (observed.get(card["id"]) or {}).get("optionId") != source_targets[selected["optionId"]]:
                raise github_setup.SetupError(f"card {card['id']} Status readback mismatch")
        saved = save_options(wanted)
        if [option["name"] for option in saved] != list(common.LANES):
            raise github_setup.SetupError("canonical Status option readback mismatch")
        target_ids = {option["name"]: option["id"] for option in saved}
    else:
        target_ids = {option["name"]: option["id"] for option in options}
    for edit in plan["edits"]:
        endpoint = f"repos/{plan['repository']}/issues/comments/{edit['id']}"
        current = github_setup.gh("api", endpoint)
        if current["body"] != edit["before"]:
            raise github_setup.SetupError(f"comment {edit['id']} changed since preview; preview again")
        saved_comment = github_setup.gh(
            "api", endpoint, "--method", "PATCH", "--input", "-", data={"body": edit["after"]}
        )
        if saved_comment["id"] != edit["id"] or saved_comment["body"] != edit["after"]:
            raise github_setup.SetupError(f"comment {edit['id']} migration readback mismatch")
    return target_ids


def confirm(plan: dict[str, Any], confirmation: str | None) -> None:
    if confirmation != plan["confirmation"]:
        raise github_setup.SetupError(
            "human go required for this complete preview; pass its --confirm digest after the walkthrough"
        )


def additive_config(text: str) -> str:
    data = json.loads(text)
    options = ((data.get("project") or {}).get("statusField") or {}).get("options")
    if not isinstance(options, dict) or not any(
        source in options for source in UPGRADE_LANES if source != UPGRADE_LANES[source]
    ):
        return text
    changed = False
    for source, target in UPGRADE_LANES.items():
        if source not in options:
            continue
        if target in options and options[target] != options[source]:
            raise github_setup.SetupError(f"lane key migration conflicts at {source} / {target}")
        if target not in options:
            options[target] = options[source]
            changed = True
    return json.dumps(data, indent=2) + "\n" if changed else text


def close_upgrade(ctx: Context, confirmation: str | None) -> dict[str, Any] | None:
    """Run before ordinary lane/record validation, only for the merged upgrade's bound owner."""
    from pathlib import Path

    from delivery import lifecycle

    config = ctx.settings.config
    configured = ((config.get("project") or {}).get("statusField") or {}).get("options") or {}
    if not any(name in configured for name, target in UPGRADE_LANES.items() if name != target):
        return None
    branch, top = lifecycle.lead_binding(ctx)
    repo = ctx.settings.repository
    issue = github_setup.gh("api", f"repos/{repo}/issues/{ctx.issue}")
    if ctx.settings.upgrade_label not in {label["name"] for label in issue["labels"]}:
        return None
    default, _branch = common.default_pin(Path(top), config)
    if default != config.get(common.PIN_KEY):
        raise lifecycle.RefusalError("version-skew", "lane migration close runs only after the upgrade pin merged")
    recorded = config["project"]
    project = github_setup.graphql(
        """query($project:ID!){node(id:$project){... on ProjectV2{id
        field(name:"Status"){... on ProjectV2SingleSelectField{id options{id name color description}}}}}}""",
        project=recorded["id"],
    )["node"]
    if not project or (project.get("field") or {}).get("id") != recorded["statusField"]["id"]:
        raise github_setup.SetupError("configured Project Status unavailable for upgrade close")
    plan = preview(project, repo, config)
    own = [comment for comment in plan["records"] if comment["issue"] == ctx.issue]
    acceptance = None
    for comment in own:
        updated, _sources = record_edit(comment["body"], issue=ctx.issue)
        data = json.loads(re.fullmatch(re.escape(MARKER) + r"\n```json\n(.*)\n```\n?", updated, re.DOTALL)[1])
        if data["kind"] == "acceptance":
            acceptance = data
    if acceptance is None or acceptance["owner"] != f"{top}#{branch}" or acceptance["to"] != "Done":
        raise lifecycle.RefusalError("wrong-context", "lane migration requires this bound Lead's accepted upgrade")
    if not isinstance(acceptance.get("pr"), int) or ctx.gh.pull(acceptance["pr"]).state != "merged":
        raise lifecycle.RefusalError("wrong-context", "lane migration requires the upgrade's merged pull request")
    changes = plan["affected_comments"] or any(
        lane["option"] is not None and lane["source"] != lane["target"] for lane in plan["lanes"]
    )
    if not changes:
        return None
    require_idle(plan, repo, except_issue=ctx.issue)
    shown = public_preview(plan)
    if confirmation is None:
        return lifecycle.result(
            "close",
            ctx.issue,
            allowed=["close"],
            migration=shown,
            applied=False,
            next="Walk through this shared migration with the human; "
            "rerun close with --confirm <digest> only on their go",
        )
    confirm(plan, confirmation)
    apply(plan, project)
    return None
