# Ordo

Ordo turns photographs of handwritten course notes, whiteboards, and PDF pages into Markdown with LaTeX math. You run it inside an AI coding agent: the agent reads each page image, and the Ordo command-line tool prepares the images, checks every proposed transcription, and writes the result.

- Each page keeps a link to its original photo or PDF page.
- Math is written as LaTeX; the source language and notation are preserved.
- Marks the agent cannot read with confidence stay visible as open questions instead of being guessed.
- A separate reviewer agent adds academic notes, such as a likely error in the source, without changing the transcription.

**Status:** Early release (0.1). Transcription works end to end. Ordo can [save corrections for Markdown output](#proofreading). Editing the underlying page records through chat and exporting LaTeX documents are planned.

## Requirements

- Python 3.11 or later.
- An agent harness that can view images and run commands: [Claude Code](#claude-code), [Codex](#codex), or [Antigravity](#antigravity). The repository ships agent definitions for all three.

## Quick start

1. Clone the repository and install the dependencies in a virtual environment:

   ```sh
   git clone https://github.com/siracyucel/Ordo.git ordo
   cd ordo
   python -m venv .venv
   ```

   Activate the environment with `.venv\Scripts\Activate.ps1` in PowerShell or `source .venv/bin/activate` on macOS and Linux, then run:

   ```sh
   python -m pip install -r requirements.txt
   python ordo.py --help
   ```

2. Create a course folder with an `input/` directory and copy the course's files into it. Ordo accepts JPEG, single-frame PNG or WebP, and PDF. The `courses/` directory is ignored by git:

   ```text
   courses/
   └── linear-algebra/
       └── input/
           ├── week1.jpg
           └── week2.pdf
   ```

3. Open the repository folder in your harness, as described below, and ask:

   > Follow the Ordo workflow in `docs/workflow.md` to transcribe the sources in `courses/linear-algebra`.

   Ordo's own page headings, status lines, and messages are in English by default. Add "with Turkish labels" to the request to get them in Turkish. The transcription always keeps the source language.

4. Open `courses/linear-algebra/output/notes.md`.

## Use with your harness

The main agent follows [the workflow](docs/workflow.md). It gives each page to a reader agent and each transcribed page to a separate reviewer agent. These role agents use their own, lighter model settings, so they do not inherit the model and effort of your main session. [Role agents](docs/agents.md) describes them in detail.

### Claude Code

1. Start Claude Code in the repository folder and accept the workspace trust prompt.
2. Type `/ordo courses/linear-algebra`, or use the request from the quick start.

Readers run on Sonnet at medium effort and reviewers on Opus at low effort. For a course folder outside the repository, add it with `/add-dir`. In the default permission mode, Claude Code asks before each Ordo command and file write; auto mode runs them without prompts.

### Codex

1. Open the repository folder in the Codex app, CLI, or IDE extension, and mark it as a trusted project. Codex skips the project's `.codex/` folder, and with it the role agents, until you do.
2. Type `$ordo courses/linear-algebra`, or use the request from the quick start.

Readers and reviewers run on GPT-6.2 Sol, at medium and high effort. Keep the course under `courses/`: in the default `workspace-write` sandbox, writing to a folder outside the repository can require approval.

### Antigravity

1. Open the repository folder as the workspace.
2. Use the request from the quick start.

Readers and reviewers use the `flash` model tier. With a Gemini 4 main model it runs Gemini 4 Hydrogen at High effort, in both regular and Orchestrator chats. Antigravity has no per-agent effort setting, and the Orchestrator's Executor Model setting does not apply to these agents.

## Output

Each course gets one Markdown file, `output/notes.md`. Every page starts with a heading, a link to its source, and the review status:

```markdown
# linear-algebra

## Page 1 · week1.jpg

Source: [week1.jpg](../input/week1.jpg)

**Academic review:** Done
```

Diagrams are saved as images in `output/assets/`. Move the whole course folder to keep the links working. If you edit `notes.md` by hand, the next run keeps your file and writes the new result to `output/notes.new.md`.

## Command line

The agent runs these commands for you. Each takes `--course <folder>` and prints JSON. Run `python ordo.py <command> --help` for all options.

| Command | Purpose |
| --- | --- |
| `ingest` | Registers the files in `input/`. Options set the course title (`--label`), the label language (`--ui-lang en` or `tr`, English by default), and the PDF pages to process (`--pages`). |
| `rotate` | Sets the rotation of a sideways page. |
| `prepare` | Creates reading, review, or reread tasks with working images. |
| `crop` | Cuts a detailed region from the original source for a reader. |
| `submit` | Validates a proposal and stores it. Reads a UTF-8 JSON file given with `--file`, or standard input. |
| `commit` | Saves accepted proposals to the page records. |
| `render` | Writes `output/notes.md`. |

A course folder holds `course.json`, the page records in `pages/`, run data in `work/`, and the results in `output/`. The `.ordo/` directory contains locks and page images derived from PDFs. Do not edit these by hand. Proposal formats are described in the [proposal guide](docs/proposals.md).

## Proofreading

To correct a block and its academic notes together, save a UTF-8 JSON array in a separate file such as `corrections.json`. Use the page and block IDs from the page record. Copy the original block Markdown and its academic notes from the uncorrected output.

```json
[
  {
    "page": "pg_9c1e4a7b20",
    "block": "b01",
    "before": "$$\nx\n$$",
    "after": "$$\nx=1\n$$",
    "review": {
      "before": ["> **AI suggestion:** Check the value of x."],
      "after": ["> **AI suggestion:** The next line confirms x=1."]
    },
    "resolved_questions": ["q1"]
  }
]
```

```sh
python ordo.py render --course courses/MAT201 --proofreading corrections.json
```

- Include each page and block pair once. A new entry replaces the entire saved correction for that pair. For a review-only edit, keep the block's `before` and `after` identical.
- Omit `review` to leave academic notes untouched. If included, both lists must contain the complete set of visible academic notes in order. Each entry must be a single nonempty Markdown quote starting with `>` followed by a space. Use an empty `before` list to add notes where none exist or an empty `after` list to remove all notes.
- Ordo adapts standard academic note labels to the selected UI language. The block Markdown, quoted material, note text and order must still match exactly. Ordo does not translate the content.
- Optionally list question IDs in `resolved_questions` to hide those questions on the page while the correction applies.

Ordo saves accepted corrections in `output/.ordo/proofreading.json` and reuses them on later renders. Page records stay unchanged. If the original block or a supplied review no longer matches, Ordo rejects a new submission before publishing. On a regular render it skips the entire outdated correction, reports a warning and shows the current source content and open questions.

## Previewing math

Ordo writes numbered equations, piecewise functions, matrices, determinants, grouped equations, labeled braces and vector accents as LaTeX. See [structured math](docs/proposals.md#equations-and-structured-math) for examples. A printed number becomes a display tag or a parenthesized number after a margin formula. Function arguments remain part of the expression.

In math, an unreadable mark appears as `\text{[illegible]}`. Competing readings retain their double brackets. Ordo escapes unsupported source descriptions and keeps them visible. Recheck an old description against the image before replacing it with structured math.

Re-rendering handles historical `\quad` spacing without a new reading. Ordo also checks pre-upgrade corrections against the exact older rendering of the current block and any supplied reviews. If neither version matches, the normal stale-correction rules apply.

## Development

Install the development tools, then format, lint, and test:

```sh
python -m pip install --group dev
ruff format .
ruff check .
python -m unittest discover -s tests -v
```

`python -m pip install --group dev` needs pip 25.1 or later. Markdown is checked with `npx markdownlint-cli2`. The style rules are in `pyproject.toml`, `.markdownlint-cli2.jsonc`, and `.editorconfig`.

The real-source acceptance test runs only when the `ORDO_ACCEPTANCE_DIR` environment variable points to a local acceptance dataset; otherwise it is skipped. The other tests use synthetic inputs, including Turkish text to check that the source language is preserved. Instructions for coding agents are in [AGENTS.md](AGENTS.md).

## License

The code and documentation are licensed under [Apache-2.0](LICENSE). Course inputs and the images derived from them belong to their respective rights holders.
