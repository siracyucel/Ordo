"""Command line for Ordo Stage 1.

Every command prints one UTF-8 JSON object. The exit code is 0 on success, 1 for a handled error,
and 2 for a usage error.
"""

import argparse
import contextlib
import json
import sys
from pathlib import Path

from .common import Error, lock, read_json, safe, ui_language, write_json

COURSE_SCHEMA = "ordo.course/0.1"
COMMANDS = ("ingest", "rotate", "prepare", "crop", "submit", "commit", "render")


class Parser(argparse.ArgumentParser):
    """Argument parser that reports usage errors as JSON instead of plain text."""

    def error(self, message):
        """Print the usage error as a JSON error object and exit with status 2."""
        print(json.dumps({"ok": False, "errors": [{"path": "cli", "message": message}]}))
        self.exit(2)


def parser():
    """Build the parser with one subcommand per Ordo command."""
    cli = Parser(description="Ordo: Markdown from course photos and PDF pages")
    sub = cli.add_subparsers(dest="command", required=True)

    # All commands share --course; the other options depend on the command.
    for name in COMMANDS:
        cmd = sub.add_parser(name)
        cmd.add_argument("--course", default=".", help="course folder")
        if name == "ingest":
            cmd.add_argument("--label")
            cmd.add_argument("--description")
            cmd.add_argument("--pages", action="append", default=[])
        if name in ("ingest", "render"):
            cmd.add_argument("--ui-lang", choices=("tr", "en"))
        if name == "render":
            cmd.add_argument("--proofreading", type=Path, help="UTF-8 block corrections file")
        if name in ("rotate", "crop", "submit"):
            cmd.add_argument("--page", required=True)
        if name == "rotate":
            cmd.add_argument("--rot", type=int, choices=(0, 90, 180, 270), required=True)
        if name in ("prepare", "submit", "commit", "crop"):
            cmd.add_argument("--run", required=name != "prepare")
        if name in ("prepare", "submit"):
            cmd.add_argument(
                "--role",
                choices=("reader", "academic_review"),
                default="reader",
                required=name == "submit",
            )
        if name in ("submit", "crop"):
            cmd.add_argument("--task", required=True)
        if name == "submit":
            cmd.add_argument("--model")
            cmd.add_argument("--file", help="UTF-8 proposal file (standard input if omitted)")
        if name == "prepare":
            cmd.add_argument("--pages", required=True)
            cmd.add_argument("--reread", action="store_true")
            cmd.add_argument("--review", choices=("off", "unavailable"))
        if name == "crop":
            cmd.add_argument("--view", required=True)
            cmd.add_argument("--box", required=True)
            cmd.add_argument("--line-height", type=int)
    return cli


def load_course(path, language, *, allow_new):
    """Read and check course.json.

    When the stored language is valid, this also sets the message language, so that the remaining
    checks report errors in it.

    Args:
        path: Path to course.json.
        language: Language from --ui-lang, or None to use the course setting.
        allow_new: Return a new course record when the file does not exist (for ingest).

    Raises:
        Error: course.json is missing, has another schema, or has invalid fields.
    """
    try:
        course = read_json(path)
    except FileNotFoundError:
        if allow_new:
            return dict(
                schema=COURSE_SCHEMA,
                label=path.parent.name,
                ui_lang="en",
                sources={},
                pages={},
                page_order=[],
            )
        raise Error("course", "course.json bulunamadı / course.json missing") from None

    if isinstance(course, dict) and course.get("ui_lang") in ("tr", "en"):
        ui_language.set(language or course["ui_lang"])

    if not isinstance(course, dict) or course.get("schema") != COURSE_SCHEMA:
        raise Error(
            "course",
            f"course.json şeması {COURSE_SCHEMA} olmalı / course.json schema must be {COURSE_SCHEMA}",
        )
    lang = course.setdefault("ui_lang", "en")
    if (
        lang not in ("tr", "en")
        or not isinstance(course.get("label"), str)
        or not isinstance(course.get("description", ""), str)
        or not isinstance(course.get("sources"), dict)
        or not isinstance(course.get("pages"), dict)
        or not isinstance(course.get("page_order"), list)
        or any(
            not isinstance(page, str) or page not in course["pages"]
            for page in course["page_order"]
        )
    ):
        raise Error("course", "course.json ders alanları geçersiz / invalid course.json fields")
    return course


def execute(args):
    """Run one parsed command and return its result as a dict.

    Commands that change the course hold the course writer lock. submit and crop lock only their own
    task, so several readers can work at the same time.
    """
    from . import records, rendering, sources, workflow

    # Refuse a course folder that is reached through a symbolic link or junction.
    root = Path(args.course).absolute()
    for ancestor in reversed((root, *root.parents)):
        safe(ancestor, ".")

    cmd = args.command
    warnings = []
    coursepath = safe(root, "course.json")
    language = getattr(args, "ui_lang", None)
    ui_language.set(language or "en")

    # The first read sets the message language and fails early. Commands that write the
    # course read it again under the lock, in case another command changed it meanwhile.
    course = load_course(coursepath, language, allow_new=cmd == "ingest")
    if cmd == "ingest" and not safe(root, "input").is_dir():
        raise Error("input", "input/ bulunamadı / input/ not found")
    writes_course = cmd not in ("submit", "crop")
    writer = (
        lock(root, ".ordo/write.lock", cmd, warnings) if writes_course else contextlib.nullcontext()
    )
    with writer:
        if writes_course:
            course = load_course(coursepath, language, allow_new=cmd == "ingest")
        if cmd == "ingest":
            for key in ("label", "description", "ui_lang"):
                value = getattr(args, key)
                if value is not None:
                    course[key] = value
            result = sources.ingest(root, course, args.pages)
            if result["pages"]:
                write_json(coursepath, course)
            else:
                return {
                    **result,
                    "ok": False,
                    "errors": [
                        {
                            "path": "input",
                            "message": "No processable pages"
                            if course["ui_lang"] == "en"
                            else "İşlenebilir sayfa yok",
                        }
                    ],
                    "warnings": warnings + result.get("warnings", []),
                }
        elif cmd == "rotate":
            if args.page not in course["pages"]:
                raise Error("page", "Bilinmeyen sayfa / unknown page")
            if workflow.page_record(root, args.page).get("readings"):
                raise Error("page", "İşlenmiş sayfa döndürülemez / page already transcribed")
            result = {
                "source": sources.rotate(root, course, args.page, args.rot),
                "page_id": args.page,
            }
            workflow.invalidate(root, args.page, warnings)
            write_json(coursepath, course)
        elif cmd == "prepare":
            result = workflow.prepare(root, course, args)
        elif cmd == "render":
            result = rendering.render(root, course, args.ui_lang, proofreading=args.proofreading)
        elif cmd == "commit":
            workflow.manifest_for(root, args.run)
            result = records.commit(root, args.run)
        else:
            # submit and crop: the task must belong to this run and page.
            manifest = workflow.manifest_for(root, args.run)
            entry = manifest["tasks"].get(args.task)
            if not entry or entry["page_id"] != args.page:
                raise Error("task", "Görev ve sayfa uyuşmuyor / task and page mismatch")
            if cmd == "submit":
                # Read bytes and decode them here, so the shell's code page cannot alter them.
                data = Path(args.file).read_bytes() if args.file else sys.stdin.buffer.read()
                proposal = json.loads(data.decode("utf-8-sig"))
                result = records.submit(
                    root, args.run, args.task, args.page, args.role, proposal, args.model
                )
            else:
                # Only an open reader task may request crops of its own working image.
                with lock(root, f"work/{args.run}/proposals/{args.task}.lock", "crop", warnings):
                    task = read_json(safe(root, entry["path"]))
                    if (
                        task["role"] != "reader"
                        or task["view"] != args.view
                        or not workflow.active(root, args.run, args.task)
                    ):
                        raise Error(
                            "view",
                            "Görüntü etkin okuyucu görevine ait olmalı / active reader view required",
                        )
                    try:
                        box = [int(x) for x in args.box.split(",")]
                    except ValueError as exc:
                        raise Error("box", "x,y,w,h bekleniyor / expected x,y,w,h") from exc
                    result = sources.crop(
                        root,
                        course,
                        args.run,
                        args.task,
                        args.page,
                        manifest["views"][args.view],
                        box,
                        args.line_height,
                    )
    return {"ok": True, **result, "warnings": warnings + result.get("warnings", [])}


def main():
    """Run the command from the process arguments, print its result, and return the exit code."""
    # Print UTF-8 regardless of the console code page.
    sys.stdout.reconfigure(encoding="utf-8")
    args = parser().parse_args()
    try:
        result = execute(args)
    except (Error, OSError, UnicodeError, ValueError, RecursionError, ImportError) as exc:
        result = {
            "ok": False,
            "errors": [{"path": getattr(exc, "path", args.command), "message": str(exc)}],
        }
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
