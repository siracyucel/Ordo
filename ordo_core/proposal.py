"""Validate the proposal formats that role agents submit.

Validation is strict: an unknown field, a missing field, or an inconsistent reference is rejected
with the JSON path of the problem, so the agent can correct its file and submit it again.
"""

import json
import re
from copy import deepcopy
from hashlib import sha256

from .common import Error
from .sources import frame_box

READING = "ordo.proposal.reading/0.1"
ROTATION = "ordo.proposal.rotation/0.1"
REVISION = "ordo.proposal.revision/0.1"
REVIEW = "ordo.proposal.review/0.1"
# Statuses of a mark that has no transcription.
FAILED = {"illegible", "unrepresentable"}
# Fixed children are listed in reading order. Lists and grids have their own traversal.
MATH_FIELDS = {
    "row": (),
    "sym": (),
    "text": (),
    "cases": (),
    "matrix": (),
    "determinant": (),
    "group": (),
    "vector": ("body",),
    "hat": ("body",),
    "underbrace": ("body", "label"),
    "overbrace": ("body", "label"),
    "sup": ("base", "exp"),
    "sub": ("base", "idx"),
    "frac": ("num", "den"),
    "sqrt": ("rad",),
}
BLOCK_TYPES = {"paragraph", "heading", "equation", "list_item", "figure", "table"}
# Fields that only Ordo sets; normalize_proposal removes them from agent input.
CODE_FIELDS = {"id", "page_id", "reading_id", "readings", "next_node", "ref_map"}
# Temporary references in a proposal, such as L1 or B2.
REF = re.compile(r"[A-Z][0-9]+")
# Permanent math node IDs, such as n3.
NODE_ID = re.compile(r"n[0-9]+")


def at(path, key):
    """Join a JSON path and a key, for example "blocks[0]" and "ref" into "blocks[0].ref"."""
    return f"{path}.{key}" if path else key


def contains(outer, inner):
    """Return whether box inner lies entirely within box outer; boxes are [x, y, w, h]."""
    x, y, width, height = outer
    ix, iy, iwidth, iheight = inner
    return x <= ix and y <= iy and ix + iwidth <= x + width and iy + iheight <= y + height


def _math_content(value):
    """Return a math tree without position fields, to compare alternatives by content."""
    if isinstance(value, list):
        return [_math_content(item) for item in value]
    if isinstance(value, dict):
        return {key: _math_content(item) for key, item in value.items() if key not in {"box", "in"}}
    return value


def normalize_proposal(proposal, lang):
    """Remove fields that only Ordo may set, such as permanent IDs.

    base.page_id and base.readings are kept, because reviews and rereads must cite them.

    Returns:
        The cleaned copy of the proposal and a warning for each removed field.
    """
    proposal = deepcopy(proposal)
    warnings = []

    def visit(value, path):
        if isinstance(value, list):
            for i, child in enumerate(value):
                visit(child, f"{path}[{i}]")
        if isinstance(value, dict):
            for key in list(value):
                field = at(path, key)
                base_field = path == "base" and key in {"page_id", "readings"}
                if not base_field and (key in CODE_FIELDS or NODE_ID.fullmatch(key)):
                    message = (
                        "A permanent ID field was ignored."
                        if lang == "en"
                        else "Kalıcı kimlik alanı yok sayıldı."
                    )
                    warnings.append({"path": field, "message": message})
                    del value[key]
                else:
                    visit(value[key], field)

    visit(proposal, "")
    return proposal, warnings


def block_math_nodes(block):
    """Yield every math node of a block with its stable path, in reading order."""

    def nodes(node, path):
        """Visit addressable children in source order, independent of JSON key order."""
        yield node, path
        for index, item in enumerate(node.get("row", [])):
            yield from nodes(item, f"{path}/row/{index}")
        for index, branch in enumerate(node.get("cases", [])):
            for name in ("value", "condition"):
                if name in branch:
                    yield from nodes(branch[name], f"{path}/cases/{index}/{name}")

        for index, line in enumerate(node.get("group", {}).get("lines", [])):
            yield from nodes(line, f"{path}/group/lines/{index}")

        if "matrix" in node or "determinant" in node:
            grid = "matrix" if "matrix" in node else "determinant"
            for i, row in enumerate(node[grid]["rows"]):
                for j, cell in enumerate(row):
                    yield from nodes(cell, f"{path}/{grid}/rows/{i}/{j}")

        for field in MATH_FIELDS:
            if field in node:
                for name in (*MATH_FIELDS[field], *(("deg",) if field == "sqrt" else ())):
                    if name in node[field]:
                        yield from nodes(node[field][name], f"{path}/{field}/{name}")

    def parts(items, path):
        """Visit inline math in a block or cell."""
        for index, part in enumerate(items):
            if part["t"] == "math":
                yield from nodes(part["math"], f"{path}/{index}/math")

    if "math" in block:
        yield from nodes(block["math"], "/math")
    yield from parts(block.get("parts", []), "/parts")
    for row_index, row in enumerate(block.get("rows", [])):
        for cell_index, cell in enumerate(row["cells"]):
            yield from parts(cell["parts"], f"/rows/{row_index}/cells/{cell_index}/parts")


class Validator:
    """Check one proposal against its task, working image, and current page record.

    Each method raises Error at the first problem it finds. References defined so far are kept in
    refs, lines, line_view_boxes, and blocks, so that later fields can be checked against them.
    """

    def __init__(self, task, view, page, lang, *, accepted=False):
        self.accepted = accepted
        self.task = task
        self.view = view
        self.page = page or {}
        self.lang = lang
        self.refs = set()
        self.lines = {}
        self.line_view_boxes = {}
        self.blocks = {}

    def fail(self, path, tr, en):
        """Raise Error for path with the message in the course language."""
        raise Error(path, en if self.lang == "en" else tr)

    def object(self, value, path, allowed, required=()):
        """Require a dict whose keys are all allowed and include every required key."""
        if not isinstance(value, dict):
            self.fail(path, "nesne olmalı", "must be an object")
        for key in required:
            if key not in value:
                self.fail(at(path, key), "zorunlu", "required")
        for key in value:
            if key not in allowed:
                if path == "" and self.task["role"] == "academic_review":
                    self.fail(
                        key,
                        "academic_review rolü yalnızca not ekleyebilir",
                        "the academic_review role can only add notes",
                    )
                self.fail(at(path, key), "bu alan kullanılamaz", "this field is not allowed")

    def array(self, value, path, nonempty=False):
        """Require a list, nonempty if requested, and return it."""
        if not isinstance(value, list):
            self.fail(path, "dizi olmalı", "must be an array")
        if nonempty and not value:
            self.fail(path, "boş olmamalı", "must not be empty")
        return value

    def string(self, value, path, nonempty=True):
        """Require text that encodes as UTF-8, nonempty unless nonempty is False."""
        if not isinstance(value, str) or (nonempty and not value.strip()):
            self.fail(
                path,
                "boş olmayan metin olmalı" if nonempty else "metin olmalı",
                "must be nonempty text" if nonempty else "must be text",
            )
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            self.fail(path, "geçerli Unicode metni olmalı", "must be valid Unicode text")
        return value

    def int(self, value, path, minimum):
        """Require an integer of at least minimum, rejecting booleans, and return it."""
        if type(value) is not int or value < minimum:
            self.fail(
                path,
                f"en az {minimum} olan bir tam sayı olmalı",
                f"must be an integer of at least {minimum}",
            )
        return value

    def flag(self, value, path):
        """Require true or false."""
        if type(value) is not bool:
            self.fail(path, "true veya false olmalı", "must be true or false")

    def choice(self, value, path, choices):
        """Require one of the given strings and return it."""
        if not isinstance(value, str) or value not in choices:
            options = ", ".join(sorted(choices))
            self.fail(
                path,
                f"beklenen değerlerden biri olmalı ({options})",
                f"must be one of the accepted values ({options})",
            )
        return value

    def ref(self, value, path):
        """Register a new temporary reference, rejecting bad formats and duplicates."""
        if not isinstance(value, str) or not REF.fullmatch(value):
            self.fail(
                path,
                "referans ^[A-Z][0-9]+$ biçiminde olmalı",
                "the reference must match ^[A-Z][0-9]+$",
            )
        if value in self.refs:
            self.fail(path, f"{value} iki kez tanımlanmış", f"{value} is defined twice")
        self.refs.add(value)
        return value

    def lookup(self, value, path, values):
        """Return the object that a defined reference points to."""
        if not isinstance(value, str) or value not in values:
            self.fail(path, f"{value} tanımlı değil", f"{value} is not defined")
        return values[value]

    def box(self, value, path):
        """Check a box in working-image pixels and return it in frame pixels."""
        return frame_box(value, self.view, path=path, lang=self.lang)

    def line(self, line, path):
        """Check a physical line record and register its reference and boxes."""
        self.object(line, path, {"ref", "box", "hint"}, ("ref", "box", "hint"))
        ref = self.ref(line["ref"], f"{path}.ref")
        self.lines[ref] = self.box(line["box"], f"{path}.box")
        self.line_view_boxes[ref] = line["box"]
        hint = line["hint"]
        self.object(hint, f"{path}.hint", {"where", "near", "target"}, ("where", "near", "target"))
        self.string(hint["where"], f"{path}.hint.where")
        self.string(hint["target"], f"{path}.hint.target")
        near = self.array(hint["near"], f"{path}.hint.near")
        if len(near) != 2:
            self.fail(
                f"{path}.hint.near",
                "sol ve sağ komşu için iki değer gerekli",
                "two entries are required for the left and right neighbors",
            )
        for index, text in enumerate(near):
            if text is not None:
                self.string(text, f"{path}.hint.near[{index}]")

    def line_refs(self, refs, path):
        """Check a nonempty list of distinct, defined line references."""
        seen = set()
        for index, ref in enumerate(self.array(refs, path, nonempty=True)):
            element = f"{path}[{index}]"
            self.lookup(ref, element, self.lines)
            if ref in seen:
                self.fail(element, f"{ref} yinelenmiş", f"{ref} is repeated")
            seen.add(ref)
        return refs

    def position(self, value, path, refs, *, needs_line=False, line_position=None):
        """Check the optional struck, in, and box fields of a part or math node.

        A box must lie within the line named by in.
        """
        if "struck" in value:
            self.flag(value["struck"], f"{path}.struck")
        if "in" in value:
            if not isinstance(value["in"], str) or value["in"] not in refs:
                self.fail(
                    f"{path}.in",
                    f"{value['in']} bu bloğun satırlarında yok",
                    f"{value['in']} is not in the block's lines",
                )
            if line_position is not None and value["in"] != line_position:
                self.fail(
                    f"{path}.in",
                    "in ve line aynı satırı göstermeli",
                    "in and line must point to the same line",
                )
        elif needs_line or "box" in value:
            self.fail(f"{path}.in", "zorunlu", "required")
        if "box" in value:
            box = self.box(value["box"], f"{path}.box")
            if not self.box_contains_line(value["in"], box, value["box"]):
                self.fail(
                    f"{path}.box",
                    "kutu ait olduğu satırın dışına taşıyor",
                    "the box extends beyond its line",
                )

    def box_contains_line(self, ref, frame_box, view_box, *, line_is_outer=True):
        """Compare a box with the box of a line.

        Lines defined in this proposal are compared in working-image pixels; lines from the page
        record have only frame boxes. With line_is_outer, the box must lie within the line;
        otherwise the line must lie within the box, as table rows require.
        """
        if ref in self.line_view_boxes:
            line_box, subject = self.line_view_boxes[ref], view_box
        else:
            line_box, subject = self.lines[ref], frame_box
        return contains(line_box, subject) if line_is_outer else contains(subject, line_box)

    def status_fields(self, value, path, choices):
        """Check an optional status and return the fields it allows: status, raw, alt."""
        if "status" not in value:
            return set()
        status = self.choice(value["status"], f"{path}.status", choices)
        fields = {"status"}
        if status == "unrepresentable":
            if "raw" not in value:
                self.fail(f"{path}.raw", "zorunlu", "required")
            self.string(value["raw"], f"{path}.raw")
            fields.add("raw")
        if status == "uncertain":
            if "alt" not in value:
                self.fail(f"{path}.alt", "zorunlu", "required")
            fields.add("alt")
        return fields

    def alternatives(self, value, path, object_name, english_name):
        """Require at least two alternatives for an uncertain value."""
        alt = self.array(value, path)
        if len(alt) < 2:
            self.fail(
                path,
                f"belirsiz {object_name} en az iki farklı seçenek gerekir",
                f"an uncertain {english_name} needs at least two distinct alternatives",
            )
        return alt

    def math(self, node, path, refs, *, alternative=False):
        """Check a math node and its children recursively.

        Alternatives of an uncertain node cannot define references.
        """
        self.object(
            node, path, {*MATH_FIELDS, "ref", "in", "box", "struck", "status", "alt", "raw"}
        )
        # Work out which fields this node may have, then check it again with that set.
        fields = {"in", "box", "struck"}
        if not alternative:
            fields.add("ref")
        status_fields = self.status_fields(node, path, FAILED | {"uncertain"})
        fields |= status_fields
        status = node.get("status")
        content = [name for name in MATH_FIELDS if name in node]
        if not status:
            if len(content) != 1:
                self.fail(
                    path,
                    "tam bir matematik düğümü türü gerekli",
                    "exactly one math node type is required",
                )
            fields.add(content[0])
        self.object(node, path, fields)
        if "ref" in node:
            self.ref(node["ref"], f"{path}.ref")
        self.position(node, path, refs, needs_line=status in FAILED)

        if status in FAILED:
            return
        if status == "uncertain":
            alt_path = f"{path}.alt"
            alt = self.alternatives(node["alt"], alt_path, "düğümde", "node")
            for index, item in enumerate(alt):
                self.math(item, f"{alt_path}[{index}]", refs, alternative=True)
            if len({json.dumps(_math_content(item), sort_keys=True) for item in alt}) < 2:
                self.fail(
                    alt_path,
                    "belirsiz düğümde en az iki farklı seçenek gerekir",
                    "an uncertain node needs at least two distinct alternatives",
                )
            return

        # Check the content of a certain node.
        field = content[0]
        value = node[field]
        field_path = f"{path}.{field}"
        if field in {"sym", "text"}:
            self.string(value, field_path)
            if not self.accepted and field == "sym" and value == r"\quad":
                self.fail(
                    field_path,
                    "Denklem numarası için label kullanın veya boşluğu kaldırın",
                    "Use equation label for a printed number or omit spacing",
                )
        elif field == "cases":
            for index, branch in enumerate(self.array(value, field_path, nonempty=True)):
                branch_path = f"{field_path}[{index}]"
                self.object(branch, branch_path, {"value", "condition"}, ("value",))
                for name, child in branch.items():
                    self.math(child, f"{branch_path}.{name}", refs, alternative=alternative)
        elif field in {"matrix", "determinant"}:
            keys = ("rows", "delimiter") if field == "matrix" else ("rows",)
            self.object(value, field_path, keys, keys)
            if field == "matrix":
                self.choice(
                    value["delimiter"],
                    f"{field_path}.delimiter",
                    {"round", "square", "none", "curly"},
                )

            rows_path = f"{field_path}.rows"
            rows = self.array(value["rows"], rows_path, nonempty=True)
            width = len(rows) if field == "determinant" else None
            for i, row in enumerate(rows):
                row_path = f"{rows_path}[{i}]"
                self.array(row, row_path, nonempty=True)
                if width is None:
                    width = len(row)
                if len(row) != width:
                    self.fail(row_path, f"{width} hücre gerekli", f"expected {width} cells")
                for j, cell in enumerate(row):
                    self.math(cell, f"{row_path}[{j}]", refs, alternative=alternative)
        elif field == "group":
            self.object(value, field_path, {"side", "lines"}, ("side", "lines"))
            self.choice(value["side"], f"{field_path}.side", {"left", "right"})
            lines = self.array(value["lines"], f"{field_path}.lines", nonempty=True)
            for i, line in enumerate(lines):
                self.math(line, f"{field_path}.lines[{i}]", refs, alternative=alternative)
        elif field == "row":
            for index, child in enumerate(self.array(value, field_path, nonempty=True)):
                self.math(child, f"{field_path}[{index}]", refs, alternative=alternative)
        else:
            required = MATH_FIELDS[field]
            self.object(
                value, field_path, set(required) | ({"deg"} if field == "sqrt" else set()), required
            )
            for name, child in value.items():
                self.math(child, f"{field_path}.{name}", refs, alternative=alternative)

    def parts(self, parts, path, refs, *, allow_empty=False):
        """Check the inline text and math parts of a block or table cell."""
        current_line = 0
        for index, part in enumerate(self.array(parts, path, nonempty=not allow_empty)):
            part_path = f"{path}[{index}]"
            common = {"t", "line"}
            self.object(
                part,
                part_path,
                common | {"v", "math", "in", "box", "struck", "status", "alt", "raw"},
                ("t",),
            )
            kind = self.choice(part["t"], f"{part_path}.t", {"text", "math"})

            # line marks where a later physical line starts; markers must move forward.
            if "line" in part:
                line = part["line"]
                if not isinstance(line, str) or line not in refs:
                    self.fail(
                        f"{part_path}.line",
                        f"{line} bu bloğun satırlarında yok",
                        f"{line} is not in the block's lines",
                    )
                if index and refs.index(line) <= current_line:
                    self.fail(
                        f"{part_path}.line",
                        "satır işaretleri blok satır sırasıyla ilerlemeli",
                        "line markers must follow the block's line order",
                    )
                current_line = refs.index(line)

            if kind == "math":
                self.object(part, part_path, common | {"math"}, ("math",))
                self.math(part["math"], f"{part_path}.math", refs)
                continue

            # A text part has either a value (v) or a status.
            status_fields = self.status_fields(part, part_path, FAILED | {"uncertain"})
            fields = common | {"in", "box", "struck"} | status_fields
            if not status_fields:
                self.object(part, part_path, fields | {"v"}, ("v",))
                self.string(part["v"], f"{part_path}.v", nonempty=False)
            else:
                self.object(part, part_path, fields)
            self.position(
                part,
                part_path,
                refs,
                needs_line=bool(status_fields),
                line_position=part.get("line"),
            )

            if part.get("status") == "uncertain":
                alt_path = f"{part_path}.alt"
                alt = self.alternatives(part["alt"], alt_path, "metinde", "text part")
                for alt_index, text in enumerate(alt):
                    self.string(text, f"{alt_path}[{alt_index}]")
                if len(set(alt)) < 2:
                    self.fail(
                        alt_path,
                        "belirsiz metinde en az iki farklı seçenek gerekir",
                        "an uncertain text part needs at least two distinct alternatives",
                    )

    def table(self, block, path, refs, box):
        """Check the rows, cells, spans, and line coverage of a table block."""
        rows = self.array(block["rows"], f"{path}.rows", nonempty=True)
        columns = self.int(block["columns"], f"{path}.columns", 1)
        header = self.int(block["header_rows"], f"{path}.header_rows", 0)
        if header > len(rows):
            self.fail(
                f"{path}.header_rows",
                "başlık satırı sayısı tablonun satır sayısını aşıyor",
                "the header row count exceeds the table's row count",
            )

        # Every row lies within the table box, and the rows together use the block's lines
        # in order.
        row_refs = []
        for index, row in enumerate(rows):
            row_path = f"{path}.rows[{index}]"
            self.object(row, row_path, {"lines", "cells"}, ("lines", "cells"))
            for ref in self.line_refs(row["lines"], f"{row_path}.lines"):
                if not self.box_contains_line(ref, box, block["box"], line_is_outer=False):
                    self.fail(
                        f"{row_path}.lines",
                        f"{ref} kutusu tablonun dışına taşıyor",
                        f"the box for {ref} extends beyond the table",
                    )
            row_refs.extend(row["lines"])
        if row_refs != refs:
            self.fail(
                f"{path}.rows",
                "tablo satırlarının birleşimi blok satırlarıyla eşleşmeli",
                "the concatenated table row lines must match the block's lines",
            )

        # Each grid position must be covered by exactly one cell. coverage holds the
        # (first column, last column) intervals already used in each row.
        coverage = [[] for _ in rows]
        for row_index, row in enumerate(rows):
            cells_path = f"{path}.rows[{row_index}].cells"
            last_col = 0
            for index, cell in enumerate(self.array(row["cells"], cells_path)):
                cell_path = f"{cells_path}[{index}]"
                self.object(
                    cell, cell_path, {"col", "colspan", "rowspan", "parts"}, ("col", "parts")
                )
                col = self.int(cell["col"], f"{cell_path}.col", 1)
                colspan = self.int(cell.get("colspan", 1), f"{cell_path}.colspan", 1)
                rowspan = self.int(cell.get("rowspan", 1), f"{cell_path}.rowspan", 1)
                if col <= last_col:
                    self.fail(
                        f"{cell_path}.col",
                        "hücre sütunları artan sırada olmalı",
                        "cell columns must be in strictly increasing order",
                    )
                last_col = col

                end_col = col + colspan - 1
                end_row = row_index + rowspan
                if end_col > columns or end_row > len(rows):
                    field = "colspan" if end_col > columns and "colspan" in cell else "col"
                    if end_col <= columns:
                        field = "rowspan"
                    self.fail(
                        f"{cell_path}.{field}",
                        "hücre tablo sınırını aşıyor",
                        "the cell exceeds the table bounds",
                    )
                # A cell that spans rows can use the lines of all of them.
                cell_refs = []
                for covered in range(row_index, end_row):
                    if any(start <= end_col and col <= end for start, end in coverage[covered]):
                        self.fail(
                            f"{cell_path}.col",
                            "hücre başka bir hücreyle örtüşüyor",
                            "the cell overlaps another cell",
                        )
                    coverage[covered].append((col, end_col))
                    cell_refs.extend(rows[covered]["lines"])
                self.parts(cell["parts"], f"{cell_path}.parts", cell_refs, allow_empty=True)

        for index, intervals in enumerate(coverage):
            if sum(end - start + 1 for start, end in intervals) != columns:
                self.fail(
                    f"{path}.rows[{index}].cells",
                    "tabloda tanımlanmamış hücre konumu var",
                    "the table contains an uncovered cell position",
                )

    def block(self, block, path, *, replacement=None):
        """Check one block.

        In a revision, replacement is the permanent ID of the block being replaced, and the block
        has no ref of its own.
        """
        common = {"type", "lines", "placement", "struck", "box"}
        contents = {
            "paragraph": ("parts",),
            "heading": ("parts", "level"),
            "equation": ("math",),
            "list_item": ("parts", "level", "marker"),
            "figure": ("box", "caption"),
            "table": ("box", "columns", "header_rows", "rows"),
        }
        required = ["type", "lines"]
        if replacement is None:
            common.add("ref")
            required.append("ref")

        # First accept any block field, then the fields of this type. A block with a
        # failed status has no content but keeps its list level and marker.
        union = {key for fields in contents.values() for key in fields}
        self.object(block, path, common | union | {"status", "raw", "label"}, required)
        kind = self.choice(block["type"], f"{path}.type", BLOCK_TYPES)
        status_fields = self.status_fields(block, path, FAILED)
        if status_fields:
            structural = set(contents[kind]) & {"level", "marker"}
            self.object(block, path, common | status_fields | structural)
        else:
            if kind == "equation":
                common.add("label")
                if "label" in block:
                    label = self.string(block["label"], f"{path}.label")
                    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*[A-Za-z]?", label):
                        self.fail(
                            f"{path}.label",
                            "Parantezsiz 3, 4a veya 2.1 gibi bir etiket gerekli",
                            "Use a label like 3, 4a or 2.1 without parentheses",
                        )

            self.object(block, path, common | set(contents[kind]), contents[kind])

        ref = replacement if replacement is not None else self.ref(block["ref"], f"{path}.ref")
        refs = self.line_refs(block["lines"], f"{path}.lines")
        self.blocks[ref] = block

        if "placement" in block:
            self.choice(block["placement"], f"{path}.placement", {"margin"})
        if "struck" in block:
            self.flag(block["struck"], f"{path}.struck")
        box = self.box(block["box"], f"{path}.box") if "box" in block else None
        if "level" in block:
            self.int(block["level"], f"{path}.level", 1)
        for key in ("marker", "caption"):
            if key in block:
                self.string(block[key], f"{path}.{key}")
        if "math" in block:
            self.math(block["math"], f"{path}.math", refs)
        if "parts" in block:
            self.parts(block["parts"], f"{path}.parts", refs)
        if "rows" in block:
            self.table(block, path, refs, box)

    def target(self, target, path, *, review=False):
        """Check a reference to a block and optionally a line, math node, or quote."""
        self.object(
            target, path, {"block", "line", "node", "quote"} if review else {"block", "line"}
        )
        if review or "line" in target:
            if "block" not in target:
                self.fail(f"{path}.block", "zorunlu", "required")
        if "block" not in target:
            return

        ref = target["block"]
        block = self.lookup(ref, f"{path}.block", self.blocks)
        if "line" in target:
            line = target["line"]
            if not isinstance(line, str) or line not in block["lines"]:
                self.fail(
                    f"{path}.line",
                    f"{line} {ref}'in satırlarında yok",
                    f"{line} is not in the lines of {ref}",
                )
        if "node" in target:
            node = self.string(target["node"], f"{path}.node")
            if not any(current.get("id") == node for current, _ in block_math_nodes(block)):
                self.fail(
                    f"{path}.node", f"{ref} içinde {node} yok", f"{ref} does not contain {node}"
                )
        if "quote" in target:
            self.string(target["quote"], f"{path}.quote")

    def questions(self, proposal):
        """Check the optional questions list."""
        for index, question in enumerate(self.array(proposal.get("questions", []), "questions")):
            path = f"questions[{index}]"
            self.object(question, path, {"ref", "target", "text"}, ("ref", "text"))
            self.ref(question["ref"], f"{path}.ref")
            if "target" in question:
                self.target(question["target"], f"{path}.target")
            self.string(question["text"], f"{path}.text")

    def reading(self, proposal):
        """Check a first reading (ordo.proposal.reading/0.1)."""
        self.object(
            proposal,
            "",
            {"schema", "view", "blank", "lines", "blocks", "questions", "seen"},
            ("schema", "view", "lines", "blocks"),
        )
        blank = proposal.get("blank", False)
        self.flag(blank, "blank")
        lines = self.array(proposal["lines"], "lines")
        blocks = self.array(proposal["blocks"], "blocks")
        if blank and (lines or blocks):
            self.fail(
                "blank",
                "boş sayfa satır veya blok içeremez",
                "a blank page cannot contain lines or blocks",
            )
        if not blank and not (lines and blocks):
            self.fail(
                "blocks",
                'boş sayfa için "blank": true gerekir',
                'a blank page requires "blank": true',
            )

        for index, line in enumerate(lines):
            self.line(line, f"lines[{index}]")
        for index, block in enumerate(blocks):
            self.block(block, f"blocks[{index}]")
        self.questions(proposal)

    def base(self, base):
        """Require the proposal to cite the current page record, as the task does."""
        self.object(base, "base", {"page_id", "readings"}, ("page_id", "readings"))
        current = {"page_id": self.page.get("page_id"), "readings": self.page.get("readings", [])}
        if base != current or base != self.task.get("base", current):
            self.fail(
                "base",
                "öneri sayfanın güncel hâline dayanmıyor; kaydı yeniden oku",
                "the proposal is based on an earlier page record; read the current record again",
            )

    def review(self, proposal):
        """Check an academic review (ordo.proposal.review/0.1)."""
        self.object(
            proposal,
            "",
            {"schema", "base", "notes", "transcription_doubts", "view", "seen", "image_code"},
            ("schema", "base", "notes", "transcription_doubts"),
        )
        self.base(proposal["base"])

        # Only reviews accepted before the visual check may lack a declared view.
        expected = self.view.get("code_sha256")
        if expected or not self.accepted:
            seen = self.array(proposal.get("seen"), "seen", nonempty=True)
            if self.task["view"] not in seen:
                self.fail("seen", "Görev görüntüsünü ekleyin", "Include the task view path")
        if expected:
            code = proposal.get("image_code")
            if (
                not isinstance(code, str)
                or not re.fullmatch("[0-9]{6}", code)
                or sha256(code.encode()).hexdigest() != expected
            ):
                self.fail(
                    "image_code",
                    "Görüntünün altındaki ORDO kodunu altı haneli metin olarak girin",
                    "Read the six-digit ORDO code below the task image and submit it as a string",
                )

        # Notes target committed blocks. A note may replace (supersede) a stale note.
        self.blocks = {block["id"]: block for block in self.page.get("blocks", [])}
        stale = {
            note["id"]: note for note in self.page.get("notes", []) if note.get("status") == "stale"
        }
        for index, note in enumerate(self.array(proposal["notes"], "notes")):
            path = f"notes[{index}]"
            self.object(
                note,
                path,
                {"ref", "kind", "target", "text", "supersedes"},
                ("ref", "kind", "target", "text"),
            )
            self.ref(note["ref"], f"{path}.ref")
            self.choice(note["kind"], f"{path}.kind", {"source_error", "suggestion"})
            self.target(note["target"], f"{path}.target", review=True)
            self.string(note["text"], f"{path}.text")
            if "supersedes" in note:
                self.lookup(note["supersedes"], f"{path}.supersedes", stale)
                del stale[note["supersedes"]]

        doubts = self.array(proposal["transcription_doubts"], "transcription_doubts")
        for index, doubt in enumerate(doubts):
            path = f"transcription_doubts[{index}]"
            self.object(doubt, path, {"target", "reason"}, ("target", "reason"))
            self.target(doubt["target"], f"{path}.target", review=True)
            self.string(doubt["reason"], f"{path}.reason")

    def revision(self, proposal):
        """Check a targeted reread (ordo.proposal.revision/0.1)."""
        self.object(
            proposal,
            "",
            {"schema", "base", "view", "lines", "revisions", "questions", "seen"},
            ("schema", "base", "view", "revisions"),
        )
        self.base(proposal["base"])

        # A reread can change only the blocks named by open doubts and their lines. Lines
        # from the page record are known by their frame boxes.
        doubts = {
            doubt["id"]: doubt
            for doubt in self.page.get("open_doubts", [])
            if doubt["status"] == "open"
        }
        scoped = {doubt["target"]["block"] for doubt in doubts.values()}
        self.blocks = {
            block["id"]: block for block in self.page.get("blocks", []) if block["id"] in scoped
        }
        line_ids = {ref for block in self.blocks.values() for ref in block["lines"]}
        self.lines = {
            line["id"]: line["seen"][0]["box"]
            for line in self.page.get("lines", [])
            if line["id"] in line_ids
        }
        for index, line in enumerate(self.array(proposal.get("lines", []), "lines")):
            self.line(line, f"lines[{index}]")

        # Each open doubt gets at most one answer: confirm, or replace its block.
        addressed = set()
        replacements = {}
        for index, change in enumerate(
            self.array(proposal["revisions"], "revisions", nonempty=True)
        ):
            path = f"revisions[{index}]"
            common = {"doubt", "action", "reason"}
            self.object(change, path, common | {"target_block", "block"}, tuple(sorted(common)))
            doubt = self.lookup(change["doubt"], f"{path}.doubt", doubts)
            if change["doubt"] in addressed:
                self.fail(
                    f"{path}.doubt", "şüphe zaten ele alınmış", "the doubt is already addressed"
                )
            addressed.add(change["doubt"])
            action = self.choice(change["action"], f"{path}.action", {"confirm", "replace_block"})
            self.string(change["reason"], f"{path}.reason")
            if action == "confirm":
                self.object(change, path, common)
                continue
            self.object(change, path, common | {"target_block", "block"}, ("target_block", "block"))
            target = change["target_block"]
            if target != doubt["target"]["block"]:
                self.fail(
                    f"{path}.target_block",
                    f"{target} açık şüphelerde (open_doubts) yer almıyor",
                    f"{target} is not targeted by this open doubt",
                )
            if target in replacements:
                if replacements[target] != change["block"]:
                    self.fail(
                        f"{path}.block",
                        "aynı blok için birbiriyle çelişen değişiklikler var",
                        "the revisions contain conflicting replacements for the same block",
                    )
                # Two doubts on the same block may repeat the same replacement.
                continue
            replacements[target] = change["block"]
            self.block(change["block"], f"{path}.block", replacement=target)

        self.questions(proposal)

    def validate(self, proposal):
        """Check a proposal against the schemas accepted for the task's role."""
        if not isinstance(proposal, dict):
            self.fail("proposal", "nesne olmalı", "must be an object")

        # Each role accepts its own schemas; a reader may also propose a rotation.
        if self.task["role"] == "academic_review":
            accepted = {REVIEW}
        elif self.task.get("reread"):
            accepted = {REVISION}
        else:
            accepted = {READING, ROTATION}
        schema = self.choice(proposal.get("schema"), "schema", accepted)
        if "view" in proposal and proposal["view"] != self.task["view"]:
            self.fail(
                "view", "görüntü bu göreve ait değil", "the view does not belong to this task"
            )

        if schema == ROTATION:
            self.object(
                proposal,
                "",
                {"schema", "view", "rot", "reason"},
                ("schema", "view", "rot", "reason"),
            )
            if type(proposal["rot"]) is not int or proposal["rot"] not in (90, 180, 270):
                self.fail("rot", "90, 180 veya 270 olmalı", "must be 90, 180, or 270")
            self.string(proposal["reason"], "reason")
        elif schema == READING:
            self.reading(proposal)
        elif schema == REVISION:
            self.revision(proposal)
        else:
            self.review(proposal)

        if "seen" in proposal:
            for index, path in enumerate(self.array(proposal["seen"], "seen")):
                self.string(path, f"seen[{index}]")
