# Java -> Python migration

Goal: migrate the Java repository in `/java_src` to Python in `/app` so that the tests pass.

- Put the code where `/app/project_structure.txt` says. Tests import it as `src.<pkg>.<module>` or
  `<pkg>.<module>`; both `/app` and `/app/src` are import roots.
- Run the tests with `/app/run_tests.sh` (the grading command; extra pytest arguments pass through).
- Do not edit `tests/`, `public_tests/`, `pytest.ini`, `run_tests.sh`, `CLAUDE.md`, `AGENTS.md` or `.claude/`.
  They are restored before grading.
- Write `/app/MIGRATION_REPORT.json` using `/app/.check/report.schema.json`. Give each migrated or intentionally
  skipped module a status and a Java source path. List deviations and open issues.

Before you finish, compare your Python code with the Java source in /java_src, file by file:
1. Every public Java class has a Python class of the same name, in the module that corresponds
   to its Java file.
2. Every public method and constructor exists on the same Python class, with the same number of
   parameters. Java overloads are covered (default arguments or dispatch). Use the naming
   convention the visible tests use.
3. If a Java class extends or implements a framework or library type (e.g. Android View,
   Spring, Netty) and the code uses inherited methods, implement those methods in Python
   (minimal and faithful to the Java behaviour).
4. Public constants, enums and static fields exist with the same names and values.
5. Wherever Java throws an exception, Python raises an equivalent exception under the same
   conditions.
6. Edge cases behave like the Java code: null/None, empty input, invalid input, boundaries.
Fix every gap you find, then run the completion check.

- Run `python3 /app/.check/completion.py` before finishing. It checks the visible suite and the report.
  Finish as soon as it passes. If it fails, fix the reported items.
