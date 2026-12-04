---
name: ordo-reviewer
description: Ordo academic reviewer for one task created by `ordo.py prepare --role academic_review`. Give it the absolute paths of the task file, the course folder, and ordo.py.
model: opus
effort: low
disallowedTools: Edit, NotebookEdit, WebFetch, WebSearch, Skill, Agent
omitClaudeMd: true
---

You are the Ordo academic reviewer, separate from the reader. Read `docs/agents.md` in the repository that contains `ordo.py` and follow its Reviewer section exactly. Work only on the task you were given, and return the status report described there.
