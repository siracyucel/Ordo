"""Store submitted proposals and commit them to reading files and page records.

submit validates a proposal and keeps it as the task's pending proposal. commit turns the pending
proposals of a run into reading files, which are never changed afterwards, and updates the page
records.
"""

import json
import re
from copy import deepcopy
from hashlib import sha256
from math import ceil, floor

from PIL import Image, ImageOps

from .common import Error, atomic_write, lock, now, read_json, safe, write_json
from .proposal import (
    READING,
    REVIEW,
    REVISION,
    ROTATION,
    Validator,
    block_math_nodes,
    normalize_proposal,
)
from .rendering import math_tex
from .sources import frame_box
from .workflow import active, manifest_for, page_record


def _message(lang, tr, en):
    """Return the Turkish or English text for the given language."""
    return en if lang == "en" else tr


def _id(pattern, value, path, lang):
    """Require value to be a string that matches the ID pattern."""
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise Error(path, _message(lang, "geçersiz kimlik", "invalid ID"))


def _proposal_path(run_id, task_id, suffix="json"):
    """Return the course-relative path of a task's proposal or marker file."""
    return f"work/{run_id}/proposals/{task_id}.{suffix}"


def _reading_path(page_id, reading_id):
    """Return the course-relative path of a reading file."""
    return f"pages/{page_id}.readings/{reading_id}.json"


def _task(root, manifest, run_id, task_id, lang):
    """Load a task file and check that it matches its entry in the run manifest."""
    _id(r"t[1-9][0-9]*", task_id, "task", lang)
    entry = manifest["tasks"].get(task_id)
    if not entry:
        raise Error(
            "task",
            _message(lang, "görev bu çalışmaya ait değil", "the task does not belong to this run"),
        )
    task_path = f"work/{run_id}/tasks/{task_id}.json"
    if entry.get("path") != task_path:
        raise Error("task", _message(lang, "görev yolu uyuşmuyor", "the task path does not match"))

    task = read_json(safe(root, task_path))
    if (task.get("run_id"), task.get("task_id"), task.get("page_id"), task.get("role")) != (
        run_id,
        task_id,
        entry["page_id"],
        entry["role"],
    ):
        raise Error(
            "task",
            _message(
                lang, "görev kaydı manifestle uyuşmuyor", "the task does not match the manifest"
            ),
        )
    _id(r"pg_[0-9a-f]{10}(?:_p[0-9]{4,})?", task["page_id"], "page", lang)
    return task


def _view(manifest, task, lang):
    """Return the task's working image record from the manifest."""
    view_id = task["view"]
    view = manifest["views"].get(view_id)
    if not view or view["path"] != view_id or view["page_id"] != task["page_id"]:
        raise Error(
            "view",
            _message(lang, "görüntü bu göreve ait değil", "the view does not belong to this task"),
        )
    return view


def _crop_records(root, manifest, task):
    """Return the crops the task may cite: earlier crops listed by prepare and its own."""
    crops = {}
    reader_view = manifest["views"][task["view"]].get("reader_view", task["view"])
    current = task["task_id"]
    allowed = set(task["crops"])
    # Each task logs its crops in crops/<task>.jsonl.
    for task_id, entry in manifest["tasks"].items():
        if entry["page_id"] != task["page_id"] or (task_id != current and not allowed):
            continue
        path = safe(root, f"work/{task['run_id']}/crops/{task_id}.jsonl")
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            crop = json.loads(line)
            if (
                crop["page_id"] == task["page_id"]
                and crop["view"] == reader_view
                and (task_id == current or crop["path"] in allowed)
            ):
                crops[crop["path"]] = crop
    return crops


def _check_evidence(root, record, path, lang):
    """Require the image file to exist with its recorded SHA-256 digest."""
    file = safe(root, record["path"])
    if file.is_file():
        with file.open("rb") as stream:
            digest = sha256()
            for chunk in iter(lambda: stream.read(64 * 1024), b""):
                digest.update(chunk)
        if digest.hexdigest() == record["sha256"]:
            return
    raise Error(
        path,
        _message(
            lang,
            "kayıtlı görüntü eksik veya değişmiş",
            "the registered image is missing or changed",
        ),
    )


def _validate(root, manifest, task, page, proposal, lang, *, accepted=False):
    """Validate a proposal and the images it lists in seen.

    Returns:
        The view record and the records of the images the proposal cites, for the reading
        header.
    """
    view = _view(manifest, task, lang)
    Validator(task, view, page, lang, accepted=accepted).validate(proposal)
    _check_evidence(root, view, "view", lang)

    # Every image in seen must be the view or a crop this task may cite, and unchanged.
    seen = proposal.get("seen", [] if task["role"] == "academic_review" else [view["path"]])
    crops = (
        _crop_records(root, manifest, task) if any(path != view["path"] for path in seen) else {}
    )
    evidence = []
    checked = set()
    for index, path in enumerate(seen):
        if path in checked:
            continue
        checked.add(path)
        record = view if path == view["path"] else crops.get(path)
        if record is None:
            raise Error(
                f"seen[{index}]",
                _message(
                    lang, "kırpım bu göreve ait değil", "the crop does not belong to this task"
                ),
            )
        if record is not view:
            _check_evidence(root, record, f"seen[{index}]", lang)
        evidence.append(record)
    return view, evidence


def _linked_readings(root, page_id, page):
    """Yield the reading files linked from a page record."""
    for reading_id in page.get("readings", []):
        _id(r"r[1-9][0-9]*", reading_id, "readings", "en")
        yield read_json(safe(root, _reading_path(page_id, reading_id)))


def _linked_task(root, page, task):
    """Return the ID of the reading already committed for a task, or None."""
    for reading in _linked_readings(root, task["page_id"], page):
        header = reading["header"]
        if header["run"] == task["run_id"] and header.get("task") == task["task_id"]:
            return reading["reading_id"]
    return None


def reread_used(root, page_id, run_id, page=None):
    """Return whether the page already had its one reread in this run."""
    if page is None:
        page = page_record(root, page_id)
    return any(
        reading["header"].get("kind") == "reread" and reading["header"]["run"] == run_id
        for reading in _linked_readings(root, page_id, page)
    )


def submit(root, run_id, task_id, page_id, role, proposal, model=None):
    """Validate an agent proposal and store it as the task's pending proposal.

    A later submit for the same task replaces the pending proposal until the task is committed.
    """
    lang = read_json(safe(root, "course.json")).get("ui_lang", "en")
    manifest = manifest_for(root, run_id)
    task = _task(root, manifest, run_id, task_id, lang)
    if task["page_id"] != page_id:
        raise Error(
            "page",
            _message(lang, "sayfa bu göreve ait değil", "the page does not belong to this task"),
        )
    if task["role"] != role:
        raise Error(
            "role",
            _message(
                lang,
                f"görev {task['role']} rolüne ait",
                f"the task requires the {task['role']} role",
            ),
        )

    proposal, warnings = normalize_proposal(proposal, lang)
    relative = _proposal_path(run_id, task_id)

    # Validate and write under the task lock, so commit cannot read a half-written proposal.
    with lock(root, _proposal_path(run_id, task_id, "lock"), "submit", warnings):
        page = page_record(root, page_id)
        if not active(root, run_id, task_id) or _linked_task(root, page, task):
            raise Error(
                "task",
                _message(lang, "görev kapatılmış veya işlenmiş", "the task is closed or committed"),
            )
        _validate(root, manifest, task, page, proposal, lang)
        envelope = {
            "run_id": run_id,
            "task_id": task_id,
            "page_id": page_id,
            "role": role,
            "finished": now(),
            "proposal": proposal,
        }
        if model is not None:
            envelope["model"] = model
        write_json(safe(root, relative), envelope)

    result = {
        "status": "needs_rotation" if proposal["schema"] == ROTATION else "submitted",
        "proposal": relative,
        "open_questions": len(proposal.get("questions", [])),
        "warnings": warnings,
    }
    if proposal["schema"] == ROTATION:
        result["rot"] = proposal["rot"]
    return result


def _ids(items, prefix, width=1):
    """Yield new IDs after the highest existing one, for example l03, l04, and so on."""
    next_id = max((int(item["id"][len(prefix) :]) for item in items), default=0) + 1
    while True:
        yield f"{prefix}{next_id:0{width}d}"
        next_id += 1


class ReadingUpdate:
    """Apply one accepted proposal to a page record.

    Temporary references become permanent IDs and working-image boxes become frame boxes. refs keeps
    the mapping, which is saved in the reading file.
    """

    def __init__(self, root, run_id, page, view, evidence, reading_id, lang, warnings):
        self.root = root
        self.run_id = run_id
        self.page = page
        self.view = view
        self.evidence = evidence
        self.rid = reading_id
        self.lang = lang
        self.warnings = warnings
        # Temporary reference -> permanent ID, saved in the reading file as ref_map.
        self.refs = {}
        # Grayscale images loaded for ink checks, by path.
        self.images = {}
        self.line_ids = _ids(page["lines"], "l", 2)
        self.block_ids = _ids(page["blocks"], "b", 2)
        self.note_ids = _ids(page["notes"], "nt")
        self.question_ids = _ids(page["questions"], "q")
        self.doubt_ids = _ids(page.get("open_doubts", []), "d")

    def reference(self, ref):
        """Return the permanent ID for a temporary reference, or the value unchanged."""
        return self.refs.get(ref, ref)

    def map_ids(self, data, keys):
        """Replace temporary references in the given keys of data."""
        for key in keys:
            if key in data:
                data[key] = self.reference(data[key])

    def box(self, value):
        """Convert a box from working-image pixels to frame pixels."""
        return frame_box(value, self.view, lang=self.lang)

    def add_line(self, line):
        """Add a physical line with a new permanent ID."""
        line_id = next(self.line_ids)
        self.refs[line["ref"]] = line_id
        self.page["lines"].append(
            {
                "id": line_id,
                "seen": [{"src": self.view["of"], "box": self.box(line["box"])}],
                "hint": line["hint"],
                "readings": [self.rid],
            }
        )

    def _has_ink(self, original, frame):
        """Return whether the view, or a crop that covers the box, shows ink inside it."""
        for image in [*self.evidence, self.view]:
            if image["path"] == self.view["path"]:
                region = original
            else:
                # Use a crop only if it covers the whole box, and scale the box into it.
                x, y, width, height = image["frame_box"]
                ix, iy, iwidth, iheight = frame
                if not (
                    x <= ix and y <= iy and ix + iwidth <= x + width and iy + iheight <= y + height
                ):
                    continue
                out_width, out_height = image["size"]
                left = (ix - x) * out_width // width
                top = (iy - y) * out_height // height
                right = ((ix + iwidth - x) * out_width + width - 1) // width
                bottom = ((iy + iheight - y) * out_height + height - 1) // height
                region = [left, top, right - left, bottom - top]

            if image["path"] not in self.images:
                with Image.open(safe(self.root, image["path"])) as pixels:
                    self.images[image["path"]] = ImageOps.grayscale(pixels.convert("RGB"))
            if _has_ink_pixels(self.images[image["path"]], region):
                return True
        return False

    def positioned(self, item, block_id):
        """Map the line references of a part or node and check its box.

        A box without visible ink is dropped with a warning; the line reference is kept.
        """
        self.map_ids(item, ("line", "in"))
        if "box" in item:
            original = item["box"]
            frame = self.box(original)
            if self._has_ink(original, frame):
                item["box"] = {
                    "src": self.view["of"],
                    "box": frame,
                    "in": item["in"],
                    "check": "ok",
                }
            else:
                del item["box"]
                self.warnings.append(
                    {
                        "path": f"{block_id}/{item.get('id', 'parts')}.box",
                        "message": _message(
                            self.lang,
                            "kutuda mürekkep doğrulanamadı; satır konumu korundu",
                            "no ink could be verified in the box; the line location was kept",
                        ),
                    }
                )

    def _alternative(self, node, block_id):
        """Map positions inside an alternative of an uncertain node."""
        # Alternatives carry provenance but do not consume addressable node IDs.
        for child, _ in block_math_nodes({"math": node}):
            self.positioned(child, block_id)
            for alternative in child.get("alt", []):
                self._alternative(alternative, block_id)

    def block(self, proposal, block_id, previous=None):
        """Build a stored block with permanent IDs.

        When the block replaces previous, its reading list continues and new math nodes are numbered
        after the old ones, so node IDs are never reused.
        """
        block = deepcopy(proposal)
        block.pop("ref", None)
        block["id"] = block_id
        block["lines"] = [self.reference(ref) for ref in block["lines"]]
        block["readings"] = [*(previous["readings"] if previous else []), self.rid]
        counter = previous["next_node"] if previous else 1
        if "box" in block:
            block["box"] = self.box(block["box"])

        # Inline parts of the block and of every table cell.
        part_lists = [block.get("parts", [])]
        for row in block.get("rows", []):
            row["lines"] = [self.reference(ref) for ref in row["lines"]]
            part_lists.extend(cell["parts"] for cell in row["cells"])
        for parts in part_lists:
            for part in parts:
                self.positioned(part, block_id)
                if part.get("status") == "uncertain":
                    part["readings"] = [self.rid]

        # Number the math nodes and record their references as block/node paths.
        for node, _ in block_math_nodes(block):
            node["id"] = f"n{counter}"
            counter += 1
            if "ref" in node:
                self.refs[node.pop("ref")] = f"{block_id}/{node['id']}"
            self.positioned(node, block_id)
            for option in node.get("alt", []):
                self._alternative(option, block_id)
                option["readings"] = [self.rid]
        block["next_node"] = counter
        return block

    def questions(self, proposal):
        """Store the reader's questions as open questions."""
        for question in proposal.get("questions", []):
            question_id = next(self.question_ids)
            self.refs[question["ref"]] = question_id
            stored = {
                "id": question_id,
                "text": question["text"],
                "status": "open",
                "by": "reader",
                "readings": [self.rid],
            }
            if "target" in question:
                stored["target"] = dict(question["target"])
                self.map_ids(stored["target"], ("line", "block"))
            self.page["questions"].append(stored)

    def reading(self, proposal):
        """Apply a first reading."""
        for line in proposal["lines"]:
            self.add_line(line)
        for block in proposal["blocks"]:
            block_id = next(self.block_ids)
            self.refs[block["ref"]] = block_id
            self.page["blocks"].append(self.block(block, block_id))
        self.questions(proposal)
        if proposal.get("blank"):
            self.page["blank"] = True
            self.page["checks"]["academic_review"] = "done"

    def revision(self, proposal):
        """Apply a targeted reread.

        Its doubts are closed, replaced blocks are rebuilt, and notes on replaced blocks become
        stale. The page then needs another academic review.
        """
        for line in proposal.get("lines", []):
            self.add_line(line)

        doubts = {doubt["id"]: doubt for doubt in self.page["open_doubts"]}
        replacements = {}
        for change in proposal["revisions"]:
            doubts[change["doubt"]]["status"] = "closed"
            if change["action"] == "replace_block":
                replacements[change["target_block"]] = change["block"]

        for index, block in enumerate(self.page["blocks"]):
            block_id = block["id"]
            if block_id in replacements:
                self.page["blocks"][index] = self.block(replacements[block_id], block_id, block)

        # A note about a replaced block may no longer apply.
        for note in self.page["notes"]:
            if note["target"]["block"] in replacements and note.get("status", "active") == "active":
                note["status"] = "stale"
        self.questions(proposal)
        self.page["checks"]["academic_review"] = "pending"

    def review(self, proposal):
        """Apply an academic review: store its notes and handle its transcription doubts.

        Doubts go back to a reader once per run. After that reread, new doubts become open questions
        for the user.
        """
        blocks = {block["id"]: block for block in self.page["blocks"]}
        previous = {note["id"]: note for note in self.page["notes"]}
        for note in proposal["notes"]:
            note_id = next(self.note_ids)
            self.refs[note["ref"]] = note_id
            target = dict(note["target"])
            block = blocks[target["block"]]
            if "node" in target:
                # Keep the node's path and TeX, so the note can still be shown if the
                # node changes later.
                for node, path in block_math_nodes(block):
                    if node["id"] == target["node"]:
                        target.update(
                            path=path, tex=math_tex(node, self.lang, table=block["type"] == "table")
                        )
                        break
            stored = {
                "id": note_id,
                "kind": note["kind"],
                "target": target,
                "text": note["text"],
                "by": "academic_review",
                "readings": list(block["readings"]),
            }
            if "supersedes" in note:
                previous[note["supersedes"]]["status"] = "superseded"
                stored["supersedes"] = note["supersedes"]
            self.page["notes"].append(stored)

        # Earlier doubts are answered by this review; new ones replace them.
        doubts = self.page.setdefault("open_doubts", [])
        for doubt in doubts:
            if doubt["status"] == "open":
                doubt["status"] = "closed"
        remaining = proposal["transcription_doubts"]

        # Send the doubts to a reader if this run has not used its reread yet.
        if remaining and not reread_used(self.root, self.page["page_id"], self.run_id, self.page):
            for doubt in remaining:
                doubts.append(
                    {
                        **doubt,
                        "id": next(self.doubt_ids),
                        "status": "open",
                        "from_reading": self.rid,
                    }
                )
            self.page["checks"]["academic_review"] = "pending"
            return

        # Otherwise each doubt becomes an open question for the user.
        for doubt in remaining:
            target = {
                key: value for key, value in doubt["target"].items() if key in {"block", "line"}
            }
            reason = doubt["reason"]
            question = {
                "id": next(self.question_ids),
                "target": target,
                "text": reason,
                "reason": reason,
                "status": "open",
                "by": "academic_review",
                "readings": [self.rid],
            }
            if "quote" in doubt["target"]:
                quote_label = _message(self.lang, "alıntı", "quote")
                question["quote"] = doubt["target"]["quote"]
                question["text"] += f" ({quote_label}: {question['quote']})"
            self.page["questions"].append(question)
        self.page["checks"]["academic_review"] = "done"


def _has_ink_pixels(image, box):
    """Return whether an image region has enough contrast to contain a mark."""
    x, y, width, height = box
    x1, y1, x2, y2 = floor(x), floor(y), ceil(x + width), ceil(y + height)
    bounds = x1, y1, x2, y2
    inner = image.crop(bounds)
    low, high = inner.getextrema()
    # A range of at least 28 gray levels counts as a mark.
    if high - low >= 28:
        return True
    # A tight, solid dark stroke can have no contrast within its own bounds.
    context = image.crop(
        (max(0, x1 - 4), max(0, y1 - 4), min(image.width, x2 + 4), min(image.height, y2 + 4))
    )
    return context.getextrema()[1] - low >= 28


def _new_page(page_id, view):
    """Return an empty page record for the first reading of a page."""
    return {
        "schema": "ordo.page/0.1",
        "page_id": page_id,
        "sources": [{"src": view["of"], "role": "primary"}],
        "readings": [],
        "lines": [],
        "blocks": [],
        "notes": [],
        "questions": [],
        "open_doubts": [],
        "checks": {"academic_review": "pending"},
    }


def _number_readings(root, page_id, page, lang, warnings):
    """Return the next free reading number, warning about reading files the page does not link."""
    linked = set(page.get("readings", []))
    last = 0
    directory = safe(root, f"pages/{page_id}.readings")
    # Count files that exist on disk too, so an unlinked reading's ID is never reused.
    for path in sorted(directory.glob("r*.json")):
        if re.fullmatch(r"r[1-9][0-9]*", path.stem):
            safe(root, path.relative_to(root))
            last = max(last, int(path.stem[1:]))
            if path.stem not in linked:
                warnings.append(
                    {
                        "path": path.relative_to(root).as_posix(),
                        "message": _message(
                            lang,
                            "sayfa kaydına bağlanmamış okuma korundu",
                            "an unlinked reading was preserved",
                        ),
                    }
                )
    return last + 1


def _commit_one(root, manifest, task, page, next_reading, lang, warnings):
    """Commit the pending proposal of one task.

    A reading that was written before an interruption is recovered instead of committed twice.

    Returns:
        A result with reading_id when committed, or with status and message when skipped.
    """
    run_id, task_id, page_id = task["run_id"], task["task_id"], task["page_id"]
    marker = safe(root, _proposal_path(run_id, task_id, "committed"))

    # The page already links this task's reading: an earlier commit stopped before writing
    # its marker.
    reading_id = _linked_task(root, page, task)
    if reading_id:
        atomic_write(marker, f"{reading_id}\n".encode())
        return {"reading_id": reading_id, "recovered": True}

    path = safe(root, _proposal_path(run_id, task_id))
    closed = safe(root, _proposal_path(run_id, task_id, "closed"))
    if not path.is_file():
        atomic_write(closed, b"missing\n")
        return {
            "status": "missing",
            "message": _message(lang, "işlenmedi (öneri yok)", "not processed (no proposal)"),
        }

    # Validate the stored proposal again: the page or the images may have changed since submit.
    envelope = read_json(path)
    for key in ("run_id", "task_id", "page_id", "role"):
        if envelope.get(key) != task[key]:
            raise Error(
                key,
                _message(lang, "öneri görevle uyuşmuyor", "the proposal does not match the task"),
            )
    proposal = envelope["proposal"]
    # Pre-upgrade submissions may already contain legacy spacing symbols.
    view, evidence = _validate(root, manifest, task, page, proposal, lang, accepted=True)

    # The main agent applies a rotation with rotate, which closes this task.
    schema = proposal["schema"]
    if schema == ROTATION:
        return {
            "status": "needs_rotation",
            "rot": proposal["rot"],
            "message": _message(
                lang, "işlenmedi (döndürme bekliyor)", "not processed (rotation pending)"
            ),
        }
    if schema == READING and page.get("readings"):
        atomic_write(closed, b"already-read\n")
        raise Error(
            "page",
            _message(
                lang,
                "sayfanın kayda geçmiş ilk okuması var",
                "the page already has a committed first reading",
            ),
        )
    if schema == REVISION and reread_used(root, page_id, run_id, page):
        atomic_write(closed, b"reread-used\n")
        raise Error(
            "revisions",
            _message(
                lang,
                "yeniden okuma turu bu çalışmada kullanıldı",
                "the reread round for this run has already been used",
            ),
        )
    # Apply the proposal to the page record.
    page = page or _new_page(page_id, view)
    reading_id = f"r{next_reading}"
    update = ReadingUpdate(root, run_id, page, view, evidence, reading_id, lang, warnings)
    apply = {READING: update.reading, REVISION: update.revision, REVIEW: update.review}
    apply[schema](proposal)

    # Write the reading file, then the page record, then the marker. If the process stops
    # after the page record, the next commit finds the reading through _linked_task; a
    # reading file without a page record is kept, and its ID is not reused.
    header = {
        "mode": "standard",
        "role": task["role"],
        "run": run_id,
        "task": task_id,
        "seen": evidence,
        "started": task["started"],
        "finished": envelope["finished"],
    }
    for key in ("derived_sha256", "pdfium_version"):
        if key in view:
            header[key] = view[key]
    if schema == REVISION:
        header["kind"] = "reread"
    if "model" in envelope:
        header["model"] = envelope["model"]
    raw = {
        "schema": "ordo.reading/0.1",
        "reading_id": reading_id,
        "page_id": page_id,
        "header": header,
        "ref_map": update.refs,
        "proposal": proposal,
    }
    reading_path = safe(root, _reading_path(page_id, reading_id))
    if reading_path.exists():
        raise Error(
            reading_path,
            _message(lang, "okuma kimliği zaten kullanılmış", "reading ID is already in use"),
        )
    write_json(reading_path, raw)
    page["readings"].append(reading_id)
    write_json(safe(root, f"pages/{page_id}.json"), page)
    atomic_write(marker, f"{reading_id}\n".encode())
    return {"reading_id": reading_id, "proposal": path.relative_to(root).as_posix()}


def _commit_review_updates(root, manifest):
    """Save the review statuses set with prepare --review off or unavailable."""
    updates = {}
    for page_id, status in manifest.get("review_updates", {}).items():
        page = page_record(root, page_id)
        if page and not page.get("blank") and page["checks"]["academic_review"] != status:
            page["checks"]["academic_review"] = status
            write_json(safe(root, f"pages/{page_id}.json"), page)
            updates[page_id] = status
    return updates


def commit(root, run_id):
    """Commit the pending proposals of a run while the caller holds the course writer lock.

    First readings are committed first, then rereads, then reviews, each in task order. An error in
    one task is reported and does not stop the others.
    """
    manifest = manifest_for(root, run_id)
    lang = read_json(safe(root, "course.json")).get("ui_lang", "en")
    tasks = [_task(root, manifest, run_id, task_id, lang) for task_id in manifest["tasks"]]
    # Order: first readings (0), rereads (1), reviews (2); then by task number.
    tasks.sort(
        key=lambda task: (
            2 if task["role"] == "academic_review" else int(task.get("reread", False)),
            int(task["task_id"][1:]),
        )
    )
    warnings, committed, skipped, errors = [], [], [], []
    # Next reading number for each page touched in this commit.
    numbers = {}
    for task in tasks:
        task_id, page_id = task["task_id"], task["page_id"]
        identity = {"task_id": task_id, "page_id": page_id}
        try:
            with lock(root, _proposal_path(run_id, task_id, "lock"), "commit", warnings):
                page = page_record(root, page_id)
                if page_id not in numbers:
                    numbers[page_id] = _number_readings(root, page_id, page, lang, warnings)
                if not active(root, run_id, task_id):
                    continue
                try:
                    result = _commit_one(
                        root, manifest, task, page, numbers[page_id], lang, warnings
                    )
                except Error as exc:
                    # A proposal based on an outdated page record can never be committed.
                    if exc.path == "base":
                        atomic_write(
                            safe(root, _proposal_path(run_id, task_id, "closed")), b"stale-base\n"
                        )
                    raise
                if "reading_id" in result:
                    if not result.get("recovered"):
                        numbers[page_id] += 1
                    committed.append({**identity, **result})
                else:
                    skipped.append({**identity, **result})
        except (Error, OSError) as exc:
            # Count the page's readings again, in case a file was written before the error.
            numbers.pop(page_id, None)
            errors.append({**identity, "path": getattr(exc, "path", "commit"), "message": str(exc)})

    updates = _commit_review_updates(root, manifest)
    result = {
        "run_id": run_id,
        "committed": committed,
        "skipped": skipped,
        "review_updates": updates,
        "warnings": warnings,
    }
    if errors:
        result.update(ok=False, errors=errors)
    return result
