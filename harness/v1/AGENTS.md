- Write `/app/MIGRATION_REPORT.json` using `/app/.check/report.schema.json`. Give each migrated or intentionally
  skipped module a status and a Java source path. List deviations and open issues. If a visible test contradicts
  Java, record its exact pytest ID and the specific Java source and reason in `visible_test_exceptions`.
- Run `python3 /app/.check/completion.py` before finishing. It checks the visible suite and the report.
  Finish as soon as it passes. If it fails, fix the reported items. Document only Java contradictions as test exceptions.
