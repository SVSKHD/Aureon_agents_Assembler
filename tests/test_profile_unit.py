"""The profile document (docs/53-profile.md): validation, the public filter and the
conversion of the old portfolio JSON, without a database."""

from __future__ import annotations

import json
import re
from copy import deepcopy
from typing import Any

import pytest

from app.profile.document import Document, from_legacy, images_in, parse_dates, public_view
from app.services.profile import LEGACY_DEFAULT, sniff

IMG = "a" * 64


def _doc() -> dict[str, Any]:
    return {
        "schema": 1,
        "hero": {
            "name": "Ada",
            "photo": IMG,
            "links": [
                {"id": "gh", "label": "GitHub", "url": "https://github.com/x", "kind": "github"},
                {"id": "ph", "label": "Phone", "url": "tel:+91 1234", "kind": "phone",
                 "visibility": "private"},
            ],
        },
        "sections": [
            {"id": "about", "kind": "about", "title": "About", "body": "Hi",
             "items": [{"id": "secret", "title": "Private note", "visibility": "private"}]},
            {"id": "exp", "kind": "experience", "title": "Experience", "order": ["job", "side"]},
            {"id": "hidden", "kind": "custom", "title": "Hidden", "body": "x",
             "visibility": "private"},
            {"id": "edu", "kind": "education", "title": "Education"},
        ],
        "entries": [
            {"id": "job", "kind": "work", "title": "Engineer", "start": "2021-03",
             "ongoing": True, "related": ["side"]},
            {"id": "side", "kind": "work", "title": "Side job", "start": "2020",
             "end": "2021", "visibility": "private", "logo": "b" * 64},
        ],
        "skills": [{"id": "fe", "name": "Frontend", "items": ["Vue"]}],
    }  # fmt: skip


def test_valid_document_round_trips() -> None:
    d = Document.model_validate(_doc()).dump()
    assert d["schema"] == 1 and d["entries"][0]["start"] == "2021-03"
    assert images_in(d) == {IMG, "b" * 64}


@pytest.mark.parametrize(
    ("path", "value", "needle"),
    [
        (("entries", 0, "end"), "2022", "ongoing"),
        (("entries", 1, "end"), "2019", "ends before"),
        (("entries", 1, "start"), "2020-13", "pattern"),
        (("entries", 0, "related"), ["nope"], "do not exist"),
        (("entries", 1, "id"), "job", "duplicate"),
        (("hero", "links", 0, "url"), "javascript:alert(1)", "https"),
        (("hero", "links", 0, "url"), "http://plain.example", "https"),
        (("sections", 1, "kind"), "nonsense", "literal"),
    ],
)
def test_invalid_documents_are_refused(path: tuple[Any, ...], value: Any, needle: str) -> None:
    d = deepcopy(_doc())
    target: Any = d
    for p in path[:-1]:
        target = target[p]
    target[path[-1]] = value
    with pytest.raises(ValueError) as exc:
        Document.model_validate(d)
    assert needle in str(exc.value).lower()


def test_unknown_fields_are_refused() -> None:
    d = _doc()
    d["entries"][0]["salary"] = 1
    with pytest.raises(ValueError):
        Document.model_validate(d)


def test_public_view_removes_every_private_part() -> None:
    p = public_view(_doc())
    text = json.dumps(p)
    assert "tel:" not in text and "Private note" not in text and "Side job" not in text
    assert "b" * 64 not in text  # the private entry's logo goes with it
    assert [s["id"] for s in p["sections"]] == ["about", "exp"]  # private and empty sections go
    assert p["entries"][0]["related"] == [] and p["sections"][1]["order"] == ["job"]
    assert images_in(p) == {IMG}


def test_dates_are_read_only_as_written() -> None:
    assert parse_dates("Jan 2021 - Present") == ("2021-01", None, True)
    assert parse_dates("2019 - 2022") == ("2019", "2022", False)
    assert parse_dates("March 2018 to Sep 2020") == ("2018-03", "2020-09", False)
    assert parse_dates("[Start ? End]") == (None, None, False)
    assert parse_dates("Present") == (None, None, False)
    assert parse_dates("2022 - 2019") == (None, None, False)


def test_legacy_portfolio_converts_without_placeholders() -> None:
    raw = json.loads(LEGACY_DEFAULT.read_text("utf-8"))
    d = from_legacy(raw)
    text = json.dumps(d)
    assert not re.search(r"\[[A-Za-z][^\]\"]*\]", text)  # no [Role]-style placeholder survives
    assert "[Role]" not in text and "[Degree]" not in text and "[Company" not in text
    kinds = {e["id"]: e["kind"] for e in d["entries"]}
    assert kinds["pawsattva"] == "business" and kinds["aureon-beast"] == "project"
    assert next(e for e in d["entries"] if e["featured"])["id"] == "aureon-beast"
    assert not any(e["start"] for e in d["entries"])  # the old data has no dates; none invented
    assert d["hero"]["name"] == raw["hero"]["name"]
    assert sum(len(g["items"]) for g in d["skills"]) == sum(len(g["items"]) for g in raw["stack"])
    assert {i["title"] for s in d["sections"] if s["kind"] == "glance" for i in s["items"]} == {
        g["k"] for g in raw["glance"]
    }


def test_legacy_with_real_experience_keeps_it_and_its_dates() -> None:
    d = from_legacy({"experience": [{"role": "Dev", "org": "Acme", "dates": "Jun 2020 - Present",
                                     "bullets": ["Built it", "[Achievement]"]}]})  # fmt: skip
    (e,) = d["entries"]
    assert (e["kind"], e["start"], e["ongoing"], e["bullets"]) == (
        "work",
        "2020-06",
        True,
        ["Built it"],
    )


def test_sniff_accepts_only_images() -> None:
    assert sniff(b"\x89PNG\r\n\x1a\n....") == "image/png"
    assert sniff(b"GIF89a....") == "image/gif"
    assert sniff(b"<svg xmlns=") is None and sniff(b"%PDF-1.7") is None
