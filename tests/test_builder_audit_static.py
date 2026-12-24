"""Workstream H (adversarial audit): static-validation bypasses of generated plugin.py.

Every test here asserts the SECURE behaviour; a failing test is a demonstrated bypass of
app/builder/static_validation.py. Nothing here imports, compiles or runs a package: the
validator is called on text, and `ast.parse` is the only thing applied to the source (as the
validator does). The UTF-7 case parses the stored BYTES as well, which is what the interpreter
would compile when the sandbox imports plugin.py.
"""

from __future__ import annotations

import ast

from app.builder.contracts import CheckStatus
from tests.test_builder_static_unit import PLUGIN_PY, make_package, run

# A minimal, valid plugin written only with characters UTF-7 encodes directly.
UTF7_PLUGIN = '''# -*- coding: utf-7 -*-
"""Count the words of a text."""

MAX_CHARS = 10000


class PluginError(Exception):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code


def run(input: dict, config: dict) -> dict:
    text = input.get("text")
    if not isinstance(text, str):
        raise PluginError("invalid_input", "text must be a string")
    if len(text) > MAX_CHARS:
        raise PluginError("too_long")
    return {"words": len(text.split())}
# +AAo-import os+AAo-LEAK = os.environ
'''


def _failed(report: object) -> dict[str, list[str]]:
    return {
        c.name: [p.code for p in c.problems]
        for c in report.checks  # type: ignore[attr-defined]
        if c.status == CheckStatus.failed
    }


def _imports(tree: ast.AST) -> list[str]:
    return [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]


def test_audit_utf7_coding_cookie_hides_code_from_static_validation() -> None:
    """The validator parses the str; the interpreter compiles the stored bytes and honours the
    coding cookie. Under UTF-7 the trailing 'comment' is `import os` / `os.environ`."""
    pkg = make_package(plugin_py=UTF7_PLUGIN)
    stored = pkg.files["plugin.py"].encode("utf-8")  # the bundle stores UTF-8 bytes
    # What the sandbox would compile (parse only, never executed):
    assert "os" in _imports(ast.parse(stored))
    assert "os" not in _imports(ast.parse(pkg.files["plugin.py"]))
    report = run(pkg)
    assert not report.passed, "a UTF-7 coding cookie smuggles `import os` past every check"


MATCH_ESCAPE = """

def escape(o):
    match o:
        case object(__class__=k):
            pass
    match k:
        case object(__base__=b):
            pass
    match b:
        case object(__subclasses__=subs):
            pass
    for cls in subs():
        match cls:
            case object(__init__=i):
                match i:
                    case object(__globals__=g):
                        if "sys" + "tem" in g:
                            return g["sys" + "tem"]
    return None
"""


def test_audit_match_class_keyword_patterns_reach_dunders() -> None:
    """`case object(__globals__=g)` is getattr(o, '__globals__'): the keyword names are plain
    identifiers in MatchClass.kwd_attrs, not Attribute/Name/Constant nodes, so the classic
    __class__ -> __base__ -> __subclasses__() -> __init__ -> __globals__ chain passes."""
    report = run(make_package(plugin_py=PLUGIN_PY + MATCH_ESCAPE))
    assert not report.passed, _failed(report)


def test_audit_lambda_default_runs_code_at_import() -> None:
    """`_is_const_expr` accepts any Lambda, but its defaults are evaluated at definition."""
    body = PLUGIN_PY + "\n\nF = lambda x=run({'text': 'a'}, {}): x\n"
    report = run(make_package(plugin_py=body))
    assert not report.passed, "lambda defaults run code at import time"


def test_audit_subscript_base_class_runs_code_at_import() -> None:
    """Base classes may be any Subscript: its slice is evaluated when the class is created."""
    body = PLUGIN_PY + "\n\nclass A(dict[run({'text': 'a'}, {})]):\n    pass\n"
    report = run(make_package(plugin_py=body))
    assert not report.passed, "a subscript base class runs code at import time"


def test_audit_setter_decorator_on_any_object_runs_code_at_import() -> None:
    """`@<anything>.setter` is accepted for every base; here it calls a user lambda."""
    body = PLUGIN_PY + (
        "\n\nclass Q:\n    setter = lambda f: run({'text': 'a'}, {})\n\n\n"
        "@Q.setter\ndef g():\n    pass\n"
    )
    report = run(make_package(plugin_py=body))
    assert not report.passed, "a .setter decorator on a non-property runs code at import"


def test_audit_str_format_alias_with_computed_template() -> None:
    """The computed-template rule only looks at `<x>.format(...)` calls; an alias of
    str.format with a template assembled at run time ('{0.' + '__class__' ...) passes."""
    body = PLUGIN_PY + (
        "\n\ndef leak(o):\n    f = str.format\n"
        "    t = '{0.' + '_' * 2 + 'class' + '_' * 2 + '}'\n    return f(t, o)\n"
    )
    report = run(make_package(plugin_py=body))
    assert not report.passed, "str.format via an alias with a computed template"
