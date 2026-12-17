"""Formatting of request results: readable Markdown, with no way for the text to add markup."""

import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from dashboard.richtext import render  # noqa: E402

ALLOWED = {"p", "br", "h3", "h4", "ul", "li", "strong", "code", "table", "thead", "tbody", "tr", "th", "td",
           "div class=scroll", "div"}


class RichTextTests(unittest.TestCase):
    def test_table(self):
        html = render("| Dimension | Score |\n|---|:-:|\n| Skills | 60/100 |\n| **Fit** | a \\| b |\nafter")
        self.assertIn("<th>Dimension</th><th>Score</th>", html)
        self.assertIn("<td>Skills</td><td>60/100</td>", html)
        self.assertIn("<td><strong>Fit</strong></td><td>a | b</td>", html)
        self.assertIn("</table></div><p>after</p>", html)
        self.assertNotIn("---", html)

    def test_uneven_rows_keep_every_cell(self):
        html = render("| A | B |\n|---|---|\n| 1 |\n| 1 | 2 | extra |")
        self.assertIn("<tr><td>1</td><td></td></tr>", html)
        self.assertIn("<td>extra</td>", html)

    def test_headings_bullets_bold_code_and_paragraphs(self):
        html = render("## Title\n### Sub\none\ntwo\n\n- **7+ years** needed\n* run `x **y**`")
        self.assertEqual(html, "<h3>Title</h3><h4>Sub</h4><p>one<br>two</p><ul><li><strong>7+ years</strong> needed</li>"
                               "<li>run <code>x **y**</code></li></ul>")

    def test_text_that_is_not_markdown_is_kept(self):
        for text in ("a | b", "| only | header |", "#hashtag", "2 * 3 * 4", "**open", "`open", "-dash", "1. first"):
            self.assertEqual(render(text), f"<p>{text}</p>")
        self.assertEqual(render(""), "")
        self.assertEqual(render(None), "")

    def test_only_fixed_tags_are_ever_produced(self):
        hostile = ['<script>alert(1)</script>', '<img src=x onerror=alert(1)>', '[x](javascript:alert(1))',
                   '![x](https://evil.example/t.png)', '" onmouseover="x', "**<b onclick=x>**", "`<svg/onload=x>`",
                   "https://evil.example/", "&lt;script&gt;"]
        for h in hostile:
            html = render(f"# {h}\n{h}\n- {h}\n\n| {h} | b |\n|---|---|\n| {h} | {h} |")
            tags = set(re.findall(r"<([^/>][^>]*)>", html))
            self.assertLessEqual(tags, ALLOWED, h)
            self.assertNotIn("href", html)
        self.assertIn("&amp;lt;script&amp;gt;", render("&lt;script&gt;"))


if __name__ == "__main__":
    unittest.main()
