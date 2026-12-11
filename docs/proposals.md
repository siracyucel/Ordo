# Submit and commit proposals

Run `ingest` to register source pages and `prepare --pages <page-id>` to create a reading task. Use the task's run ID, task ID, page ID, and role with `submit`:

```sh
python ordo.py submit --course /path/to/course --run <run-id> --task <task-id> --page <page-id> --role reader --file /path/to/ordo/<draft_dir>/proposal.json
```

Create the task's `draft_dir` under the repository root. Keep helper files and `proposal.json` in this directory and pass the absolute proposal path. Without `--file`, `submit` reads the proposal from standard input. Prefer `--file`: Windows PowerShell 5.1 pipes text to programs as ASCII and silently replaces characters such as `ü`, `ı`, and `∫` with `?`.

For new academic reviews, include `seen` with the task's relative view path and any inspected crop paths. Submit `image_code` as the six-digit string printed below the page, including leading zeros. These fields apply even when both `notes` and `transcription_doubts` are empty. Write `questions[].text` and `transcription_doubts[].reason` in the task's `context.ui_lang`, preserving original quotations.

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
- Use `line` on an inline part to mark where a new physical line starts within a block. Use `status: "uncertain"` with distinct alternatives in `alt` when the image supports multiple readings. Use `illegible` for unreadable marks and `unrepresentable` with `raw` for a visible form the schema cannot represent.
- Academic review proposals use `ordo.proposal.review/0.1` and identify their base through `base.page_id` and `base.readings`. Notes use `suggestion` or `source_error`. A review can return `transcription_doubts` for targeted rereading.
- A targeted reread uses `ordo.proposal.revision/0.1` and identifies each doubt with a `confirm` or `replace_block` action. A rotation proposal uses `ordo.proposal.rotation/0.1` with a relative clockwise angle. The `rotate` command accepts the resulting absolute angle.

Run `commit --run <run-id>` to save accepted readings. The reading files retain proposals and reference mappings, and page records contain the current committed content. Run `render` after the final commit to produce Markdown.

The executable validators are in [proposal.py](../ordo_core/proposal.py). Synthetic payloads used by the automated tests are in [transcription.json](../tests/fixtures/transcription.json). They include Turkish text to exercise source-language preservation.

## Equations and structured math

An equation block may carry an optional `label` for a printed equation number. Copy digits, any dotted numeric sections, and an optional final ASCII letter. Omit the surrounding parentheses. Ordo renders `label: "4a"` as `\tag{4a}` in display math and as `(4a)` after inline math in a margin block.

```json
{"ref":"B1","type":"equation","lines":["L1"],"label":"4a","math":{"row":[{"sym":"x"},{"sym":"="},{"sym":"0"}]}}
```

For an expression such as `f(3)`, keep the parentheses and the argument in the math tree. Use the label only when the number labels the equation itself. Omit TeX spacing such as `\quad` from new proposals. Ordo still renders historical records that used `sym` for that spacing.

A math node uses one content field. Use `sym` for individual symbols and recognized names such as `cos`, `row` for ordered mathematical items, and `text` for literal words inside an expression. Use `sup`, `sub`, `frac`, and `sqrt` to preserve script, fraction, and radical structure.

Use `cases` for piecewise expressions. Record branches in source order. Each branch has a math node in `value` and may have a math node in `condition`. Preserve the original wording of written conditions and omit the condition field when no condition appears in the source.

```json
{
  "cases": [
    {"value":{"sym":"x"},"condition":{"row":[{"sym":"x"},{"sym":"≥"},{"sym":"0"}]}},
    {"value":{"row":[{"sym":"−"},{"sym":"x"}]},"condition":{"text":"aksi halde"}}
  ]
}
```

Use `matrix` with nonempty `rows` of equal length and a `delimiter` of `none`, `round`, `square`, or `curly`. Use `determinant` with square `rows` for determinant bars. Each cell is a math node. Verify row order, column order, and signs against the image and mark unreadable cells with their usual status and line reference.

```json
{"determinant":{"rows":[[{"sym":"a"},{"sym":"b"}],[{"sym":"c"},{"sym":"d"}]]}}
```

Use `group` for ordered lines that share a left or right curly brace. Use `underbrace` or `overbrace` with separate `body` and `label` nodes for a horizontal brace with a label. Use `vector` or `hat` with a `body` containing precisely the expression covered by the accent.

```json
{
  "group": {
    "side": "right",
    "lines": [
      {"vector":{"body":{"row":[{"sym":"P"},{"sym":"Q"}]}}},
      {"underbrace":{"body":{"sym":"x"},"label":{"text":"sabit"}}}
    ]
  }
}
```

For an academic note or a transcription doubt, target a committed block and optionally a node within it. For example, `{"block":"b01","node":"n4"}` can identify a branch condition or matrix cell. Read the actual IDs in the task's page record. The IDs in this example are illustrative.
