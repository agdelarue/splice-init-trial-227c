"""Spec check: the product/technical spec catalog, its schema, requirement identity, links and index coverage, and
diff-sensitive requirement/test conformance against a baseline; with --contract, the candidate's changes against
that work contract's Spec relation. Prints one JSON report; exit 1 on any error.

Documents under the configured docs root (config `specs.root`, default `docs`) follow the spec schema when they sit
in the overview-specs/, product-specs/ or technical-specs/ trees, are the root index or constitution, or declare a
`type` in their frontmatter. Such a document without the schema is legacy: reported, never failed while unchanged;
touching it converts it. Overview pages require `type: overview-spec`, `summary` and `covers`, with optional
`marp: true`; the repository's root
README is the overview's entry page, its covers declared on its line in the overview index."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import posixpath
import re
import subprocess
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

ID = r"[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+"
DOMAIN = r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*"
STATES = {"proposed", "approved", "implemented"}
KINDS = {"product-spec", "technical-spec", "index"}
KEYS = {"type", "domain", "summary", "implements", "depends_on"}
OVERVIEW = "overview-spec"
OVERVIEW_KEYS = {"type", "summary", "covers"}
DETAILED = {"product-spec", "technical-spec"}
# The repository's root README: the overview's entry page, registered by its line in the overview index.
ROOT_README = "README.md"
LINK = re.compile(r"\[([^\]\n]+)\]\(([^)\n]+)\)")
JS_TEST = re.compile(r"\.(?:test|spec)\.[cm]?[jt]sx?$")


class SpecError(ValueError):
    """Malformed or unavailable spec input; never an empty-catalog fallback."""


@dataclass(frozen=True)
class Layout:
    """Where the specs live: the docs root and the root domain cross-domain documents declare (config `specs`)."""

    root: str = "docs"
    domain: str = "project"
    # The research root (config `research`): one `<root>/<date>-<slug>/` folder per piece of research. None: off.
    research: str | None = "research"

    def __post_init__(self) -> None:
        for name, value in (("specs.root", self.root), ("research", self.research)):
            if value is None and name == "research":
                continue
            parts = str(value).split("/")
            if not value or any(part in {"", ".", ".."} for part in parts) or str(value).startswith("/"):
                raise SpecError(f"{name} must be a plain repository-relative directory, not {value!r}")
        if not re.fullmatch(DOMAIN, self.domain):
            raise SpecError(f"specs.domain must be lowercase kebab-case, not {self.domain!r}")

    @property
    def index(self) -> str:
        return f"{self.root}/README.md"

    @property
    def constitution(self) -> str:
        return f"{self.root}/constitution.md"

    @property
    def trees(self) -> tuple[str, str]:
        """The detailed spec trees, each holding one directory per domain."""
        return f"{self.root}/product-specs/", f"{self.root}/technical-specs/"

    @property
    def overview(self) -> str:
        return f"{self.root}/overview-specs/"

    @property
    def spec_trees(self) -> tuple[str, str, str]:
        return self.overview, *self.trees

    def contains(self, path: str) -> bool:
        return path.startswith(self.root + "/")

    def managed(self, path: str, text: str) -> bool:
        """Whether the document takes part in the spec system: in a spec tree, the root index, the constitution, or
        another document whose frontmatter declares a `type` (other site frontmatter stays outside)."""
        if not (self.contains(path) and path.endswith(".md")):
            return False
        if path.startswith(self.spec_trees) or path in {self.index, self.constitution}:
            return True
        return _declared_type(text) is not None

    def overview_page(self, path: str, text: str) -> bool:
        """A managed overview page: in the overview tree other than its index, or declaring `type: overview-spec`."""
        if not self.managed(path, text):
            return False
        if path.startswith(self.overview):
            return path != self.overview + "README.md"
        return _declared_type(text) == OVERVIEW

    def cross_domain(self, path: str) -> bool:
        """Documents directly under the root and the tree indexes declare the root domain."""
        return posixpath.dirname(path) == self.root or path in {tree + "README.md" for tree in self.spec_trees}

    def tree_domain(self, path: str) -> str | None:
        """The domain directory of a document below a spec tree's domain directory."""
        for tree in self.trees:
            rest = path.removeprefix(tree)
            if rest != path and "/" in rest:
                return rest.split("/", 1)[0]
        return None


def _declared_type(text: str) -> str | None:
    head = text.split("\n---", 1)[0] if text.startswith("---\n") else ""
    found = re.search(r"(?m)^type:[ \t]*(.*?)[ \t]*$", head)
    return found[1].strip("'\"") if found else None


def kebab(name: str) -> str:
    return "-".join(re.findall(r"[a-z0-9]+", name.lower()))


def layout_from(config: Mapping[str, Any], repository_name: str) -> Layout:
    """The layout a merged configuration names; the root domain defaults to the repository name in kebab-case."""
    specs = config.get("specs") or {}
    if not isinstance(specs, dict):
        raise SpecError('specs must be {"root": "docs", "domain": "<root domain>"}')
    domain = specs.get("domain") or kebab(repository_name)
    if not re.fullmatch(DOMAIN, domain):
        domain = "project"
    research = config.get("research", "research")
    if research is not None and not isinstance(research, str):
        raise SpecError('research must be a directory such as "research", or null')
    return Layout(str(specs.get("root") or "docs").rstrip("/"), str(domain), research.rstrip("/") if research else None)


LAYOUT = Layout()


@dataclass(frozen=True)
class Metadata:
    type: str
    domain: str
    summary: str
    implements: tuple[str, ...]
    depends_on: tuple[str, ...]
    # Overview pages and the root README entry: the product and technical spec documents they describe.
    covers: tuple[str, ...] = ()


@dataclass
class Requirement:
    id: str
    title: str
    text: str
    converted: bool


@dataclass
class Feature:
    path: str
    title: str
    anchor: str
    status: str
    text: str = ""
    requirements: list[Requirement] = field(default_factory=list)
    # The section as written, fenced examples included (`text` blanks them).
    source: str = ""


@dataclass
class Document:
    path: str
    metadata: Metadata
    title: str
    text: str
    features: list[Feature]
    legacy: bool = False
    # The repository's root README, registered as the overview's entry page by the overview index.
    entry: bool = False


@dataclass
class Catalog:
    documents: dict[str, Document] = field(default_factory=dict)
    requirements: dict[str, tuple[Document, Feature, Requirement]] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def current(self) -> list[Document]:
        """Documents that follow the spec schema, by path."""
        return sorted((d for d in self.documents.values() if not d.legacy), key=lambda d: d.path)

    def coverage(self) -> dict[str, set[str]]:
        """Covered spec document -> the overview pages (and root README entry) whose `covers` name it."""
        result: dict[str, set[str]] = {}
        for doc in self.current():
            for target in doc.metadata.covers:
                result.setdefault(target, set()).add(doc.path)
        return result

    def legacy(self) -> list[str]:
        return sorted(path for path, doc in self.documents.items() if doc.legacy)

    def counts(self) -> dict[str, int]:
        totals = Counter(f.status for d in self.current() for f in d.features)
        return {state: totals[state] for state in sorted(STATES)}

    def unproven(self, markers: Mapping[str, set[str]]) -> list[dict[str, object]]:
        result: list[dict[str, object]] = []
        for doc in self.current():
            for feature in doc.features:
                missing = sorted(r.id for r in feature.requirements if not markers.get(r.id))
                if feature.status == "implemented" and (missing or not feature.requirements):
                    result.append({"document": doc.path, "feature": feature.title, "requirements": missing})
        return result


def unfenced(text: str) -> str:
    """Blank fenced examples while retaining line positions."""
    fence: str | None = None
    lines = []
    for line in text.splitlines():
        match = re.match(r"^\s{0,3}(`{3,}|~{3,})(.*)$", line)
        if match:
            marker = match[1]
            if fence is None:
                fence = marker
            elif marker[0] == fence[0] and len(marker) >= len(fence) and not match[2].strip():
                fence = None
            lines.append("")
        else:
            lines.append("" if fence else line)
    if fence:
        raise SpecError("unclosed fenced block")
    return "\n".join(lines)


def _scalar(value: str) -> str:
    if value.startswith(("'", '"')):
        try:
            parsed = ast.literal_eval(value)
        except (ValueError, SyntaxError) as error:
            raise SpecError("invalid quoted frontmatter string") from error
        if not isinstance(parsed, str):
            raise SpecError("frontmatter scalar must be a string")
        return parsed
    if not value or value.casefold() in {"null", "true", "false", "~"} or value[:1] in "&*!>|[{":
        raise SpecError("frontmatter scalar must be a plain or quoted string")
    if re.fullmatch(r"[+-]?\d+(?:\.\d+)?", value):
        raise SpecError("frontmatter scalar must not be numeric")
    return value


def _frontmatter(text: str, keys: set[str], lists: set[str]) -> tuple[dict[str, str | list[str]], str]:
    """The frontmatter values of `keys` (`lists` as string lists) and the body after it."""
    lines = text.splitlines()
    if not lines or lines[0] != "---" or "---" not in lines[1:]:
        raise SpecError("missing YAML frontmatter")
    end = lines.index("---", 1)
    values: dict[str, str | list[str]] = {}
    active: str | None = None
    for line in lines[1:end]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        item = re.fullmatch(r"\s+-\s+(.+)", line)
        if item and active and isinstance(values[active], list):
            items = values[active]
            assert isinstance(items, list)
            items.append(_scalar(item[1].strip()))
            continue
        match = re.fullmatch(r"([a-z_]+):(?:\s+(.*))?", line)
        if not match or match[1] not in keys or match[1] in values:
            raise SpecError("unknown, duplicate or malformed frontmatter key")
        active, raw = match[1], (match[2] or "").strip()
        if active in lists:
            try:
                parsed = json.loads(raw) if raw else []
            except json.JSONDecodeError as error:
                raise SpecError("inline frontmatter lists must be JSON string lists") from error
            if not isinstance(parsed, list) or not all(isinstance(v, str) and v for v in parsed):
                raise SpecError("frontmatter list must contain nonempty strings")
            values[active] = parsed
        elif active == "marp":
            if raw != "true":
                raise SpecError("overview marp must be the literal true")
            values[active] = raw
        else:
            values[active] = _scalar(raw)
    return values, "\n".join(lines[end + 1 :])


def metadata(text: str) -> tuple[Metadata, str]:
    values, body = _frontmatter(text, KEYS, {"implements", "depends_on"})
    if set(values) != KEYS:
        raise SpecError("frontmatter needs exactly type, domain, summary, implements, depends_on")
    kind, domain, summary = (values[k] for k in ("type", "domain", "summary"))
    implements, dependencies = (values[k] for k in ("implements", "depends_on"))
    assert isinstance(kind, str) and isinstance(domain, str) and isinstance(summary, str)
    assert isinstance(implements, list) and isinstance(dependencies, list)
    if kind not in KINDS or not re.fullmatch(DOMAIN, domain):
        raise SpecError("invalid frontmatter type or domain")
    if not summary.strip() or "\n" in summary:
        raise SpecError("summary must be one nonempty single-line sentence")
    if len(implements) != len(set(implements)) or len(dependencies) != len(set(dependencies)):
        raise SpecError("frontmatter lists contain duplicates")
    if (kind != "technical-spec" and implements) or any(not re.fullmatch(ID, r) for r in implements):
        raise SpecError("implements must list explicit product requirement IDs on technical specs only")
    return Metadata(kind, domain, summary, tuple(implements), tuple(dependencies)), body


def overview_metadata(text: str, domain: str) -> tuple[Metadata, str]:
    """An overview page requires `type: overview-spec`, a one-line `summary` and `covers`; `marp: true` is optional."""
    values, body = _frontmatter(text, OVERVIEW_KEYS | {"marp"}, {"covers"})
    missing = sorted(OVERVIEW_KEYS - set(values))
    if missing:
        raise SpecError("overview frontmatter misses " + ", ".join(missing) + " (needs type, summary, covers)")
    kind, summary, covers = values["type"], values["summary"], values["covers"]
    assert isinstance(kind, str) and isinstance(summary, str) and isinstance(covers, list)
    if kind != OVERVIEW:
        raise SpecError(f"overview pages declare type: {OVERVIEW}")
    if not summary.strip() or "\n" in summary:
        raise SpecError("summary must be one nonempty single-line sentence")
    if len(covers) != len(set(covers)):
        raise SpecError("covers contains duplicates")
    return Metadata(OVERVIEW, domain, summary, (), (), tuple(covers)), body


def _lifecycle_errors(body: str) -> None:
    if re.search(r"^>\s*(?:\*\*)?Status:|^## Specification Coverage\b", body, re.MULTILINE):
        raise SpecError("document lifecycle headers and coverage tables are forbidden")


def overview_document(path: str, text: str, layout: Layout = LAYOUT) -> Document:
    """A freeform overview page: its metadata is checked, its body is never parsed as features or requirements."""
    meta, body = overview_metadata(text, layout.domain)
    body = unfenced(body)
    _lifecycle_errors(body)
    titles = re.findall(r"^# (.+)$", body, re.MULTILINE)
    return Document(path, meta, titles[0] if len(titles) == 1 else path, body, [])


def overview_entry(files: Mapping[str, str], layout: Layout = LAYOUT) -> tuple[str, ...] | None:
    """The root README's covers as the overview index declares them: the backticked `.md` paths on the index line
    linking the repository's root README; None when the index declares no root README entry."""
    index = layout.overview + "README.md"
    text = files.get(index)
    if text is None or ROOT_README not in files:
        return None
    try:
        _values, body = _frontmatter(text, KEYS, {"implements", "depends_on"})
        body = unfenced(body)
    except SpecError:
        return None
    for line in body.splitlines():
        for _label, raw in LINK.findall(line):
            target = urlsplit(raw.strip("<>"))
            if target.scheme or target.netloc or not target.path:
                continue
            if posixpath.normpath(posixpath.join(posixpath.dirname(index), unquote(target.path))) == ROOT_README:
                return tuple(dict.fromkeys(re.findall(r"`([^`\s]+\.md)`", line)))
    return None


def anchor(title: str) -> str:
    return re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-")


def _requirement_errors(requirement: Requirement) -> list[str]:
    if not requirement.converted:
        return []
    text = requirement.text
    errors = []
    statement = text.split("#### Scenario:", 1)[0].strip()
    if len(re.findall(r"\bSHALL\b", statement)) != 1:
        errors.append("converted requirement needs exactly one SHALL sentence")
    if not re.match(r"(?:The\b|WHEN\b|WHILE\b|IF\b|WHERE\b)", statement):
        errors.append("requirement must use an EARS form")
    if statement.startswith("IF ") and not re.search(r"\bTHEN\b", statement):
        errors.append("IF EARS form requires THEN")
    scenarios = re.split(r"^#### Scenario:\s*(.+)$", text, flags=re.MULTILINE)
    names = scenarios[1::2]
    if not names or len(set(names)) != len(names):
        errors.append("requirement needs uniquely named scenarios")
    for name, body in zip(names, scenarios[2::2], strict=True):
        if not re.search(r"(?ms)^Given\s+\S.*?^When\s+\S.*?^Then\s+\S", body):
            errors.append(f"scenario {name!r} needs nonempty Given/When/Then in order")
    return errors


def _legacy_row(line: str, definitions: bool) -> tuple[bool, Requirement | None]:
    """A legacy `| ID | Requirement |` table line: whether definitions continue, and the row's requirement."""
    if not line.lstrip().startswith("|"):
        return (definitions and not line.strip()), None
    cells = [c.strip() for c in re.split(r"(?<!\\)\|", line.strip().strip("|"))]
    if cells and cells[0].lower() in {"id", "requirement id"}:
        return any(c.lower() == "requirement" for c in cells[1:]), None
    if definitions and len(cells) >= 2 and re.fullmatch(rf"`?({ID})`?", cells[0]):
        return True, Requirement(cells[0].strip("`"), "", " | ".join(cells[1:]), False)
    return definitions, None


def document(path: str, text: str, layout: Layout = LAYOUT) -> Document:
    meta, body = metadata(text)
    if layout.cross_domain(path) and meta.domain != layout.domain:
        raise SpecError(f"cross-domain documents declare the root domain {layout.domain}")
    owner = layout.tree_domain(path)
    if owner is not None and meta.domain != owner:
        raise SpecError(f"documents under the {owner}/ domain directory declare domain {owner}")
    raw_lines = body.splitlines()
    body = unfenced(body)
    titles = re.findall(r"^# (.+)$", body, re.MULTILINE)
    if len(titles) != 1 or titles[0].startswith(("PRD:", "Spec:")):
        raise SpecError("one H1 without PRD:/Spec: prefix is required")
    _lifecycle_errors(body)
    features: list[Feature] = []
    feature: Feature | None = None
    requirement: Requirement | None = None
    sections = re.split(r"(?m)^(## .+)$", body)
    # `unfenced` keeps line positions, so each section's written lines sit between the same headings.
    heads = [i for i, line in enumerate(body.split("\n")) if re.fullmatch(r"## .+", line)]
    written = ["\n".join(raw_lines[s + 1 : e]) for s, e in zip(heads, [*heads[1:], len(raw_lines)], strict=False)]
    for index, (heading, content) in enumerate(zip(sections[1::2], sections[2::2], strict=True)):
        title = heading[3:]
        first = content.splitlines()[1:2]
        status = re.fullmatch(r"Status: (\S+)", first[0]) if first else None
        if status:
            if status[1] not in STATES or meta.type == "index":
                raise SpecError(f"invalid feature status: {status[1]}")
            feature = Feature(path, title, anchor(title), status[1], content, source=written[index])
            features.append(feature)
        else:
            feature = None
        requirement = None
        lines = content.splitlines()
        definitions = False
        for line in lines:
            if line.startswith("Status:") and (not status or line != first[0] or lines.count(line) != 1):
                raise SpecError("feature status must occur exactly once immediately after its heading")
            heading_match = re.fullmatch(rf"### ({ID}): (.+)", line)
            if heading_match:
                if feature is None:
                    raise SpecError("requirement must belong to a status-bearing feature")
                requirement = Requirement(heading_match[1], heading_match[2], "", True)
                feature.requirements.append(requirement)
            elif line.startswith("### "):
                requirement = None
            elif requirement is not None:
                requirement.text += line + "\n"
            definitions, row = _legacy_row(line, definitions)
            if row is not None:
                if feature is None:
                    raise SpecError("legacy requirement must belong to a status-bearing feature")
                feature.requirements.append(row)
    if len(re.findall(r"^Status:", body, re.MULTILINE)) != len(features):
        raise SpecError("feature status must occur exactly once immediately after its heading")
    defined = len(re.findall(rf"^### {ID}: ", body, re.MULTILINE))
    assigned = sum(r.converted for f in features for r in f.requirements)
    if defined != assigned:
        raise SpecError("requirement must belong to a status-bearing feature")
    return Document(path, meta, titles[0], body, features)


def legacy_document(path: str, text: str, layout: Layout = LAYOUT) -> Document:
    """A document without the spec schema, read leniently so its later conversion can be matched against it: each
    level-two section (and the preamble) an implemented feature, with `### ID:` and legacy table requirements."""
    try:
        _meta, body = metadata(text)
    except SpecError:
        body = text
    try:
        clean = unfenced(body)
    except SpecError:
        clean = body
    title = next(iter(re.findall(r"^# (.+)$", clean, re.MULTILINE)), path)
    kind = "technical-spec" if path.startswith(layout.trees[1]) else "product-spec"
    doc = Document(path, Metadata(kind, layout.domain, "Legacy document.", (), ()), title, clean, [], legacy=True)
    sections = re.split(r"(?m)^## (.+)$", clean)
    for heading, content in zip([title, *sections[1::2]], [sections[0], *sections[2::2]], strict=True):
        if not content.strip():
            continue
        feature = Feature(path, heading, anchor(heading), "implemented", content)
        requirement: Requirement | None = None
        definitions = False
        for line in content.splitlines():
            heading_match = re.fullmatch(rf"### ({ID}): (.+)", line)
            if heading_match:
                requirement = Requirement(heading_match[1], heading_match[2], "", True)
                feature.requirements.append(requirement)
            elif line.startswith("### "):
                requirement = None
            elif requirement is not None:
                requirement.text += line + "\n"
            definitions, row = _legacy_row(line, definitions)
            if row is not None:
                feature.requirements.append(row)
        doc.features.append(feature)
    return doc


def catalog(files: Mapping[str, str], layout: Layout = LAYOUT, *, changed: Iterable[str] | None = None) -> Catalog:
    """The catalog of `files`. `changed` names the paths the candidate changes: a changed document without the
    spec schema is an error (touch it, convert it). None reads a snapshot, where every such document is legacy."""
    touched = None if changed is None else set(changed)
    result = Catalog()
    for path, text in sorted(files.items()):
        if not layout.managed(path, text):
            continue
        overview = layout.overview_page(path, text)
        try:
            doc = overview_document(path, text, layout) if overview else document(path, text, layout)
        except SpecError as error:
            if touched is not None and path in touched:
                schema = "the overview page schema" if overview else "the spec schema"
                result.errors.append(f"{path}: {error} (a changed document follows {schema})")
                continue
            if overview:
                meta = Metadata(OVERVIEW, layout.domain, "Legacy document.", (), ())
                doc = Document(path, meta, path, text, [], legacy=True)
            else:
                doc = legacy_document(path, text, layout)
        result.documents[path] = doc
        for feature in doc.features:
            for requirement in feature.requirements:
                if requirement.id in result.requirements:
                    result.errors.append(f"{path}: duplicate requirement {requirement.id}")
                else:
                    result.requirements[requirement.id] = (doc, feature, requirement)
                if not doc.legacy:
                    result.errors.extend(
                        f"{path}: {requirement.id}: {error}" for error in _requirement_errors(requirement)
                    )
    covers = overview_entry(files, layout)
    if covers is not None:
        text = files[ROOT_README]
        titles = re.findall(r"^# (.+)$", text, re.MULTILINE)
        meta = Metadata(OVERVIEW, layout.domain, "The overview's entry page.", (), (), covers)
        result.documents[ROOT_README] = Document(
            ROOT_README, meta, titles[0] if titles else ROOT_README, text, [], entry=True
        )
    for doc in result.current():
        for target in doc.metadata.covers:
            covered = result.documents.get(target)
            if covered is None or covered.metadata.type not in DETAILED:
                page = "root README overview entry" if doc.entry else "overview page"
                result.errors.append(
                    f"{doc.path}: {page} covers {target}, which is not an existing product or technical spec document"
                )
        for rid in doc.metadata.implements:
            definition = result.requirements.get(rid)
            if definition is None or definition[0].metadata.type != "product-spec":
                result.errors.append(f"{doc.path}: implements {rid} does not define a product requirement")
        for dependency in doc.metadata.depends_on:
            if (
                dependency not in result.documents
                or dependency == doc.path
                or not layout.contains(dependency)
                or posixpath.normpath(dependency) != dependency
            ):
                result.errors.append(f"{doc.path}: invalid depends_on target {dependency}")
    return result


JS_TOKEN = re.compile(
    r"""(?P<comment>//[^\n]*|/\*[\s\S]*?\*/)"""
    r"""|(?P<string>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)"""
    r"""|(?P<word>[a-zA-Z_$][\w$]*)|(?P<punct>[^\s])"""
)
JS_REGEX = re.compile(r"/(?:\\[^\n\r]|\[(?:\\[^\n\r]|[^\]\\\n\r])*\]|[^/\\[\n\r])+/[a-z]*")
# Tokens after which a `/` starts a regular expression rather than a division.
EXPRESSION_START = frozenset(
    {
        *"([{}=:,;!?&|+-*%/^~<>",
        "return",
        "throw",
        "case",
        "yield",
        "await",
        "else",
        "do",
    }
)


def _js_tokens(text: str) -> list[re.Match[str]]:
    tokens: list[re.Match[str]] = []
    cursor = 0
    expression_start = True
    parentheses: list[bool] = []
    while cursor < len(text):
        if text[cursor].isspace():
            cursor += 1
            continue
        token = JS_TOKEN.match(text, cursor)
        assert token is not None
        if token.lastgroup == "comment":
            cursor = token.end()
            continue
        if text[cursor] == "/" and expression_start:
            regex = JS_REGEX.match(text, cursor)
            if regex is not None:
                token = regex
        value = token[0]
        previous = tokens[-1][0] if tokens else ""
        if value == "(":
            parentheses.append(previous in {"if", "while", "for", "with", "switch", "catch"})
        control_end = value == ")" and bool(parentheses) and parentheses.pop()
        expression_start = control_end or value in EXPRESSION_START
        tokens.append(token)
        cursor = token.end()
    return tokens


def _test_title_tokens(text: str) -> list[re.Match[str]]:
    tokens = _js_tokens(text)
    titles = []
    for index, token in enumerate(tokens):
        if token[0] not in {"it", "test", "describe"}:
            continue
        cursor = index + 1
        while cursor + 1 < len(tokens) and tokens[cursor][0] == ".":
            modifier = tokens[cursor + 1][0]
            cursor += 2
            if modifier == "each" and cursor < len(tokens) and tokens[cursor][0] == "(":
                depth = 1
                cursor += 1
                while cursor < len(tokens) and depth:
                    depth += (tokens[cursor][0] == "(") - (tokens[cursor][0] == ")")
                    cursor += 1
        if cursor + 2 < len(tokens) and tokens[cursor][0] == "(":
            title = tokens[cursor + 1]
            if (
                title.lastgroup == "string"
                and not (title[0].startswith("`") and "${" in title[0])
                and tokens[cursor + 2][0] in {",", ")"}
            ):
                titles.append(title)
    return titles


def _test_titles(text: str) -> list[str]:
    return [token[0][1:-1] for token in _test_title_tokens(text)]


def _python_test_path(path: str) -> bool:
    name = posixpath.basename(path)
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def _js_test_path(path: str) -> bool:
    return JS_TEST.search(path) is not None


def unread_test_markers(files: Mapping[str, str]) -> list[str]:
    diagnostics = []
    for path, text in sorted(files.items()):
        if not _js_test_path(path) or "[spec:" not in text:
            continue
        read = {
            token.start() + marker.start()
            for token in _test_title_tokens(text)
            for marker in re.finditer(rf"\[spec:({ID})\]", token[0])
        }
        for marker in re.finditer(r"\[spec:", text):
            if marker.start() not in read:
                line = text.count("\n", 0, marker.start()) + 1
                diagnostics.append(f"{path}:{line}: unread [spec: text (not a literal test-title marker)")
    return diagnostics


def _spec_decorated(node: ast.AST) -> list[ast.Call]:
    decorators = getattr(node, "decorator_list", [])
    return [d for d in decorators if isinstance(d, ast.Call) and ast.unparse(d.func) == "pytest.mark.spec"]


def test_markers(files: Mapping[str, str]) -> dict[str, set[str]]:
    """Requirement ID -> test files marking it: `@pytest.mark.spec("ID")` on Python test functions/classes, or a
    literal `[spec:ID]` in a JavaScript/TypeScript test title."""
    markers: dict[str, set[str]] = {}
    for path, text in files.items():
        ids: set[str] = set()
        if _python_test_path(path):
            try:
                tree = ast.parse(text, filename=path)
            except SyntaxError as error:
                raise SpecError(f"{path}: invalid Python test syntax") from error
            for node in ast.walk(tree):
                if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                    continue
                if not node.name.startswith(("test_", "Test")):
                    continue
                for decorator in _spec_decorated(node):
                    for arg in decorator.args:
                        if not isinstance(arg, ast.Constant) or not isinstance(arg.value, str):
                            raise SpecError(f"{path}: spec marker IDs must be literal strings")
                        ids.add(arg.value)
        elif _js_test_path(path):
            for title in _test_titles(text):
                ids.update(re.findall(rf"\[spec:({ID})\]", title))
        for rid in ids:
            if not re.fullmatch(ID, rid):
                raise SpecError(f"{path}: invalid spec marker ID {rid!r}")
            markers.setdefault(rid, set()).add(path)
    return markers


def _normalized(text: str) -> str:
    text = LINK.sub(lambda m: re.sub(r"^(?:PRD|Spec): ", "", m[1]), text)
    text = text.replace("`", "")
    text = re.sub(r"(?m)^Status: .+\n?", "", text)
    return " ".join(re.sub(r"(?m)^#+\s*", "", text).split())


def _test_signature(path: str, text: str) -> str:
    if path.endswith(".py"):
        return ast.dump(ast.parse(text))
    return repr([token[0] for token in _js_tokens(text)])


def _preserved_parts(text: str, sources: list[str]) -> bool:
    """Every paragraph of `text` (headings aside, link targets ignored) appears in one of the sources."""

    def structural_text(value: str) -> str:
        return _normalized(LINK.sub("[document reference]", value))

    clean = re.sub(r"(?m)^#{1,6} .*$", "", text)
    originals = [structural_text(source) for source in sources]
    parts = re.split(r"\n\s*\n|\n(?=\s*\|)", clean)
    return all(not (part := structural_text(raw)) or any(part in source for source in originals) for raw in parts)


@dataclass
class Origin:
    """A candidate feature defining requirements, against the base features defining the same requirement IDs."""

    sources: list[Feature]
    old: Feature | None
    changed: bool
    preserved_conversion: bool


def _origin(feature: Feature, previous: Catalog) -> Origin:
    old_features = {
        (found[0].path, found[1].anchor): found[1]
        for requirement in feature.requirements
        if (found := previous.requirements.get(requirement.id))
    }
    old = next(iter(old_features.values())) if len(old_features) == 1 else None
    unchanged_requirements = all(
        (found := previous.requirements.get(r.id)) is not None and _normalized(found[2].text) == _normalized(r.text)
        for r in feature.requirements
    )
    source_documents = {
        found[0].path: found[0]
        for requirement in feature.requirements
        if (found := previous.requirements.get(requirement.id))
    }
    preserved_conversion = (
        unchanged_requirements
        and any(source.legacy for source in source_documents.values())
        and _preserved_parts(feature.text, [source.text for source in source_documents.values()])
    )
    changed = not preserved_conversion and (
        not unchanged_requirements or old is None or _normalized(old.text) != _normalized(feature.text)
    )
    return Origin(list(old_features.values()), old, changed, preserved_conversion)


def _rewritten(old: Feature, new: Feature) -> bool:
    """The feature's written text differs, fenced examples and link targets included, its Status line and trailing
    whitespace aside."""
    return _feature_body(old.source) != _feature_body(new.source)


def _feature_changed(feature: Feature, origin: Origin, previous: Catalog) -> bool:
    """A feature changed from its base features: by written text for schema-following sources, by normalized text for
    a legacy source (a conversion), always without a single source."""
    if not origin.sources or any(previous.documents[source.path].legacy for source in origin.sources):
        return origin.changed
    return len(origin.sources) > 1 or _rewritten(origin.sources[0], feature)


def _changed_implemented(current: Catalog, previous: Catalog) -> list[tuple[Feature, list[Feature]]]:
    """Candidate features whose text changed from a base feature that was `implemented`, with those base features."""
    result = []
    for doc in current.current():
        for feature in doc.features:
            if not feature.requirements:
                continue
            origin = _origin(feature, previous)
            implemented = [source for source in origin.sources if source.status == "implemented"]
            if not origin.sources:
                # A feature defining its first requirement IDs keeps its place in its schema-following base document.
                base = previous.documents.get(feature.path)
                same = [f for f in base.features if f.anchor == feature.anchor] if base and not base.legacy else []
                implemented = [f for f in same if f.status == "implemented" and _rewritten(f, feature)]
                if implemented:
                    result.append((feature, implemented))
                continue
            if _feature_changed(feature, origin, previous) and implemented:
                result.append((feature, implemented))
    return result


def changed_implemented_features(current: Catalog, previous: Catalog) -> list[dict[str, object]]:
    """Each feature `implemented` on the base whose text the candidate changes: the features whose proof needs an
    independent review verdict on whether the new text still mirrors the code."""
    return [
        {
            "feature": f"{feature.path}#{feature.anchor}",
            "status": feature.status,
            "requirements": [requirement.id for requirement in feature.requirements],
        }
        for feature, _sources in _changed_implemented(current, previous)
    ]


def conformance_errors(
    current: Catalog,
    previous: Catalog,
    files: Mapping[str, str],
    before: Mapping[str, str],
    *,
    structure_only: bool = False,
) -> list[str]:
    """Requirement/test conformance. Features preserved from a legacy document (a conversion) need no new proof;
    structure-only exempts ID-less features preserved from their base document. A changed implemented feature is
    listed for review (`changed_implemented_features`), not failed for unchanged tests."""
    errors = []
    markers = test_markers(files)
    legacy_sources = [doc for doc in previous.documents.values() if doc.legacy and doc.metadata.type != OVERVIEW]
    for doc in current.current():
        for feature in doc.features:
            old: Feature | None = None
            if not feature.requirements:
                matches = [
                    f
                    for d in previous.documents.values()
                    for f in d.features
                    if _normalized(f.text) == _normalized(feature.text)
                ]
                if len(matches) == 1:
                    old = matches[0]
                elif len(matches) > 1:
                    same = [f for f in matches if f.path == feature.path and f.anchor == feature.anchor]
                    old = same[0] if len(same) == 1 else None
                if (
                    old is None
                    and feature.text.strip()
                    and any(_preserved_parts(feature.text, [source.text]) for source in legacy_sources)
                ):
                    continue
                base = previous.documents.get(doc.path)
                if old is None and structure_only and base and _preserved_parts(feature.text, [base.text]):
                    continue
                if old is None:
                    errors.append(f"{doc.path}#{feature.anchor}: new or changed feature must define requirement IDs")
                continue
            origin = _origin(feature, previous)
            if origin.changed and any(not r.converted for r in feature.requirements):
                errors.append(f"{doc.path}#{feature.anchor}: changed legacy feature must be converted")
            if feature.status != "implemented":
                continue
            old = origin.old
            if not _feature_changed(feature, origin, previous) and (
                origin.preserved_conversion or (old is not None and old.status == "implemented")
            ):
                continue
            errors.extend(
                f"{doc.path}: {requirement.id} newly/changed implemented requirement has no test marker"
                for requirement in feature.requirements
                if not markers.get(requirement.id)
            )
    return errors


def heading_anchors(text: str) -> set[str]:
    seen: Counter[str] = Counter()
    result = set()
    for title in re.findall(r"^#{1,6} (.+)$", unfenced(text), re.MULTILINE):
        slug = anchor(title)
        count = seen[slug]
        result.add(f"{slug}-{count}" if count else slug)
        seen[slug] += 1
    return result


def link_errors(current: Catalog, files: Mapping[str, str], layout: Layout = LAYOUT) -> list[str]:
    """Links resolve, label their target's H1 and stay out of code; indexes copy summaries and reach every spec."""
    errors = []
    edges: dict[str, set[str]] = {}
    documents = {doc.path: doc for doc in current.current()}
    for doc in documents.values():
        if doc.entry:
            continue
        index_targets: dict[str, set[str]] = {}
        for label, raw in LINK.findall(doc.text):
            target = urlsplit(raw.strip("<>"))
            if target.scheme or target.netloc:
                continue
            path = posixpath.normpath(posixpath.join(posixpath.dirname(doc.path), unquote(target.path)))
            if not target.path:
                path = doc.path
            if path not in files and not any(p.startswith(path.rstrip("/") + "/") for p in files):
                errors.append(f"{doc.path}: unresolved link {raw}")
                continue
            if doc.metadata.type != "index" and not layout.contains(path) and not path.endswith(".md"):
                errors.append(f"{doc.path}: code/test link is forbidden: {raw}")
            destination = documents.get(path)
            if target.fragment and unquote(target.fragment) not in heading_anchors(files.get(path, "")):
                errors.append(f"{doc.path}: unresolved anchor {raw}")
            if destination and destination.metadata.type != OVERVIEW and label != destination.title:
                errors.append(f"{doc.path}: link label must match H1 of {path}")
            if doc.metadata.type == "index" and destination and path != doc.path:
                index_targets.setdefault(path, set()).add(raw)
                edges.setdefault(doc.path, set()).add(path)
        for path, targets in index_targets.items():
            if documents[path].entry:
                continue
            summary = documents[path].metadata.summary
            if not any(
                summary in line and any(f"]({raw})" in line for raw in targets) for line in doc.text.splitlines()
            ):
                errors.append(f"{doc.path}: index entry must copy summary for {path}")
    # A legacy root index starts no traversal: coverage applies once the root index is converted.
    root_index = current.documents.get(layout.index)
    if root_index is None or not root_index.legacy:
        indexed: set[str] = set()
        pending = [layout.index] if layout.index in documents else []
        while pending:
            path = pending.pop()
            if path not in indexed:
                indexed.add(path)
                pending.extend(edges.get(path, set()) - indexed)
        errors.extend(f"{path}: missing index coverage" for path in documents if path not in indexed)
    for root in layout.spec_trees:
        if any(p.startswith(root) for p in documents):
            if root + "README.md" not in documents:
                errors.append(f"{root}: missing tree index")
            if root == layout.overview:
                continue
            domains = {p[len(root) :].split("/")[0] for p in documents if p.startswith(root) and "/" in p[len(root) :]}
            for domain in sorted(domains):
                if root + domain + "/README.md" not in documents:
                    errors.append(f"{root}{domain}: missing domain index")
    return errors


def delta_document(delta: str, layout: Layout = LAYOUT) -> tuple[Document | None, list[str]]:
    """Parse a contract's spec delta as the features of one technical spec, with requirement errors."""
    path = f"{layout.trees[1]}contract-delta/delta.md"
    header = 'type: technical-spec\ndomain: contract-delta\nsummary: "Delta."\nimplements: []\ndepends_on: []'
    text = f"---\n{header}\n---\n\n# Delta\n\n{delta}"
    try:
        doc = document(path, text, layout)
    except SpecError as error:
        return None, [str(error)]
    errors = [
        f"{r.id}: {error}" for feature in doc.features for r in feature.requirements for error in _requirement_errors(r)
    ]
    return doc, errors


def _feature_body(text: str) -> str:
    return "\n".join(line.rstrip() for line in re.sub(r"(?m)^Status: \S+\n?", "", text, count=1).splitlines()).strip()


def _changed_features(
    current: Catalog, previous: Catalog, *, exact: bool
) -> list[tuple[str, Feature | None, Feature | None]]:
    """Features added, removed or changed in text (exact up to trailing whitespace, or normalized) or status."""
    keys: dict[tuple[str, str], list[Feature | None]] = {}
    for index, source in enumerate((previous, current)):
        for doc in source.documents.values():
            for feature in doc.features:
                keys.setdefault((doc.path, feature.anchor), [None, None])[index] = feature
    changed = []
    for (path, _anchor), (old, new) in sorted(keys.items()):
        text = _feature_body if exact else _normalized
        if old is None or new is None or (text(old.text), old.status) != (text(new.text), new.status):
            changed.append((path, old, new))
    return changed


def changed_paths(files: Mapping[str, str], before: Mapping[str, str]) -> list[str]:
    return sorted(path for path in files.keys() | before.keys() if files.get(path) != before.get(path))


def _marked_tests(files: Mapping[str, str]) -> dict[str, str]:
    """Signatures of spec-marked tests: each marked Python test, or a whole JS/TS test file with spec titles."""
    marked: dict[str, str] = {}
    for name in sorted({path for paths in test_markers(files).values() for path in paths}):
        text = files[name]
        if not name.endswith(".py"):
            marked[name] = _test_signature(name, text)
            continue
        for node in ast.walk(ast.parse(text, filename=name)):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) and _spec_decorated(node):
                marked[f"{name}::{node.name}"] = ast.dump(node)
    return marked


def _structure_free_text(text: str) -> list[str]:
    """Lines outside headings, `Status:` lines and blank lines; fenced code lines always count."""
    kept, fence = [], None
    for line in text.splitlines():
        marker = re.match(r"\s{0,3}(`{3,}|~{3,})", line)
        if fence is None and marker:
            fence = marker.group(1)
        elif fence is not None and marker and line.strip().startswith(fence) and not line.strip().strip(fence[0]):
            fence = None
        elif fence is None and (
            not line.strip() or re.match(r"\s{0,3}#{1,6}(\s|$)", line) or re.fullmatch(r"Status:\s*\S+\s*", line)
        ):
            continue
        kept.append(line)
    return kept


def _without_sections(text: str, anchors: set[str]) -> str:
    """`text` without the level-two sections whose heading anchors are in `anchors`, up to the next heading of level
    one or two outside fenced code."""
    if not anchors:
        return text
    kept, fence, dropping = [], None, False
    for line in text.splitlines():
        marker = re.match(r"\s{0,3}(`{3,}|~{3,})", line)
        if fence is None and marker:
            fence = marker.group(1)
        elif fence is not None and marker and line.strip().startswith(fence) and not line.strip().strip(fence[0]):
            fence = None
        elif fence is None and (heading := re.match(r"(#{1,2}) (.+)$", line)):
            dropping = heading[1] == "##" and anchor(heading[2]) in anchors
        if not dropping:
            kept.append(line)
    return "\n".join(kept)


def _conversion_only(path: str, feature: Feature | None, previous: Catalog) -> bool:
    """A feature change that only converts a legacy document: a pseudo-feature of the legacy document that the
    conversion removed, or a converted feature whose text the legacy document already held."""
    source = previous.documents.get(path)
    if source is None or not source.legacy:
        return False
    return feature is None or _preserved_parts(feature.text, [source.text])


def _without_added_frontmatter(text: str, base: str) -> str:
    """`text` without a frontmatter block that `base` lacked: converting a legacy document adds one."""
    lines = text.splitlines()
    if base.startswith("---\n") or not lines or lines[0] != "---" or "---" not in lines[1:]:
        return text
    return "\n".join(lines[lines.index("---", 1) + 1 :])


def classification_change_errors(
    relation: str,
    subjects: tuple[str, ...],
    delta: str | None,
    current: Catalog,
    previous: Catalog,
    files: Mapping[str, str],
    before: Mapping[str, str],
    no_spec_reason: str | None = None,
    layout: Layout = LAYOUT,
) -> list[str]:
    """The candidate's changes against its contract's Spec relation and payload."""
    errors = []
    paths = changed_paths(files, before)
    if relation in {"delivers", "changes"}:
        for rid in subjects:
            found = current.requirements.get(rid)
            if found is None or found[0].legacy or found[1].status != "implemented":
                errors.append(f"{rid}: delivered feature must finish implemented")
    if relation == "specifies":
        outside = outside_specs(paths, current, previous, layout)
        if outside:
            errors.append(f"specifies may change only {layout.root}/**: " + ", ".join(outside))
        for path, _old, feature in _changed_features(current, previous, exact=False):
            if feature is None:
                continue
            target = f"{path}#{feature.anchor}"
            if target not in subjects and _conversion_only(path, feature, previous):
                continue
            if feature.status not in {"proposed", "approved"}:
                errors.append(f"{target}: specifies must author proposed or approved features")
            if target not in subjects:
                errors.append(f"{target}: changed feature is absent from Spec references")
        for target in subjects:
            path, _, slug = target.partition("#")
            target_doc = current.documents.get(path)
            target_feature = next((f for f in target_doc.features if f.anchor == slug), None) if target_doc else None
            if target_feature is None or target_doc.legacy or target_feature.status not in {"proposed", "approved"}:
                errors.append(f"{target}: Spec references target must be an existing proposed/approved feature")
    elif relation == "changes":
        doc, problems = delta_document(delta or "", layout)
        expected = {feature.title: feature for feature in doc.features} if doc else {}
        errors.extend(f"spec delta: {problem}" for problem in problems)
        matched: set[str] = set()
        for path, old, feature in _changed_features(current, previous, exact=True):
            either = feature or old
            assert either is not None
            approved = expected.get(either.title)
            if (feature is None or approved is None) and _conversion_only(path, feature, previous):
                continue
            if feature is None or approved is None:
                errors.append(f"{path}#{either.anchor}: spec change is outside the approved delta")
                continue
            matched.add(feature.title)
            if _feature_body(feature.text) != _feature_body(approved.text):
                errors.append(f"{path}#{feature.anchor}: spec text differs from the approved delta")
        errors.extend(f"{title}: approved delta feature is missing" for title in expected if title not in matched)
    elif relation == "no-spec":
        specs_changed = [path for path in paths if path.startswith(layout.trees)]
        if no_spec_reason == "structure-only":
            # A reworded feature that stays implemented is no behavior change once its review says it mirrors the code.
            masked: dict[str, tuple[set[str], set[str]]] = {}
            for feature, sources in _changed_implemented(current, previous):
                if feature.status == "implemented" and not any(
                    previous.documents[source.path].legacy for source in sources
                ):
                    masked.setdefault(feature.path, (set(), set()))[0].add(feature.anchor)
                    for source in sources:
                        masked.setdefault(source.path, (set(), set()))[1].add(source.anchor)

            def structure(text: str, path: str, side: int) -> list[str]:
                return _structure_free_text(_without_sections(text, masked.get(path, (set(), set()))[side]))

            reworded = [
                path
                for path in specs_changed
                if path not in files
                or path not in before
                or structure(_without_added_frontmatter(files[path], before[path]), path, 0)
                != structure(before[path], path, 1)
            ]
            if reworded:
                errors.append(
                    "structure-only may change only headings, Status lines and added frontmatter: "
                    + ", ".join(reworded)
                )
        elif specs_changed:
            errors.append("no-spec must not change spec files: " + ", ".join(specs_changed))
        after, prior = _marked_tests(files), _marked_tests(before)
        tests_changed = sorted(key for key in after.keys() | prior.keys() if after.get(key) != prior.get(key))
        if tests_changed:
            errors.append("no-spec must not change spec-marked tests: " + ", ".join(tests_changed))
    return errors


def outside_specs(paths: Iterable[str], current: Catalog, previous: Catalog, layout: Layout = LAYOUT) -> list[str]:
    """Changed paths outside the specs root other than the root README the overview index declares as its entry."""
    entry = any(found.entry for c in (current, previous) if (found := c.documents.get(ROOT_README)))
    return [path for path in paths if not layout.contains(path) and not (entry and path == ROOT_README)]


def overview_alignment(current: Catalog, previous: Catalog, paths: Iterable[str]) -> list[dict[str, object]]:
    """Each changed product or technical spec document with every overview page covering it in the base or the
    candidate, the root README entry included: the pages its proof reviews for alignment."""
    covered = [current.coverage(), previous.coverage()]
    result: list[dict[str, object]] = []
    for path in sorted(paths):
        docs = [found for c in (current, previous) if (found := c.documents.get(path))]
        if docs and any(doc.metadata.type in DETAILED for doc in docs):
            pages = sorted(set().union(*(coverage.get(path, set()) for coverage in covered)))
            result.append({"spec": path, "covering pages": pages})
    return result


def research_errors(files: Mapping[str, str], before: Mapping[str, str], layout: Layout = LAYOUT) -> list[str]:
    """Research files are never edited; a dated folder may be deleted only as a whole, and nothing new sits loose
    directly in the research root besides its README.md; loose files an older repository already had are kept."""
    if layout.research is None:
        return []
    root = layout.research + "/"
    readme = root + "README.md"
    errors = []
    added = Counter(text for path, text in files.items() if path.startswith(root) and path not in before)
    for path, text in sorted(before.items()):
        if not path.startswith(root) or path == readme or files.get(path) == text:
            continue
        if path in files:
            errors.append(f"{path}: existing research is never edited")
        elif added[text]:
            added[text] -= 1
        else:
            folder_end = path.find("/", len(root))
            folder = path[: folder_end + 1] if folder_end != -1 else None
            if folder is None:
                errors.append(f"{path}: an existing loose research file cannot be deleted")
            elif any(candidate.startswith(folder) for candidate in files):
                errors.append(f"{path}: partial research folder deletion is not allowed")
    errors.extend(
        f"{path}: {root} holds only README.md and {root}<date>-<slug>/ folders"
        for path in sorted(files)
        if path.startswith(root) and "/" not in path[len(root) :] and path != readme and path not in before
    )
    return errors


def kind_change_errors(
    kind: str,
    ids: tuple[str, ...],
    current: Catalog,
    previous: Catalog,
    files: Mapping[str, str],
    before: Mapping[str, str],
    layout: Layout = LAYOUT,
) -> list[str]:
    """The candidate's changes against its contract-form Kind."""
    from delivery.contract import research_folder

    paths = changed_paths(files, before)
    if kind == "hitl-decide":
        return ["hitl-decide produces no PR: " + ", ".join(paths)] if paths else []
    if kind in {"afk-spec", "hitl-spec"}:
        outside = outside_specs(paths, current, previous, layout)
        if not outside:
            return []
        return [f"{kind} may change only {layout.root}/** and the root README overview entry: " + ", ".join(outside)]
    if kind == "afk-research":
        pattern = research_folder(layout.research)
        if pattern is None:
            return ["afk-research needs the research rules on (config `research`)"]
        folders = {match.group(0) for path in paths if (match := pattern.match(path))}
        outside = [path for path in paths if not pattern.match(path)]
        errors = [f"afk-research may add only one new {layout.research}/<date>-<slug>/ folder: " + ", ".join(outside)]
        errors = errors if outside else []
        if len(folders) > 1:
            errors.append("afk-research adds exactly one folder, not " + ", ".join(sorted(folders)))
        errors.extend(
            f"{folder}: afk-research adds a new folder"
            for folder in sorted(folders)
            if any(p.startswith(folder) for p in before)
        )
        return errors
    if kind == "afk-deliver":
        if ids:
            return classification_change_errors("delivers", ids, None, current, previous, files, before, layout=layout)
        return classification_change_errors(
            "no-spec", (), None, current, previous, files, before, "structure-only", layout
        )
    return []


def _file_content(content: bytes) -> str:
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        return "\0binary-sha256:" + hashlib.sha256(content).hexdigest()


def _git(root: Path, *args: str, stdin: bytes | None = None) -> bytes:
    return subprocess.run(
        ["git", "-C", str(root), *args], input=stdin, capture_output=True, check=True, timeout=60
    ).stdout


def _working_file(root: Path, name: str) -> str | None:
    """A working-tree file as Git stores it: a symlink as its target, never the content it points to."""
    path = root / name
    if path.is_symlink():
        return os.readlink(path)
    return _file_content(path.read_bytes()) if path.is_file() else None


def git_files(root: Path, revision: str | None = None, paths: tuple[str, ...] = ()) -> dict[str, str]:
    """Path -> content of the commit `revision`, or of the working tree (tracked and untracked, not ignored) without
    one; limited to `paths` (files or directories) when given."""
    pathspec = ("--", *paths) if paths else ()
    if revision is None:
        listed = _git(root, "ls-files", "-co", "--exclude-standard", "-z", *pathspec).decode()
        found = {name: _working_file(root, name) for name in sorted(set(listed.split("\0")) - {""})}
        return {name: text for name, text in found.items() if text is not None}
    listed = _git(root, "ls-tree", "-r", "-z", "--full-tree", revision, *pathspec).decode()
    blobs: list[tuple[str, str]] = []
    for entry in filter(None, listed.split("\0")):
        info, name = entry.split("\t", 1)
        _mode, kind, sha = info.split()
        if kind == "blob":
            blobs.append((name, sha))
    if not blobs:
        return {}
    output = _git(root, "cat-file", "--batch", stdin="".join(f"{sha}\n" for _name, sha in blobs).encode())
    files: dict[str, str] = {}
    cursor = 0
    for name, _sha in blobs:
        header_end = output.index(b"\n", cursor)
        size = int(output[cursor:header_end].split()[2])
        files[name] = _file_content(output[header_end + 1 : header_end + 1 + size])
        cursor = header_end + 1 + size + 1
    return files


def candidate_files(root: Path, base: str) -> dict[str, str]:
    """The working tree as Git compares it with `base`: paths Git reports changed (untracked included) read from the
    working tree, every other path as its `base` blob, so checkout filters (LFS) and symlinks change nothing."""
    before = git_files(root, base)
    diff = _git(root, "diff", "--no-renames", "--name-only", "-z", base, "--").decode().split("\0")
    untracked = _git(root, "ls-files", "-o", "--exclude-standard", "-z").decode().split("\0")
    changed = set(diff + untracked) - {""}
    working = {name: _working_file(root, name) for name in sorted(changed)}
    return {
        **{p: v for p, v in before.items() if p not in changed},
        **{p: v for p, v in working.items() if v is not None},
    }


def report(
    files: Mapping[str, str],
    before: Mapping[str, str],
    layout: Layout,
    contract: str | None = None,
    default_branch: str | None = None,
) -> dict[str, Any]:
    """The check of the candidate `files` against the baseline `before`, and against `contract` when given."""
    current = catalog(files, layout, changed=changed_paths(files, before))
    previous = catalog(before, layout)
    kind = None
    if contract is not None:
        from delivery.contract import classification, parse_contract

        parsed = parse_contract(contract, default_branch, research_root=layout.research)
        kind = classification(parsed, previous, specs_root=layout.root)
    structure_only = kind is not None and (
        (kind.relation == "no-spec" and kind.no_spec_reason == "structure-only")
        or (kind.kind == "afk-deliver" and not kind.requirement_ids)
    )
    errors = [
        *current.errors,
        *link_errors(current, files, layout),
        *conformance_errors(current, previous, files, before, structure_only=structure_only),
        *research_errors(files, before, layout),
    ]
    if kind is not None and kind.kind is not None:
        errors.extend(kind_change_errors(kind.kind, kind.requirement_ids, current, previous, files, before, layout))
    elif kind is not None:
        subjects = kind.spec_references if kind.relation == "specifies" else kind.requirement_ids
        errors.extend(
            classification_change_errors(
                kind.relation, subjects, kind.spec_delta, current, previous, files, before, kind.no_spec_reason, layout
            )
        )
    return {
        "counts": current.counts(),
        "implemented, unproven": current.unproven(test_markers(files)),
        "unread markers": unread_test_markers(files),
        "legacy documents": current.legacy(),
        "overview alignment": overview_alignment(current, previous, changed_paths(files, before)),
        "changed implemented features": changed_implemented_features(current, previous),
        **({"classification": kind.summary} if kind is not None else {}),
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="splice.py specs", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--base",
        help="Baseline revision; its merge-base with HEAD is used. Default origin/<defaultBranch>; an empty value "
        "checks the working tree against itself (structure, links and coverage only)",
    )
    parser.add_argument("--contract", type=Path, help="Also check the candidate against this issue body file")
    args = parser.parse_args(argv)
    try:
        from delivery import common as splice_common

        root = splice_common.repo_root()
        # In a SPLICE repository (its configuration present) a SPLICE version other than its pin refuses.
        config = splice_common.load_config(root, required=(root / splice_common.CONFIG_PATH).is_file())
        try:
            name = splice_common.repository(root).split("/", 1)[1]
        except splice_common.BlockedError:
            name = root.name
        layout = layout_from(config, name)
        base = f"origin/{config['defaultBranch']}" if args.base is None else args.base
        if base:
            merge_base = _git(root, "merge-base", base, "HEAD").decode().strip()
            files, before = candidate_files(root, merge_base), git_files(root, merge_base)
        else:
            files = git_files(root)
            before = dict(files)
        contract = args.contract.read_text(encoding="utf-8") if args.contract else None
        output = report(files, before, layout, contract, str(config["defaultBranch"]))
        print(json.dumps(output, indent=2))
        return 1 if output["errors"] else 0
    except (ValueError, OSError, UnicodeError, subprocess.SubprocessError, RuntimeError) as error:
        detail = (
            error.stderr.decode(errors="replace").strip() if isinstance(error, subprocess.CalledProcessError) else ""
        )
        print(json.dumps({"error": detail or str(error)}))
        return 1
