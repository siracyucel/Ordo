# Ordo

Ordo turns course photographs and PDF pages into Markdown linked to the original sources. Models read the images. Only `ordo.py` writes course records.

## Transcribing a course

- Follow [docs/workflow.md](docs/workflow.md) step by step. Ask for the course folder if it was not given, and pass the same `--course` path to every command.
- Assign one reader per reader task and a separate reviewer per academic review task. Use the predefined role agents listed in [docs/agents.md](docs/agents.md): `ordo-reader` and `ordo-reviewer` in Claude Code and Antigravity, `ordo_reader` and `ordo_reviewer` in Codex. Do not override their model when spawning them.
- Submit proposals from UTF-8 files with `submit --file <path>`. Do not pipe JSON through a shell.
- Never edit `course.json`, `pages/`, `work/`, `output/`, or `.ordo/` by hand, and never give a role agent the original PDF or its text layer.

## Developing Ordo

- Python 3.11+. Install the dependencies with `python -m pip install -r requirements.txt` and the development tools with `python -m pip install --group dev` (pip 25.1 or later).
- Format and lint Python with `ruff format .` and `ruff check .`. The rules are in `pyproject.toml`.
- Give every module, class, and function a docstring in Google style: a one-line summary, then details only when the behavior is not obvious. Write comments to explain why, not what the code says. Separate the logical steps inside a function with one blank line.
- Lint Markdown with `npx markdownlint-cli2`. The rules are in `.markdownlint-cli2.jsonc`: one paragraph per line, `-` for lists, and a language on every code block.
- `.editorconfig` sets UTF-8, LF line endings, and a final newline for every file.
- Run the tests with `python -m unittest discover -s tests -v`.
