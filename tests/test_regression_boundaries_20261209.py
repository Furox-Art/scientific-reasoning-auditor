"""Regression tests for boundary hardening (2026-12-09)."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sra.document import load_document
from sra.json_utils import load_json_bounded


class TestPdfMalformed(unittest.TestCase):
    def test_malformed_pdf_is_value_error_not_pypdf_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.pdf"
            path.write_bytes(b"not a pdf at all")
            with self.assertRaises(ValueError):
                load_document(path)

    def test_corrupt_page_extraction_is_value_error(self) -> None:
        class BadPage:
            def extract_text(self, extraction_mode=None):
                raise RuntimeError("corrupt page")

        class FakeReader:
            def __init__(self, stream) -> None:
                self.pages = [BadPage()]

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad2.pdf"
            path.write_bytes(b"%PDF-1.4 fake")
            with mock.patch("pypdf.PdfReader", FakeReader):
                with self.assertRaises(ValueError):
                    load_document(path)


class TestStrictJsonLoaders(unittest.TestCase):
    def test_load_json_bounded_rejects_duplicates_and_constants(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dup = Path(tmp) / "dup.json"
            dup.write_text('{"a": 1, "a": 2}', encoding="utf-8")
            with self.assertRaises(ValueError):
                load_json_bounded(dup)
            nan_file = Path(tmp) / "nan.json"
            nan_file.write_text('{"a": NaN}', encoding="utf-8")
            with self.assertRaises(ValueError):
                load_json_bounded(nan_file)

    def test_load_json_bounded_rejects_oversize_before_parse(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            big = Path(tmp) / "big.json"
            big.write_bytes(b'{"a": "' + b"x" * 100 + b'"}')
            with self.assertRaises(ValueError):
                load_json_bounded(big, max_bytes=64)

    def test_validation_rejects_duplicate_keys(self) -> None:
        from sra.validation import evaluate_blinded_labels

        with tempfile.TemporaryDirectory() as tmp:
            benchmark = Path(tmp) / "b.json"
            labels = Path(tmp) / "l.json"
            benchmark.write_text(
                '{"kind": "unlabeled_real_paper_smoke_test", "paper_results": []}',
                encoding="utf-8",
            )
            labels.write_text(
                '{"finding_codes": ["x"], "finding_codes": ["y"], "cases": []}',
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                evaluate_blinded_labels(benchmark, labels)

    def test_benchmark_manifest_rejects_duplicate_keys(self) -> None:
        from sra.benchmark import run_pmc_benchmark

        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "m.json"
            manifest.write_text('{"pmcids": ["PMC12345"], "pmcids": ["BAD"]}', encoding="utf-8")
            with self.assertRaises(ValueError):
                run_pmc_benchmark(online=True, manifest_path=manifest)

    def test_benchmark_manifest_size_limit(self) -> None:
        import sra.benchmark as benchmark_module
        from sra.benchmark import run_pmc_benchmark

        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "m.json"
            manifest.write_text('{"pmcids": ["PMC12345"]}', encoding="utf-8")
            with mock.patch.object(benchmark_module, "MAX_JSON_BYTES", 5):
                with self.assertRaisesRegex(ValueError, "byte limit"):
                    run_pmc_benchmark(online=True, manifest_path=manifest)


class TestHeadingParsingSpeed(unittest.TestCase):
    def test_many_headings_parse_quickly(self) -> None:
        import time

        text = "".join(f"# Heading {i}\nbody text here\n" for i in range(32000))
        started = time.perf_counter()
        from sra.document import _split_sections

        sections, _lines = _split_sections(text)
        elapsed = time.perf_counter() - started
        self.assertGreater(len(sections), 1000)
        self.assertLess(elapsed, 5.0)


class TestOutputsAndTimeouts(unittest.TestCase):
    def test_write_new_under_existing_file_is_parser_error(self) -> None:
        import argparse

        from sra.outputs import write_new

        parser = argparse.ArgumentParser()
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "blocker"
            blocker.write_text("x", encoding="utf-8")
            with self.assertRaises(SystemExit):
                write_new(parser, blocker / "sub" / "report.json", "{}")

    def test_write_new_oserror_is_parser_error(self) -> None:
        import argparse

        from sra.outputs import write_new

        parser = argparse.ArgumentParser()
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "sub" / "report.json"
            with mock.patch.object(Path, "mkdir", side_effect=OSError("boom")):
                with self.assertRaises(SystemExit):
                    write_new(parser, target, "{}")

    def test_model_review_timeout_is_capped(self) -> None:
        import sys

        from sra.cli import main

        for bad in ("1000000000", "0"):
            with mock.patch.object(
                sys, "argv", ["sra", "review-model", "input.txt", "--model", "m", "--timeout", bad]
            ):
                with self.assertRaises(SystemExit):
                    main()
        with mock.patch.object(sys, "argv", ["sra", "review-model", "--help"]):
            with self.assertRaises(SystemExit) as caught:
                main()
            self.assertEqual(caught.exception.code, 0)


class TestHugeNValidation(unittest.TestCase):
    def test_group_rejects_unrepresentable_n(self) -> None:
        from sra.stats import _group

        with self.assertRaises(ValueError):
            _group({"mean": 0.0, "sd": 1.0, "n": 10**400}, "sample")


class TestCoverageFillersSRA(unittest.TestCase):
    def test_timeout_seconds_helper(self) -> None:
        import argparse

        from sra.cli import _timeout_seconds

        self.assertEqual(_timeout_seconds("600"), 600)
        with self.assertRaises(argparse.ArgumentTypeError):
            _timeout_seconds("abc")
        with self.assertRaises(argparse.ArgumentTypeError):
            _timeout_seconds("601")

    def test_model_client_rejects_out_of_range_timeout(self) -> None:
        from sra.model_client import request_single_model_review

        with self.assertRaises(ValueError):
            request_single_model_review(
                {"review_mode": "single"}, "text", model="m",
                base_url="https://example.com", timeout=601,
            )

    def test_validation_size_limits(self) -> None:
        import sra.validation as validation_module
        from sra.validation import evaluate_blinded_labels

        with tempfile.TemporaryDirectory() as tmp:
            benchmark = Path(tmp) / "b.json"
            labels = Path(tmp) / "l.json"
            benchmark.write_text("{}", encoding="utf-8")
            labels.write_text("{}", encoding="utf-8")
            with mock.patch.object(validation_module, "MAX_JSON_BYTES", 1):
                with self.assertRaises(ValueError):
                    evaluate_blinded_labels(benchmark, labels)
            labels.write_bytes(b"x" * 50)
            with mock.patch.object(validation_module, "MAX_JSON_BYTES", 10):
                with self.assertRaises(ValueError):
                    evaluate_blinded_labels(benchmark, labels)

    def test_labeling_size_limits(self) -> None:
        import sra.labeling as labeling_module
        from sra.labeling import _load_benchmark, build_validation_pack

        with tempfile.TemporaryDirectory() as tmp:
            benchmark = Path(tmp) / "b.json"
            benchmark.write_text('{"kind": "unlabeled_real_paper_smoke_test", "paper_results": []}', encoding="utf-8")
            with mock.patch.object(labeling_module, "MAX_JSON_BYTES", 10):
                with self.assertRaises(ValueError):
                    _load_benchmark(benchmark)
            manual = Path(tmp) / "manual.md"
            manual.write_text("x" * 50, encoding="utf-8")
            with (
                mock.patch.object(labeling_module, "_load_benchmark", return_value=(b"{}", [])),
                mock.patch.object(labeling_module, "MAX_JSON_BYTES", 10),
            ):
                with self.assertRaisesRegex(ValueError, "Coding manual exceeds"):
                    build_validation_pack(
                        benchmark, Path(tmp) / "out", ["r1", "r2"], ["code"], online=True, manual_path=manual
                    )

    def test_verify_stats_file_size_limit(self) -> None:
        import sra.stats as stats_module
        from sra.stats import verify_stats_file

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "spec.json"
            path.write_text('{"test": "welch_t"}', encoding="utf-8")
            with mock.patch.object(stats_module, "MAX_JSON_BYTES", 5):
                with self.assertRaises(ValueError):
                    verify_stats_file(path)

    def test_welch_overflow_is_value_error(self) -> None:
        from sra.stats import verify_welch_t_test

        spec = {
            "test": "welch_t",
            "group_a": {"mean": 1e308, "sd": 1e308, "n": 2},
            "group_b": {"mean": 1e308, "sd": 1e308, "n": 2},
            "reported": {"t": 0.0, "df": 2.0, "p_value": 1.0},
        }
        with self.assertRaises(ValueError):
            verify_welch_t_test(spec, "0" * 64)

    def test_welch_overflow_error_is_converted(self) -> None:
        from sra.stats import verify_welch_t_test

        spec = {
            "test": "welch_t",
            "group_a": {"mean": 2.0, "sd": 1.0, "n": 20},
            "group_b": {"mean": 1.0, "sd": 2.0, "n": 25},
            "reported": {"t": 0.0, "df": 2.0, "p_value": 1.0},
        }
        with mock.patch("sra.stats.math.sqrt", side_effect=OverflowError("boom")):
            with self.assertRaisesRegex(
                ValueError, "Welch calculation exceeded the supported floating-point range"
            ):
                verify_welch_t_test(spec, "0" * 64)


class TestVersionLockstep(unittest.TestCase):
    def test_all_surfaces_agree(self) -> None:
        import re

        root = Path(__file__).resolve().parents[1]
        pyproject = (root / "pyproject.toml").read_text(encoding="utf-8")
        version = re.search(r'^version = "([^"]+)"', pyproject, re.MULTILINE).group(1)  # type: ignore[union-attr]
        package = json.loads((root / "package.json").read_text(encoding="utf-8"))["version"]
        self.assertEqual(package, version)
        init_text = (root / "src/sra/__init__.py").read_text(encoding="utf-8")
        self.assertIn(f'__version__ = "{version}"', init_text)
        citation = (root / "CITATION.cff").read_text(encoding="utf-8")
        self.assertEqual(citation.count(f"version: {version}"), 2)


if __name__ == "__main__":
    unittest.main()
