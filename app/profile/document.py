"""The profile document: one typed JSON document per profile (docs/53-profile.md).

One source of truth for both views of /profile. `entries` are the records the portfolio cards
and the career timeline both draw (a job, a business, a project, a degree...), each with a
stable id; sections only arrange and title them. Dates are partial (`2021`, `2021-06`,
`2021-06-14`) because people often remember only a year; an entry with no start date is shown
in the portfolio and listed as "undated" by the timeline, never placed on a guessed date.

`public_view()` is the only way a document reaches an unauthenticated reader: it drops every
private section, entry, item and link, and the references to them.
`from_legacy()` converts the old portfolio JSON (finance.portfolio_profiles) and drops the
template placeholders it carried (`[Role]`, `[Company / Freelance]`...), so they never
become real-looking content.
"""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

SCHEMA = 1
Visibility = Literal["public", "private"]
Size = Literal["s", "m", "l", "w"]
Id = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,47}$")]
ImageId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
PartialDate = Annotated[
    str, StringConstraints(pattern=r"^\d{4}(-(0[1-9]|1[0-2])(-(0[1-9]|[12]\d|3[01]))?)?$")
]
Short = Annotated[str, StringConstraints(max_length=160)]
Text = Annotated[str, StringConstraints(max_length=4000)]
Tag = Annotated[str, StringConstraints(min_length=1, max_length=80)]

ENTRY_KINDS = (
    "work",
    "business",
    "project",
    "education",
    "certification",
    "skill",
    "research",
    "achievement",
    "personal",
)
EntryKind = Literal[
    "work",
    "business",
    "project",
    "education",
    "certification",
    "skill",
    "research",
    "achievement",
    "personal",
]
SectionKind = Literal[
    "about",
    "glance",
    "experience",
    "businesses",
    "projects",
    "skills",
    "education",
    "certifications",
    "achievements",
    "research",
    "learning",
    "interests",
    "links",
    "custom",
]
# Sections that list entries, and the entry kind each one lists.
SECTION_ENTRIES: dict[str, str] = {
    "experience": "work",
    "businesses": "business",
    "projects": "project",
    "education": "education",
    "certifications": "certification",
    "achievements": "achievement",
    "research": "research",
}
LinkKind = Literal["github", "linkedin", "website", "email", "phone", "x", "youtube", "other"]
_URL = re.compile(r"^(https://[^\s]{3,500}|mailto:[^\s@]+@[^\s@]+|tel:\+?[0-9 ()-]{4,40})$")


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Link(_M):
    id: Id
    label: Short
    url: Annotated[str, StringConstraints(max_length=520)]
    kind: LinkKind = "website"
    visibility: Visibility = "public"

    @model_validator(mode="after")
    def _url(self) -> Link:
        if not _URL.match(self.url):
            raise ValueError("a link is https://, mailto: or tel:")
        return self


class Fact(_M):
    k: Short
    v: Short


class FlowStep(_M):
    label: Short
    tech: Short = ""


class Item(_M):
    """A row of a text section: an about focus, a glance fact, an interest, a learning goal."""

    id: Id
    title: Short = ""
    body: Text = ""
    tag: Short = ""
    visibility: Visibility = "public"


class Hero(_M):
    name: Short = ""
    headline: Short = ""
    roles: Annotated[list[Tag], Field(max_length=12)] = []
    summary: Text = ""
    location: Short = ""
    photo: ImageId | None = None
    links: Annotated[list[Link], Field(max_length=24)] = []
    ticker: Annotated[list[Tag], Field(max_length=16)] = []


class SkillGroup(_M):
    id: Id
    name: Short
    items: Annotated[list[Tag], Field(max_length=60)] = []
    visibility: Visibility = "public"


class Entry(_M):
    id: Id
    kind: EntryKind
    title: Short
    org: Short = ""
    role: Short = ""
    summary: Text = ""
    bullets: Annotated[
        list[Annotated[str, StringConstraints(max_length=600)]], Field(max_length=30)
    ] = []
    tech: Annotated[list[Tag], Field(max_length=40)] = []
    start: PartialDate | None = None
    end: PartialDate | None = None
    ongoing: bool = False
    dates_text: Short = ""
    location: Short = ""
    logo: ImageId | None = None
    images: Annotated[list[ImageId], Field(max_length=12)] = []
    links: Annotated[list[Link], Field(max_length=12)] = []
    related: Annotated[list[Id], Field(max_length=24)] = []
    facts: Annotated[list[Fact], Field(max_length=12)] = []
    flow: Annotated[list[FlowStep], Field(max_length=12)] = []
    flow_label: Short = ""
    visibility: Visibility = "public"
    featured: bool = False

    @model_validator(mode="after")
    def _dates(self) -> Entry:
        if self.ongoing and self.end:
            raise ValueError(f"{self.id}: an ongoing entry has no end date")
        if self.end and not self.start:
            raise ValueError(f"{self.id}: an end date needs a start date")
        if self.start and self.end and _pad(self.end, True) < _pad(self.start, False):
            raise ValueError(f"{self.id}: ends before it starts")
        if self.id in self.related:
            raise ValueError(f"{self.id}: an entry is not related to itself")
        return self


class Section(_M):
    id: Id
    kind: SectionKind
    title: Short
    size: Size = "m"
    visibility: Visibility = "public"
    collapsed: bool = False
    body: Text = ""
    items: Annotated[list[Item], Field(max_length=40)] = []
    # Entry ids in display order for entry sections; entries of the kind not listed follow.
    order: Annotated[list[Id], Field(max_length=200)] = []


class Document(_M):
    schema_: Literal[1] = Field(default=1, alias="schema")
    hero: Hero = Hero()
    sections: Annotated[list[Section], Field(max_length=40)] = []
    entries: Annotated[list[Entry], Field(max_length=200)] = []
    skills: Annotated[list[SkillGroup], Field(max_length=24)] = []

    model_config = ConfigDict(extra="forbid", populate_by_name=True, str_strip_whitespace=True)

    @model_validator(mode="after")
    def _ids(self) -> Document:
        seen: set[str] = set()

        def add(kind: str, ident: str) -> None:
            key = f"{kind}:{ident}"
            if key in seen:
                raise ValueError(f"duplicate {kind} id {ident}")
            seen.add(key)

        for sec in self.sections:
            add("section", sec.id)
            for it in sec.items:
                add("item", it.id)
        for e in self.entries:
            add("entry", e.id)
            for ln in e.links:
                add("link", ln.id)
        for ln in self.hero.links:
            add("link", ln.id)
        for g in self.skills:
            add("skill", g.id)
        entry_ids = {e.id for e in self.entries}
        for e in self.entries:
            missing = [r for r in e.related if r not in entry_ids]
            if missing:
                raise ValueError(f"{e.id}: related entries {missing} do not exist")
        for sec in self.sections:
            missing = [r for r in sec.order if r not in entry_ids]
            if missing:
                raise ValueError(f"section {sec.id}: ordered entries {missing} do not exist")
        return self

    def dump(self) -> dict[str, Any]:
        return self.model_dump(mode="json", by_alias=True)


def _pad(d: str, end: bool) -> str:
    """A partial date as a comparable full date: its first day, or its last for an end."""
    if len(d) == 4:
        return f"{d}-12-31" if end else f"{d}-01-01"
    if len(d) == 7:
        return f"{d}-31" if end else f"{d}-01"
    return d


def images_in(doc: dict[str, Any]) -> set[str]:
    """Every image id a (validated, dumped) document refers to."""
    out: set[str] = set()
    photo = (doc.get("hero") or {}).get("photo")
    if photo:
        out.add(photo)
    for e in doc.get("entries") or []:
        if e.get("logo"):
            out.add(e["logo"])
        out.update(e.get("images") or [])
    return out


def pub(x: dict[str, Any]) -> bool:
    return bool(x.get("visibility", "public") == "public")


def public_view(doc: dict[str, Any]) -> dict[str, Any]:
    """What an unauthenticated reader may see: private parts removed, empty sections dropped."""
    d = Document.model_validate(doc).dump()
    d["hero"]["links"] = [ln for ln in d["hero"]["links"] if pub(ln)]
    entries = [e for e in d["entries"] if pub(e)]
    keep = {e["id"] for e in entries}
    for e in entries:
        e["links"] = [ln for ln in e["links"] if pub(ln)]
        e["related"] = [r for r in e["related"] if r in keep]
    d["entries"] = entries
    d["skills"] = [g for g in d["skills"] if pub(g) and g["items"]]
    sections = []
    for sec in d["sections"]:
        if not pub(sec):
            continue
        sec["items"] = [it for it in sec["items"] if pub(it)]
        sec["order"] = [r for r in sec["order"] if r in keep]
        if _has_content(sec, d):
            sections.append(sec)
    d["sections"] = sections
    return d


def _has_content(sec: dict[str, Any], d: dict[str, Any]) -> bool:
    kind = sec["kind"]
    if kind in SECTION_ENTRIES:
        return any(e["kind"] == SECTION_ENTRIES[kind] for e in d["entries"])
    if kind == "skills":
        return bool(d["skills"])
    if kind == "links":
        return bool(d["hero"]["links"])
    return bool(sec["body"] or sec["items"])


# --- the old portfolio JSON -----------------------------------------------------------------

_PLACEHOLDER = re.compile(r"\[[^\]]*\]")
_MONTHS = {
    m: i
    for i, m in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1
    )
}
_DATE = re.compile(r"(?:\b([A-Za-z]{3})[a-z]*\.?\s+)?\b((?:19|20)\d{2})\b")
_PRESENT = re.compile(r"\b(present|now|current|ongoing|today)\b", re.I)


def _clean(value: Any) -> str:
    """A legacy string, or '' when it is (or contains) a template placeholder like [Role]."""
    s = str(value or "").strip()
    return "" if _PLACEHOLDER.search(s) else s


def _clean_list(values: Any) -> list[str]:
    return [c for c in (_clean(v) for v in (values or [])) if c]


def parse_dates(text: str) -> tuple[str | None, str | None, bool]:
    """Dates written in the old free-text field (`Jan 2021 - Present`, `2019 - 2022`).
    Only what is written: no month is assumed, nothing is filled in."""
    found: list[str] = []
    for mon, year in _DATE.findall(text or ""):
        m = _MONTHS.get(mon[:3].lower()) if mon else None
        found.append(f"{year}-{m:02d}" if m else year)
    ongoing = bool(_PRESENT.search(text or ""))
    start = found[0] if found else None
    end = found[1] if len(found) > 1 and not ongoing else None
    if start and end and _pad(end, True) < _pad(start, False):
        return None, None, False
    return start, end, ongoing and start is not None


def _slug(text: str, used: set[str], prefix: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or prefix
    if not base[0].isalnum():
        base = f"{prefix}-{base}"
    out, n = base, 2
    while out in used:
        out, n = f"{base}-{n}", n + 1
    used.add(out)
    return out


def _link_kind(url: str) -> str:
    u = url.lower()
    for host, kind in (
        ("github.com", "github"),
        ("linkedin.com", "linkedin"),
        ("youtube.com", "youtube"),
        ("x.com", "x"),
        ("twitter.com", "x"),
    ):
        if host in u:
            return kind
    if u.startswith("mailto:"):
        return "email"
    if u.startswith("tel:"):
        return "phone"
    return "website"


def _links(raw: Any, used: set[str]) -> list[dict[str, Any]]:
    out = []
    for ln in raw or []:
        url = _clean(ln.get("href") or ln.get("url") or ln.get("value"))
        label = _clean(ln.get("label")) or url
        if not url or not _URL.match(url):
            continue
        out.append(
            {
                "id": _slug(label, used, "link"),
                "label": label[:160],
                "url": url,
                "kind": _link_kind(url),
            }
        )
    return out


def _entry(
    raw: dict[str, Any], used: set[str], links: set[str], featured: bool
) -> dict[str, Any] | None:
    title = _clean(raw.get("title") or raw.get("role") or raw.get("degree"))
    if not title:
        return None
    role = _clean(raw.get("role"))
    kind = "business" if "founder" in role.lower() else "project"
    flow = []
    for step in raw.get("flow") or []:
        if isinstance(step, dict):
            label, tech = _clean(step.get("label")), _clean(step.get("tech"))
        else:
            label, tech = _clean(step), ""
        if label:
            flow.append({"label": label, "tech": tech})
    facts = [{"k": _clean(f.get("k")), "v": _clean(f.get("v"))} for f in raw.get("facts") or []]
    facts = [f for f in facts if f["k"] and f["v"]]
    if _clean(raw.get("storage")):
        facts.append({"k": "storage", "v": _clean(raw.get("storage"))})
    return {
        "id": _slug(title.split(":")[0], used, "entry"),
        "kind": kind,
        "title": title,
        "org": _clean(raw.get("kind")) if kind == "project" else "",
        "role": role,
        "summary": _clean(raw.get("pitch")),
        "bullets": _clean_list(raw.get("bullets")),
        "tech": _clean_list(raw.get("stack")),
        "links": _links(raw.get("links"), links),
        "facts": facts,
        "flow": flow,
        "flow_label": _clean(raw.get("flowLabel")),
        "featured": featured,
    }


def from_legacy(content: dict[str, Any]) -> dict[str, Any]:
    """Convert the old portfolio JSON into a validated document. Placeholders are dropped."""
    used: set[str] = set()
    links: set[str] = set()
    hero_raw = content.get("hero") or {}
    hero = {
        "name": _clean(hero_raw.get("name")),
        "headline": _clean(hero_raw.get("title")),
        "roles": _clean_list(hero_raw.get("roles")),
        "summary": _clean(hero_raw.get("summary")),
        "links": _links(hero_raw.get("links"), links),
        "ticker": _clean_list(content.get("ticker")),
    }
    entries: list[dict[str, Any]] = []
    if isinstance(content.get("featured"), dict):
        e = _entry(content["featured"], used, links, featured=True)
        if e:
            entries.append(e)
    for p in content.get("projects") or []:
        e = _entry(p, used, links, featured=False)
        if e:
            entries.append(e)
    for x in content.get("experience") or []:
        role, org = _clean(x.get("role")), _clean(x.get("org"))
        if not (role or org):
            continue
        dates = _clean(x.get("dates"))
        start, end, ongoing = parse_dates(dates)
        entries.append(
            {
                "id": _slug(f"{org or role}", used, "work"),
                "kind": "work",
                "title": role or org,
                "org": org,
                "role": role,
                "bullets": _clean_list(x.get("bullets")),
                "start": start,
                "end": end,
                "ongoing": ongoing,
                "dates_text": dates,
            }
        )
    for x in content.get("education") or []:
        degree, school = _clean(x.get("degree")), _clean(x.get("school"))
        if not (degree or school):
            continue
        year = _clean(x.get("year"))
        start, end, ongoing = parse_dates(year)
        if start and not end and not ongoing:  # "2019" on a degree is when it ended
            start, end = None, None
        entries.append(
            {
                "id": _slug(f"{school or degree}", used, "edu"),
                "kind": "education",
                "title": degree or school,
                "org": school,
                "start": start,
                "end": end,
                "ongoing": ongoing,
                "dates_text": year,
            }
        )
    sids: set[str] = set()
    iids: set[str] = set()
    about = content.get("about") or {}
    sections: list[dict[str, Any]] = [
        {
            "id": _slug("about", sids, "s"),
            "kind": "about",
            "title": "About",
            "size": "l",
            "body": _clean(about.get("intro")),
            "items": [
                {
                    "id": _slug(_clean(f.get("title")) or "focus", iids, "i"),
                    "title": _clean(f.get("title")),
                    "body": _clean(f.get("body")),
                    "tag": _clean(f.get("tag")),
                }
                for f in about.get("focus") or []
                if _clean(f.get("title"))
            ],
        },
        {
            "id": _slug("glance", sids, "s"),
            "kind": "glance",
            "title": "At a glance",
            "size": "m",
            "items": [
                {
                    "id": _slug(_clean(g.get("k")) or "fact", iids, "i"),
                    "title": _clean(g.get("k")),
                    "body": _clean(g.get("v")),
                }
                for g in content.get("glance") or []
                if _clean(g.get("k")) and _clean(g.get("v"))
            ],
        },
        {"id": _slug("projects", sids, "s"), "kind": "projects", "title": "Projects", "size": "w"},
        {
            "id": _slug("businesses", sids, "s"),
            "kind": "businesses",
            "title": "Businesses",
            "size": "m",
        },
        {
            "id": _slug("experience", sids, "s"),
            "kind": "experience",
            "title": "Experience",
            "size": "l",
        },
        {"id": _slug("skills", sids, "s"), "kind": "skills", "title": "Skills", "size": "l"},
        {
            "id": _slug("education", sids, "s"),
            "kind": "education",
            "title": "Education",
            "size": "m",
        },
        {"id": _slug("links", sids, "s"), "kind": "links", "title": "Links", "size": "s"},
    ]
    gids: set[str] = set()
    skills = [
        {
            "id": _slug(_clean(g.get("group")), gids, "g"),
            "name": _clean(g.get("group")),
            "items": _clean_list(g.get("items")),
        }
        for g in content.get("stack") or []
        if _clean(g.get("group"))
    ]
    doc = {
        "schema": SCHEMA,
        "hero": hero,
        "sections": sections,
        "entries": entries,
        "skills": skills,
    }
    return Document.model_validate(doc).dump()


def empty_document() -> dict[str, Any]:
    """A new profile: the standard sections, nothing in them."""
    return from_legacy({})
