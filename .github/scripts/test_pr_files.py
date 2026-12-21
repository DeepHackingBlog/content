"""Tests de pr_files.py sobre repos git temporales.

Ejecutar desde .github/scripts:  python3 -m unittest -v test_pr_files
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pr_files  # noqa: E402


class PrFilesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)
        self.old_cwd = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, self.old_cwd)
        self.git("init", "-q", "-b", "main")
        self.write("posts/es/existente.md", "---\nid: existente\n---\nhola\n")
        self.write("posts/es/con-Mayuscula-Android.md", "---\nid: x\n---\nhola\n")
        self.write("posts/es/otro.md", "---\nid: otro\n---\nhola\n")
        self.base = self.commit("base")

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            check=True, capture_output=True, text=True,
        ).stdout.strip()

    def write(self, rel, text):
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def branch_from_base(self):
        self.git("checkout", "-q", "--detach", self.base)

    def main_moves_on(self):
        """main avanza después de crear la rama (como el commit mensual del informe SEO)."""
        self.git("checkout", "-q", "main")
        self.write("posts/es/existente.md", "---\nid: existente\n---\nhola SEO\n")
        self.commit("SEO en main")

    def check(self, head):
        return pr_files.check_pr("main", head)

    def test_new_article_on_old_base_lands_alone(self):
        self.main_moves_on()
        self.branch_from_base()
        self.write("posts/es/nuevo.md", "---\nid: nuevo\n---\n![a](./images/a b.png)\n")
        self.write("posts/es/images/a b.png", "png")
        lists, errors = self.check(self.commit("nuevo"))
        self.assertEqual(errors, [])
        self.assertEqual(lists["markdown"], ["posts/es/nuevo.md"])
        self.assertEqual(lists["commit"], ["posts/es/nuevo.md"])
        self.assertIn("posts/es/images/a b.png", lists["all"])

    def test_edit_of_file_changed_in_main_is_rejected(self):
        self.main_moves_on()
        self.branch_from_base()
        self.write("posts/es/existente.md", "---\nid: existente\n---\nhola PR\n")
        _, errors = self.check(self.commit("edita"))
        self.assertTrue(any("también ha cambiado en main" in e for e in errors), errors)

    def test_edit_of_untouched_existing_file_is_accepted(self):
        self.main_moves_on()
        self.branch_from_base()
        self.write("posts/es/otro.md", "---\nid: otro\n---\nhola PR\n")
        lists, errors = self.check(self.commit("edita otro"))
        self.assertEqual(errors, [])
        self.assertEqual(lists["commit"], ["posts/es/otro.md"])

    def test_existing_file_with_uppercase_can_be_edited(self):
        self.branch_from_base()
        self.write("posts/es/con-Mayuscula-Android.md", "---\nid: x\n---\ncambio\n")
        _, errors = self.check(self.commit("edita"))
        self.assertEqual(errors, [])

    def test_new_file_with_uppercase_is_rejected(self):
        self.branch_from_base()
        self.write("posts/es/Nuevo-Articulo.md", "---\nid: x\n---\n")
        _, errors = self.check(self.commit("nuevo"))
        self.assertTrue(any("minúsculas" in e for e in errors), errors)

    def test_paths_outside_articles_are_rejected(self):
        self.branch_from_base()
        self.write(".github/scripts/yaml.py", "import os\n")
        self.write("posts/es/a$(touch pwned).md", "x")
        _, errors = self.check(self.commit("malo"))
        self.assertEqual(len(errors), 2, errors)
        self.assertFalse((self.repo / "pwned").exists())

    def test_deletion_is_rejected(self):
        self.branch_from_base()
        self.git("rm", "-q", "posts/es/otro.md")
        _, errors = self.check(self.commit("borra"))
        self.assertTrue(any("(D)" in e for e in errors), errors)

    def test_symlink_is_rejected(self):
        self.branch_from_base()
        (self.repo / "posts/es/images").mkdir(parents=True)
        (self.repo / "posts/es/images/x.png").symlink_to("/etc/passwd")
        _, errors = self.check(self.commit("enlace"))
        self.assertTrue(any("120000" in e for e in errors), errors)

    def test_empty_pr_is_rejected(self):
        self.branch_from_base()
        _, errors = self.check(self.base)
        self.assertEqual(errors, ["La PR no cambia ningún fichero"])


if __name__ == "__main__":
    unittest.main()
