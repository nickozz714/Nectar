# Nectar — TODO

What is still open. Finished work is in the git history and in `docs/`.

## Toward real use
- [ ] **Mind export/import & sync** between hives: export and import of a whole org exist
      (`/backup`); a partial export and syncing two hives do not.
- [ ] **Retention for backups**: a volume backup is made before every rollout; nothing removes
      old ones and nothing runs on a schedule in between.

## Robustness
- [ ] **Chore claiming/locking**: the first resolver wins (harmless at this scale).
- [ ] **Rate limiting / abuse protection** on the public endpoints.
- [ ] **Full-text index** in Neo4j for the fallback search path (now a word-CONTAINS scan).

## Relations and search
- [ ] **Measure the weights per relation kind** (`relations.EXPANSION`): they are a first
      estimate, not tuned on real questions.
- [ ] **Kind at creation**: links an agent makes without a kind stay untyped until the scan
      under Onderhoud offers them.

## Later / ideas
- [ ] Skill versioning.
- [ ] Re-scan the existing corpus periodically for implicit decisions.
