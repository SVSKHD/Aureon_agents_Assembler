# ruff: noqa: F811  (the make_env fixture is imported; long request lines read better whole)
"""The profile API against the test database (docs/53-profile.md): the old portfolio carried
over, the public read with private parts removed server-side, owner-only drafts, versions,
publish/unpublish, validation, images (owner vs public) and the audit trail."""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.models.auth import AuditEvent
from tests.test_finance_db import Env, EnvFactory, make_env  # noqa: F401

pytestmark = pytest.mark.db
PUB = "/api/public/profile"
OWN = "/api/v1/profile"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


async def _ok(r: Any, code: int = 200) -> Any:
    assert r.status_code == code, r.text
    return r.json()


async def _owned(env: Env) -> dict[str, Any]:
    (p,) = await _ok(await env.get("admin", OWN))
    return dict(p)


async def _save(env: Env, p: dict[str, Any], doc: dict[str, Any], code: int = 200) -> Any:
    r = await env.send(
        "admin",
        "PUT",
        f"{OWN}/{p['handle']}/draft",
        json={"version": p["version"], "document": doc},
    )
    return await _ok(r, code)


async def test_old_portfolio_row_becomes_the_published_profile(make_env: EnvFactory) -> None:
    async with make_env() as env:
        legacy = {
            "hero": {"name": "Ada L", "title": "Engineer", "roles": ["apps"]},
            "experience": [{"role": "[Role]", "org": "[Company]", "dates": "[Start]"}],
        }
        await env.sql(
            "INSERT INTO public.portfolio_profiles (id, content, updated_at) "
            "VALUES ('hithesh', CAST(:c AS jsonb), now())",
            c=json.dumps(legacy),
        )
        pub = await _ok(await env.get("a", PUB))
        assert pub["handle"] == "hithesh" and pub["document"]["hero"]["name"] == "Ada L"
        assert pub["document"]["entries"] == []  # placeholders were not carried over
        p = await _owned(env)
        assert (p["source"], p["is_primary"], p["has_unpublished"]) == ("legacy", True, False)


async def test_without_a_row_the_bundled_portfolio_is_used(make_env: EnvFactory) -> None:
    async with make_env() as env:
        anon = env.clients["a"]
        await anon.post("/api/auth/logout", headers={"x-csrf-token": env.csrf["a"]})
        pub = await _ok(await anon.get(PUB))
        assert pub["document"]["hero"]["name"] == "Hithesh SVSK"
        assert (await _owned(env))["source"] == "bundled"
        assert (await _ok(await anon.get(f"{PUB}/hithesh")))["handle"] == "hithesh"
        assert (await anon.get(f"{PUB}/nobody")).status_code == 404


async def test_only_admins_reach_the_editor(make_env: EnvFactory) -> None:
    async with make_env() as env:
        await env.get("admin", OWN)
        assert (await env.get("a", OWN)).status_code == 403
        assert (await env.get("a", f"{OWN}/hithesh")).status_code == 403
        r = await env.send("a", "PUT", f"{OWN}/hithesh/draft", json={"version": 1, "document": {}})
        assert r.status_code == 403
        r = await env.clients["admin"].put(
            f"{OWN}/hithesh/draft", json={"version": 1, "document": {}}
        )
        assert r.status_code == 403  # no CSRF header
        assert (
            await env.send("a", "POST", f"{OWN}/hithesh/publish", json={"version": 1})
        ).status_code == 403


async def test_draft_publish_cycle_and_private_parts(make_env: EnvFactory) -> None:
    async with make_env() as env:
        p = await _owned(env)
        doc = p["draft"]
        doc["entries"].append(
            {
                "id": "acme",
                "kind": "work",
                "title": "Engineer",
                "org": "Acme",
                "start": "2021-06",
                "ongoing": True,
                "visibility": "private",
            }
        )
        doc["hero"]["links"].append(
            {
                "id": "mail",
                "label": "Email",
                "url": "mailto:a@b.co",
                "kind": "email",
                "visibility": "private",
            }
        )
        saved = await _save(env, p, doc)
        assert saved["version"] == p["version"] + 1 and saved["has_unpublished"]
        # Not public until published.
        assert "Acme" not in json.dumps(await _ok(await env.get("a", PUB)))
        # A stale version is refused; nothing is overwritten.
        await _save(env, p, doc, 409)
        stale = await env.send(
            "admin", "POST", f"{OWN}/hithesh/publish", json={"version": p["version"]}
        )
        assert stale.status_code == 409
        out = await _ok(
            await env.send(
                "admin", "POST", f"{OWN}/hithesh/publish", json={"version": saved["version"]}
            )
        )
        assert not out["has_unpublished"]
        # Published, but private parts never reach the public response.
        text = json.dumps(await _ok(await env.get("a", PUB)))
        assert "Acme" not in text and "mailto:" not in text
        # Making the entry public shows it after the next publish, with its real dates.
        doc["entries"][-1]["visibility"] = "public"
        saved = await _save(env, out, doc)
        await env.send(
            "admin", "POST", f"{OWN}/hithesh/publish", json={"version": saved["version"]}
        )
        e = next(
            x
            for x in (await _ok(await env.get("a", PUB)))["document"]["entries"]
            if x["id"] == "acme"
        )
        assert (e["start"], e["end"], e["ongoing"]) == ("2021-06", None, True)
        prev = await _ok(await env.get("admin", f"{OWN}/hithesh/preview"))
        assert "mailto:" not in json.dumps(prev)
        # Unpublish takes the page down.
        await _ok(await env.send("admin", "POST", f"{OWN}/hithesh/unpublish"))
        assert (await env.get("a", PUB)).status_code == 404
        async with env.maker() as db:
            from sqlalchemy import select

            events = (await db.execute(select(AuditEvent.event_type, AuditEvent.details))).all()
        kinds = [e for e, _ in events]
        assert kinds.count("profile_draft_saved") == 2 and "profile_unpublished" in kinds
        assert all("document" not in d for _, d in events)


async def test_invalid_documents_are_refused(make_env: EnvFactory) -> None:
    async with make_env() as env:
        p = await _owned(env)
        bad = dict(p["draft"])
        bad["entries"] = [{"id": "x", "kind": "work", "title": "X", "start": "2022", "end": "2020"}]
        r = await _save(env, p, bad, 422)
        assert r["detail"]["code"] == "invalid_document" and "ends before" in r["detail"]["detail"]
        bad["entries"] = [{"id": "x", "kind": "work", "title": "X", "logo": "c" * 64}]
        assert (await _save(env, p, bad, 422))["detail"]["code"] == "unknown_image"
        assert (await _owned(env))["version"] == p["version"]


async def test_images_are_public_only_while_the_published_page_shows_them(
    make_env: EnvFactory,
) -> None:
    async with make_env() as env:
        p = await _owned(env)
        up = await env.send(
            "admin", "POST", f"{OWN}/hithesh/images", files={"file": ("me.png", PNG, "image/png")}
        )
        img = (await _ok(up, 201))["id"]
        svg = await env.send(
            "admin",
            "POST",
            f"{OWN}/hithesh/images",
            files={"file": ("x.png", b"<svg onload=alert(1)>", "image/png")},
        )
        assert svg.status_code == 415
        big = await env.send(
            "admin",
            "POST",
            f"{OWN}/hithesh/images",
            files={"file": ("x.png", PNG + b"0" * (5 * 1024 * 1024), "image/png")},
        )
        assert big.status_code == 413
        assert (
            await env.send(
                "a", "POST", f"{OWN}/hithesh/images", files={"file": ("me.png", PNG, "image/png")}
            )
        ).status_code == 403
        assert (await env.get("admin", f"{OWN}/hithesh/images/{img}")).content == PNG
        assert (
            await env.get("a", f"{PUB}/hithesh/images/{img}")
        ).status_code == 404  # not shown yet
        doc = p["draft"]
        doc["hero"]["photo"] = img
        saved = await _save(env, p, doc)
        assert (await env.get("a", f"{PUB}/hithesh/images/{img}")).status_code == 404  # draft only
        await env.send(
            "admin", "POST", f"{OWN}/hithesh/publish", json={"version": saved["version"]}
        )
        r = await env.get("a", f"{PUB}/hithesh/images/{img}")
        assert r.status_code == 200 and r.headers["content-type"] == "image/png"
        assert r.headers["x-content-type-options"] == "nosniff"
