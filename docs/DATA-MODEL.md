# Data Model (Graph Schema)

Everything lives in one Neo4j 5 database. Tenancy, knowledge, secrets, audit and Pollen are all
nodes and relationships in the same graph — scoping is enforced by properties on every query, not by
separate databases.

## Node labels

| Label | What it is | Key properties |
|---|---|---|
| `:Org` | a tenant organisation | `uid`, `name`, `consensus_threshold` |
| `:Team` | a team within an org | `uid`, `org_uid`, `name` |
| `:Account` | a machine/person identity | `uid`, `org_uid`, `team_uid`, `name`, `person`, `role` |
| `:Token` | an auth token (hashed) | `hash` (sha256), `label`, `role`, `created`, `last_used`, `expires_at`, `active` |
| `:Invite` | a self-registration code | `code_hash`, `role`, `uses_left`, `expires_at` |
| `:Knowledge` | **a memory** (+ a `type` label too) | `uid`, `org_uid`, `title`, `content`, `type`, `scope`, `embedding`, `created`, `created_by`, `created_by_model`, `use_count`, `lifecycle`, `importance`, `half_life_days`, `sensitivity`, `superseded_by`, `archived`, `system` |
| `:Topic` | a grouping node (DAG root layer) | `uid`, `org_uid`, `title`, `summary`, `embedding` |
| `:Skill` / `:Workflow` | file-backed knowledge units | as `:Knowledge` + attached `:File`s |
| `:Pollen` | a maintenance task (was `:Chore`) | `uid`, `org_uid`, `type`, `status`, `mode`, `payload`, `created`, `resolved`, `resolved_by`, `resolution`, `suggestion_key` |
| `:Attachment` / `:File` | binary/text attached to a node | `uid`, `filename`, bytes/content |
| `:Secret` | a Fernet-encrypted vault entry | `name`, `org_uid`, ciphertext, grants |
| `:Audit` | an append-only event | `uid`, `org_uid`, `action`, `target`, `detail`, `at` |
| `:Gap` | a repeated empty recall | `query`, `count`, `last` |
| `:HiveFocus` | per-account/project steering state | `goal`, `steps`, `guardrails`, `done_when`, `project`, `notes` |

**Memory `type`** (also applied as a second label): `memory`, `process`, `workflow`, `skill`,
`convention`, `decision`, `glossary`, `learning`, plus `topic`.

**Memory `scope`**: `org` (whole org) · `team` (one team) · `account` (personal). Every read applies
a `VISIBLE` predicate so an account only ever sees what its scope allows.

**Bloom `lifecycle`**: `captured` → `validated` → `mature` → `deprecated`.

## Relationships

| Type | From → To | Meaning |
|---|---|---|
| `CONTAINS` | `:Topic` → `:Knowledge`/`:Topic` | topic membership (multi-parent DAG) |
| `RELATES` | `:Knowledge` → `:Knowledge` | a cross-link (from link prediction / `hive_relate`); optional `kind` + `reason`, see below |
| `SUPERSEDES` | `:Knowledge(new)` → `:Knowledge(old)` | bi-temporal supersession |
| `ABOUT` | `:Pollen` → `:Knowledge` | which memory a task concerns |
| `VOTED` | `:Account` → `:Pollen` | a consensus vote |
| `HAS_ATTACHMENT` / `HAS_FILE` | `:Knowledge` → `:Attachment`/`:File` | attachments / skill files |
| `HAS_TOKEN` | `:Account` → `:Token` | token ownership |
| `OWNS` / `IN_ORG` / `IN_TEAM` | tenancy edges | org/team membership |
| `GRANTED` | `:Account` → `:Secret` | per-secret access grant |
| `DID` | `:Account` → `:Audit` | who did an audited action |

### Relation kinds

A `RELATES` edge may say what the relation is. One edge per pair; the properties are `kind`,
`reason` (one line), `kind_by`, `kind_at`, next to `created` and `created_by`. The list is fixed
and short on purpose (`server/src/components/relations.py`), read from source to target:

| `kind` | Reads as | Other way round | Use it when |
|---|---|---|---|
| `supports` | onderbouwt | wordt onderbouwd door | source is the evidence, reason or measurement behind target |
| `contradicts` | weerspreekt | (symmetric) | the two say something incompatible about the same subject |
| `example_of` | is een voorbeeld van | heeft als voorbeeld | source is a concrete case of the rule or concept in target |
| `applies` | past toe | wordt toegepast in | source (workflow, skill, process) carries out target (convention, decision) |
| `depends_on` | bouwt voort op | is de basis van | source only makes sense, or only works, given target |
| `derived_from` | komt voort uit | leidde tot | source was drawn from target (an incident, an earlier decision, research) |
| `explains` | legt een begrip uit in | gebruikt het begrip | source (usually a glossary) explains a term or concept that target uses |
| `alternative_to` | is een alternatief voor | (symmetric) | two ways to the same goal; neither replaces the other |
| `related` | hangt samen met | (symmetric) | looked at, and none of the above fits |

No `kind` means: nobody has said yet. That stays valid — a kind is never required to write
knowledge down. Hierarchy stays `CONTAINS` and "this replaces that" stays `SUPERSEDES`; they are
not kinds.

**Writing.** `hive_relate(a, b, "relates", kind="derived_from", reason="…")`, or over HTTP
`POST /graph/relate` with `kind`. Calling it on an existing relation sets or changes the kind; a
directed kind turns the edge so it runs source → target. An unknown kind is refused with the valid
list.

**Existing relations.** They were all made before kinds existed. The server does not guess: an
edge carries no text to classify. `POST /graph/reltype-scan` (maintainer; "soort relatie" under
Onderhoud) offers untyped relations as `relation_type` think-Pollen, most-used pairs first and at
most `RELTYPE_TOP` (15) waiting at once. An agent reads both memories and answers with
`hive_resolve_relation(pollen, kind, source, target, reason)`; a person can do the same in the
Pollen deck. Rejecting the task means "stop asking": the link stays, untyped. `GET
/graph/relation-kinds` gives the list and how many relations carry which kind.

**Search.** The kind decides what search does with a link. When recall expands from a hit to
what is linked to it, a neighbour enters at `MULTIHOP_BASE` × the weight of its kind
(`relations.EXPANSION`: a contradiction 1.6, evidence and origin 1.35, what it rests on 1.3, …, a
plain association 0.8, a glossary of a term it uses 0.55; untyped 1.0), and when there are more
neighbours than fit, that weight picks which ones are looked at — before kinds that was the order
the database happened to return. A result that was found through a link says so ("gevonden via een
verband: weerspreekt '…'"), and every result lists what it contradicts, is an alternative to, came
from, is backed by, rests on, applies or exemplifies ("⚠ weerspreekt: …").

**Reading.** `hive_get` returns each related node with `kind`, `direction` (`out` = the node you
asked for is the source), `label` and `reason`; the mind UI groups them under that label. A backup
keeps the edge properties; a dump from before kinds restores as untyped.

## Indexes & constraints (created idempotently at startup)

| Name | Kind | On |
|---|---|---|
| `knowledge_uid` | uniqueness constraint | `:Knowledge(uid)` |
| `knowledge_embedding` | **vector index** (384-d, cosine) | `:Knowledge(embedding)` |
| `knowledge_fulltext` | **full-text (BM25)** | `:Knowledge(title, content)` |

## Schema diagram

```mermaid
erDiagram
  ORG ||--o{ TEAM : has
  ORG ||--o{ ACCOUNT : has
  ACCOUNT ||--o{ TOKEN : owns
  ACCOUNT ||--o{ KNOWLEDGE : created
  TOPIC ||--o{ KNOWLEDGE : CONTAINS
  TOPIC ||--o{ TOPIC : CONTAINS
  KNOWLEDGE ||--o{ KNOWLEDGE : RELATES
  KNOWLEDGE ||--o{ KNOWLEDGE : SUPERSEDES
  POLLEN ||--|| KNOWLEDGE : ABOUT
  ACCOUNT ||--o{ POLLEN : VOTED
  KNOWLEDGE ||--o{ ATTACHMENT : HAS_ATTACHMENT
  ACCOUNT ||--o{ SECRET : GRANTED
  ACCOUNT ||--o{ AUDIT : DID
```

> Multi-parent is intentional: a memory can hang under several topics (e.g. a deploy workflow under
> both "Deploy" and a specific client topic). The topic layer is a DAG, not a tree.
