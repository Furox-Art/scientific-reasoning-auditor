"""CLI preflight must not overwrite any input when --out collides."""
import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sra.cli import main


class CLISafetyTests(unittest.TestCase):
    def _run(self, args):
        errors=io.StringIO()
        with patch.object(sys, "argv", ["sra", *args]):
            with contextlib.redirect_stderr(errors):
                with self.assertRaises(SystemExit) as caught:
                    main()
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("overwrite", errors.getvalue().lower())

    def test_all_commands_reject_source_output_collision_before_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            manuscript=Path(tmp)/"paper.md"
            manuscript.write_text("# Methods\nA method.\n# Results\nA result.\n# Conclusion\nA conclusion.")
            stats=Path(tmp)/"stats.json"
            stats.write_text('{"test":"welch_t"}')
            originals=(manuscript.read_bytes(),stats.read_bytes())
            self._run(["audit",str(manuscript),"--out",str(manuscript.with_suffix(""))])
            self._run(["review-template",str(manuscript),"--out",str(manuscript)])
            self._run(["review-model",str(manuscript),"--model","test-model","--out",str(manuscript)])
            self._run(["verify-stats",str(stats),"--out",str(stats)])
            self.assertEqual((manuscript.read_bytes(),stats.read_bytes()),originals)

    def test_symlink_output_alias_to_source_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"paper.md"
            source.write_text("# Methods\nA method.")
            alias=Path(tmp)/"output.md"
            try:
                alias.symlink_to(source)
            except (OSError, NotImplementedError):
                # Windows needs Developer Mode or elevation for symlinks; a hard
                # link is the other way to give one file a second name, and it is
                # the stricter case because the paths do not even resolve together.
                try:
                    os.link(source, alias)
                except OSError as error:
                    self.fail(
                        "this platform can create neither a symlink nor a hard link, so "
                        f"the alias guard cannot be exercised: {error}"
                    )
            before=source.read_bytes()
            self._run(["review-template",str(source),"--out",str(alias)])
            self.assertEqual(source.read_bytes(),before)

    def test_hard_link_alias_to_source_is_rejected(self):
        """A hard link is a second name for the same file, on every platform.

        The resolved-path preflight cannot see it, so this is the case that
        exercises the file-identity guard: writing the "output" would have
        truncated the manuscript.
        """
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/"paper.md"
            source.write_text("# Methods\nA method.\n", encoding="utf-8", newline="")
            alias=Path(tmp)/"output.md"
            os.link(source, alias)
            before=source.read_bytes()
            self._run(["review-template",str(source),"--out",str(alias)])
            self.assertEqual(source.read_bytes(),before)

    def test_audit_refuses_to_overwrite_imported_semantic_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            paper=Path(tmp)/"paper.md"
            paper.write_text("# Methods\nA method.")
            review=Path(tmp)/"review.json"
            review.write_text('{"source_sha256":"x"}')
            before=review.read_bytes()
            self._run(["audit",str(paper),"--semantic-review",str(review),
                       "--out",str(review.with_suffix(""))])
            self.assertEqual(review.read_bytes(),before)

    def test_audit_refuses_hard_linked_json_and_markdown_outputs(self):
        """Two output names for one inode would destroy the JSON report.

        The resolved-path preflight cannot see a hard link, so the second write
        would have silently replaced the first report while still exiting zero.
        """
        with tempfile.TemporaryDirectory() as tmp:
            paper=Path(tmp)/"paper.md"
            paper.write_text("# Methods\nA method.\n", encoding="utf-8", newline="")
            prefix=Path(tmp)/"report"
            json_path,md_path=prefix.with_suffix(".json"),prefix.with_suffix(".md")
            json_path.write_text("original report\n", encoding="utf-8", newline="")
            os.link(json_path, md_path)
            before=(json_path.read_bytes(),md_path.read_bytes())
            self._run(["audit",str(paper),"--out",str(prefix)])
            self.assertEqual((json_path.read_bytes(),md_path.read_bytes()),before)

    def test_audit_refuses_symlinked_json_and_markdown_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            paper=Path(tmp)/"paper.md"
            paper.write_text("# Methods\nA method.\n", encoding="utf-8", newline="")
            prefix=Path(tmp)/"report"
            json_path,md_path=prefix.with_suffix(".json"),prefix.with_suffix(".md")
            json_path.write_text("original report\n", encoding="utf-8", newline="")
            try:
                md_path.symlink_to(json_path)
            except (OSError, NotImplementedError):
                # Windows needs Developer Mode or elevation for symlinks; a hard
                # link is the other way to give one file a second name.
                try:
                    os.link(json_path, md_path)
                except OSError as error:
                    self.fail(
                        "this platform can create neither a symlink nor a hard link, so "
                        f"the output alias guard cannot be exercised: {error}"
                    )
            before=(json_path.read_bytes(),md_path.read_bytes())
            self._run(["audit",str(paper),"--out",str(prefix)])
            self.assertEqual((json_path.read_bytes(),md_path.read_bytes()),before)

    def test_audit_still_writes_distinct_json_and_markdown_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            paper=Path(tmp)/"paper.md"
            paper.write_text("# Methods\nA method.\n# Results\nA result.\n# Conclusion\nA conclusion.")
            prefix=Path(tmp)/"report"
            with patch.object(sys,"argv",["sra","audit",str(paper),"--out",str(prefix)]):
                with contextlib.redirect_stdout(io.StringIO()) as printed:
                    self.assertEqual(main(),0)
            json_path,md_path=prefix.with_suffix(".json"),prefix.with_suffix(".md")
            self.assertTrue(json_path.is_file())
            self.assertTrue(md_path.is_file())
            self.assertIn("Audit complete:",printed.getvalue())
            self.assertFalse(os.path.samefile(json_path,md_path))

    def test_output_alias_preflight_reports_unresolvable_paths(self):
        """The alias guard must close on an unsafe filesystem, not crash."""
        from sra import cli
        real=cli._same_document
        def unsafe(left,right):
            if left.stem==right.stem:
                raise OSError("unsafe filesystem path")
            return real(left,right)
        with tempfile.TemporaryDirectory() as tmp:
            paper=Path(tmp)/"paper.md"
            paper.write_text("# Methods\nA method.")
            with patch.object(sys,"argv",["sra","audit",str(paper),"--out",str(Path(tmp)/"report")]):
                with patch("sra.cli._same_document",unsafe):
                    with contextlib.redirect_stderr(io.StringIO()) as errors:
                        with self.assertRaises(SystemExit) as caught:
                            main()
            self.assertEqual(caught.exception.code,2)
            self.assertIn("Could not safely resolve",errors.getvalue())
            self.assertFalse((Path(tmp)/"report.json").exists())


if __name__ == "__main__":
    unittest.main()
