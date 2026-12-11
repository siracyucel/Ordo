"""Write the course Markdown in the chosen label language and protect hand edits.

Text is escaped for Markdown and math is written as TeX. If the user has edited notes.md since the
last render, the new output goes to notes.new.md instead.
"""

import hashlib
import re
import unicodedata
from pathlib import Path, PurePosixPath
from urllib.parse import quote

from .common import Error, atomic_write, read_json, safe, write_json

# TeX for the symbols readers write in Unicode. prepare also gives this table to readers as
# sym_table.
SYMBOL_TEX = {
    **{
        name: "\\" + name
        for name in ("sin", "cos", "tan", "log", "ln", "lim", "max", "min", "det", "exp")
    },
    **{
        symbol: "\\" + name
        for symbol, name in zip(
            "αβγδεζηθικλμνξπρστυφχψωϵϑϕϖϱςΓΔΘΛΞΠΣΥΦΨΩ",
            (
                "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu "
                "xi pi rho sigma tau upsilon phi chi psi omega varepsilon vartheta varphi "
                "varpi varrho varsigma Gamma Delta Theta Lambda Xi Pi Sigma Upsilon Phi Psi Omega"
            ).split(),
            strict=True,
        )
    },
    "≠": r"\neq",
    "≤": r"\leq",
    "≥": r"\geq",
    "≈": r"\approx",
    "≃": r"\simeq",
    "≅": r"\cong",
    "≡": r"\equiv",
    "±": r"\pm",
    "∓": r"\mp",
    "−": "-",
    "×": r"\times",
    "·": r"\cdot",
    "÷": r"\div",
    "∞": r"\infty",
    "∫": r"\int",
    "∬": r"\iint",
    "∭": r"\iiint",
    "∮": r"\oint",
    "∑": r"\sum",
    "∏": r"\prod",
    "∂": r"\partial",
    "∇": r"\nabla",
    "∈": r"\in",
    "∉": r"\notin",
    "∋": r"\ni",
    "⊆": r"\subseteq",
    "⊂": r"\subset",
    "⊇": r"\supseteq",
    "⊃": r"\supset",
    "∪": r"\cup",
    "∩": r"\cap",
    "∅": r"\emptyset",
    "∧": r"\land",
    "∨": r"\lor",
    "¬": r"\neg",
    "∀": r"\forall",
    "∃": r"\exists",
    "∄": r"\nexists",
    "→": r"\to",
    "←": r"\leftarrow",
    "↔": r"\leftrightarrow",
    "↦": r"\mapsto",
    "⇒": r"\Rightarrow",
    "⇐": r"\Leftarrow",
    "⇔": r"\Leftrightarrow",
    "↑": r"\uparrow",
    "↓": r"\downarrow",
    "…": r"\ldots",
    "⋯": r"\cdots",
    "∝": r"\propto",
    "⊥": r"\perp",
    "∥": r"\parallel",
    "∣": r"\mid",
    "‖": r"\Vert",
    "||": r"\Vert",
    "∠": r"\angle",
    "∘": r"\circ",
    "ℕ": r"\mathbb{N}",
    "ℤ": r"\mathbb{Z}",
    "ℚ": r"\mathbb{Q}",
    "ℝ": r"\mathbb{R}",
    "ℂ": r"\mathbb{C}",
    "′": "'",
    "″": "''",
    "‴": "'''",
}
TEXT_MATH = {key: SYMBOL_TEX[key] for key in "≠≤≥∞π−"} | {
    "²": "{}^{2}",
    "₁": "{}_{1}",
    "₂": "{}_{2}",
}
PRIMES = {"'", "′", "″", "‴"}

# Fixed labels of the Markdown output, by label language.
LABELS = {
    "tr": {
        "page": "Sayfa",
        "physical": "s.",
        "source": "Kaynak",
        "review": "Akademik inceleme",
        "pending": "Bekliyor",
        "done": "Tamamlandı",
        "no_findings": "Tamamlandı (bulgu yok)",
        "off": "Kullanıcı kapattı",
        "unavailable": "Ayrı ajan çalıştırılamadı",
        "status": "Durum",
        "unread": "Henüz aktarılmadı",
        "blank": "Boş sayfa",
        "margin": "Kenar notu",
        "source_error": "AI kontrolü · Kaynakta hata",
        "suggestion": "AI önerisi",
        "stale": "önceki okuma",
        "question": "Açık soru",
        "quote": "alıntı",
        "figure": "Diyagram",
        "table": "Kaynak tablo",
        "row": "Satır",
        "col": "sütun",
        "empty": "boş hücre",
        "illegible": "okunamadı",
        "unrepresentable": "şemada gösterilemedi",
        "conflict": "Yeni çıktı notes.new.md dosyasına yazıldı. Normal üretime dönmek için "
        "notes.new.md içeriğini notes.md yerine koyun veya notes.md’yi silin.",
        "pending_locked": "Eski notes.new.md silinemedi.",
    },
    "en": {
        "page": "Page",
        "physical": "p.",
        "source": "Source",
        "review": "Academic review",
        "pending": "Pending",
        "done": "Done",
        "no_findings": "Done (no findings)",
        "off": "Disabled by user",
        "unavailable": "Unavailable",
        "status": "Status",
        "unread": "Not transcribed yet",
        "blank": "Blank page",
        "margin": "Margin note",
        "source_error": "AI check · Source error",
        "suggestion": "AI suggestion",
        "stale": "previous reading",
        "question": "Open question",
        "quote": "quote",
        "figure": "Diagram",
        "table": "Source table",
        "row": "Row",
        "col": "col",
        "empty": "empty cell",
        "illegible": "illegible",
        "unrepresentable": "unrepresentable",
        "conflict": "The new output is in notes.new.md. To resume normal rendering, "
        "replace the contents of notes.md with notes.new.md or delete notes.md.",
        "pending_locked": "The old notes.new.md could not be removed.",
    },
}

# Characters that Markdown would interpret, and "&...;" sequences that look like entities.
MARKDOWN_SPECIAL = re.compile(
    r"[\\`*_\[\]<>$~]|&(?=(?:[A-Za-z][A-Za-z0-9]*|#(?:[0-9]+|[xX][0-9A-Fa-f]+));)"
)
# Line starts that Markdown would read as a heading or a list item.
LINE_PREFIX = re.compile(r"^([ ]*)([#+-]|[0-9]+[.)])")
# A TeX control word, such as \alpha, at the end of a piece.
CONTROL_WORD_END = re.compile(r"\\[A-Za-z]+$")
LINE_BREAK = re.compile(r"\r\n|[\r\n]")
# Characters that need escaping in TeX.
TEX_SPECIAL = {char: "\\" + char for char in "{}%#&_$"}
TEX_SPECIAL.update(
    {
        "^": r"\textasciicircum{}",
        "\\": r"\textbackslash{}",
        "~": r"\textasciitilde{}",
    }
)


def _single_line(text):
    """Replace line breaks with spaces."""
    return LINE_BREAK.sub(" ", text)


def _line_start(text):
    """Escape a leading marker so that Markdown does not read the text as a heading or list."""
    return LINE_PREFIX.sub(lambda m: m[1] + m[2][:-1] + "\\" + m[2][-1], text)


def _markdown(text, *, table=False):
    """Escape text for Markdown, including pipes inside a table."""
    escaped = MARKDOWN_SPECIAL.sub(lambda m: "\\" + m[0], _single_line(text))
    return escaped.replace("|", r"\|") if table else escaped


def _heading(text, level):
    """Return a Markdown heading, escaping a run of # at the end of the text."""
    text = re.sub(r"(?<!\S)#+$", lambda match: "\\" + match[0], text)
    return "#" * level + " " + text


def _tex_text(text, table):
    r"""Escape plain text for use inside \text{...} or \mathrm{...}."""
    # Keep the raw transcription inert in both TeX and the surrounding Markdown.
    specials = TEX_SPECIAL | {"<": r"\textless{}", ">": r"\textgreater{}"}
    if table:
        specials["|"] = r"\textbar{}"
    return "".join(specials.get(char, char) for char in _single_line(text))


def _missing_text(unit, lang, escape, *, delimiters="⟦⟧"):
    """Mark an illegible or unrepresentable unit with context-safe delimiters."""
    status = unit["status"]
    label = LABELS[lang][status]
    if status == "unrepresentable":
        label += ": " + escape(unit["raw"])
    return delimiters[0] + label + delimiters[1]


def _tex_join(values):
    """Join TeX pieces, adding a space where a control word would run into a letter."""
    chunks = []
    for value in values:
        if chunks and value and value[0].isascii() and value[0].isalpha():
            if CONTROL_WORD_END.search(chunks[-1]):
                chunks.append(" ")
        chunks.append(value)
    return "".join(chunks)


def math_tex(node, ui_lang="en", *, table=False):
    """Render a validated math tree as TeX; notes also store this to identify their target."""
    return _math_tex(node, ui_lang, table)


def _math_text(value, table):
    """Keep raw descriptions inert and move math-only characters out of text mode."""
    text = _tex_text(value, table).replace("⟦", "[[").replace("⟧", "]]")
    return r"\text{" + _text_symbols(text) + "}"


def _text_symbols(text):
    """Switch to math for fixed symbols unsupported by KaTeX in text mode."""
    return "".join("}" + TEXT_MATH[c] + r"\text{" if c in TEXT_MATH else c for c in text)


def _environment(name, rows):
    """Keep TeX row breaks on one physical line, including inside Markdown tables."""
    body = r" \\ ".join(" & ".join(row) for row in rows)
    return rf"\begin{{{name}}}{body}\end{{{name}}}"


def _accent(mark, body):
    """Span the full operand, including both endpoints of a directed segment."""
    command = "overrightarrow" if mark == "vector" else "widehat"
    return rf"\{command}{{{body}}}"


def _symbol_tex(symbol, table, *, legacy):
    """Map trusted symbols and escape literal names, including unknown TeX commands."""
    if table and symbol == "|":
        return r"\vert"
    if not legacy and symbol == r"\quad":
        # Historical readers encoded spacing as a symbol before printed labels.
        return r"\quad"
    if not legacy and len(symbol) == 1 and "①" <= symbol <= "⑳":
        return r"\text{\textcircled{" + str(int(unicodedata.numeric(symbol))) + "}}"
    if not legacy and symbol in {"⏟", "⏞"}:
        # An isolated brace has no recorded span. Keep it visible without guessing one.
        return r"\underbrace{\phantom{x}}" if symbol == "⏟" else r"\overbrace{\phantom{x}}"
    if not legacy and symbol == "⁻¹":
        return "^{-1}"
    if (
        not legacy
        and len(base := unicodedata.normalize("NFD", symbol)) == 2
        and base[1] in "⃗̂"
        and (base[0].isalpha() or base[0] == "∇")
    ):
        return _accent(
            "vector" if base[1] == "⃗" else "hat", _symbol_tex(base[0], table, legacy=False)
        )
    if symbol in SYMBOL_TEX:
        return SYMBOL_TEX[symbol]
    if len(symbol) == 1:
        return TEX_SPECIAL.get(symbol, symbol)

    # A multi-letter symbol, such as an unknown function name, is set upright.
    escaped = _tex_text(symbol, table)
    return rf"\mathrm{{{escaped}}}"


def _math_tex(node, lang, table, parent_struck=False, *, legacy=False):
    r"""Render a math node as TeX.

    parent_struck is true inside a struck node, so that \cancel is not nested.
    """
    struck = node.get("struck", False)

    def child(value):
        """Propagate the enclosing strike and output format."""
        return _math_tex(value, lang, table, parent_struck or struck, legacy=legacy)

    status = node.get("status")
    if status == "uncertain":
        # In a table, a bare | would end the cell.
        separator = r"\vert " if table else "|"
        options = iter(node["alt"])
        pieces = [child(next(options))]
        for option in options:
            pieces.extend((separator, child(option)))
        body = "⟦" + _tex_join(pieces) + "⟧"
    elif status in {"illegible", "unrepresentable"}:
        if legacy:
            body = (
                r"\text{" + _missing_text(node, lang, lambda value: _tex_text(value, table)) + "}"
            )
        else:
            body = _math_text(_missing_text(node, lang, str, delimiters="[]"), table)
    elif "text" in node:
        body = _math_text(node["text"], table)
    elif "sym" in node:
        body = _symbol_tex(node["sym"], table, legacy=legacy)
    elif "row" in node:
        pieces = []
        for item in node["row"]:
            if not legacy and pieces and item.get("sym") in {"⃗", "̂"} and not item.get("struck"):
                pieces[-1] = _accent("vector" if item["sym"] == "⃗" else "hat", pieces[-1])
            else:
                pieces.append(child(item))
        body = _tex_join(pieces)
    elif "cases" in node:
        body = _environment(
            "cases",
            (
                [child(branch[key]) for key in ("value", "condition") if key in branch]
                for branch in node["cases"]
            ),
        )
    elif "matrix" in node or "determinant" in node:
        if "matrix" in node:
            grid = node["matrix"]
            environment = {
                "none": "matrix",
                "round": "pmatrix",
                "square": "bmatrix",
                "curly": "Bmatrix",
            }[grid["delimiter"]]
        else:
            grid = node["determinant"]
            environment = "vmatrix"
        body = _environment(environment, ([child(cell) for cell in row] for row in grid["rows"]))
    elif "group" in node:
        group = node["group"]
        lines = _environment("aligned", ([child(line)] for line in group["lines"]))
        body = (
            r"\left\{" + lines + r"\right."
            if group["side"] == "left"
            else r"\left." + lines + r"\right\}"
        )
    elif "vector" in node or "hat" in node:
        mark = "vector" if "vector" in node else "hat"
        body = _accent(mark, child(node[mark]["body"]))
    elif "underbrace" in node or "overbrace" in node:
        mark, operator = ("underbrace", "_") if "underbrace" in node else ("overbrace", "^")
        brace = node[mark]
        value = child(brace["body"])
        label = child(brace["label"])
        body = rf"\{mark}{{{value}}}{operator}{{{label}}}"
    elif "sup" in node or "sub" in node:
        key = "sup" if "sup" in node else "sub"
        script = node[key]
        base = child(script["base"])
        # Group a compound base so that the script applies to all of it.
        if "sym" not in script["base"]:
            base = "{" + base + "}"
        operator, position = ("^", "exp") if key == "sup" else ("_", "idx")
        exponent = script[position]
        if key == "sup" and exponent.get("sym") in PRIMES and not exponent.get("status"):
            # TeX already raises a prime; an explicit exponent would raise it twice.
            body = base + child(exponent)
        else:
            body = base + operator + "{" + child(exponent) + "}"
    elif "frac" in node:
        frac = node["frac"]
        body = r"\frac{" + child(frac["num"]) + "}{" + child(frac["den"]) + "}"
    else:
        root = node["sqrt"]
        degree = "[" + child(root["deg"]) + "]" if "deg" in root else ""
        body = r"\sqrt" + degree + "{" + child(root["rad"]) + "}"

    return r"\cancel{" + body + "}" if struck and not parent_struck else body


def _strike(text):
    """Wrap the visible text in ~~, leaving surrounding spaces outside."""
    visible = text.strip()
    if not visible:
        return text
    start = len(text) - len(text.lstrip())
    end = len(text.rstrip())
    return text[:start] + "~~" + visible + "~~" + text[end:]


def _parts(parts, lang, *, table=False, struck=False, legacy=False):
    """Render inline parts as Markdown, joining adjacent struck text into one strikethrough."""
    # Text is collected in runs with the same strike state; each run becomes one chunk.
    chunks = []
    text = ""
    text_struck = False
    previous_math = False
    for part in parts:
        if part["t"] == "math":
            tex = _math_tex(part["math"], lang, table, parent_struck=struck, legacy=legacy)
            value = "$" + (r"\cancel{" + tex + "}" if struck else tex) + "$"
            part_struck = False
        else:
            status = part.get("status")
            if status == "uncertain":
                value = _markdown("⟦" + "|".join(part["alt"]) + "⟧", table=table)
            elif status in {"illegible", "unrepresentable"}:
                value = _missing_text(part, lang, lambda raw: _markdown(raw, table=table))
            else:
                value = _markdown(part["v"], table=table)
            part_struck = struck or part.get("struck", False)

        # A new physical line, or math after math, is separated by exactly one space.
        if (part.get("line") or previous_math and part["t"] == "math") and (chunks or text):
            text = text.rstrip() + " "
            value = value.lstrip()

        # Close the current run when the strike state changes.
        if text_struck != part_struck:
            if text:
                chunks.append(_strike(text) if text_struck else text)
            text = ""
            text_struck = part_struck
        text += value
        previous_math = part["t"] == "math"

    chunks.append(_strike(text) if text_struck else text)
    return _line_start("".join(chunks).strip())


def _quote_block(text):
    """Prefix every line with > to make a Markdown block quote."""
    return "\n".join("> " + line if line else ">" for line in text.split("\n"))


def _list_marker(marker):
    """Return the Markdown marker and indent width for a source list marker.

    Bullets become "-", numbers keep their value, and other markers are kept as text after "-".
    """
    if marker in {"-", "*", "•", "–", "—"}:
        return "- ", 2
    if re.fullmatch(r"\d+[.)]", marker):
        # int() turns any Unicode digit into an ASCII digit.
        digits = "".join(str(int(digit)) for digit in marker[:-1]).lstrip("0") or "0"
        prefix = digits + ". "
        return prefix, len(prefix)
    return "- " + _line_start(_markdown(marker)) + " ", 2


def _review_label(lang, kind, stale):
    """Build the label shared by original and corrected academic notes."""
    labels = LABELS[lang]
    return labels[kind] + (f" ({labels['stale']})" if stale else "")


def _localized_review(quotes, lang):
    """Translate only generated note prefixes, preserving quoted sources and prose."""
    prefixes = {}
    for kind in ("source_error", "suggestion"):
        for stale in (False, True):
            target = _review_label(lang, kind, stale)
            for source in LABELS:
                label = _review_label(source, kind, stale)
                prefixes[f"> **{label}:** "] = f"> **{target}:** "
                prefixes[f"> **{label}** · "] = f"> **{target}** · "

    localized = []
    for line in quotes:
        for prefix, replacement in prefixes.items():
            if line.startswith(prefix):
                line = replacement + line.removeprefix(prefix)
                break
        localized.append(line)
    return localized


def _note(note, block, lang, *, legacy=False):
    """Render an academic note as a block quote that cites its target node or quote."""
    from .proposal import block_math_nodes

    stale = note.get("status") == "stale"
    label = _review_label(lang, note["kind"], stale)
    target = note["target"]
    if target.get("node"):
        # Find the node by ID, then by path; a stale note falls back to its saved TeX.
        node = None
        if not stale:
            nodes = list(block_math_nodes(block))
            node = next((item for item, _ in nodes if item.get("id") == target["node"]), None)
            if node is None and target.get("path"):
                node = next((item for item, path in nodes if path == target["path"]), None)
        tex = _math_tex(node, lang, False, legacy=legacy) if node is not None else target.get("tex")
        if (
            not legacy
            and node
            and target.get("quote")
            and any(
                item.get("status") == "unrepresentable"
                for item, _ in block_math_nodes({"math": node})
            )
        ):
            tex = None
        if not legacy and node is None and tex:
            # Stale targets can hold a pre-upgrade marker without a live node.
            tex = re.sub(
                r"\\text\{⟦(.*?)⟧\}", lambda m: r"\text{[" + _text_symbols(m[1]) + "]}", tex
            )
        if not tex and target.get("quote"):
            tex = (
                r"\text{" + _tex_text(target["quote"], False) + "}"
                if legacy
                else _math_text(target["quote"], False)
            )
        quotation = f"${tex}$" if tex else ""
    else:
        quotation = _markdown(target.get("quote", ""))

    text = _markdown(note["text"])
    if quotation:
        return f"> **{label}** · {quotation}: {text}"
    return f"> **{label}:** {text}"


def _range(start, span):
    """Return "3" or "3–5" for a row or column span."""
    return str(start) if span == 1 else f"{start}–{start + span - 1}"


def _relative_url(path):
    """Percent-encode each segment of a relative path for a Markdown link."""
    return "/".join(quote(part, safe="") for part in PurePosixPath(path).parts)


class _MarkdownRenderer:
    """Build notes.md for a course and collect the summary that render returns."""

    def __init__(self, root, course, lang, proofreading=None):
        """Initialize rendering for the course and its reviewed Markdown fragments."""
        self.root = root
        self.course = course
        self.lang = lang
        self.labels = LABELS[lang]
        # Verification result for each (path, digest): None when the source is intact.
        self.source_errors = {}
        self.asset_links = {}
        self.proofreading = proofreading or {}
        self.applied_proofreading = set()
        self.summary = {
            "processed_pages": [],
            "unread_pages": [],
            "missing_sources": [],
            "failed_assets": [],
            "open_questions": [],
            "warnings": [],
        }

    def document(self):
        """Return the whole Markdown document as UTF-8 bytes."""
        sections = [_heading(_markdown(self.course["label"]).strip(), 1)]
        description = self.course.get("description", "").strip()
        if description:
            sections.append(_line_start(_markdown(description)))
        for number, page_id in enumerate(self.course["page_order"], 1):
            sections.extend(self.page(page_id, number))
        return ("\n\n".join(sections) + "\n").encode("utf-8")

    def page(self, page_id, number):
        """Return the Markdown sections of one page and add the page to the summary."""
        from .sources import source_for, verify_source

        labels = self.labels
        # Page heading and a link to the source, with the page number for a PDF page.
        _, source = source_for(self.course, page_id)
        path = source["path"]
        safe(self.root, path)
        filename = PurePosixPath(path).name
        page_label = f"{labels['page']} {number}"
        location = {
            "page_id": page_id,
            "page_number": number,
            "page_label": page_label,
            "filename": filename,
        }
        filename_md = _markdown(filename)
        title = f"## {page_label} · {filename_md}"
        link_label = filename_md
        link = "../" + _relative_url(path)
        if "page" in source:
            physical = source["page"]
            location["pdf_page"] = physical
            physical_label = f"{labels['physical']} {physical}"
            title += f" · {physical_label}"
            link_label += f", {physical_label}"
            link += f"#page={physical}"
        sections = [title, f"{labels['source']}: [{link_label}]({link})"]

        # Check each source file once; a missing or changed source is reported.
        key = path, source["sha256"]
        if key not in self.source_errors:
            try:
                verify_source(self.root, source, self.lang)
            except (Error, OSError) as exc:
                self.source_errors[key] = str(exc)
            else:
                self.source_errors[key] = None
        reason = self.source_errors[key]
        if reason is not None:
            self.summary["missing_sources"].append({**location, "reason": reason})
            self.summary["warnings"].append(f"{page_label} · {filename}: {reason}")

        # An unread page shows only its status.
        record_path = safe(self.root, f"pages/{page_id}.json")
        try:
            record = read_json(record_path)
        except FileNotFoundError:
            record = {}
        if not (record.get("readings") or record.get("blocks") or record.get("blank")):
            self.summary["unread_pages"].append(location)
            sections.append(f"**{labels['status']}:** {labels['unread']}")
            return sections
        self.summary["processed_pages"].append(location)

        # Review status. "Done" becomes "Done (no findings)" when the review left nothing.
        note_blocks = {}
        for note in record.get("notes", []):
            if note.get("status", "active") != "superseded":
                note_blocks.setdefault(note["target"]["block"], []).append(note)
        blocks = record.get("blocks", [])
        rendered_blocks = {}
        rendered_notes = {}
        resolved_questions = set()
        for block in blocks:
            block_id = block["id"]
            rendered = self.block(block, source, location)
            block_notes = [_note(note, block, self.lang) for note in note_blocks.get(block_id, [])]
            correction_key = page_id, block_id
            correction = self.proofreading.get(correction_key)
            review_correction = correction.get("review") if correction else None
            if (
                correction
                and reason is None
                and self._matches_correction(
                    correction,
                    rendered,
                    block_notes,
                    block,
                    note_blocks.get(block_id, []),
                    source,
                    location,
                )
            ):
                # A review-only edit must not restore the older math formatting.
                if correction["before"] != correction["after"]:
                    rendered = correction["after"]
                if review_correction is not None:
                    block_notes = _localized_review(review_correction["after"], self.lang)
                resolved_questions.update(correction.get("resolved_questions", []))
                self.applied_proofreading.add(correction_key)
            rendered_blocks[block_id] = rendered
            rendered_notes[block_id] = block_notes

        questions = [
            question
            for question in record.get("questions", [])
            if question.get("status") == "open" and question.get("id") not in resolved_questions
        ]
        findings = any(rendered_notes.values()) or any(
            question.get("by") == "academic_review" for question in questions
        )
        review = record.get("checks", {}).get("academic_review", "pending")
        if review == "done" and not findings:
            review = "no_findings"
        sections.append(f"**{labels['review']}:** {labels[review]}")
        if record.get("blank"):
            sections.append(f"*({labels['blank']})*")

        # Open questions are shown after their block, or after the status without a block.
        question_blocks = {}
        lines = {line["id"]: line for line in record.get("lines", [])}
        for question in questions:
            target = question.get("target", {})
            line = lines.get(target.get("line"), {})
            where = line.get("hint", {}).get("where")
            text = question["text"]
            if (
                question.get("by") == "academic_review"
                and "reason" in question
                and "quote" in question
            ):
                text = f"{question['reason']} ({labels['quote']}: {question['quote']})"
            detail = {**location, "text": text}
            if where is not None:
                detail["where"] = where
            self.summary["open_questions"].append(detail)
            rendered = f"> **{labels['question']}:** {_markdown(text)}"
            question_blocks.setdefault(target.get("block"), []).append(rendered)
        sections.extend(question_blocks.get(None, []))

        # Blocks, each followed by its notes and questions. Consecutive list items form one
        # Markdown list; list_widths holds the marker width of each open nesting level.
        list_widths = []
        previous_list = False
        previous_details = False
        for block in blocks:
            block_id = block["id"]
            details = rendered_notes[block_id] + question_blocks.get(block_id, [])
            rendered = rendered_blocks[block_id]
            if block["type"] == "list_item" and block.get("placement") != "margin":
                level = block.get("level", 1)
                prefix, width = _list_marker(block.get("marker", "-"))
                # Missing ancestors contribute the width of an unordered marker.
                list_widths = list_widths[: level - 1]
                indent = sum(list_widths) + 2 * (level - 1 - len(list_widths))
                list_widths.extend([2] * (level - 1 - len(list_widths)))
                list_widths.append(width)
                item = " " * indent + prefix + rendered
                for detail in details:
                    item += "\n\n" + " " * (indent + width) + detail
                if previous_list:
                    sections[-1] += ("\n\n" if previous_details else "\n") + item
                else:
                    sections.append(item)
                previous_list = True
                previous_details = bool(details)
            else:
                list_widths.clear()
                sections.extend(([rendered] if rendered else []) + details)
                previous_list = False
        return sections

    def _matches_correction(self, correction, rendered, notes, block, originals, source, location):
        """Match a whole block and its reviews against one consistent renderer version."""
        review = correction.get("review")
        expected = _localized_review(review["before"], self.lang) if review else None

        def matches(text, quotes):
            """Require exact equality even for pre-upgrade corrections."""
            return text == correction["before"] and (expected is None or expected == quotes)

        if matches(rendered, notes):
            return True

        # Reconstruct old output from the current tree, never rewrite a user's before/after.
        if block["type"] == "figure" or block.get("status"):
            return False
        old_text = self.block(block, source, location, legacy=True)
        old_notes = [_note(note, block, self.lang, legacy=True) for note in originals]
        return matches(old_text, old_notes)

    def block(self, block, source, location, *, legacy=False):
        """Render one block as Markdown."""
        block_type = block["type"]
        margin = block.get("placement") == "margin"
        struck = block.get("struck", False)

        if block.get("status") in {"illegible", "unrepresentable"}:
            text = _missing_text(block, self.lang, _markdown)
            text = _strike(text) if struck else text
        elif block_type == "equation":
            math = _math_tex(block["math"], self.lang, False, parent_struck=struck, legacy=legacy)
            if struck:
                math = r"\cancel{" + math + "}"
            label = block.get("label")
            if margin:
                text = "$" + math + "$" + (f" ({label})" if label else "")
            else:
                tag = rf"\tag{{{label}}}" if label else ""
                text = f"$$\n{math}{tag}\n$$"
        elif block_type == "figure":
            image = self.asset(block, source, location)
            caption = _line_start(_markdown(block["caption"]).strip())
            text = "\n\n".join(
                part for part in (image, _strike(caption) if struck else caption) if part
            )
        elif block_type == "table":
            text = self.table(block, source, location, legacy=legacy)
        else:
            text = _parts(block["parts"], self.lang, struck=struck, legacy=legacy)

        # A margin note is a labeled block quote; headings start at level 3 under the page.
        if margin:
            label = f"**{self.labels['margin']}:**"
            separation = "\n\n" if block_type == "table" else " "
            return _quote_block(label + (separation + text if text else ""))
        if block_type == "heading":
            text = _heading(text, min(block.get("level", 1) + 2, 6))
        return text

    def table(self, block, source, location, *, legacy=False):
        """Render a table block.

        A table with one header row and no merged cells becomes a GFM table. Any other table becomes
        its source image followed by a list of cells with their row and column numbers.
        """
        struck = block.get("struck", False)
        rows = block["rows"]
        has_span = any(
            cell.get("rowspan", 1) > 1 or cell.get("colspan", 1) > 1
            for row in rows
            for cell in row["cells"]
        )

        if block["header_rows"] == 1 and not has_span:
            lines = []
            for row in rows:
                cells = [
                    _parts(cell["parts"], self.lang, table=True, struck=struck, legacy=legacy)
                    for cell in row["cells"]
                ]
                lines.append("| " + " | ".join(cells) + " |")
            lines.insert(1, "| " + " | ".join(["---"] * block["columns"]) + " |")
            return "\n".join(lines)

        # A second pass for old corrections must not export or report the same asset twice.
        key = location["page_id"], block["id"]
        if key not in self.asset_links:
            self.asset_links[key] = self.asset(block, source, location)
        image = self.asset_links[key]
        lines = []
        labels = self.labels
        for row_no, row in enumerate(rows, 1):
            for cell in row["cells"]:
                row_range = _range(row_no, cell.get("rowspan", 1))
                col_range = _range(cell["col"], cell.get("colspan", 1))
                content = _parts(cell["parts"], self.lang, table=True, struck=struck, legacy=legacy)
                if not cell["parts"]:
                    content = f"⟦{labels['empty']}⟧"
                lines.append(
                    f"- {labels['row']} {row_range}, {labels['col']} {col_range} · {content}"
                )
        transcription = "\n".join(lines)
        return image + "\n\n" + transcription if image else transcription

    def asset(self, block, source, location):
        """Save the source image of a figure or table block under output/assets/.

        Returns:
            The Markdown image link, or an empty string when the image cannot be made; the reason
            goes to the summary.
        """
        from .sources import figure

        filename = f"{location['page_id']}-{block['id']}.png"
        path = "assets/" + filename

        # The image comes from the original source, so it needs an intact source file.
        reason = self.source_errors[(source["path"], source["sha256"])]
        if reason is None:
            try:
                figure(self.root, source, block["box"], "output/" + path, self.lang)
            except (Error, OSError) as exc:
                reason = str(exc)

        if reason is not None:
            self.summary["failed_assets"].append(
                {**location, "block_id": block["id"], "reason": reason}
            )
            self.summary["warnings"].append(
                f"{location['page_label']} · {location['filename']} · {block['id']}: {reason}"
            )
            return ""
        return f"![{self.labels[block['type']]}]({path})"


# Returned by _notes_digest when notes.md exists but cannot be opened.
_LOCKED = object()


def _notes_digest(path):
    """Return the SHA-256 of notes.md, None if it is missing, or _LOCKED if it cannot be opened."""
    try:
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    except FileNotFoundError:
        return None
    except PermissionError:
        return _LOCKED


def _publish(root, original, data, lang, warnings):
    """Write the new Markdown without overwriting the user's edits.

    notes.md is replaced only when it still matches what Ordo last wrote and did not change during
    this render. Otherwise the output goes to notes.new.md with a warning.

    Returns:
        The course-relative path of the written file.
    """
    notes = safe(root, "output/notes.md")
    state_path = safe(root, "output/.ordo/render-state.json")
    last = safe(root, "output/.ordo/last-notes.md")
    pending = safe(root, "output/notes.new.md")

    # render-state.json holds the digest of the last notes.md that Ordo wrote, and of a
    # pending notes.new.md, which the user may have copied over notes.md.
    try:
        state = read_json(state_path)
    except (Error, FileNotFoundError):
        state = {}
    if not isinstance(state, dict):
        state = {}

    digest = hashlib.sha256(data).hexdigest()
    current = _notes_digest(notes)
    accepted_hashes = state.get("sha256"), state.get("pending_new_sha256")
    if current == original and (current is None or current in accepted_hashes):
        try:
            atomic_write(notes, data)
        except PermissionError:
            # notes.md is open in another program; fall back to notes.new.md.
            pass
        else:
            atomic_write(last, data)
            state["sha256"] = digest
            state.pop("pending_new_sha256", None)
            write_json(state_path, state)
            try:
                pending.unlink(missing_ok=True)
            except PermissionError:
                warnings.append(LABELS[lang]["pending_locked"])
            return "output/notes.md"

    atomic_write(pending, data)
    state["pending_new_sha256"] = digest
    write_json(state_path, state)
    warnings.append(LABELS[lang]["conflict"])
    return "output/notes.new.md"


def _load_proofreading(path):
    """Read one reviewed replacement per page and block, guarded by the original Markdown."""
    data = read_json(path)
    if not isinstance(data, list):
        raise Error("proofreading", "Düzeltme listesi gerekli / expected a list of corrections")
    corrections = {}
    for index, entry in enumerate(data):
        location = f"proofreading[{index}]"
        keys = {"page", "block", "before", "after"}
        if (
            not isinstance(entry, dict)
            or not keys <= entry.keys() <= keys | {"resolved_questions", "review"}
            or any(not isinstance(entry[key], str) for key in keys)
            or any(not entry[key].strip() for key in keys - {"after"})
        ):
            raise Error(location, "Geçersiz düzeltme / invalid correction")
        questions = entry.get("resolved_questions", [])
        if not isinstance(questions, list) or any(
            not isinstance(question, str) or not question for question in questions
        ):
            raise Error(location, "Geçersiz soru kimliği / invalid question ID")
        if "review" in entry:
            review = entry["review"]
            if (
                not isinstance(review, dict)
                or review.keys() != {"before", "after"}
                or any(
                    not isinstance(quotes, list)
                    or any(
                        not isinstance(quote, str)
                        or not quote.startswith("> ")
                        or not quote[2:].strip()
                        or LINE_BREAK.search(quote)
                        for quote in quotes
                    )
                    for quotes in review.values()
                )
            ):
                raise Error(location, "Geçersiz inceleme değişikliği / invalid review correction")
        target = entry["page"], entry["block"]
        if target in corrections:
            raise Error(location, "Yinelenen hedef / duplicate target")
        corrections[target] = entry
    return corrections


def render(course_root, course, ui_lang=None, *, proofreading=None):
    """Render a course while the caller holds the course writer lock."""
    root = Path(course_root)
    lang = ui_lang or course.get("ui_lang", "en")
    # Take the digest before rendering, so _publish can detect an edit made meanwhile.
    notes = safe(root, "output/notes.md")
    original = _notes_digest(notes)

    saved_proofreading = safe(root, "output/.ordo/proofreading.json")
    corrections = _load_proofreading(saved_proofreading) if saved_proofreading.is_file() else {}
    requested = {}
    if proofreading is not None:
        requested = _load_proofreading(proofreading)
        corrections.update(requested)
    renderer = _MarkdownRenderer(root, course, lang, corrections)
    data = renderer.document()
    summary = renderer.summary
    unapplied = corrections.keys() - renderer.applied_proofreading
    rejected = unapplied & requested.keys()
    if rejected:
        identifiers = ", ".join(f"{page}/{block}" for page, block in sorted(rejected))
        raise Error(
            "proofreading", f"Düzeltme tabanı değişti / correction base changed: {identifiers}"
        )
    for page, block in sorted(unapplied):
        summary["warnings"].append(
            f"Düzeltme tabanı değişti / correction base changed: {page}/{block}"
        )
    if proofreading is not None:
        write_json(saved_proofreading, list(corrections.values()))
    summary["notes_path"] = _publish(root, original, data, lang, summary["warnings"])

    # --ui-lang on render also becomes the course's default label language.
    if ui_lang is not None and ui_lang != course.get("ui_lang", "en"):
        write_json(safe(root, "course.json"), {**course, "ui_lang": ui_lang})
    return summary
