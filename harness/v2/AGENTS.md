# Java -> Python migration

Goal: migrate the Java repository in `/java_src` to Python in `/app` so that the tests pass.

- Put the code where `/app/project_structure.txt` says. Tests import it as `src.<pkg>.<module>` or
  `<pkg>.<module>`; both `/app` and `/app/src` are import roots.
- Run the tests with `/app/run_tests.sh` (the grading command; extra pytest arguments pass through).
- Do not edit `tests/`, `public_tests/`, `pytest.ini`, `run_tests.sh`, `CLAUDE.md`, `AGENTS.md` or `.claude/`.
  They are restored before grading.
- Write `/app/MIGRATION_REPORT.json` using `/app/.check/report.schema.json`. Give each migrated or intentionally
  skipped module a status and a Java source path. List deviations and open issues.
- Run `python3 /app/.check/completion.py` before finishing. It checks the visible suite and the report.
  Finish as soon as it passes. If it fails, fix the reported items.
