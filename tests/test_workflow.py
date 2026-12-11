"""Exercise the documented proposal and task lifecycle through the public CLI."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

from ordo_core.sources import _review_image

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = Path(__file__).with_name("fixtures") / "transcription.json"


def examples(key):
    """Return the example proposals stored under key in the shared fixture."""
    return json.loads(FIXTURE.read_text(encoding="utf-8"))[key]


class WorkflowTest(unittest.TestCase):
    """Runs ordo.py as a subprocess in a temporary course folder."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.course = Path(folder.name)
        self.inputs = self.course / "input"
        self.inputs.mkdir()

    def cli(self, cmd, *args, proposal=None, code=0):
        """Run an Ordo command, check its exit code, and return its JSON result."""
        result = subprocess.run(
            [sys.executable, str(ROOT / "ordo.py"), cmd, "--course", str(self.course), *args],
            capture_output=True,
            encoding="utf-8",
            input=json.dumps(proposal, ensure_ascii=False) if proposal else "",
        )
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def photo(self):
        """Add one photo with a small mark, ingest it, and return its page ID."""
        with Image.new("RGB", (1024, 1568), "white") as image:
            draw = ImageDraw.Draw(image)
            draw.text((205, 217), "6", fill="black")
            image.save(self.inputs / "ders.png")
        return self.cli("ingest", "--label", "MAT201")["pages"][0]

    def read_json(self, path):
        """Read a JSON file from the course folder."""
        return json.loads((self.course / path).read_text(encoding="utf-8-sig"))

    def tasks(self, prepared):
        """Read the task files created by a prepare result."""
        return [self.read_json(path) for path in prepared["tasks"]]

    def image_code(self, task):
        """Read six digit cells from the generated PNG, using the same font as the CLI."""
        sample = Image.new("RGB", (1, 1))
        digits = {}
        for digit in "0123456789":
            strip = _review_image(sample, digit * 6)
            digits[strip.crop((108, 1, 144, 49)).tobytes()] = digit

        with Image.open(self.course / task["view"]) as image:
            self.assertEqual(list(image.size), task["view_size"])
            return "".join(
                digits[image.crop((x, image.height - 48, x + 36, image.height)).tobytes()]
                for x in range(108, 324, 36)
            )

    def task_args(self, task):
        """Return the --run, --task, and --page arguments for a task."""
        return ["--run", task["run_id"], "--task", task["task_id"], "--page", task["page_id"]]

    def submit(self, task, proposal, code=0):
        """Submit a proposal for a task through standard input."""
        return self.cli(
            "submit", *self.task_args(task), "--role", task["role"], proposal=proposal, code=code
        )

    def paragraphs(self, task, *texts):
        """Build a reading proposal with one line and one paragraph per text."""
        lines, blocks = [], []
        for number, value in enumerate(texts, 1):
            line = f"L{number}"
            lines.append(
                {
                    "ref": line,
                    "box": [5, 10 * number, 20, 8],
                    "hint": {"where": f"satır {number}", "near": [None, None], "target": value},
                }
            )
            blocks.append(
                {
                    "ref": f"B{number}",
                    "type": "paragraph",
                    "lines": [line],
                    "parts": [{"t": "text", "v": value}],
                }
            )
        return {
            "schema": "ordo.proposal.reading/0.1",
            "view": task["view"],
            "seen": [task["view"]],
            "lines": lines,
            "blocks": blocks,
        }

    def test_lock_and_failed_reader_recovery(self):
        page = self.photo()

        # A lock held by a running process blocks the command and names its owner.
        path = self.course / ".ordo/write.lock"
        path.write_text(json.dumps(dict(pid=os.getpid(), command="test", started="now")))
        busy = self.cli("prepare", "--pages", page, code=1)["errors"][0]["message"]
        for detail in (str(os.getpid()), "test", "now"):
            self.assertIn(detail, busy)

        # A lock left by a process that no longer exists is removed with a warning.
        path.write_text(json.dumps(dict(pid=1900000000, command="test", started="now")))
        first = self.cli("prepare", "--pages", page)
        self.assertTrue(first["warnings"])

        # A reader that never submits blocks the page until commit closes its task; the
        # page can then be prepared again, and the closed task rejects a late proposal.
        self.assertFalse(self.cli("prepare", "--pages", page)["tasks"])
        self.cli("commit", "--run", first["run_id"])
        self.assertTrue(self.cli("prepare", "--pages", page)["tasks"])
        rejected = self.cli(
            "submit",
            "--run",
            first["run_id"],
            "--page",
            page,
            "--task",
            "t1",
            "--role",
            "reader",
            proposal={"schema": "ordo.proposal.rotation/0.1", "rot": 90},
            code=1,
        )
        self.assertEqual(rejected["errors"][0]["path"], "task")

    def test_documented_proposal_to_markdown(self):
        page = self.photo()

        # Reader: crop a mark, submit the documented reading, and commit it. The wrong role
        # is rejected, and a transcribed page can no longer be rotated.
        prepared = self.cli("prepare", "--pages", page)
        run = prepared["run_id"]
        task = json.loads((self.course / prepared["tasks"][0]).read_text(encoding="utf-8-sig"))
        self.assertIn('label:"3"', task["instructions"])
        self.assertIn("vector.body", task["instructions"])
        args = ["--run", run, "--page", page, "--task", task["task_id"]]
        crop = self.cli(
            "crop", *args, "--view", task["view"], "--box", "190,205,45,40", "--line-height", "52"
        )
        reading = examples("reading")[0]
        reading.update(view=task["view"], seen=[task["view"], crop["path"]])
        self.cli("submit", *args, "--role", "academic_review", proposal=reading, code=1)
        self.cli("submit", *args, "--role", "reader", proposal=reading)
        self.cli("commit", "--run", run)
        self.cli("rotate", "--page", page, "--rot", "90", code=1)

        # Reviewer: a single page has no neighbors.
        rt = self.cli("prepare", "--run", run, "--pages", page, "--role", "academic_review")
        review_task = json.loads((self.course / rt["tasks"][0]).read_text(encoding="utf-8-sig"))
        self.assertIsNone(review_task["context"]["previous"])
        self.assertIsNone(review_task["context"]["next"])
        review = examples("review")[0]
        review.update(
            base=review_task["base"],
            seen=[review_task["view"], crop["path"]],
            image_code=self.image_code(review_task),
        )
        self.cli(
            "submit",
            "--task",
            review_task["task_id"],
            "--run",
            run,
            "--page",
            page,
            "--role",
            "academic_review",
            proposal=review,
        )
        # A second commit finds nothing left to do.
        self.cli("commit", "--run", run)
        self.cli("commit", "--run", run)

        self.cli("render")
        md = (self.course / "output/notes.md").read_text(encoding="utf-8")
        self.assertIn("⟦4|6⟧", md)
        self.assertIn("AI suggestion", md)
        self.assertIn("**Academic review:** Done", md)
        self.assertIn("ders.png", md)
        self.assertEqual(len(list((self.course / f"pages/{page}.readings").glob("r*.json"))), 2)
        evidence = self.read_json(f"pages/{page}.readings/r2.json")["header"]["seen"]
        self.assertEqual([item["path"] for item in evidence], review["seen"])

    def test_mixed_run_evidence_membership_and_review_neighbors(self):
        with Image.new("RGB", (96, 70), "white") as image:
            image.save(self.inputs / "sayfa1.pdf", resolution=72)
            image.putpixel((20, 20), (0, 0, 0))
            image.save(self.inputs / "sayfa2.pdf", resolution=72)
            image.putpixel((0, 0), (0, 0, 0))
            image.save(self.inputs / "sayfa3.png")
        first, pdf, last = self.cli("ingest", "--label", "MAT201", "--description", "Ders bağlamı")[
            "pages"
        ]
        (earlier,) = self.tasks(self.cli("prepare", "--pages", first))

        # Deliberately start and submit the mixed tasks opposite to delivery order.
        batch = self.cli("prepare", "--pages", f"{last},{pdf}")
        tail, middle = self.tasks(batch)
        self.assertNotEqual(tail["draft_dir"], middle["draft_dir"])
        self.assertEqual(Path(middle["draft_dir"]).parent, Path("drafts"))
        self.assertIn(middle["draft_dir"], middle["instructions"])
        self.assertIn("questions[].text in English", middle["instructions"])
        self.assertEqual({tail["page_id"], middle["page_id"]}, {pdf, last})
        self.assertNotEqual(tail["view"], middle["view"])
        self.assertTrue(all((self.course / task["view"]).is_file() for task in (tail, middle)))

        # A task cannot be used with another run, another role, or another task's view.
        reading = self.paragraphs(middle, "PDF aktarımı")
        foreign_task = self.cli(
            "submit",
            "--run",
            earlier["run_id"],
            "--task",
            middle["task_id"],
            "--page",
            pdf,
            "--role",
            "reader",
            proposal=reading,
            code=1,
        )
        self.assertEqual(foreign_task["errors"][0]["path"], "task")
        wrong_role = self.cli(
            "submit", *self.task_args(middle), "--role", "academic_review", proposal=reading, code=1
        )
        self.assertEqual(wrong_role["errors"][0]["path"], "role")
        for view in (earlier["view"], tail["view"]):
            with self.subTest(view=view):
                bad_crop = self.cli(
                    "crop", *self.task_args(middle), "--view", view, "--box", "5,5,10,10", code=1
                )
                self.assertEqual(bad_crop["errors"][0]["path"], "view")
                misplaced = self.submit(middle, {**reading, "view": view, "seen": [view]}, code=1)
                self.assertEqual(misplaced["errors"][0]["path"], "view")

        # Commit both runs; the review of the middle page sees its neighbors' edge blocks.
        self.submit(
            earlier,
            self.paragraphs(earlier, "Önceki ilk", "Koşul", "Çözüm adımı", "Önceki son"),
        )
        self.cli("commit", "--run", earlier["run_id"])
        self.submit(tail, self.paragraphs(tail, "Sonraki ilk", "Sonraki son"))
        self.submit(middle, reading)
        self.cli("commit", "--run", batch["run_id"])
        self.assertFalse(self.cli("prepare", "--pages", f"{first},{pdf},{last}")["tasks"])
        (review,) = self.tasks(
            self.cli(
                "prepare", "--run", batch["run_id"], "--role", "academic_review", "--pages", pdf
            )
        )
        context = review["context"]
        self.assertEqual(context["label"], "MAT201")
        self.assertEqual(context["description"], "Ders bağlamı")
        course = self.read_json("course.json")
        previous, following = context["previous"], context["next"]
        for neighbor, page in ((previous, first), (following, last)):
            with self.subTest(page=page):
                self.assertEqual(neighbor["page_id"], page)
                self.assertEqual(neighbor["source_id"], course["pages"][page]["sources"][0])
                self.assertNotIn("path", neighbor)
        self.assertEqual(previous["pdf_page"], 1)
        self.assertNotIn("pdf_page", following)
        self.assertEqual(
            [block["parts"][0]["v"] for block in previous["blocks"]],
            ["Koşul", "Çözüm adımı", "Önceki son"],
        )
        self.assertEqual(
            [block["parts"][0]["v"] for block in following["blocks"]],
            ["Sonraki ilk", "Sonraki son"],
        )
        self.assertIn("before reporting a missing assumption or step", review["instructions"])
        self.assertEqual(
            [item["page_id"] for item in self.cli("render")["processed_pages"]], [first, pdf, last]
        )

    def test_rotation_closes_old_task_and_crop_follows_upright_frame(self):
        with Image.new("RGB", (120, 80), "white") as image:
            ImageDraw.Draw(image).rectangle((11, 22, 22, 33), fill="black")
            image.save(self.inputs / "yan.png")
        (page,) = self.cli("ingest")["pages"]

        # The reader proposes a rotation; commit leaves the page unread.
        (sideways,) = self.tasks(self.cli("prepare", "--pages", page))
        rotation = {
            "schema": "ordo.proposal.rotation/0.1",
            "view": sideways["view"],
            "rot": 90,
            "reason": "Sayfa yan duruyor.",
        }
        self.assertEqual(self.submit(sideways, rotation)["status"], "needs_rotation")
        waiting = self.cli("commit", "--run", sideways["run_id"])
        self.assertFalse(waiting["committed"])
        self.assertEqual(waiting["skipped"][0]["status"], "needs_rotation")
        self.assertFalse((self.course / f"pages/{page}.readings").exists())

        # rotate turns the frame and closes the old task, which can no longer submit or crop.
        result = self.cli("rotate", "--page", page, "--rot", "90")
        self.assertEqual(
            [result["source"][key] for key in ("rot", "width", "height")], [90, 80, 120]
        )
        self.assertTrue(
            (
                self.course / f"work/{sideways['run_id']}/proposals/{sideways['task_id']}.closed"
            ).is_file()
        )
        self.assertEqual(self.submit(sideways, rotation, code=1)["errors"][0]["path"], "task")
        self.cli(
            "crop",
            *self.task_args(sideways),
            "--view",
            sideways["view"],
            "--box",
            "5,5,10,10",
            code=1,
        )

        # A new task sees the upright page, and its crops come from the rotated frame.
        (upright,) = self.tasks(self.cli("prepare", "--pages", page))
        self.assertEqual(upright["view_size"], [80, 120])
        crop = self.cli(
            "crop", *self.task_args(upright), "--view", upright["view"], "--box", "46,11,12,12"
        )
        self.assertEqual(crop["requested_frame_box"], [46, 11, 12, 12])
        x, y, _, _ = crop["frame_box"]
        with Image.open(self.course / crop["path"]) as image:
            self.assertEqual(image.convert("RGB").getpixel((50 - x, 15 - y)), (0, 0, 0))
        self.submit(upright, self.paragraphs(upright, "Dik okuma"))
        self.cli("commit", "--run", upright["run_id"])
        self.cli("rotate", "--page", page, "--rot", "180", code=1)

    def test_review_settings_blank_page_and_unread_statuses(self):
        for number in range(1, 5):
            with Image.new("RGB", (50, 50), (number, number, number)) as image:
                image.save(self.inputs / f"sayfa{number}.png")
        # Turkish labels must be requested explicitly; English is the default.
        pages = self.cli("ingest", "--ui-lang", "tr")["pages"]

        # Read three of four pages; the third is blank and must be submitted as blank.
        plan = self.cli("prepare", "--pages", ",".join(pages[:3]))
        first, second, blank = self.tasks(plan)
        self.submit(first, self.paragraphs(first, "Birinci"))
        self.submit(second, self.paragraphs(second, "İkinci"))
        empty = self.paragraphs(blank)
        rejected = self.submit(blank, empty, code=1)
        self.assertEqual(rejected["errors"][0]["path"], "blocks")
        self.submit(blank, {**empty, "blank": True})
        self.cli("commit", "--run", plan["run_id"])

        # A blank page needs no review; the fourth page is unread.
        self.cli("render")
        before = (self.course / "output/notes.md").read_text(encoding="utf-8")
        self.assertEqual(before.count("**Akademik inceleme:** Bekliyor"), 2)
        self.assertIn("**Akademik inceleme:** Tamamlandı (bulgu yok)\n\n*(Boş sayfa)*", before)
        self.assertIn("**Durum:** Henüz aktarılmadı", before)

        # --review off and --review unavailable are stored in the manifest, skip the blank
        # page, and reach the page records only at commit.
        for task, status in ((first, "off"), (second, "unavailable")):
            result = self.cli(
                "prepare",
                "--run",
                plan["run_id"],
                "--role",
                "academic_review",
                "--pages",
                f"{task['page_id']},{blank['page_id']}",
                "--review",
                status,
            )
            self.assertFalse(result["tasks"])
            self.assertEqual(result["review_updates"], {task["page_id"]: status})
            self.assertEqual(result["skipped"][0]["page_id"], blank["page_id"])
            self.assertEqual(
                self.read_json(f"pages/{task['page_id']}.json")["checks"]["academic_review"],
                "pending",
            )
        updates = self.cli("commit", "--run", plan["run_id"])
        self.assertEqual(updates["review_updates"], {pages[0]: "off", pages[1]: "unavailable"})
        summary = self.cli("render")
        after = (self.course / "output/notes.md").read_text(encoding="utf-8")
        self.assertIn("**Akademik inceleme:** Kullanıcı kapattı", after)
        self.assertIn("**Akademik inceleme:** Ayrı ajan çalıştırılamadı", after)
        self.assertEqual([item["page_id"] for item in summary["unread_pages"]], [pages[3]])

    def test_cancelled_targeted_reread_does_not_spend_round(self):
        page = self.photo()
        self.cli("ingest", "--ui-lang", "tr")

        # Read two lines, then review the page with a doubt about the second.
        prep = self.cli("prepare", "--pages", page)
        run = prep["run_id"]
        (task,) = self.tasks(prep)
        self.assertEqual(task["context"]["ui_lang"], "tr")
        self.assertIn("questions[].text in Turkish", task["instructions"])
        self.submit(task, self.paragraphs(task, "İlk satır", "Şüpheli satır"))
        self.cli("commit", "--run", run)
        (review,) = self.tasks(
            self.cli("prepare", "--run", run, "--pages", page, "--role", "academic_review")
        )
        self.assertIn("transcription_doubts[].reason in Turkish", review["instructions"])
        self.assertIn(review["draft_dir"], review["instructions"])
        doubt = {
            "target": {"block": "b02", "line": "l02"},
            "reason": "İkinci satırdaki işaret belirsiz.",
        }
        self.submit(
            review,
            {
                "schema": "ordo.proposal.review/0.1",
                "seen": [review["view"]],
                "image_code": self.image_code(review),
                "base": review["base"],
                "notes": [],
                "transcription_doubts": [doubt],
            },
        )
        self.cli("commit", "--run", run)

        # The reread covers only the disputed block and line. Commit closes it unanswered.
        args = ("--run", run, "--pages", page, "--reread")
        (cancelled,) = self.tasks(self.cli("prepare", *args))
        self.assertIn("questions[].text in Turkish", cancelled["instructions"])
        self.assertIn(cancelled["draft_dir"], cancelled["instructions"])
        self.assertEqual([block["id"] for block in cancelled["blocks"]], ["b02"])
        self.assertEqual([line["id"] for line in cancelled["lines"]], ["l02"])
        self.assertIn("algebraic inference", cancelled["instructions"].lower())
        self.assertNotIn("page", cancelled)
        closed = self.cli("commit", "--run", run)
        self.assertEqual(closed["skipped"][0]["task_id"], cancelled["task_id"])
        revision = {
            "schema": "ordo.proposal.revision/0.1",
            "base": cancelled["base"],
            "view": cancelled["view"],
            "seen": [cancelled["view"]],
            "revisions": [
                {"doubt": "d1", "action": "confirm", "reason": "Görselde aktarım doğrulandı."}
            ],
        }
        self.assertEqual(self.submit(cancelled, revision, code=1)["errors"][0]["path"], "task")

        # The closed reread did not use up the run's round, so a new one can answer the doubt.
        (restarted,) = self.tasks(self.cli("prepare", *args))
        self.assertNotEqual(restarted["task_id"], cancelled["task_id"])
        self.assertEqual(restarted["open_doubts"], cancelled["open_doubts"])
        revision.update(base=restarted["base"], view=restarted["view"], seen=[restarted["view"]])
        self.submit(restarted, revision)
        self.cli("commit", "--run", run)
        result = self.read_json(f"pages/{page}.json")
        self.assertEqual(result["open_doubts"][0]["status"], "closed")
        self.assertEqual(result["checks"]["academic_review"], "pending")

    def test_submit_file_preserves_utf8_text(self):
        page = self.photo()
        task = self.tasks(self.cli("prepare", "--pages", page))[0]
        proposal = self.paragraphs(task, "Türev çözümü ∫ y₁ ışık")
        path = self.course / "öneri.json"
        path.write_text(json.dumps(proposal, ensure_ascii=False), encoding="utf-8-sig")
        result = self.cli("submit", *self.task_args(task), "--role", "reader", "--file", str(path))
        stored = self.read_json(result["proposal"])["proposal"]
        self.assertEqual(stored["blocks"][0]["parts"][0]["v"], "Türev çözümü ∫ y₁ ışık")

        missing = self.cli(
            "submit",
            *self.task_args(task),
            "--role",
            "reader",
            "--file",
            str(self.course / "yok.json"),
            code=1,
        )
        self.assertEqual(missing["errors"][0]["path"], "submit")

    def test_cli_rejects_invalid_course_schema_before_rendering(self):
        self.photo()
        path = self.course / "course.json"
        course = self.read_json("course.json")
        for malformed in ({**course, "schema": "other.course/0.1"}, []):
            with self.subTest(malformed=malformed):
                path.write_text(json.dumps(malformed), encoding="utf-8")
                result = self.cli("render", code=1)
                self.assertEqual(result["errors"][0]["path"], "course")
                self.assertFalse((self.course / "output").exists())


if __name__ == "__main__":
    unittest.main()
