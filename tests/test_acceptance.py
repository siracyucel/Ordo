"""Recheck the hand-marked regions and portable links in the real acceptance set."""

import hashlib
import json
import os
import re
import unittest
from pathlib import Path
from urllib.parse import unquote, urlsplit

ENV_VAR = "ORDO_ACCEPTANCE_DIR"
ROOT = Path(os.environ[ENV_VAR]).expanduser() if os.environ.get(ENV_VAR) else None


def load(path):
    """Read a UTF-8 JSON file; a byte order mark is accepted."""
    return json.loads(path.read_text(encoding="utf-8-sig"))


@unittest.skipIf(ROOT is None, f"Set {ENV_VAR} to run the real-source acceptance test")
class AcceptanceTest(unittest.TestCase):
    """Checks committed real courses against regions marked by hand."""

    @classmethod
    def setUpClass(cls):
        if not ROOT.is_dir():
            raise AssertionError(f"{ENV_VAR} is not a directory: {ROOT}")

    def test_layout_evidence_and_delivery(self):
        for sample in load(ROOT / "source-regions.json")["pages"]:
            with self.subTest(course=sample["course"], number=sample["page"]):
                self.check_page(sample)

    def check_page(self, sample):
        """Check one sample page: source digests, line boxes, marked regions, and output links."""
        root = ROOT / sample["course"]
        course = load(root / "course.json")
        number = sample["page"]
        page_id = course["page_order"][number - 1]
        page = load(root / "pages" / f"{page_id}.json")
        source_id = course["pages"][page_id]["sources"][0]
        source = course["sources"][source_id]
        self.assertEqual(page["sources"][0]["src"], source_id)
        self.assertEqual(page["checks"]["academic_review"], "done")

        original = root / source["path"]
        self.assertEqual(hashlib.sha256(original.read_bytes()).hexdigest(), source["sha256"])
        archived = ROOT / "originals" / original.name
        self.assertEqual(hashlib.sha256(archived.read_bytes()).hexdigest(), source["sha256"])
        width, height = source["width"], source["height"]
        boxes = []
        for line in page["lines"]:
            for seen in line["seen"]:
                self.assertEqual(seen["src"], source_id)
                x, y, w, h = seen["box"]
                self.assertTrue(0 <= x < x + w <= width and 0 <= y < y + h <= height)
                boxes.append((x, y, w, h))
        boxes.extend(b["box"]["box"] for b in page["blocks"] if isinstance(b.get("box"), dict))
        for px, py, label in sample["regions"]:
            x = px * width / sample["size"][0]
            y = py * height / sample["size"][1]
            self.assertTrue(any(a <= x <= a + w and b <= y <= b + h for a, b, w, h in boxes), label)

        output = root / "output"
        notes = (output / "notes.md").read_bytes()
        section = notes.decode().split(f"## Sayfa {number} · ", 1)[1].split("## Sayfa ", 1)[0]
        link = urlsplit(re.search(r"Kaynak: .*?\]\(([^)]+)\)", section).group(1))
        self.assertEqual((output / unquote(link.path)).resolve(), original.resolve())
        self.assertEqual(link.fragment, f"page={source['page']}" if "page" in source else "")
        for asset in re.findall(r"!\[.*?\]\((.*?)\)", section):
            self.assertTrue((output / unquote(asset)).is_file(), asset)
        state = load(output / ".ordo/render-state.json")
        self.assertEqual(hashlib.sha256(notes).hexdigest(), state["sha256"])
        self.assertEqual((output / ".ordo/last-notes.md").read_bytes(), notes)
        self.assertNotIn("pending_new_sha256", state)
