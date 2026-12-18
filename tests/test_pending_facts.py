"""Guard for staged profile facts (documents/profile/pending_facts.md).

Claude Code protects `.claude/`, so a run where nobody can approve an edit
(`claude -p`, a dashboard request) is refused the write to
01-candidate-profile.md. The Phase 1 validation lost two user answers that
way, and the grounding audit then stripped them from the drafts as unsupported.
These tests pin the fallback: the fact is staged outside `.claude/`, counted as
a source by every grounding check, offered back for the profile, kept out of
git, and limited to the user's own words.
"""
import subprocess
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
STAGE = "documents/profile/pending_facts.md"


def read(rel):
    return (REPO / rel).read_text(encoding="utf-8")


class StagedFactsTests(unittest.TestCase):
    def setUp(self):
        self.apply = read(".claude/commands/apply.md")

    def test_apply_stages_a_refused_profile_write(self):
        self.assertIn("When the profile cannot be written, stage the fact", self.apply)
        for needle in ("**Fact:**", "**User's words:**", "**Belongs in:**", "# Pending profile facts"):
            self.assertIn(needle, self.apply)
        self.assertIn("Step 6 report", self.apply)

    def test_only_the_users_own_words_are_staged(self):
        self.assertIn("Only facts the **user** stated", self.apply)
        self.assertIn("Never stage anything taken from a posting", self.apply)
        self.assertIn("Never stage a guess", self.apply)

    def test_every_grounding_check_counts_staged_facts(self):
        self.assertNotIn("union of three sources", self.apply)
        self.assertEqual(self.apply.count("union of four sources"), 2)
        step1 = self.apply[self.apply.index("## Step 1: DRAFTER"):self.apply.index("## Step 2")]
        self.assertIn(STAGE, step1)
        reviewer = self.apply[self.apply.index("### 2. Read Reference Materials"):self.apply.index("### 3. Factual Grounding Audit")]
        self.assertIn(STAGE, reviewer)
        self.assertIn("sole source of truth", self.apply)

    def test_staged_facts_are_offered_back_and_removed_once_moved(self):
        self.assertIn("Moving staged facts into the profile", self.apply)
        self.assertIn("delete those entries from the staging file", self.apply)
        self.assertIn("leave the entries where they are", self.apply)
        self.assertIn(STAGE, read(".claude/commands/interview.md"))
        setup = read(".claude/commands/setup.md")
        self.assertIn(STAGE, setup)
        self.assertIn("delete those entries from the staging file", setup)

    def test_staging_file_is_personal_and_ignored(self):
        proc = subprocess.run(["git", "check-ignore", "-q", STAGE], cwd=REPO)
        self.assertEqual(proc.returncode, 0)
        self.assertIn('"documents/profile/**"', read("tools/security_guards.py"))
        self.assertIn("pending_facts.md", read("documents/README.md"))

    def test_staging_path_is_outside_protected_claude_dir(self):
        self.assertFalse(STAGE.startswith(".claude/"))


if __name__ == "__main__":
    unittest.main()
