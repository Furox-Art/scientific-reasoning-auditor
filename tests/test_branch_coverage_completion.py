"""Branch-completion tests for decision points the main suite left partially covered.

Every test drives real production code. Nothing is skipped, xfailed, deselected
or weakened, and no coverage exclusion or ``# pragma: no cover`` is introduced.
"""
import contextlib
import csv
import hashlib
import io
import json
import sys
import tempfile
import unittest
import warnings
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from rapidfuzz import fuzz
from scipy import stats as scipy_stats

from sra import cli
from sra.academic_benchmark import evaluate_arxiv_edit_pairs
from sra.audit import audit_file
from sra.benchmark import _get_article
from sra.document import ParsedDocument, parse_document_text
from sra.domain_evidence import _paragraphs
from sra.graph import build_reasoning_graph
from sra.inspection import inspection_markdown, prepare_inspection
from sra.inspection_calculations import context_matches, statistic_consistency
from sra.logic_spec import prepare_logic_spec
from sra.model_client import _read_bounded_response, request_single_model_review
from sra.models import AuditReport, ClaimEvidenceCandidate, Finding
from sra.report import to_markdown
from sra.rule_ablation import evaluate_rule_corpus
from sra.scientific_validation import verify_scientific_spec
from sra.semantic_review import build_semantic_review_template
from sra.toolkit import verify_toolkit_spec
from sra.toolkit_spec import prepare_toolkit_spec
from sra.writing_style import style_review


def _document(text: str) -> ParsedDocument:
    return parse_document_text(
        text, source="paper.md", sha256=hashlib.sha256(text.encode("utf-8")).hexdigest()
    )


def _spec(item: dict) -> dict:
    return {"schema_version": "1.0", "checks": [item]}


def _check(item: dict) -> dict:
    return verify_toolkit_spec(_spec(item))["checks"][0]


# --------------------------------------------------------------------------
# academic_benchmark: the capped examples_of_nonmatches list
# --------------------------------------------------------------------------

BENCHMARK_SOURCE = (
    "A analysis of an study was conducted due to the fact that in order to "
    "complete it we should of alot comprises of a observational an unique design. "
    "The results indicates these data suggests less participants were enrolled "
    "with regard to the protocol, and it is important to note that the model was "
    "based off of a novel new framework."
)
BENCHMARK_TARGET = "The revision was accepted after external review."


class AcademicBenchmarkBranchTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def _row(self, sample_id, source, target, paper, intention):
        return {
            "id": sample_id,
            "sentence-1": source,
            "sentence-2": target,
            "arxiv-id": paper,
            "edits-combination-0": repr({"e": {"intention": intention}}),
            "edits-combination-1": "{}",
            "edits-combination-2": "{}",
        }

    def test_nonmatch_examples_stop_at_the_documented_ten_example_cap(self):
        rows = [
            self._row("1", BENCHMARK_SOURCE, BENCHMARK_TARGET, "2401.00001", "Lang-grammar"),
            self._row("2", "Alpha beta gamma.", "Alpha beta gamma delta.", "2401.00002", "Content"),
        ]
        path = self.root / "corpus.csv"
        with path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        report = evaluate_arxiv_edit_pairs(path)
        self.assertEqual(report["rows_evaluated"], 2)
        replacements = report["suggested_replacements"]
        self.assertEqual(replacements["machine_string_substitution_candidates"], 16)
        self.assertEqual(replacements["exact_normalized_matches_in_human_target"], 0)
        self.assertEqual(replacements["exact_target_agreement_fraction"], 0.0)
        # 16 non-matching suggestions were produced; only the first ten are kept.
        examples = report["inspection_cases_without_text"]
        self.assertEqual(len(examples), 10)
        self.assertEqual({row["sample_id"] for row in examples}, {"1"})
        # The first ten suggestions in document order are the ones retained.
        self.assertEqual(
            {row["rule"] for row in examples},
            {"article_agreement", "concision", "grammar_construction", "spelling",
             "subject_verb_agreement"},
        )


# --------------------------------------------------------------------------
# benchmark: consecutive passages inside one BioC section
# --------------------------------------------------------------------------

class _BioCResponse:
    def __init__(self, payload: bytes):
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def read(self, size=-1):
        return self._payload if size is None or size < 0 else self._payload[:size]


def _bioc_payload() -> bytes:
    passages = [
        {"infons": {"article-id_pmc": "PMC1234567", "article-id_doi": "10.1000/synthetic",
                    "type": "front", "section_type": "TITLE", "license": "CC BY"},
         "text": "A synthetic article title."},
        {"infons": {"type": "paragraph", "section_type": "METHODS"}, "text": "First methods passage."},
        {"infons": {"type": "paragraph", "section_type": "METHODS"}, "text": "Second methods passage."},
        {"infons": {"type": "paragraph", "section_type": "RESULTS"}, "text": "First results passage."},
        {"infons": {"type": "paragraph", "section_type": "RESULTS"}, "text": "Second results passage."},
    ]
    body = [{"documents": [{"id": "PMC1234567", "passages": passages}]}]
    return json.dumps(body).encode("utf-8")


class BenchmarkArticleBranchTests(unittest.TestCase):
    def test_consecutive_passages_in_one_section_share_a_single_heading(self):
        payload = _bioc_payload()
        with patch("sra.benchmark.urlopen", return_value=_BioCResponse(payload)):
            text, metadata = _get_article("PMC1234567")
        self.assertEqual(text.count("# Methods"), 1)
        self.assertEqual(text.count("# Results"), 1)
        self.assertIn("First methods passage.\n\nSecond methods passage.", text)
        self.assertIn("First results passage.\n\nSecond results passage.", text)
        self.assertEqual(metadata["doi"], "10.1000/synthetic")
        self.assertTrue(metadata["license_present"])
        self.assertEqual(metadata["response_sha256"], hashlib.sha256(payload).hexdigest())


# --------------------------------------------------------------------------
# cli: an accepted semantic-review import prints no validation-error line
# --------------------------------------------------------------------------

REVIEW_TEXT = (
    "# Methods\nThis observational cohort included patients.\n"
    "# Results\nThe intervention increased recovery by five units.\n"
    "# Conclusion\nThe intervention increased recovery by five units."
)
REVIEW_QUOTE = "The intervention increased recovery by five units."


class CliSemanticReviewBranchTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.manuscript = self.root / "paper.md"
        # newline="" keeps the on-disk bytes identical to REVIEW_TEXT.encode().
        self.manuscript.write_text(REVIEW_TEXT, encoding="utf-8", newline="")
        self.review_path = self.root / "review.json"
        self.review_path.write_text(
            json.dumps(self._accepted_review(), ensure_ascii=False), encoding="utf-8"
        )

    def _accepted_review(self) -> dict:
        audited = audit_file(self.manuscript).to_dict()
        review = build_semantic_review_template(audited, source_text=REVIEW_TEXT)
        review["reviewer"] = {
            "name": "Synthetic fixture reviewer",
            "model_or_agent": "regression-test-only",
            "reviewed_at_utc": "2026-11-04T00:00:00Z",
        }
        review["assessments"][0].update({
            "relation": "entailed",
            "confidence": 0.85,
            "rationale": "Structural import contract only; not a truth claim.",
            "source_quotes": [REVIEW_QUOTE],
        })
        return review

    def test_accepted_semantic_review_import_prints_no_validation_errors(self):
        prefix = self.root / "audit" / "paper"
        captured = io.StringIO()
        argv = ["sra", "audit", str(self.manuscript),
                "--semantic-review", str(self.review_path), "--out", str(prefix)]
        with patch.object(sys, "argv", argv):
            with contextlib.redirect_stdout(captured):
                code = cli.main()
        output = captured.getvalue()
        self.assertEqual(code, 0, output)
        self.assertIn("Semantic review import: ACCEPTED_FOR_REVIEW", output)
        self.assertNotIn("Semantic review validation errors:", output)
        payload = json.loads(prefix.with_suffix(".json").read_text(encoding="utf-8"))
        self.assertEqual(payload["semantic_review"]["status"], "ACCEPTED_FOR_REVIEW")
        self.assertEqual(payload["semantic_review"]["errors"], [])


# --------------------------------------------------------------------------
# domain_evidence: a whitespace-only line is not a paragraph
# --------------------------------------------------------------------------

class DomainEvidenceBranchTests(unittest.TestCase):
    def test_a_whitespace_only_line_never_becomes_a_paragraph(self):
        text = "# Methods\nEthics approval was obtained.\n\n   \n\nMore prose here.\n"
        paragraphs = list(_paragraphs(_document(text), ()))
        self.assertEqual(
            [item["text"] for item in paragraphs],
            ["Ethics approval was obtained.", "More prose here."],
        )
        self.assertEqual([item["line"] for item in paragraphs], [2, 6])
        self.assertEqual({item["section"] for item in paragraphs}, {"Methods"})


# --------------------------------------------------------------------------
# graph: unmatched lexical support and unmatched contradiction endpoints
# --------------------------------------------------------------------------

GRAPH_TEXT = (
    "# Methods\nWe randomised 40 participants.\n"
    "# Results\nThe outcome increased by five units.\n"
    "# Conclusion\nThe outcome increased by five units.\n"
)
GRAPH_RESULT = "The outcome increased by five units."


class GraphBranchTests(unittest.TestCase):
    def test_support_text_absent_from_the_evidence_nodes_creates_no_basis_edge(self):
        document = _document(GRAPH_TEXT)
        candidate = ClaimEvidenceCandidate(
            claim=GRAPH_RESULT,
            candidate_support="A sentence that does not occur in Results.",
            lexical_overlap=0.1,
            interpretation="heuristic",
            claim_line=6,
            support_line=4,
            claim_section="Conclusion",
            support_section="Results",
        )
        graph = build_reasoning_graph(document, [candidate], [])
        self.assertNotIn("lexical_candidate_basis", [edge["relation"] for edge in graph["edges"]])
        self.assertIn("yields_claim", [edge["relation"] for edge in graph["edges"]])

    def test_a_contradiction_signal_with_unknown_endpoints_creates_no_edge(self):
        document = _document(GRAPH_TEXT)
        candidate = ClaimEvidenceCandidate(
            claim=GRAPH_RESULT,
            candidate_support=GRAPH_RESULT,
            lexical_overlap=0.9,
            interpretation="heuristic",
            claim_line=6,
            support_line=4,
            claim_section="Conclusion",
            support_section="Results",
        )
        unmatched = [{
            "relation": "possible_directional_contradiction",
            "results_line": 4,
            "results_sentence": "A sentence that does not occur in Results.",
            "conclusion_line": 6,
            "conclusion_sentence": GRAPH_RESULT,
            "topic_overlap": 0.5,
        }]
        graph = build_reasoning_graph(document, [candidate], unmatched)
        self.assertNotIn(
            "possible_contradiction_candidate", [edge["relation"] for edge in graph["edges"]]
        )
        # Control: the same signal with endpoints that do resolve produces the edge.
        matched = [dict(unmatched[0], results_sentence=GRAPH_RESULT)]
        control = build_reasoning_graph(document, [candidate], matched)
        self.assertIn(
            "possible_contradiction_candidate", [edge["relation"] for edge in control["edges"]]
        )


# --------------------------------------------------------------------------
# inspection: an inequality has no symbolic-identity draft
# --------------------------------------------------------------------------

class InspectionBranchTests(unittest.TestCase):
    def test_an_inequality_equation_gets_no_symbolic_identity_draft(self):
        text = (
            "# Methods\nIdentity $x + y = y + x$ holds.\n"
            "Inequality $x <= y$ holds.\n"
        )
        report = prepare_inspection(_document(text))
        equations = [item for item in report["candidates"] if item["kind"] == "equation"]
        self.assertEqual(len(equations), 2)
        self.assertEqual(equations[0]["suggested_check"]["kind"], "symbolic_identity")
        self.assertIsNone(equations[1]["suggested_check"])
        self.assertEqual(len(report["proposed_toolkit_specs"]), 1)
        self.assertEqual(len(report["proposed_toolkit_specs"][0]["checks"]), 1)

        markdown = inspection_markdown(report)
        self.assertIn("## candidate\\_1: equation", markdown)
        self.assertIn("## candidate\\_2: equation", markdown)
        # Only the candidate that carries a draft emits its JSON line.
        self.assertEqual(markdown.count('"kind": "symbolic'), 1)


# --------------------------------------------------------------------------
# inspection_calculations: guarded abstentions that must not fire
# --------------------------------------------------------------------------

class _CdfWarningDistribution:
    """Delegate to SciPy but warn from the one-tailed CDF probe."""

    def __init__(self, distribution):
        self._distribution = distribution

    def __getattr__(self, name):
        return getattr(self._distribution, name)

    def cdf(self, *args, **kwargs):
        warnings.warn(
            "Synthetic numerical warning in the one-tailed probe.", RuntimeWarning, stacklevel=2
        )
        return self._distribution.cdf(*args, **kwargs)


class InspectionCalculationBranchTests(unittest.TestCase):
    def _negative_t_item(self) -> dict:
        return prepare_toolkit_spec(_spec(
            {"id": "neg", "kind": "statistic_consistency", "test": "t", "df": [29],
             "statistic": "-1.80", "reported_p": ".04", "relation": "="}
        ))["checks"][0]

    def test_a_numerical_warning_in_the_one_tailed_probe_keeps_the_refuted_verdict(self):
        prepared = self._negative_t_item()
        status, details = statistic_consistency(
            prepared, SimpleNamespace(t=_CdfWarningDistribution(scipy_stats.t))
        )
        self.assertEqual(status, "REFUTED")
        self.assertNotIn("possible_undeclared_one_tailed", details)
        self.assertNotIn("one_tailed_p_interval", details)
        # Control: with a warning-free backend the same input abstains instead.
        real_status, real_details = statistic_consistency(prepared, scipy_stats)
        self.assertEqual(real_status, "UNDETERMINED")
        self.assertTrue(real_details["possible_undeclared_one_tailed"])

    def test_a_df_correction_bound_below_the_reported_p_keeps_the_refuted_verdict(self):
        result = _check(
            {"id": "f", "kind": "statistic_consistency", "test": "F", "df": [2, 30],
             "statistic": "8.0", "reported_p": ".06", "relation": "="}
        )
        self.assertEqual(result["status"], "REFUTED")
        self.assertNotIn("possible_undeclared_df_correction", result["details"])
        self.assertNotIn("df_correction_p_max", result["details"])
        self.assertLess(result["details"]["computed_p_interval"][1], 0.055)

    def test_a_whitespace_only_sentence_window_is_never_retrieved(self):
        text = "Alpha result.   \nBeta result."
        matches = context_matches(
            "Alpha result",
            [{"id": "s", "text": text, "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}],
            fuzz,
        )
        self.assertEqual([row["passage"] for row in matches], ["Alpha result.", "Beta result."])
        self.assertTrue(all(row["passage"].strip() for row in matches))


# --------------------------------------------------------------------------
# logic_spec: quote cache reuse and offset-based line resolution
# --------------------------------------------------------------------------

LOGIC_TEXT = (
    "# Methods\nParticipants gave written informed consent before enrolment.\n"
    "Randomisation used permuted blocks of four.\n"
)
LOGIC_QUOTE_A = "Participants gave written informed consent before enrolment."
LOGIC_QUOTE_B = "Randomisation used permuted blocks of four."


class LogicSpecBranchTests(unittest.TestCase):
    def _spec(self, document: ParsedDocument, assumptions: list, claims: list) -> dict:
        return {
            "schema_version": "1.0",
            "variables": {"p": "Bool"},
            "assumptions": assumptions,
            "claims": claims,
            "source_sha256": document.sha256,
            "extracted_text_sha256": hashlib.sha256(document.text.encode("utf-8")).hexdigest(),
        }

    def test_a_quote_reused_by_two_statements_resolves_to_the_same_source(self):
        document = _document(LOGIC_TEXT)
        problem = prepare_logic_spec(
            self._spec(
                document,
                [{"id": "a1", "expression": "p", "source_quote": LOGIC_QUOTE_A, "line": 2}],
                [{"id": "c1", "expression": "p", "source_quote": LOGIC_QUOTE_A, "line": 2}],
            ),
            document,
        )
        for group in (problem.assumptions, problem.claims):
            source = group[0]["source"]
            self.assertEqual(source["status"], "quote_present_semantics_unverified")
            self.assertEqual(source["quote"], LOGIC_QUOTE_A)
            self.assertEqual(source["line"], 2)
            self.assertFalse(source["ambiguous"])

    def test_a_quote_without_a_declared_line_is_located_by_offset(self):
        document = _document(LOGIC_TEXT)
        problem = prepare_logic_spec(
            self._spec(
                document,
                [{"id": "a1", "expression": "p", "source_quote": LOGIC_QUOTE_A, "line": 2}],
                [{"id": "c1", "expression": "p", "source_quote": LOGIC_QUOTE_B}],
            ),
            document,
        )
        source = problem.claims[0]["source"]
        self.assertEqual(source["status"], "quote_present_semantics_unverified")
        self.assertEqual(source["line"], 3)
        self.assertFalse(source["ambiguous"])


# --------------------------------------------------------------------------
# model_client: in-limit Content-Length and an already-complete endpoint
# --------------------------------------------------------------------------

class _BoundedResponse:
    def __init__(self, payload: bytes, headers=None):
        self.stream = io.BytesIO(payload)
        self.headers = headers or {}
        self.read_sizes: list[int] = []

    def read(self, size=-1):
        self.read_sizes.append(size)
        return self.stream.read(size)


class _JsonResponse:
    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def read(self, size=-1):
        return json.dumps({"choices": [{"message": {"content": '{"ok": true}'}}]}).encode()


class ModelClientBranchTests(unittest.TestCase):
    def test_a_declared_length_at_the_limit_is_read_in_full(self):
        response = _BoundedResponse(b"1234", {"Content-Length": "4"})
        self.assertEqual(_read_bounded_response(response, maximum=4), b"1234")
        self.assertEqual(response.read_sizes, [5])

    def test_a_base_url_that_already_targets_chat_completions_is_not_appended_twice(self):
        base_url = "https://example.test/v1/chat/completions"
        with patch.dict("os.environ", {"SRA_TEST_KEY": "test-key"}):
            with patch("sra.model_client._open_api_request", return_value=_JsonResponse()) as mocked:
                result = request_single_model_review(
                    {"review_mode": "single"}, "paper", model="m",
                    base_url=base_url, api_key_env="SRA_TEST_KEY",
                )
        self.assertEqual(result, {"ok": True})
        self.assertEqual(mocked.call_args.args[0].full_url, base_url)


# --------------------------------------------------------------------------
# report: findings and candidates without a section name
# --------------------------------------------------------------------------

class ReportMarkdownBranchTests(unittest.TestCase):
    def test_markdown_renders_evidence_and_candidates_without_section_names(self):
        report = AuditReport(
            schema_version="1.0",
            source="paper.md",
            sha256="0" * 64,
            section_names=[],
            findings=[Finding(
                check_id="structure.methods_missing",
                title="Methods section not detected",
                severity="warning",
                status="review_required",
                message="No Methods heading was recognised.",
                evidence=["excerpt without a section"],
                evidence_locations=[{"line": 3}],
            )],
            claim_evidence_candidates=[ClaimEvidenceCandidate(
                claim="Claim text.",
                candidate_support=None,
                lexical_overlap=0.0,
                interpretation="No lexical candidate found.",
                claim_line=None,
                support_line=None,
                claim_section=None,
                support_section=None,
                match_status="no_candidate",
            )],
            scope_note="Scope note.",
        )
        markdown = to_markdown(report)
        self.assertIn("> **Line 3:** excerpt without a section", markdown)
        self.assertIn("**Claim (line unknown):** Claim text.", markdown)
        self.assertIn(
            "**Candidate result evidence (not located):** No lexical candidate found", markdown
        )
        self.assertNotIn("— ", markdown.split("## Claim–evidence candidates")[1])


# --------------------------------------------------------------------------
# research_checks: a manifest that makes no temporal claim
# --------------------------------------------------------------------------

class ResearchCheckBranchTests(unittest.TestCase):
    def _item(self, **overrides) -> dict:
        item = {
            "id": "ml",
            "kind": "ml_validation",
            "samples": [{"id": "a", "group": "g1", "time": 5},
                        {"id": "b", "group": "g2", "time": 2}],
            "splits": {"train": ["a"], "test": ["b"]},
            "preprocessing_fit_ids": ["a"],
            "group_exclusive": True,
        }
        item.update(overrides)
        return item

    def test_a_manifest_without_a_temporal_claim_is_not_time_checked(self):
        result = _check(self._item())
        self.assertEqual(result["details"]["protocol_status"], "no_violations_detected")
        self.assertEqual(result["details"]["violations"], [])
        self.assertEqual(result["details"]["unassessed_checks"], [])
        # Control: declaring the temporal claim exposes the reversed timestamps.
        temporal = _check(self._item(temporal=True))
        self.assertIn("temporal_order_violation", temporal["details"]["violations"])


# --------------------------------------------------------------------------
# rule_ablation: observed rules outside the scored rule set
# --------------------------------------------------------------------------

class RuleAblationBranchTests(unittest.TestCase):
    def test_observed_rules_outside_the_scored_set_are_reported_but_not_scored(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        (root / "case.md").write_text("# Methods\nA randomized trial was run.\n", encoding="utf-8")
        (root / "spec.json").write_text(
            json.dumps({"cases": [{"document": "case.md",
                                   "expected": ["structure.methods_missing"]}]}),
            encoding="utf-8",
        )
        report = evaluate_rule_corpus(root / "spec.json", ["structure.methods_missing"])
        case = report["case_results"][0]
        self.assertEqual(case["expected"], ["structure.methods_missing"])
        self.assertEqual(case["missing"], ["structure.methods_missing"])
        self.assertTrue(case["extra"])
        self.assertNotIn("structure.methods_missing", case["extra"])
        self.assertEqual(
            report["per_rule"]["structure.methods_missing"],
            {"tp": 0, "fp": 0, "fn": 1, "cases_fired": 0},
        )
        self.assertEqual(report["summary"]["never_fired"], ["structure.methods_missing"])
        self.assertEqual(report["summary"]["missed_planted"], ["structure.methods_missing"])
        self.assertEqual(report["summary"]["exercised"], 0)


# --------------------------------------------------------------------------
# scientific_validation: a zero dimension exponent
# --------------------------------------------------------------------------

class ScientificValidationBranchTests(unittest.TestCase):
    def test_a_zero_dimension_exponent_is_dropped_from_the_derived_unit_map(self):
        case = {
            "id": "eq",
            "kind": "dimension_equation",
            "left": "force",
            "right": "mass * acceleration",
            "dimensions": {
                "force": {"kg": 1, "m": 1, "s": -2, "A": 0},
                "mass": {"kg": 1},
                "acceleration": {"m": 1, "s": -2},
            },
        }
        result = verify_scientific_spec(_spec(case))["checks"][0]
        self.assertEqual(result["dimension_status"], "PASS")
        self.assertEqual(result["left_units"], {"kg": 1, "m": 1, "s": -2})
        self.assertNotIn("A", result["left_units"])
        self.assertEqual(result["right_units"], {"kg": 1, "m": 1, "s": -2})


# --------------------------------------------------------------------------
# writing_style: duplicate (code, line, offset) suggestions
# --------------------------------------------------------------------------

class WritingStyleBranchTests(unittest.TestCase):
    def test_two_sections_mapped_to_one_source_line_report_a_suggestion_once(self):
        line = "A analysis of the cohort was performed."
        document = ParsedDocument(
            source="paper.md",
            text=line,
            sha256="0" * 64,
            sections={"First": line, "Second": line},
            section_start_lines={"First": 1, "Second": 1},
            input_format="markdown",
            source_size_bytes=len(line.encode("utf-8")),
            parser_backend="branch-coverage-fixture",
        )
        suggestions = style_review(document, language="en", long_sentence_words=200)
        self.assertEqual([item["code"] for item in suggestions], ["article_agreement"])
        self.assertEqual(suggestions[0]["line"], 1)
        self.assertEqual(suggestions[0]["suggestion"], "an analysis")
        # Control: distinct source lines keep both occurrences.
        document.section_start_lines = {"First": 1, "Second": 2}
        self.assertEqual(len(style_review(document, language="en", long_sentence_words=200)), 2)


if __name__ == "__main__":
    unittest.main()
