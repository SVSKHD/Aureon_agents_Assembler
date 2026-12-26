# ruff: noqa: E501, S603, S607  (messages read best unwrapped; a CI tool that runs node/go/python on the repo's own packs)
"""Validate course packs: structure (app/learning/packs.py) and EXECUTION of every exercise whose
language can run (docs/51-learning.md, "Course packs").

    python scripts/validate_learning_packs.py                 # every pack
    python scripts/validate_learning_packs.py path/to/x.json  # one file

Exit 1 with one line per problem. Needs node >= 22.13 (JavaScript / TypeScript), python3, go
(only for Go packs) and sqlite (stdlib). This is a build/CI tool; the API never imports it.
"""

from __future__ import annotations

import contextlib
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.learning import courses as cz  # noqa: E402
from app.learning import packs as pk  # noqa: E402

JS_RUNNER = ROOT / "scripts" / "learning_js_runner.mjs"


def norm(s: str) -> str:
    return "\n".join(line.rstrip() for line in s.replace("\r", "").split("\n")).strip()


# --- runners: each returns {"output": str, "error": str | None, "passed": [bool] | None} --------


def run_js(jobs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    if not jobs:
        return {}
    p = subprocess.run(
        ["node", "--no-warnings", str(JS_RUNNER)],
        input=json.dumps({"jobs": jobs}), capture_output=True, text=True, timeout=120,
    )  # fmt: skip
    if p.returncode != 0:
        raise RuntimeError(f"node failed: {p.stderr[-400:]}")
    res: dict[str, dict[str, Any]] = json.loads(p.stdout)
    return res


PY_CHILD = r"""
import contextlib, io, json, sys
job = json.loads(sys.stdin.read())
ns = {"__name__": "__main__"}
buf = io.StringIO()
r = {}
try:
    with contextlib.redirect_stdout(buf):
        exec(compile(job["code"], "<exercise>", "exec"), ns)
        r["passed"] = []
        for t in job.get("tests") or []:
            try:
                r["passed"].append(bool(eval(t, ns)))
            except Exception:
                r["passed"].append(False)
except Exception as e:
    r["error"] = f"{type(e).__name__}: {e}"
    r["passed"] = [False for _ in job.get("tests") or []]
r["output"] = buf.getvalue()
print(json.dumps(r))
"""


def run_py(code: str, tests: list[str] | None = None) -> dict[str, Any]:
    p = subprocess.run(
        [sys.executable, "-I", "-c", PY_CHILD],
        input=json.dumps({"code": code, "tests": tests or []}), capture_output=True, text=True, timeout=30,
    )  # fmt: skip
    if p.returncode != 0:
        return {"output": "", "error": p.stderr[-300:], "passed": [False] * len(tests or [])}
    res: dict[str, Any] = json.loads(p.stdout.strip().splitlines()[-1])
    return res


def run_go(code: str) -> dict[str, Any]:
    if not shutil.which("go"):
        raise RuntimeError("go is not installed")
    with tempfile.TemporaryDirectory() as d:
        Path(d, "main.go").write_text(code)
        p = subprocess.run(
            ["go", "run", "main.go"], cwd=d, capture_output=True, text=True, timeout=120
        )
    if p.returncode != 0:
        return {"output": p.stdout, "error": p.stderr[-300:]}
    return {"output": p.stdout, "error": None}


def run_sql(script: str) -> dict[str, Any]:
    con = sqlite3.connect(":memory:")
    lines: list[str] = []
    stmt = ""
    try:
        for line in script.splitlines(keepends=True):
            stmt += line
            if sqlite3.complete_statement(stmt):
                cur = con.execute(stmt)
                if cur.description:
                    for row in cur.fetchall():
                        lines.append("|".join("" if v is None else str(v) for v in row))
                stmt = ""
        if stmt.strip():
            raise sqlite3.Error("incomplete statement at the end")
        return {"output": "\n".join(lines), "error": None}
    except sqlite3.Error as e:
        return {"output": "\n".join(lines), "error": str(e)}
    finally:
        con.close()


# --- one pack -------------------------------------------------------------------------------


def execute(p: pk.Pack) -> list[str]:
    out: list[str] = []
    js_jobs: list[dict[str, Any]] = []
    js_checks: list[tuple[str, cz.Exercise, str]] = []  # (where, exercise, what)
    lang = p.language.lower()

    def run_one(el: str, code: str, tests: list[str] | None = None) -> dict[str, Any]:
        if el == "python":
            return run_py(code, tests)
        if el == "go":
            return run_go(code)
        if el == "sql":
            return run_sql(code)
        raise RuntimeError(el)

    for m in p.modules:
        for les in m.lessons:
            for e in les.content.exercises:
                el = (e.language or lang).lower()
                where = f"{les.concept_id}/{e.id}"
                if el not in pk.EXECUTED or e.kind in ("concept_check", "concept_compare"):
                    continue
                if el in ("javascript", "typescript"):
                    ts = el == "typescript"
                    if e.kind == "predict_output":
                        js_jobs.append(
                            {"id": f"{where}::out", "kind": "output", "code": e.code, "ts": ts}
                        )
                    elif e.kind == "fix_bug":
                        js_jobs.append(
                            {
                                "id": f"{where}::sol",
                                "kind": "tests",
                                "code": e.solution,
                                "tests": e.tests,
                                "ts": ts,
                            }
                        )
                        js_jobs.append(
                            {
                                "id": f"{where}::bug",
                                "kind": "tests",
                                "code": e.code,
                                "tests": e.tests,
                                "ts": ts,
                            }
                        )
                    elif e.kind == "write_from_memory":
                        js_jobs.append(
                            {
                                "id": f"{where}::sol",
                                "kind": "tests",
                                "code": e.solution,
                                "tests": e.tests,
                                "ts": ts,
                            }
                        )
                    elif e.kind == "fill_missing":
                        js_jobs.append(
                            {
                                "id": f"{where}::fill",
                                "kind": "tests" if e.tests else "output",
                                "code": e.code.replace("___", e.answer),
                                "tests": e.tests,
                                "ts": ts,
                            }
                        )
                        if e.solution:
                            js_jobs.append(
                                {
                                    "id": f"{where}::out",
                                    "kind": "output",
                                    "code": e.solution,
                                    "ts": ts,
                                }
                            )
                    js_checks.append((where, e, el))
                    continue
                # python / go / sql, run one by one
                try:
                    if e.kind == "predict_output":
                        r = run_one(el, e.code)
                        if r.get("error"):
                            out.append(f"{where}: does not run: {r['error']}")
                        elif norm(r["output"]) != norm(e.answer):
                            out.append(
                                f"{where}: prints {norm(r['output'])!r}, answer says {norm(e.answer)!r}"
                            )
                    elif e.kind == "fill_missing":
                        r = run_one(
                            el, e.code.replace("___", e.answer), e.tests if el == "python" else None
                        )
                        if r.get("error"):
                            out.append(f"{where}: filled-in code does not run: {r['error']}")
                        elif el == "python" and e.tests and not all(r["passed"]):
                            out.append(f"{where}: filled-in code fails its tests")
                        elif e.solution:
                            ref = run_one(el, e.solution)
                            if norm(ref["output"]) != norm(r["output"]):
                                out.append(
                                    f"{where}: filled-in code prints something else than the solution"
                                )
                    elif e.kind in ("fix_bug", "write_from_memory"):
                        if el == "python":
                            sol = run_py(e.solution, e.tests)
                            if sol.get("error") or not sol["passed"] or not all(sol["passed"]):
                                out.append(
                                    f"{where}: the solution fails its tests ({sol.get('error') or sol['passed']})"
                                )
                            if e.kind == "fix_bug":
                                bug = run_py(e.code, e.tests)
                                if bug["passed"] and all(bug["passed"]) and not bug.get("error"):
                                    out.append(f"{where}: the tests also pass on the buggy code")
                        else:  # go, sql: compare stdout with `answer`
                            sol = run_one(el, e.solution)
                            if sol.get("error") or norm(sol["output"]) != norm(e.answer):
                                out.append(
                                    f"{where}: the solution prints {norm(sol['output'])!r} ({sol.get('error')}), answer says {norm(e.answer)!r}"
                                )
                            if e.kind == "fix_bug":
                                bug = run_one(el, e.code)
                                if not bug.get("error") and norm(bug["output"]) == norm(e.answer):
                                    out.append(f"{where}: the buggy code already prints the answer")
                except (subprocess.TimeoutExpired, RuntimeError) as exc:
                    out.append(f"{where}: could not be executed: {exc}")
    if js_jobs:
        try:
            raw = run_js(js_jobs)
        except (subprocess.TimeoutExpired, RuntimeError) as exc:
            return [*out, f"javascript/typescript: could not be executed: {exc}"]
        ok = lambda r: bool(r) and not r.get("error") and bool(r.get("passed")) and all(r["passed"])  # noqa: E731
        for where, e, _ in js_checks:
            if e.kind == "predict_output":
                r = raw[f"{where}::out"]
                if r.get("error"):
                    out.append(f"{where}: does not run: {r['error']}")
                elif norm(r["output"]) != norm(e.answer):
                    out.append(
                        f"{where}: prints {norm(r['output'])!r}, answer says {norm(e.answer)!r}"
                    )
            elif e.kind == "fix_bug":
                if not ok(raw[f"{where}::sol"]):
                    out.append(f"{where}: the solution fails its tests ({raw[f'{where}::sol']})")
                if ok(raw[f"{where}::bug"]):
                    out.append(f"{where}: the tests also pass on the buggy code")
            elif e.kind == "write_from_memory":
                if not ok(raw[f"{where}::sol"]):
                    out.append(f"{where}: the solution fails its tests ({raw[f'{where}::sol']})")
            elif e.kind == "fill_missing":
                f = raw[f"{where}::fill"]
                if f.get("error"):
                    out.append(f"{where}: filled-in code does not run: {f['error']}")
                elif e.tests and not ok(f):
                    out.append(f"{where}: filled-in code fails its tests")
                elif f"{where}::out" in raw and norm(raw[f"{where}::out"]["output"]) != norm(
                    f["output"]
                ):
                    out.append(f"{where}: filled-in code prints something else than the solution")
    return out


def validate_file(path: Path) -> list[str]:
    try:
        p = pk._load(path)
    except cz.Bad as exc:
        return [str(exc)]
    probs = [f"{path.name}: {x}" for x in pk.problems(p)]
    if path.stem != p.id:
        probs.append(f"{path.name}: the file name must be the pack id ({p.id}.json)")
    if probs:
        return probs
    return [f"{path.name}: {x}" for x in execute(p)]


def main(argv: list[str]) -> int:
    files = [Path(a) for a in argv] or sorted(pk.PACK_DIR.glob("*.json"))
    bad = 0
    for f in files:
        probs = validate_file(f)
        if probs:
            bad += 1
            print("\n".join(probs))
        else:
            p = pk._load(f)
            n = sum(len(m.lessons) for m in p.modules)
            print(
                f"OK {f.name}: {n} lessons, {sum(len(x.content.exercises) for m in p.modules for x in m.lessons)} exercises"
            )
    with contextlib.suppress(Exception):
        sys.stdout.flush()
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
