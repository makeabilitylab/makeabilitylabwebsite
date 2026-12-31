"""
Guard: ``format_html()`` is never called with only a format string (#1522).

Django 5.0 deprecated that and 6.0 raises ``TypeError``. Use ``mark_safe`` for
static markup.
"""

import ast
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase


class FormatHtmlUsageTests(SimpleTestCase):

    def test_format_html_always_gets_arguments(self):
        offenders = []
        base = Path(settings.BASE_DIR)
        for package in ("website", "makeabilitylab", "image_cropping",
                        "sortedm2m_filter_horizontal_widget"):
            for path in sorted((base / package).rglob("*.py")):
                for node in ast.walk(ast.parse(path.read_bytes())):
                    if (isinstance(node, ast.Call)
                            and getattr(node.func, "id", getattr(node.func, "attr", None)) == "format_html"
                            and len(node.args) < 2 and not node.keywords):
                        offenders.append(f"{path.relative_to(base)}:{node.lineno}")
        self.assertEqual(offenders, [], "Use mark_safe() for static HTML.")
