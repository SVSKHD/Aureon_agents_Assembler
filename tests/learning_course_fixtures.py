# ruff: noqa: E501  (scripted model answers read best unwrapped)
"""Scripted model answers for the course builder tests (a syllabus, lessons, a revision)."""

from __future__ import annotations

import json
from typing import Any

PLAN: dict[str, Any] = {
    "title": "JavaScript array methods",
    "technology": "javascript",
    "technology_name": "JavaScript",
    "category": "programming",
    "level": "beginner",
    "objective": "Transform, filter and combine arrays with the built-in methods, and know when each one fits.",
    "language": "javascript",
    "prerequisites": ["JavaScript functions"],
    "modules": [
        {
            "key": "transform",
            "title": "Transforming arrays",
            "kind": "core",
            "lessons": [
                {
                    "concept_id": "javascript.transform.map",
                    "title": "map",
                    "summary": "A new array from each element.",
                },
                {
                    "concept_id": "javascript.transform.filter",
                    "title": "filter",
                    "summary": "Keep the elements that pass a test.",
                },
            ],
        },
        {
            "key": "combine",
            "title": "Combining",
            "kind": "core",
            "lessons": [
                {
                    "concept_id": "javascript.combine.reduce",
                    "title": "reduce",
                    "summary": "Fold an array into one value.",
                },
            ],
        },
    ],
    "sources": [
        {
            "title": "Array on MDN",
            "url": "https://developer.mozilla.org/en-US/docs/Web/JavaScript/Reference/Global_Objects/Array",
        }
    ],
}


def lesson(name: str, *, wrong_output: bool = False) -> dict[str, Any]:
    return {
        "explanation": f"{name} calls your function once per element and builds a new array; the original is unchanged.",
        "syntax": f"array.{name}(callback(element, index, array))",
        "example": f"const a = [1, 2, 3]\nconst b = a.{name}(x => x * 2)\nconsole.log(b)",
        "example_language": "javascript",
        "visual": {
            "kind": "trace",
            "title": "Step by step",
            "steps": [
                {"line": 1, "note": "the input"},
                {"line": 2, "note": "one call per element"},
                {"line": 3, "note": "the result"},
            ],
        },
        "mistakes": ["Forgetting to return a value from the callback"],
        "memory": f"{name}: one in, one out, a new box every time.",
        "docs": [
            {
                "title": f"Array.prototype.{name}",
                "url": f"https://developer.mozilla.org/en-US/docs/Web/JavaScript/Reference/Global_Objects/Array/{name}",
            }
        ],
        "exercises": [
            {
                "id": "predict",
                "kind": "predict_output",
                "prompt": "What does this print?",
                "language": "javascript",
                "code": "console.log([1, 2].map(x => x + 1).join(','))",
                "answer": "9,9" if wrong_output else "2,3",
            },
            {
                "id": "fix",
                "kind": "fix_bug",
                "prompt": "Double every number.",
                "language": "javascript",
                "code": "function double(a) { return a.map(x => { x * 2 }) }",
                "solution": "function double(a) { return a.map(x => x * 2) }",
                "tests": ["double([1, 2]).join() === '2,4'"],
            },
            {
                "id": "check",
                "kind": "concept_check",
                "prompt": "Does it change the original array?",
                "options": ["Yes", "No"],
                "correct": 1,
                "explanation": "It returns a new array.",
            },
            {
                "id": "compare",
                "kind": "concept_compare",
                "prompt": "Which Python form matches?",
                "language": "javascript",
                "code": "a.map(x => x * 2)",
                "compare_language": "python",
                "compare_code": "[x * 2 for x in a]",
                "options": ["A list comprehension", "A while loop"],
                "correct": 0,
            },
            {
                "id": "broken",
                "kind": "concept_check",
                "prompt": "No options",
                "options": ["Only one"],
                "correct": 0,
            },
        ],
        "flashcards": [{"front": f"What does {name} return?", "back": "A new array"}],
    }


def j(x: Any) -> str:
    return json.dumps(x)


def core(name: str) -> dict[str, Any]:
    """The first call's answer for a lesson (everything but the exercises)."""
    return {k: v for k, v in lesson(name).items() if k != "exercises"}


def exercises(name: str, *, wrong_output: bool = False) -> dict[str, Any]:
    """The second call's answer for a lesson."""
    return {"exercises": lesson(name, wrong_output=wrong_output)["exercises"]}


def arrays_pack() -> dict[str, Any]:
    """A one-lesson prebuilt pack (every exercise valid) for enrolment tests."""
    ex = [e for e in lesson("map")["exercises"] if e["id"] != "broken"]
    return {
        "id": "arrays-pack", "version": "1.0.0", "title": "Arrays in JavaScript", "summary": "A small prebuilt course about array methods.",
        "technology": "javascript", "technology_name": "JavaScript", "category": "programming", "level": "beginner",
        "objective": "Use map and filter with confidence.", "language": "javascript", "prerequisites": [],
        "sources": [{"title": "MDN", "url": "https://developer.mozilla.org/en-US/docs/Web/JavaScript"}],
        "modules": [{"key": "transform", "title": "Transforming", "kind": "core", "lessons": [
            {"concept_id": "javascript.transform.map", "title": "map", "summary": "A new array.", "content": {**lesson("map"), "exercises": ex, "flashcards": [*lesson("map")["flashcards"], {"front": "Does map change the input?", "back": "No"}]}},
        ]}],
    }  # fmt: skip
