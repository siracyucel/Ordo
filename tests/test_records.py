"""Cover rejection paths and page history under the Stage 1 proposal lifecycle."""

import json
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image, ImageDraw

from ordo_core.cli import execute, parser
from ordo_core.common import Error, read_json
from ordo_core.proposal import Validator, block_math_nodes
from ordo_core.records import _validate, commit, submit

FIXTURE = Path(__file__).with_name("fixtures") / "transcription.json"


def examples(key):
    """Return the example proposals stored under key in the shared fixture."""
    return json.loads(FIXTURE.read_text(encoding="utf-8"))[key]


class RecordsTest(unittest.TestCase):
    """Calls submit and commit directly on a course with one ingested page."""

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "input").mkdir()
        with Image.new("RGB", (2048, 3136), "white") as image:
            ImageDraw.Draw(image).rectangle((414, 440, 425, 455), fill="black")
            image.save(self.root / "input/source.png")
        self.page_id = self.command("ingest", "--label", "MAT201")["pages"][0]
        self.reader = self.prepare()
        self.run = self.reader["run_id"]

    def command(self, command, *arguments):
        """Run an Ordo command in-process and return its result."""
        return execute(parser().parse_args([command, "--course", str(self.root), *arguments]))

    def prepare(self, *arguments):
        """Prepare a task for the page and return the task file."""
        with patch("ordo_core.sources.secrets.randbelow", return_value=1234):
            result = self.command("prepare", "--pages", self.page_id, *arguments)
        return read_json(self.root / result["tasks"][0])

    def submit(self, task, proposal):
        """Submit a proposal for a task in the current run."""
        return submit(self.root, self.run, task["task_id"], self.page_id, task["role"], proposal)

    def page(self):
        """Return the committed page record."""
        return read_json(self.root / f"pages/{self.page_id}.json")

    def raw(self, n):
        """Return the path of reading file rN."""
        return self.root / f"pages/{self.page_id}.readings/r{n}.json"

    def reading(self):
        """Return the documented example reading, pointed at the reader task's view."""
        proposal = examples("reading")[0]
        proposal.update(view=self.reader["view"], seen=[self.reader["view"]])
        return proposal

    def structured_reading(self):
        """Return a labeled equation that exercises all structured math forms."""
        proposal = self.reading()
        math = {
            "row": [
                {
                    "cases": [
                        {"condition": {"text": "aksi halde", "in": "L1"}, "value": {"sym": "x"}},
                        {"value": {"sym": "0"}},
                    ]
                },
                {"matrix": {"delimiter": "square", "rows": [[{"sym": "a"}, {"sym": "b"}]]}},
                {"determinant": {"rows": [[{"sym": "d", "ref": "N1"}]]}},
                {
                    "group": {
                        "side": "right",
                        "lines": [
                            {"vector": {"body": {"row": [{"sym": "P"}, {"sym": "Q"}]}}},
                            {"hat": {"body": {"sym": "n"}}},
                        ],
                    }
                },
                {"underbrace": {"label": {"sym": "1"}, "body": {"sym": "x"}}},
                {"overbrace": {"body": {"sym": "y"}, "label": {"text": "toplam"}}},
            ]
        }
        proposal["blocks"] = [
            {"ref": "B1", "type": "equation", "lines": ["L1"], "math": math, "label": "4a"}
        ]
        proposal["questions"] = []
        return proposal

    def test_old_pending_spacing_can_still_be_committed(self):
        """Keep validation of previously accepted spacing independent of new submissions."""
        node = {"sym": r"\quad"}
        Validator(self.reader, {}, None, "en", accepted=True).math(node, "math", [])
        with self.assertRaisesRegex(Error, "label"):
            Validator(self.reader, {}, None, "en").math(node, "math", [])

    def test_structured_math_rejects_invalid_shapes_at_the_field(self):
        proposal = self.structured_reading()
        accepted = self.submit(self.reader, proposal)
        path = self.root / accepted["proposal"]
        original = path.read_bytes()
        edits = (
            (0, {"cases": []}, ".cases"),
            (0, {"cases": [{"condition": {"sym": "x"}}]}, ".cases[0].value"),
            (0, {"cases": [{"value": {"sym": "x"}, "condition": "else"}]}, ".cases[0].condition"),
            (0, {"cases": [{"value": {"sym": r"\quad"}}]}, ".cases[0].value.sym"),
            (
                0,
                {"cases": [{"value": {"sym": "x"}, "condition": {"text": " "}}]},
                ".cases[0].condition.text",
            ),
            (1, {"matrix": {"rows": [[{"sym": "x"}]]}}, ".matrix.delimiter"),
            (1, {"matrix": {"delimiter": r"\left", "rows": [[{"sym": "x"}]]}}, ".matrix.delimiter"),
            (1, {"matrix": {"delimiter": "none", "rows": [[{"sym": "x"}], []]}}, ".matrix.rows[1]"),
            (
                1,
                {
                    "matrix": {
                        "delimiter": "round",
                        "rows": [[{"sym": "x"}], [{"sym": "x"}, {"sym": "y"}]],
                    }
                },
                ".matrix.rows[1]",
            ),
            (2, {"determinant": {"rows": [[{"sym": "x"}, {"sym": "y"}]]}}, ".determinant.rows[0]"),
            (3, {"group": {"side": "both", "lines": [{"sym": "x"}]}}, ".group.side"),
            (3, {"group": {"side": "left", "lines": []}}, ".group.lines"),
            (
                3,
                {"group": {"side": "left", "lines": [{"vector": {}}]}},
                ".group.lines[0].vector.body",
            ),
            (
                3,
                {"group": {"side": "left", "lines": [{"hat": {"body": "x"}}]}},
                ".group.lines[0].hat.body",
            ),
            (4, {"underbrace": {"body": {"sym": "x"}}}, ".underbrace.label"),
            (5, {"overbrace": {"label": {"text": "toplam"}}}, ".overbrace.body"),
        )
        for index, node, suffix in edits:
            with self.subTest(node=node):
                invalid = deepcopy(proposal)
                invalid["blocks"][0]["math"]["row"][index] = node
                with self.assertRaises(Error) as error:
                    self.submit(self.reader, invalid)
                self.assertEqual(error.exception.path, f"blocks[0].math.row[{index}]{suffix}")
                self.assertEqual(path.read_bytes(), original)

        for label in (3, "(3)", "", r"3\text{x}", "3.", "3\n"):
            with self.subTest(label=label):
                invalid = deepcopy(proposal)
                invalid["blocks"][0]["label"] = label
                with self.assertRaises(Error) as error:
                    self.submit(self.reader, invalid)
                self.assertEqual(error.exception.path, "blocks[0].label")

        invalid = self.reading()
        invalid["blocks"][0]["label"] = "3"
        with self.assertRaises(Error) as error:
            self.submit(self.reader, invalid)
        self.assertEqual(error.exception.path, "blocks[0].label")

    def test_structured_math_preserves_node_order_and_review_targets_through_reread(self):
        reading = self.structured_reading()
        self.submit(self.reader, reading)
        commit(self.root, self.run)

        block = self.page()["blocks"][0]
        self.assertEqual(block["label"], "4a")
        nodes = {path: node for node, path in block_math_nodes(block)}
        targets = {
            "/math/row/0/cases/0/value": "n3",
            "/math/row/0/cases/0/condition": "n4",
            "/math/row/1/matrix/rows/0/1": "n8",
            "/math/row/2/determinant/rows/0/0": "n10",
            "/math/row/3/group/lines/0/vector/body/row/1": "n15",
            "/math/row/3/group/lines/1/hat/body": "n17",
            "/math/row/4/underbrace/label": "n20",
            "/math/row/5/overbrace/label": "n23",
        }
        self.assertEqual({p: nodes[p]["id"] for p in targets}, targets)
        self.assertEqual(nodes["/math/row/0/cases/0/condition"]["in"], "l01")
        self.assertEqual(read_json(self.raw(1))["ref_map"]["N1"], "b01/n10")

        review = self.prepare("--run", self.run, "--role", "academic_review")
        finding = {
            "schema": "ordo.proposal.review/0.1",
            "seen": [review["view"]],
            "image_code": "001234",
            "base": review["base"],
            "notes": [
                {
                    "ref": f"N{index}",
                    "kind": "suggestion",
                    "target": {"block": "b01", "node": node},
                    "text": "Check the stated expression.",
                }
                for index, node in enumerate(targets.values(), 1)
            ],
            "transcription_doubts": [
                {"target": {"block": "b01", "node": "n4"}, "reason": "Check the branch condition."}
            ],
        }
        invalid = deepcopy(finding)
        invalid["notes"][0]["target"]["node"] = "n100"
        with self.assertRaises(Error) as error:
            self.submit(review, invalid)
        self.assertEqual(error.exception.path, "notes[0].target.node")
        self.submit(review, finding)
        commit(self.root, self.run)
        self.assertEqual(
            {note["target"]["path"]: note["target"]["node"] for note in self.page()["notes"]},
            targets,
        )
        condition_path = "/math/row/0/cases/0/condition"
        quotes = {note["target"]["path"]: note["target"]["tex"] for note in self.page()["notes"]}
        self.assertEqual(quotes[condition_path], r"\text{aksi halde}")

        reread = self.prepare("--run", self.run, "--reread")
        replacement = deepcopy(reading["blocks"][0])
        replacement.pop("ref")
        replacement["lines"] = ["l01"]
        condition = replacement["math"]["row"][0]["cases"][0]["condition"]
        condition.update(text="diğer durumlarda", **{"in": "l01"})
        self.submit(
            reread,
            {
                "schema": "ordo.proposal.revision/0.1",
                "base": reread["base"],
                "view": reread["view"],
                "seen": [reread["view"]],
                "revisions": [
                    {
                        "doubt": reread["open_doubts"][0]["id"],
                        "action": "replace_block",
                        "reason": "The source reads diğer durumlarda.",
                        "target_block": "b01",
                        "block": replacement,
                    }
                ],
            },
        )
        commit(self.root, self.run)
        updated = self.page()
        self.assertTrue(all(note["status"] == "stale" for note in updated["notes"]))
        self.assertEqual(updated["blocks"][0]["math"]["id"], "n24")
        self.assertEqual(updated["open_doubts"][0]["status"], "closed")
        self.command("render")
        notes = (self.root / "output/notes.md").read_text(encoding="utf-8")
        self.assertIn(r"\text{diğer durumlarda}", notes)
        self.assertIn(r"$\text{aksi halde}$", notes)

    def test_invalid_replacements_keep_last_valid_proposal_and_numbered_positions(self):
        # An agent-supplied ID is dropped with a warning.
        proposal = self.reading()
        proposal["blocks"][0]["id"] = "not-an-agent-id"
        accepted = self.submit(self.reader, proposal)
        self.assertEqual(accepted["warnings"][0]["path"], "blocks[0].id")
        proposal_path = self.root / accepted["proposal"]
        first = proposal_path.read_bytes()

        # Each invalid change is rejected at its field and leaves the stored proposal as is.
        mutations = (
            ("blocks[0].lines[2]", lambda p: p["blocks"][0]["lines"].append("L3")),
            ("lines[1].ref", lambda p: p["lines"][1].update(ref="L1")),
            ("blocks[0].parts[3].line", lambda p: p["blocks"][0]["parts"][3].update(line="L3")),
            ("blocks[0].parts[3].line", lambda p: p["blocks"][0]["lines"].reverse()),
            ("lines[1].box", lambda p: p["lines"][1].update(box=[59, 215, 1600, 52])),
            ("lines[0].hint.near", lambda p: p["lines"][0]["hint"].pop("near")),
            ("seen[1]", lambda p: p["seen"].append("work/elsewhere/crops/unknown.png")),
        )
        for field, edit in mutations:
            with self.subTest(field=field):
                invalid = deepcopy(proposal)
                edit(invalid)
                with self.assertRaises(Error) as error:
                    self.submit(self.reader, invalid)
                self.assertEqual(error.exception.path, field)
                self.assertEqual(proposal_path.read_bytes(), first)

        # Commit maps references to permanent IDs and boxes to frame pixels.
        commit(self.root, self.run)
        page = self.page()
        raw = read_json(self.raw(1))
        self.assertEqual(raw["ref_map"], {"L1": "l01", "L2": "l02", "B1": "b01"})
        self.assertEqual(page["lines"][0]["seen"][0]["box"], [120, 330, 1800, 92])
        block = page["blocks"][0]
        self.assertEqual(block["next_node"], 23)
        exponent = block["parts"][3]["math"]["row"][5]["frac"]["num"]["sup"]["exp"]
        self.assertEqual(exponent["id"], "n21")
        self.assertEqual(exponent["box"]["box"], [410, 434, 28, 36])
        self.assertNotIn("id", raw["proposal"]["blocks"][0])

    def test_old_accepted_review_does_not_invent_image_evidence(self):
        self.submit(self.reader, self.reading())
        commit(self.root, self.run)
        manifest = read_json(self.root / f"work/{self.run}/manifest.json")
        page = self.page()
        base = {"page_id": self.page_id, "readings": page["readings"]}
        task = dict(self.reader, role="academic_review", base=base)
        proposal = examples("review")[0]
        proposal["base"] = base
        args = (self.root, manifest, task, page, proposal, "en")

        _, evidence = _validate(*args, accepted=True)
        self.assertEqual(evidence, [])
        with self.assertRaises(Error) as error:
            _validate(*args)
        self.assertEqual(error.exception.path, "seen")

    def test_review_requires_current_image_even_without_findings(self):
        self.submit(self.reader, self.reading())
        commit(self.root, self.run)
        review = self.prepare("--run", self.run, "--role", "academic_review")
        proposal = {
            "schema": "ordo.proposal.review/0.1",
            "base": review["base"],
            "notes": [],
            "transcription_doubts": [],
            "seen": [review["view"]],
            "image_code": "001234",
        }
        for field, values in (
            ("seen", [None, [], [self.reader["view"]]]),
            ("image_code", [None, 1234, "1234", "001235"]),
        ):
            for value in values:
                invalid = proposal.copy()
                if value is None:
                    del invalid[field]
                else:
                    invalid[field] = value
                with self.subTest(field=field, value=value), self.assertRaises(Error) as error:
                    self.submit(review, invalid)
                self.assertEqual(error.exception.path, field)

        with (
            Image.open(self.root / self.reader["view"]) as page,
            Image.open(self.root / review["view"]) as stamped,
        ):
            self.assertEqual(
                stamped.crop((0, 0, *page.size)).tobytes(), page.convert("RGB").tobytes()
            )

        self.submit(review, proposal)
        commit(self.root, self.run)
        self.assertEqual(self.page()["checks"]["academic_review"], "done")

    def test_review_reread_preserves_old_notes_and_caps_rounds(self):
        self.submit(self.reader, self.reading())
        commit(self.root, self.run)
        raw_one = self.raw(1).read_bytes()
        changes = examples("reread")

        # The review adds a note and a doubt, which opens a reread.
        review = self.prepare("--run", self.run, "--role", "academic_review")
        first = deepcopy(changes[0])
        first.update(base=review["base"], seen=[review["view"]], image_code="001234")
        self.submit(review, first)
        commit(self.root, self.run)
        self.assertEqual(self.page()["open_doubts"][0]["status"], "open")
        self.assertEqual(self.page()["notes"][0]["target"]["path"], "/parts/3/math/row/5")

        # A reread closed without a proposal does not use the round; the next one replaces
        # the block, continues its node numbering, and makes the old note stale.
        self.prepare("--run", self.run, "--reread")
        commit(self.root, self.run)
        reread = self.prepare("--run", self.run, "--reread")
        self.assertEqual(reread["base"]["readings"], ["r1", "r2"])
        revision = deepcopy(changes[1])
        revision.update(base=reread["base"], view=reread["view"], seen=[reread["view"]])
        self.submit(reread, revision)
        commit(self.root, self.run)
        after = self.page()
        self.assertEqual(after["open_doubts"][0]["status"], "closed")
        self.assertEqual(after["notes"][0]["status"], "stale")
        self.assertEqual(after["blocks"][0]["readings"], ["r1", "r3"])
        self.assertEqual(after["blocks"][0]["parts"][1]["math"]["id"], "n23")
        self.assertEqual(after["lines"][0]["readings"], ["r1"])
        self.assertEqual(read_json(self.raw(3))["header"]["kind"], "reread")

        # A second review supersedes the stale note. Its doubt becomes an open question,
        # because this run's reread is used. Reading r1 never changes.
        review = self.prepare("--run", self.run, "--role", "academic_review")
        refreshed = deepcopy(first)
        refreshed.update(base=review["base"], seen=[review["view"]])
        refreshed["notes"][0]["target"] = {"block": "b01"}
        refreshed["notes"][0]["supersedes"] = "nt1"
        refreshed["transcription_doubts"][0]["target"].pop("node")
        self.submit(review, refreshed)
        commit(self.root, self.run)
        after = self.page()
        self.assertEqual(after["checks"]["academic_review"], "done")
        self.assertEqual(after["notes"][0]["status"], "superseded")
        self.assertEqual(after["notes"][1]["supersedes"], "nt1")
        self.assertEqual(after["questions"][0]["by"], "academic_review")
        self.assertEqual(after["questions"][0]["readings"], ["r4"])
        self.assertEqual(after["questions"][0]["target"], {"block": "b01", "line": "l02"})
        self.assertEqual(self.raw(1).read_bytes(), raw_one)

    def test_interruption_preserves_orphan_and_recovers_missing_marker(self):
        self.submit(self.reader, self.reading())

        # An orphaned r1 left by an interruption is kept, and the reading becomes r2.
        self.raw(1).parent.mkdir(parents=True)
        self.raw(1).write_text("{}", encoding="utf-8")
        first = commit(self.root, self.run)
        self.assertEqual(len(first["warnings"]), 1)
        self.assertEqual(self.page()["readings"], ["r2"])
        self.assertEqual(self.raw(1).read_text(encoding="utf-8"), "{}")

        # Without its marker, the task is recovered instead of committed a second time.
        (self.root / f"work/{self.run}/proposals/t1.committed").unlink()
        recovered = commit(self.root, self.run)
        self.assertTrue(recovered["committed"][0]["recovered"])
        self.assertEqual(self.page()["readings"], ["r2"])
        self.assertFalse(self.raw(3).exists())

    def test_table_validation_and_cell_node_order(self):
        lines, blocks = examples("tables")
        proposal = {
            "schema": "ordo.proposal.reading/0.1",
            "view": self.reader["view"],
            "lines": lines,
            "blocks": blocks,
        }

        # Each invalid table change is rejected at its field.
        mutations = (
            (
                "blocks[1].rows[1].cells[0].col",
                lambda p: p["blocks"][1]["rows"][1]["cells"][0].update(col=2),
            ),
            (
                "blocks[1].rows[2].cells[0].colspan",
                lambda p: p["blocks"][1]["rows"][2]["cells"][0].update(colspan=4),
            ),
            ("blocks[1].rows[0].cells", lambda p: p["blocks"][1]["rows"][0]["cells"].pop()),
            ("blocks[0].header_rows", lambda p: p["blocks"][0].update(header_rows=3)),
            ("blocks[0].rows[0].lines", lambda p: p["blocks"][0].update(box=[46, 75, 444, 90])),
        )
        for field, edit in mutations:
            with self.subTest(field=field):
                invalid = deepcopy(proposal)
                edit(invalid)
                with self.assertRaises(Error) as error:
                    self.submit(self.reader, invalid)
                self.assertEqual(error.exception.path, field)

        # Math nodes in cells are numbered per block, in row and cell order.
        self.submit(self.reader, proposal)
        commit(self.root, self.run)
        first, second = self.page()["blocks"][:2]
        self.assertEqual(
            first["rows"][1]["cells"][1]["parts"][1]["math"]["row"][4]["sup"]["exp"]["id"], "n8"
        )
        self.assertEqual(second["rows"][0]["cells"][0]["parts"][1]["math"]["id"], "n1")
        self.assertEqual(second["box"], [80, 370, 900, 300])
        self.assertEqual(second["rows"][1]["cells"][0]["parts"][0]["in"], "l04")
