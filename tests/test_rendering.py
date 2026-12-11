"""Exercise the Markdown acceptance examples and the overwrite workflow."""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from ordo_core import rendering
from ordo_core.common import Error, read_json, write_json

FIXTURE = Path(__file__).with_name("fixtures") / "transcription.json"
PAGE = "pg_9c1e4a7b20"
SOURCE = "src_9c1e4a7b20"


class RenderingTest(unittest.TestCase):
    """Renders page records written directly into a temporary course."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        source = self.root / "input" / "Not [1] #.png"
        source.parent.mkdir()
        with Image.new("RGB", (1024, 1024), "white") as image:
            image.save(source)
        self.course = {
            "schema": "ordo.course/0.1",
            "label": "MAT201",
            "ui_lang": "tr",
            "sources": {
                SOURCE: {
                    "path": "input/" + source.name,
                    "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                    "width": 1024,
                    "height": 1024,
                    "orientation": 1,
                    "rot": 0,
                }
            },
            "pages": {PAGE: {"sources": [SOURCE]}},
            "page_order": [PAGE],
        }
        self.notes = self.root / "output/notes.md"
        self.pending = self.root / "output/notes.new.md"
        self.state = self.root / "output/.ordo/render-state.json"

    def render(self, lang=None):
        """Render the course and return the summary."""
        return rendering.render(self.root, self.course, lang)

    def record(self, blocks, **fields):
        """Write the page record with the given blocks and extra fields."""
        write_json(
            self.root / f"pages/{PAGE}.json", {"readings": ["r1"], "blocks": blocks, **fields}
        )

    def test_legacy_equation_spacing_is_not_a_general_tex_escape(self):
        for number in ("3", "4"):
            row = [{"sym": s} for s in (",", r"\quad", "(", number, ")")]
            self.assertEqual(rendering.math_tex({"row": row}), rf",\quad({number})")

        self.assertNotIn(r"\quad", rendering.SYMBOL_TEX)
        self.assertEqual(rendering.math_tex({"sym": r"\input"}), r"\mathrm{\textbackslash{}input}")

    def test_legacy_symbols_keep_their_meaning_without_preview_macros(self):
        """Avoid missing glyphs in older inverse transforms and isolated annotations."""
        for symbol, tex in (
            ("⁻¹", "^{-1}"),
            ("⏟", r"\underbrace{\phantom{x}}"),
            ("①", r"\text{\textcircled{1}}"),
        ):
            self.assertEqual(rendering.math_tex({"sym": symbol}), tex)
        self.assertEqual(rendering.math_tex({"text": "0 ≤ π"}), r"\text{0 }\leq\text{ }\pi\text{}")

    def test_equation_numbers_and_function_arguments(self):
        """Keep printed numbers outside the expression and any strike."""
        formula = {"row": [{"sym": s} for s in "f(3)"]}
        base = {"type": "equation", "math": formula}
        self.record(
            [
                dict(base, id="b01"),
                dict(base, id="b02", label="3"),
                dict(base, id="b03", label="4a", placement="margin"),
                dict(base, id="b04", label="2.1", struck=True),
            ]
        )
        self.render()
        text = self.notes.read_text(encoding="utf8")
        self.assertIn("$$\nf(3)\n$$", text)
        self.assertIn("$$\nf(3)\\tag{3}\n$$", text)
        self.assertIn("$f(3)$ (4a)", text)
        self.assertIn(r"\cancel{f(3)}\tag{2.1}", text)

    def test_branches_keep_strict_boundaries_and_literal_conditions(self):
        """Preserve both open endpoints from the translated function example."""

        def row(text):
            """Build the source's ordered single-character symbols."""
            return {"row": [{"sym": s} for s in text]}

        cases = {
            "cases": [
                {"value": row("0,"), "condition": row("t<a")},
                {"value": row("f(t-a),"), "condition": row("t>a")},
            ]
        }
        self.assertEqual(
            rendering.math_tex(cases), r"\begin{cases}0, & t<a \\ f(t-a), & t>a\end{cases}"
        )

        cases["cases"] = [
            {"value": row("x"), "condition": row("|x|≤1")},
            {"value": row("0"), "condition": {"text": "aksi halde"}},
            {"value": row("y")},
        ]
        part = {"t": "math", "math": cases}
        self.assertEqual(
            rendering._parts([part], "tr", table=True),
            r"$\begin{cases}x & \vert x\vert\leq1 \\ 0 & \text{aksi halde} \\ y\end{cases}$",
        )

    def test_matrix_delimiters_and_determinant_signs(self):
        """Verify row and column order in a vector product and a Jacobian."""
        basis = [{"hat": {"body": {"sym": axis}}} for axis in "ijk"]
        rows = [
            basis,
            *[
                [
                    {"sym": str(s)} if s > 0 else {"row": [{"sym": "-"}, {"sym": "1"}]}
                    for s in values
                ]
                for values in ((1, 1, -1), (4, -1, -1))
            ],
        ]
        self.assertEqual(
            rendering.math_tex({"determinant": {"rows": rows}}),
            r"\begin{vmatrix}\widehat{i} & \widehat{j} & \widehat{k} \\ 1 & 1 & -1 \\ 4 & -1 & -1\end{vmatrix}",
        )

        rows = [
            [{"row": [{"sym": "-"}, {"sym": "1"}]}, {"row": [{"sym": "cos"}, {"sym": "v"}]}],
            [{"sym": "0"}, {"row": [{"sym": "2"}, {"sym": "v"}]}],
        ]
        for delimiter, env in [
            ("round", "pmatrix"),
            ("square", "bmatrix"),
            ("curly", "Bmatrix"),
            ("none", "matrix"),
        ]:
            matrix = {"matrix": {"rows": rows, "delimiter": delimiter}}
            self.assertEqual(
                rendering.math_tex(matrix), rf"\begin{{{env}}}-1 & \cos v \\ 0 & 2v\end{{{env}}}"
            )

    def test_accent_and_brace_scope(self):
        """Separate the arrow's operand from a subscript or a brace label."""
        points = [{"sub": {"base": {"sym": "P"}, "idx": {"sym": i}}} for i in "12"]
        vector = {"vector": {"body": {"row": points}}}
        self.assertEqual(rendering.math_tex(vector), r"\overrightarrow{P_{1}P_{2}}")
        sub = {"sub": {"base": {"vector": {"body": {"sym": "n"}}}, "idx": {"sym": "1"}}}
        self.assertEqual(rendering.math_tex(sub), r"{\overrightarrow{n}}_{1}")
        for symbol in ("î", "î"):
            self.assertEqual(rendering.math_tex({"sym": symbol}), r"\widehat{i}")
        for node in ({"sym": "∇⃗"}, {"row": [{"sym": "∇"}, {"sym": "⃗"}]}):
            self.assertEqual(rendering.math_tex(node), r"\overrightarrow{\nabla}")

        brace = {
            "body": {"row": [{"sym": s} for s in "f(1,2)"]},
            "label": {"row": [{"sym": "−"}, {"sym": "3"}]},
        }
        group = {"group": {"side": "right", "lines": [{"underbrace": brace}, {"overbrace": brace}]}}
        self.assertEqual(
            rendering.math_tex(group),
            r"\left.\begin{aligned}\underbrace{f(1,2)}_{-3} \\ \overbrace{f(1,2)}^{-3}\end{aligned}\right\}",
        )

    def test_unsupported_math_and_saved_quotes_are_preview_safe(self):
        """Escape raw TeX, keep uncertainty and prefer a verified short quote."""
        node = {"id": "n1", "status": "unrepresentable", "raw": r"\input{x} ≠ ⟦y⟧"}
        tex = rendering.math_tex(node)
        self.assertIn(r"\textbackslash{}input\{x\}", tex)
        self.assertIn(r"}\neq\text{ [[y]]]", tex)
        self.assertEqual(rendering.math_tex({"status": "illegible"}, "tr"), r"\text{[okunamadı]}")
        note = {
            "kind": "suggestion",
            "target": {"node": "n1", "quote": "x ≠ y", "tex": r"\text{⟦illegible⟧}"},
            "text": "Check",
        }
        self.assertIn(r"$\text{x }\neq\text{ y}$", rendering._note(note, {"math": node}, "en"))
        note["status"] = "stale"
        self.assertIn(r"$\text{[illegible]}$", rendering._note(note, {"math": node}, "en"))

    def test_legacy_proofreading_requires_exact_old_output(self):
        """Keep saved edits across an upgrade only for a matching source and review."""
        node = {"id": "n1", "status": "illegible"}
        block = {"id": "b01", "type": "equation", "math": node}
        note = {"kind": "suggestion", "target": {"node": "n1", "block": "b01"}, "text": "Check"}
        self.record([block], notes=[note])
        correction = {
            "page": PAGE,
            "block": "b01",
            "before": "$$\n\\text{⟦illegible⟧}\n$$",
            "after": "$x$",
            "review": {
                "before": [r"> **AI suggestion** · $\text{⟦illegible⟧}$: Check"],
                "after": [],
            },
        }
        path = self.root / "edits.json"
        write_json(path, [correction])
        rendering.render(self.root, self.course, "en", proofreading=path)
        self.render("en")
        self.assertIn("$x$", self.notes.read_text(encoding="utf8"))

        correction["after"] = correction["before"]
        write_json(path, [correction])
        rendering.render(self.root, self.course, "en", proofreading=path)
        current = self.notes.read_text(encoding="utf8")
        self.assertIn(r"\text{[illegible]}", current)
        self.assertNotIn("AI suggestion", current)

        note["text"] = "Changed"
        self.record([block], notes=[note])
        self.assertTrue(self.render("en")["warnings"])
        self.assertIn("Changed", self.notes.read_text(encoding="utf8"))

    def test_adjacent_inline_equations_keep_separate_delimiters(self):
        parts = [{"t": "math", "math": {"sym": symbol}} for symbol in ("x", "y")]
        self.assertEqual(rendering._parts(parts, "tr"), "$x$ $y$")

    def test_proofreading_reuses_verified_block_and_rejects_changed_input(self):
        block = {"id": "b01", "type": "equation", "math": {"sym": "x"}}
        self.record([block], questions=[{"id": "q1", "status": "open", "text": "Which value?"}])
        proposal = self.root / "reviewed.json"
        write_json(
            proposal,
            [
                {
                    "page": PAGE,
                    "block": "b01",
                    "before": "$$\nx\n$$",
                    "after": "$$\nx=1\n$$",
                    "resolved_questions": ["q1"],
                }
            ],
        )
        rendering.render(self.root, self.course, proofreading=proposal)
        self.assertFalse(self.render()["open_questions"])
        self.assertIn("$$\nx=1\n$$", self.notes.read_text(encoding="utf-8"))

        self.record([{**block, "math": {"sym": "y"}}])
        with self.assertRaises(Error):
            rendering.render(self.root, self.course, proofreading=proposal)
        self.assertIn("$$\nx=1\n$$", self.notes.read_text(encoding="utf-8"))
        self.assertTrue(self.render()["warnings"])
        self.assertIn("$$\ny\n$$", self.notes.read_text(encoding="utf-8"))

    def test_derivative_primes_render_as_tex_primes(self):
        def row(*items):
            return {"row": [item if isinstance(item, dict) else {"sym": item} for item in items]}

        sup = {"sup": {"base": {"sym": "f"}, "exp": {"sym": "′"}}}
        cases = [
            (row("y", "′", "+", "y", "″"), "y'+y''"),
            (row("y", "'", "=", "0"), "y'=0"),
            (row(sup, "(", "x", ")"), "f'(x)"),
            (row({"sub": {"base": {"sym": "y"}, "idx": {"sym": "1"}}}, "′"), "y_{1}'"),
        ]
        for node, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(rendering.math_tex(node), expected)

    def test_proofreading_guards_block_and_review_together(self):
        """Publish a reviewed note with its block until the underlying review changes."""
        block = {"id": "b01", "type": "equation", "math": {"sym": "x"}}
        note = {"kind": "suggestion", "target": {"block": "b01"}, "text": "Original review"}
        question = {"id": "q1", "status": "open", "text": "Which value?"}
        self.record([block], notes=[note], questions=[question])
        proposal = self.root / "reviewed.json"
        write_json(
            proposal,
            [
                {
                    "page": PAGE,
                    "block": "b01",
                    "before": "$$\nx\n$$",
                    "after": "$$\nx=1\n$$",
                    "review": {
                        "before": ["> **AI önerisi:** Original review"],
                        "after": ["> **AI önerisi:** Verified review"],
                    },
                    "resolved_questions": ["q1"],
                },
            ],
        )

        rendering.render(self.root, self.course, proofreading=proposal)
        self.assertFalse(self.render()["open_questions"])
        corrected = self.notes.read_text(encoding="utf-8")
        self.assertIn("$$\nx=1\n$$", corrected)
        self.assertIn("Verified review", corrected)
        self.assertNotIn("Original review", corrected)

        english = self.render("en")
        self.assertFalse(english["warnings"])
        self.assertFalse(english["open_questions"])
        translated = self.notes.read_text(encoding="utf-8")
        self.assertIn("$$\nx=1\n$$", translated)
        self.assertIn("> **AI suggestion:** Verified review", translated)
        self.render("tr")
        self.assertEqual(self.notes.read_text(encoding="utf-8"), corrected)

        self.record([block], notes=[{**note, "text": "New review"}], questions=[question])
        with self.assertRaises(Error):
            rendering.render(self.root, self.course, proofreading=proposal)
        self.assertEqual(self.notes.read_text(encoding="utf-8"), corrected)
        summary = self.render()
        self.assertTrue(summary["warnings"])
        self.assertTrue(summary["open_questions"])
        revised = self.notes.read_text(encoding="utf-8")
        self.assertIn("$$\nx\n$$", revised)
        self.assertIn("New review", revised)

    def test_review_addition_and_removal_update_findings(self):
        """Count only visible findings and preserve the language of quoted material."""
        block = {"id": "b01", "type": "equation", "math": {"sym": "x"}}
        note = {
            "kind": "source_error",
            "target": {"block": "b01", "quote": "x"},
            "text": "Check x",
            "status": "stale",
        }
        proposal = self.root / "review.json"
        base = {"page": PAGE, "block": "b01", "before": "$$\nx\n$$", "after": "$$\nx\n$$"}
        original = "> **AI check · Source error (previous reading)** · x: Check x"
        added = "> **AI suggestion:** Keep AI suggestion in the text"

        for notes, before, after in [([note], [original], []), ([], [], [added])]:
            with self.subTest(after=after):
                self.record([block], notes=notes, checks={"academic_review": "done"})
                write_json(proposal, [{**base, "review": {"before": before, "after": after}}])
                rendering.render(self.root, self.course, proofreading=proposal)
                self.assertFalse(self.render()["warnings"])
                output = self.notes.read_text(encoding="utf-8")
                self.assertNotIn("Check x", output)
                self.assertEqual("Tamamlandı (bulgu yok)" in output, not after)
                self.assertEqual(
                    "> **AI önerisi:** Keep AI suggestion in the text" in output, bool(after)
                )

    def test_invalid_review_does_not_replace_saved_corrections(self):
        """Reject malformed review lists before changing saved corrections or Markdown."""
        self.record([{"id": "b01", "type": "equation", "math": {"sym": "x"}}])
        proposal = self.root / "review.json"
        base = {"page": PAGE, "block": "b01", "before": "$$\nx\n$$", "after": "verified"}
        write_json(proposal, [base])
        rendering.render(self.root, self.course, proofreading=proposal)
        saved = self.root / "output/.ordo/proofreading.json"
        output = self.notes.read_bytes()

        invalid = [None, [], {"before": []}, {"before": [], "after": [], "extra": []}]
        for value in (None, "> text", [1], ["plain"], [">  "], ["> a\nb"], ["> a\rb"]):
            for key in ("before", "after"):
                invalid.append({"before": [], "after": [], key: value})

        for review in invalid:
            with self.subTest(review=review):
                write_json(proposal, [{**base, "review": review}])
                with self.assertRaisesRegex(Error, "invalid review correction"):
                    rendering.render(self.root, self.course, proofreading=proposal)
                self.assertEqual(read_json(saved), [base])
                self.assertEqual(self.notes.read_bytes(), output)

    def test_documented_tables_and_source_states(self):
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        blocks = fixture["tables"][1]
        for i, block in enumerate(blocks, 1):
            block["id"] = f"b{i:02}"
        self.record(blocks)

        result = self.render()

        expected = fixture["tables_markdown"]
        self.assertIn(expected + "\n", self.notes.read_text(encoding="utf-8"))
        self.assertFalse(result["failed_assets"])
        with Image.open(self.root / f"output/assets/{PAGE}-b02.png") as image:
            self.assertEqual(image.size, (450, 150))

    def test_other_documented_block_types(self):
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        blocks = fixture["blocks"][0]
        for i, block in enumerate(blocks, 1):
            block["id"] = f"b{i:02}"
        self.record(blocks)

        self.render()

        expected = fixture["blocks_markdown"]
        self.assertIn(expected + "\n", self.notes.read_text(encoding="utf-8"))
        with Image.open(self.root / f"output/assets/{PAGE}-b05.png") as image:
            self.assertEqual(image.size, (400, 180))

    def test_documented_uncertain_text_notes_and_tex(self):
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        reading, review = fixture["uncertainty"]
        for i, block in enumerate(reading["blocks"], 1):
            block["id"] = f"b{i:02}"
        question = {
            "status": "open",
            "text": reading["questions"][0]["text"],
            "target": {"block": "b01"},
        }
        self.record(reading["blocks"], notes=review["notes"], questions=[question])

        self.render()

        expected = fixture["uncertainty_markdown"]
        self.assertIn(expected + "\n", self.notes.read_text(encoding="utf-8"))

    def test_page_visibility_language_and_question_summary(self):
        self.course["sources"]["src_pdf"] = {
            "path": "input/hafta 3.pdf",
            "sha256": "0" * 64,
            "page": 3,
        }
        self.course["pages"]["pg_pdf"] = {"sources": ["src_pdf"]}
        self.course["page_order"].append("pg_pdf")

        # The read page has Markdown characters to escape, a superseded note to hide, and a
        # question for the page and one for a block. The PDF page is unread and missing.
        block = {"id": "b01", "type": "paragraph", "parts": [{"t": "text", "v": "# özgün * metin"}]}
        self.record(
            [block],
            lines=[{"id": "l01", "hint": {"where": "sol sütun"}}],
            checks={"academic_review": "done"},
            notes=[
                {
                    "kind": "suggestion",
                    "status": "superseded",
                    "target": {"block": "b01"},
                    "text": "gizli",
                }
            ],
            questions=[
                {
                    "status": "open",
                    "by": "academic_review",
                    "text": "Blok sorusu (alıntı: kaynak)",
                    "reason": "Blok sorusu",
                    "quote": "kaynak",
                    "target": {"block": "b01", "line": "l01"},
                },
                {"status": "open", "by": "reader", "text": "Sayfa sorusu"},
            ],
        )

        result = self.render("en")

        text = self.notes.read_text(encoding="utf-8")
        self.assertIn(r"## Page 1 · Not \[1\] #.png", text)
        self.assertIn("../input/Not%20%5B1%5D%20%23.png", text)
        self.assertIn("**Academic review:** Done\n\n> **Open question:** Sayfa sorusu", text)
        self.assertIn(
            "\\# özgün \\* metin\n\n> **Open question:** Blok sorusu (quote: kaynak)", text
        )
        self.assertIn("[hafta 3.pdf, p. 3](../input/hafta%203.pdf#page=3)", text)
        self.assertIn("**Status:** Not transcribed yet", text)
        self.assertNotIn("gizli", text)
        self.assertEqual(result["processed_pages"][0]["page_id"], PAGE)
        self.assertEqual(result["unread_pages"][0]["pdf_page"], 3)
        self.assertEqual(result["missing_sources"][0]["filename"], "hafta 3.pdf")
        self.assertEqual(result["open_questions"][0]["where"], "sol sütun")
        self.assertEqual(result["open_questions"][0]["text"], "Blok sorusu (quote: kaynak)")
        self.assertEqual(read_json(self.root / "course.json")["ui_lang"], "en")

    def test_missing_figure_source_keeps_caption_and_reports_asset(self):
        self.record(
            [{"id": "b01", "type": "figure", "box": [10, 10, 20, 20], "caption": "Kaynak tarifi"}]
        )
        (self.root / self.course["sources"][SOURCE]["path"]).unlink()

        result = self.render()

        text = self.notes.read_text(encoding="utf-8")
        self.assertIn("Kaynak:", text)
        self.assertIn("Kaynak tarifi", text)
        self.assertNotIn("![Diyagram]", text)
        self.assertEqual(result["missing_sources"][0]["page_id"], PAGE)
        self.assertEqual(result["failed_assets"][0]["block_id"], "b01")

    def test_edit_protection_adoption_missing_state_and_locked_destination(self):
        # First render writes notes.md and remembers it.
        self.assertEqual(self.render()["notes_path"], "output/notes.md")
        last = self.root / "output/.ordo/last-notes.md"
        self.assertEqual(last.read_bytes(), self.notes.read_bytes())
        baseline = read_json(self.state)["sha256"]

        # A hand edit is kept, and the new output goes to notes.new.md.
        self.notes.write_text("elle düzenlendi", encoding="utf-8")
        self.course["label"] = "Yeni başlık"
        conflict = self.render()
        self.assertEqual(conflict["notes_path"], "output/notes.new.md")
        self.assertIn("notes.md’yi silin", conflict["warnings"][0])
        self.assertEqual(self.notes.read_text(encoding="utf-8"), "elle düzenlendi")
        self.assertEqual(read_json(self.state)["sha256"], baseline)
        pending_hash = read_json(self.state)["pending_new_sha256"]
        self.assertEqual(hashlib.sha256(self.pending.read_bytes()).hexdigest(), pending_hash)

        # Copying notes.new.md over notes.md adopts it, so rendering to notes.md resumes.
        self.notes.write_bytes(self.pending.read_bytes())
        self.assertEqual(self.render()["notes_path"], "output/notes.md")
        self.assertFalse(self.pending.exists())
        self.assertEqual(read_json(self.state), {"sha256": pending_hash})

        # Without the render state, Ordo cannot tell whether notes.md was edited and writes
        # notes.new.md. notes.md matches that output, so the next render replaces it again.
        self.state.unlink()
        self.assertEqual(self.render()["notes_path"], "output/notes.new.md")
        self.assertNotIn("sha256", read_json(self.state))
        self.assertEqual(self.render()["notes_path"], "output/notes.md")

        def locked_notes(path, data):
            if path == self.notes:
                raise PermissionError("locked")
            return atomic_write(path, data)

        # A notes.md that cannot be replaced, for example because it is open elsewhere,
        # sends the output to notes.new.md.
        atomic_write = rendering.atomic_write
        self.course["label"] = "Kilitliyken yeni başlık"
        original = self.notes.read_bytes()
        with patch("ordo_core.rendering.atomic_write", side_effect=locked_notes):
            self.assertEqual(self.render()["notes_path"], "output/notes.new.md")
        self.assertEqual(self.notes.read_bytes(), original)
        self.assertEqual(read_json(self.state)["sha256"], pending_hash)
