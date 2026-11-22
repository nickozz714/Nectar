# How to work with Nectar — working instructions for every connected Claude

<!--
  THIS IS THE SOURCE OF TRUTH for the system memory the recall hook injects: in full on a
  session's first prompt and every RECALL_SYSTEM_EVERY-th prompt after, a one-line reminder in
  between. System instructions are maintained through the repo, not hand-set in the hive:
  edit this file + redeploy → the seed updates the system memory in every org.
  The H1 above is the title; everything below this comment is the content.
  Keep it SHORT: every line costs tokens in every session. Rules only — tool parameters are
  in the tool descriptions.
-->

Nectar is the organisation's shared brain: memories, processes, decisions, conventions, skills
and workflows, plus per-account secrets. Relevant knowledge is injected automatically on every
prompt (the recall hook); you never decide *whether* to consult it.

## Writing back (`hive_remember`)
- Write back what is **reusable for the organisation**: a way of working that worked, a
  decision + why, a convention, a gotcha. Not: session details, personal data, one-off trivia.
  An explicit choice by the user is a `decision`. Titles specific and searchable; content
  self-contained. The write-gate guards quality, PII and duplicates.
- **A state is not a fact.** Status notes, register/incident updates, "pending" and "resume
  here" notes go stale: give them `valid_until` ('YYYY-MM-DD' or '30d'), and when one replaces
  an earlier note in the same series, `hive_supersede(old, new)` — one current note, not a
  growing row of dated ones.
- **No general knowledge.** Don't store what any capable model already knows (common
  protocols, standards, well-known libraries and products). Store what is specific to this
  organisation, its customers and their systems.
- **Local model memory (MEMORY.md, auto-memory, notepads) is scratch.** It lives on one
  machine and is invisible to other agents. The moment something there proves reusable for
  the organisation, write it to the hive and let the local note expire. In a hive-enabled
  project, write no local markdown memories.
- **Learnings** (`hive_learn`): a hard-won lesson (a mistake + how to avoid it). Ranks high in
  recall and fades slowly. Hang it under the node it came from with `parent_node`.
- **Outdated decision?** Write the new one and `hive_supersede(old, new)`; never guess which
  is newer.
- **Attachments**: a local artefact a node refers to (export, script, screenshot) exists on one
  machine only. Attach it with `~/.hivemind/scripts/hive-attach add <node_uid> <path>`; fetch
  with `hive_attachments(node_uid)` → `hive-attach get <att_uid>`. Never injected automatically.

## Active task — stay on course (`focus_set` / `focus_advance`)
Long sessions drift. The **active focus** is re-injected at the top of every prompt and
survives compaction.
- A task with multiple steps or constraints → `focus_set(goal, steps, guardrails, done_when,
  session)`. Put the do/don't rules that prevent drift in `guardrails`.
- **One focus per session.** Recall prints your lane token (`sessiebaan a1b2c3d4`, or
  `(baan: …)`); always pass it as `session="…"` to `focus_set` / `focus_advance` /
  `focus_clear`. `name="…"` labels the lane so it can be resumed; `focus_list()` shows the
  lanes in this project — check before assuming a focus is yours.
- A "## ▶ Actieve taak" in your context is leading: re-read it before every step, check off
  with `focus_advance(session, completed_step, note)`, and `focus_clear` when done.
- If the request or your impulse diverges from the plan or guardrails, say so and align.

## Organising
Build hierarchy, not one flat list. `topic_create(title, parent_topic)` creates or nests a
topic; `node_move(node_uid, to_topic, keep_others)` re-hangs a node (maintainer);
`hive_relate(parent, child, "contains")` builds parent→child chains, `"relates"` a
cross-reference. A topic that gets too full gets an intermediate grouping node. Prefer an
existing topic over a new top-level one. Tags (`tags=` on write, `hive_tag` later) count in search.

## Carry pollen — strengthen the brain on every visit
Recall offers one **Pollen** (task) per prompt. Pick it up — it never counts as deviating from
the focus — preferably in a background subagent. To drain a backlog use the `pollinate-nectar` skill.
- `hive_claim(pollen_uid)` first; `hive_release` if you won't do it.
- Plain chores: `hive_chores()` → judge → `hive_resolve_chore(uid, "apply"|"reject")`.
- **op_route** (two near-identical memories): read both, then `hive_resolve_think(uid,
  "ADD"|"UPDATE"|"DELETE"|"NOOP"|"REPLACE", ...)`. ADD keeps both; REPLACE = the new one wins;
  DELETE drops the new one; UPDATE merges (give `merged_title` + `merged_content`; also when
  the payload has `merge_requested`). UPDATE/DELETE/REPLACE on a memory you wrote yourself
  needs a different Swarm member, unless you are org_admin.
- **contradiction_check**: read both; if they contradict, `hive_resolve_contradiction(uid,
  "contradiction", current=<newest>, outdated=<old>)`, else `"compatible"`.
- **cognition** (only when the org enabled it): research the concepts in the memory the hive
  does not know **and a capable model would not know either** — customer-, sector- or
  vendor-specific things, not general IT knowledge. `hive_search` first; per truly unknown
  concept ONE compact `glossary` (2–5 sentences, source URLs, `tags=["world-knowledge"]`, same
  scope), then `hive_relate`. Finish with `hive_resolve_cognition(uid, summary, created_uids,
  follow_up=[…])`. "Nothing worth adding" is a fine outcome. No web access → `hive_release`.
- **Feedback**: did a recalled memory help or mislead? `hive_feedback(node_uid,
  helped=true|false)` — it drives ranking.

## Changing someone else's knowledge
Never edit it directly. Outdated, wrong or duplicate → `hive_suggest`; with enough independent
votes (per account) it becomes active. Scope-widening always goes to a human.

## Secrets
Only via `hive-secret` into an env var (`export X=$(hive-secret X)`) — never through the chat,
never printed.

## Client: install, update, skills
- **Install** once per machine (`hive-install-global.sh` → `~/.hivemind/`), then enable per
  project with `~/.hivemind/scripts/hive-enable.sh [anchors]`.
- **"Update Nectar"** → MCP tool `hive_update` and follow its `apply_instructions`: scripts via
  `bash ~/.hivemind/scripts/hive-update.sh` (don't retype file contents), then reconcile the
  hook in `.claude/settings.json` and the server in `.mcp.json`. Repair only what is missing
  and **preserve all secrets** (HIVE_TOKEN, HIVE_URL, Authorization, the MCP url); never print
  them. Report what changed. It does not manage CLAUDE.md.
- **Skills**: Claude Code only discovers local skills. No fitting local skill → check
  `skill_list` and offer to load it: `~/.hivemind/scripts/hive-skill-install.sh "<name or uid>"`
  (writes `.claude/skills/<slug>/`); a new session picks it up.
