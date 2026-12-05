# SPDX-License-Identifier: AGPL-3.0-or-later
"""Browser templates must work with a same-origin-only style policy."""

from html.parser import HTMLParser
from pathlib import Path

import pytest
from jinja2 import Environment

TEMPLATE_ENVIRONMENT = Environment(autoescape=True)
ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "templates"
PDF_TEMPLATES = {"sandbox/start_evidence.html", "verein/qr_bill.html"}


class InlineStyles(HTMLParser):
    def __init__(self):
        super().__init__()
        self.violations = []

    def handle_starttag(self, tag, attrs):
        line, _ = self.getpos()
        if tag.rsplit(":", 1)[-1] == "style":
            self.violations.append(f"line {line}: <style> block")
        if any(name == "style" for name, _ in attrs):
            self.violations.append(f"line {line}: style attribute on <{tag}>")


def _literal_markup(source):
    parts = []
    line = 1
    for start, token, value in TEMPLATE_ENVIRONMENT.lex(source):
        # Jinja whitespace control can remove entire lines from the token stream.
        parts.append("\n" * (start - line))
        if token == "data":
            parts.append(value)
        else:
            if token == "variable_begin":
                parts.append(" jinja_expression ")
            elif token in {"block_begin", "comment_begin"}:
                parts.append(" ")
            parts.append("\n" * value.count("\n"))
        line = start + value.count("\n")
    return "".join(parts)


def inline_style_violations(markup, *, jinja=False):
    parser = InlineStyles()
    parser.feed(_literal_markup(markup) if jinja else markup)
    parser.close()
    return parser.violations


def test_served_templates_use_stylesheets():
    violations = []
    for path in sorted(TEMPLATES.rglob("*.html")):
        template = path.relative_to(TEMPLATES)
        if (
            template.parts[0] in {"documents", "emails"}
            or template.as_posix() in PDF_TEMPLATES
        ):
            continue
        violations.extend(
            f"{template}: {violation}"
            for violation in inline_style_violations(
                path.read_text(encoding="utf-8"), jinja=True
            )
        )
    assert not violations, "\n".join(violations)


def test_source_guard_detects_conditional_style_attribute():
    template = '<span {% if enabled %}style="width: {{ pct }}%"{% endif %}></span>'

    assert inline_style_violations(template, jinja=True) == [
        "line 1: style attribute on <span>"
    ]


def test_rendered_guard_detects_generated_style_attribute():
    source = """<span {{ 'style="width: 40%"' | safe }}></span>"""

    assert inline_style_violations(source, jinja=True) == []
    assert inline_style_violations(
        TEMPLATE_ENVIRONMENT.from_string(source).render()
    ) == ["line 1: style attribute on <span>"]


@pytest.mark.parametrize(
    "path",
    sorted(
        path.relative_to(ROOT)
        for directory in (ROOT / "static", TEMPLATES)
        for path in directory.rglob("*.svg")
    ),
    ids=Path.as_posix,
)
def test_served_svg_uses_presentation_attributes(path):
    markup = (ROOT / path).read_text(encoding="utf-8")

    violations = inline_style_violations(markup, jinja=path.parts[0] == "templates")
    assert not violations, "\n".join(f"{path}:{item}" for item in violations)


def test_svg_style_guard_detects_style_block_and_attribute():
    svg = """<svg:svg xmlns:svg="http://www.w3.org/2000/svg">
    <svg:style>.cross { fill: white; }</svg:style>
    <svg:rect style="fill: white" />
    </svg:svg>"""

    assert inline_style_violations(svg) == [
        "line 2: <style> block",
        "line 3: style attribute on <svg:rect>",
    ]
