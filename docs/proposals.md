# Submit and commit proposals

Run `ingest` to register source pages and `prepare --pages <page-id>` to create a reading task. Use the task's run ID, task ID, page ID, and role with `submit`:

```sh
python ordo.py submit --course /path/to/course --run <run-id> --task <task-id> --page <page-id> --role reader --file /path/to/ordo/drafts/<run-id>-<task-id>.json
```

Role agents write proposals to the repository's `drafts/` folder, which git ignores, and pass the absolute path. Without `--file`, `submit` reads the proposal from standard input. Prefer `--file`: Windows PowerShell 5.1 pipes text to programs as ASCII and silently replaces characters such as `ü`, `ı`, and `∫` with `?`.

A reader proposal uses one line record per physical line and one block per logical unit. Here is a minimal paragraph example. Replace the view path and pixel coordinates with values from the task and its source image.

```json
{
  "schema": "ordo.proposal.reading/0.1",
  "view": "work/run_example/view/pg_example.png",
  "lines": [
    {
      "ref": "L1",
      "box": [60, 165, 240, 46],
      "hint": {"where": "top line", "near": [null, null], "target": "Introduction"}
    }
  ],
  "blocks": [
    {
      "ref": "B1",
      "type": "paragraph",
      "lines": ["L1"],
      "parts": [{"t": "text", "v": "Introduction"}]
    }
  ],
  "questions": [],
  "seen": ["work/run_example/view/pg_example.png"]
}
```

- Temporary references use an uppercase letter followed by digits and are scoped to the proposal. When a task references an existing page record, use its permanent IDs for existing objects and temporary references for new objects.
- Write boxes as `[x, y, width, height]` in working-image pixels. The `view` path matches the path accepted by `crop --view`. Include inspected crops in `seen`.
- Write a derivative prime as its own `sym` (`′`, or `″` for a double prime) directly after its base, not as an exponent.
- Use `line` on an inline part to mark where a new physical line starts within a block. Math nodes can use `row`, `sym`, `sup`, `sub`, `frac`, or `sqrt`. Use `status: "uncertain"` with distinct alternatives in `alt` when the image supports multiple readings. Use `illegible` for unreadable marks and `unrepresentable` with `raw` for a visible form the schema cannot represent.
- Academic review proposals use `ordo.proposal.review/0.1` and identify their base through `base.page_id` and `base.readings`. Notes use `suggestion` or `source_error`. A review can return `transcription_doubts` for targeted rereading.
- A targeted reread uses `ordo.proposal.revision/0.1` and identifies each doubt with a `confirm` or `replace_block` action. A rotation proposal uses `ordo.proposal.rotation/0.1` with a relative clockwise angle. The `rotate` command accepts the resulting absolute angle.

Run `commit --run <run-id>` to save accepted readings. The reading files retain proposals and reference mappings, and page records contain the current committed content. Run `render` after the final commit to produce Markdown.

The executable validators are in [proposal.py](../ordo_core/proposal.py). Synthetic payloads used by the automated tests are in [transcription.json](../tests/fixtures/transcription.json). They include Turkish text to exercise source-language preservation.
