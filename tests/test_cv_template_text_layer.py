"""Guard for the CV template's PDF text layer (05-cv-templates.md).

The Phase 1 validation found two template-level artefacts in every tailored CV:
FontAwesome contact icons extracting as "MOBILE-ANDROID-ALT" and an envelope
symbol in front of the phone number and email, and a blue section bullet
printed (and extracted as a stray "•") in front of every employer and degree,
because entries were written `\\item{\\cventry...}`. These tests pin the fixes.
"""
import re
import unittest
from pathlib import Path

GUIDE = (Path(__file__).resolve().parent.parent / ".claude" / "skills"
         / "job-application-assistant" / "05-cv-templates.md")


class CvTemplateTextLayer(unittest.TestCase):
    def setUp(self):
        self.text = GUIDE.read_text(encoding="utf-8")

    def test_entries_take_an_empty_label(self):
        self.assertNotIn(r"\item{\cventry", self.text)
        self.assertGreaterEqual(self.text.count(r"\item[]{\cventry"), 3)
        self.assertIn(r"Entries take an empty label: `\item[]{\cventry{...}}`", self.text)

    def test_contact_icons_are_blanked_with_def(self):
        for name in ("mobilephonesymbol", "fixedphonesymbol", "faxphonesymbol", "emailsymbol"):
            self.assertRegex(self.text, rf"(?m)^\\def\\{name}\{{\}}$", name)
        # \renewcommand would fail on a moderncv that lacks one of these names.
        self.assertNotRegex(self.text, r"\\renewcommand\*?\{\\(mobilephone|fixedphone|faxphone|email)symbol\}")

    def test_blanking_sits_in_the_template_preamble(self):
        start = self.text.index(r"\documentclass")
        doc = self.text.index(r"\begin{document}", start)
        self.assertIn(r"\def\mobilephonesymbol{}", self.text[start:doc])


if __name__ == "__main__":
    unittest.main()
