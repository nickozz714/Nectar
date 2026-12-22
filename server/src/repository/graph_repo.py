from __future__ import annotations

import re

from neo4j import Session

from src.components import relations
from src.authentication.deps import AuthedAccount

KNOWLEDGE_TYPES = {
    "topic": "Topic",
    "memory": "Memory",
    "process": "Process",
    "workflow": "Workflow",
    "skill": "Skill",
    "convention": "Convention",
    "decision": "Decision",
    "glossary": "Glossary",
    "learning": "Learning",
}
# Learnings and conventions/decisions are durable — their value is stability, so they decay slowly.
# Skills and their process steps too: a way of working stays valid however long ago it was last
# run, and with the fast half-life a skill nobody used for two months sank out of recall entirely.
STABLE_TYPES = {"convention", "decision", "learning", "skill", "process", "workflow"}

# Visibility: org-wide, own team, or own account. Comparisons with NULL are falsy in Cypher.
VISIBLE = (
    "(n.scope = 'org' "
    "OR (n.scope = 'team' AND n.team_uid = $acc_team) "
    "OR (n.scope = 'account' AND n.account_uid = $acc_uid))"
)


def _acc_params(account: AuthedAccount) -> dict:
    return {"org_uid": account.org_uid, "acc_team": account.team_uid, "acc_uid": account.uid}


def node_to_dict(node) -> dict:
    data = dict(node)
    data.pop("embedding", None)
    data["labels"] = [l for l in node.labels if l != "Knowledge"]
    return data


def anchor_descendant_uids(session: Session, account: AuthedAccount, anchors: list[str]) -> set[str]:
    """Resolve anchor topic titles to the set of uids of the topics and all their descendants."""
    result = session.run(
        """
        MATCH (t:Topic {org_uid: $org_uid})
        WHERE toLower(t.title) IN $titles
        MATCH (t)-[:CONTAINS*0..]->(n:Knowledge)
        RETURN DISTINCT n.uid AS uid
        """,
        titles=[a.strip().lower() for a in anchors if a.strip()],
        **_acc_params(account),
    )
    return {r["uid"] for r in result}


def vector_candidates(
    session: Session, account: AuthedAccount, qvec: list[float], k: int, allowed: list[str] | None
) -> list[tuple[dict, float]]:
    result = session.run(
        f"""
        CALL db.index.vector.queryNodes('knowledge_embedding', $k, $qvec)
        YIELD node AS n, score
        WHERE n.org_uid = $org_uid AND coalesce(n.archived, false) = false AND {VISIBLE}
          AND ($allowed IS NULL OR n.uid IN $allowed)
        RETURN n, score
        """,
        k=k,
        qvec=qvec,
        allowed=allowed,
        **_acc_params(account),
    )
    return [(node_to_dict(r["n"]), float(r["score"])) for r in result]


def text_candidates(
    session: Session, account: AuthedAccount, query: str, allowed: list[str] | None, limit: int = 50
) -> list[tuple[dict, float]]:
    """Fallback when embeddings are off: word-based matching, ranked by hit ratio."""
    words = [w for w in query.lower().split() if len(w) > 2]
    if not words:
        words = [query.lower()]
    result = session.run(
        f"""
        MATCH (n:Knowledge {{org_uid: $org_uid}})
        WHERE coalesce(n.archived, false) = false AND {VISIBLE}
          AND ($allowed IS NULL OR n.uid IN $allowed)
        WITH n, size([w IN $words WHERE toLower(n.title) CONTAINS w
                                     OR toLower(n.content) CONTAINS w]) AS hits
        WHERE hits > 0
        RETURN n, toFloat(hits) / size($words) AS score
        ORDER BY score DESC LIMIT $limit
        """,
        words=words,
        allowed=allowed,
        limit=limit,
        **_acc_params(account),
    )
    return [(node_to_dict(r["n"]), float(r["score"])) for r in result]


def touch_nodes(session: Session, uids: list[str]) -> None:
    """Touch-on-read: every retrieval rejuvenates the memory."""
    if not uids:
        return
    session.run(
        """
        MATCH (n:Knowledge) WHERE n.uid IN $uids
        SET n.last_used = timestamp(), n.use_count = coalesce(n.use_count, 0) + 1
        """,
        uids=uids,
    )


def get_node(session: Session, account: AuthedAccount, uid: str) -> dict | None:
    record = session.run(
        f"""
        MATCH (n:Knowledge {{uid: $uid, org_uid: $org_uid}})
        WHERE {VISIBLE}
        OPTIONAL MATCH (p:Knowledge)-[:CONTAINS]->(n)
        OPTIONAL MATCH (n)-[:CONTAINS]->(c:Knowledge)
        OPTIONAL MATCH (n)-[rel:RELATES]-(r:Knowledge)
        RETURN n,
               [x IN collect(DISTINCT p) | {{uid: x.uid, title: x.title}}] AS parents,
               [x IN collect(DISTINCT c) | {{uid: x.uid, title: x.title}}] AS children,
               [x IN collect(DISTINCT CASE WHEN r IS NULL THEN null ELSE
                    {{uid: r.uid, title: r.title, kind: coalesce(rel.kind, ''),
                      reason: coalesce(rel.reason, ''),
                      direction: CASE WHEN startNode(rel) = n THEN 'out' ELSE 'in' END}} END)
                | x] AS related
        """,
        uid=uid,
        **_acc_params(account),
    ).single()
    if record is None:
        return None
    data = node_to_dict(record["n"])
    data["parents"] = record["parents"]
    data["children"] = record["children"]
    data["related"] = [dict(x, label=relations.label(x["kind"], x["direction"]))
                       for x in record["related"] if x]
    return data


def parent_titles(session: Session, uids: list[str]) -> dict[str, list[str]]:
    """Breadcrumbs: map node uid -> titles of its parent topics."""
    if not uids:
        return {}
    result = session.run(
        """
        MATCH (p:Knowledge)-[:CONTAINS]->(n:Knowledge)
        WHERE n.uid IN $uids
        RETURN n.uid AS uid, collect(p.title) AS parents
        """,
        uids=uids,
    )
    return {r["uid"]: r["parents"] for r in result}


_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def find_or_create_topic(
    session: Session, org_uid: str, title: str, account_uid: str, embedding: list[float] | None = None
) -> dict:
    # Callers pass a topic by TITLE, but an agent holding a uid readily passes that instead —
    # and MERGE-on-title then silently creates a second topic literally named after the first
    # one's uid, splitting its knowledge in two. Resolve a uid-shaped title to the real node.
    if _UUID_RE.match(title.strip()):
        hit = session.run(
            "MATCH (t:Topic {org_uid: $org_uid, uid: $uid}) RETURN t.uid AS uid, t.title AS title",
            org_uid=org_uid, uid=title.strip().lower(),
        ).single()
        if hit:
            return {"uid": hit["uid"], "title": hit["title"], "created": False}
    # Same failure, other shape: hanging a learning under the SKILL it came from is the
    # documented pattern, but MERGE-on-title only ever matches a :Topic — so it built a Topic
    # doppelganger beside the skill and the skill's own lessons ended up on the twin instead.
    # An existing skill/workflow with this exact title IS the node the caller meant.
    # Note: only :Topic nodes carry title_key, so this matches on the title itself.
    twin = session.run(
        """
        MATCH (n:Knowledge {org_uid: $org_uid})
        WHERE n.type IN ['skill', 'workflow'] AND toLower(n.title) = toLower($title)
          AND coalesce(n.archived, false) = false
        RETURN n.uid AS uid, n.title AS title
        """,
        org_uid=org_uid, title=title.strip(),
    ).single()
    if twin:
        return {"uid": twin["uid"], "title": twin["title"], "created": False}
    record = session.run(
        """
        MERGE (t:Topic:Knowledge {org_uid: $org_uid, title_key: toLower($title)})
        ON CREATE SET t.uid = randomUUID(), t.title = $title, t.type = 'topic',
                      t.scope = 'org', t.content = '', t.archived = false,
                      t.created = timestamp(), t.last_used = timestamp(), t.use_count = 0,
                      t.created_by = $account_uid, t.embedding = $embedding, t.was_created = true
        WITH t, coalesce(t.was_created, false) AS created_now
        REMOVE t.was_created
        RETURN t.uid AS uid, t.title AS title, created_now
        """,
        org_uid=org_uid,
        title=title.strip(),
        account_uid=account_uid,
        embedding=embedding,
    ).single()
    return {"uid": record["uid"], "title": record["title"], "created": record["created_now"]}


def find_similar_topic(
    session: Session, account: AuthedAccount, embedding: list[float], threshold: float
) -> dict | None:
    """Semantic near-match against existing topic titles — prevents topic sprawl."""
    record = session.run(
        f"""
        CALL db.index.vector.queryNodes('knowledge_embedding', 5, $qvec)
        YIELD node AS n, score
        WHERE n:Topic AND n.org_uid = $org_uid AND coalesce(n.archived, false) = false
          AND {VISIBLE} AND score >= $threshold
        RETURN n.uid AS uid, n.title AS title, score
        ORDER BY score DESC LIMIT 1
        """,
        qvec=embedding,
        threshold=threshold,
        **_acc_params(account),
    ).single()
    return dict(record) if record else None


def get_artifact_by_title(
    session: Session, account: AuthedAccount, type_: str, title: str
) -> dict | None:
    label = KNOWLEDGE_TYPES[type_]
    record = session.run(
        f"""
        MATCH (n:{label} {{org_uid: $org_uid}})
        WHERE toLower(n.title) = toLower($title) AND coalesce(n.archived, false) = false
          AND {VISIBLE}
        RETURN n.uid AS uid, n.title AS title, n.created_by AS created_by
        """,
        title=title.strip(),
        **_acc_params(account),
    ).single()
    return dict(record) if record else None


def replace_skill_files(session: Session, node_uid: str, files: list[dict]) -> None:
    session.run(
        "MATCH (:Knowledge {uid: $uid})-[:HAS_FILE]->(f:SkillFile) DETACH DELETE f",
        uid=node_uid,
    )
    session.run(
        """
        MATCH (n:Knowledge {uid: $uid})
        UNWIND $files AS file
        CREATE (n)-[:HAS_FILE]->(:SkillFile {path: file.path, content: file.content})
        """,
        uid=node_uid,
        files=files,
    )


def create_knowledge(
    session: Session,
    account: AuthedAccount,
    type_: str,
    title: str,
    content: str,
    scope: str,
    embedding: list[float] | None,
    created_by_model: str = "",
    sensitivity: str = "intern",
) -> dict:
    label = KNOWLEDGE_TYPES[type_]
    record = session.run(
        f"""
        CREATE (n:Knowledge:{label} {{
            uid: randomUUID(), org_uid: $org_uid, type: $type, title: $title,
            content: $content, scope: $scope,
            team_uid: CASE WHEN $scope = 'team' THEN $acc_team ELSE NULL END,
            account_uid: CASE WHEN $scope = 'account' THEN $acc_uid ELSE NULL END,
            archived: false, created: timestamp(), last_used: timestamp(),
            use_count: 0, created_by: $acc_uid, created_by_model: $created_by_model,
            sensitivity: $sensitivity, lifecycle: 'captured',
            importance: 0.5, pos: 0, neg: 0
        }})
        SET n.embedding = $embedding
        RETURN n.uid AS uid
        """,
        type=type_,
        title=title,
        content=content,
        scope=scope,
        embedding=embedding,
        created_by_model=created_by_model,
        sensitivity=sensitivity,
        **_acc_params(account),
    ).single()
    return {"uid": record["uid"]}


def link(
    session: Session, account: AuthedAccount, parent_uid: str, child_uid: str, relation: str,
    kind: str = "", reason: str = "",
) -> bool:
    """Link two nodes. `relation` is 'contains' (hierarchy) or 'relates'; a relation may carry a
    `kind` from `components.relations` (read from parent_uid = source to child_uid = target) and a
    one-line `reason`. Relating two nodes that are already related the other way round types that
    existing edge instead of adding a second one."""
    rel = "CONTAINS" if relation == "contains" else "RELATES"
    if rel == "RELATES":
        return _relate(session, account, parent_uid, child_uid, relations.normalize(kind), reason)
    if rel == "CONTAINS":
        cycle = session.run(
            """
            MATCH (c:Knowledge {uid: $child_uid})-[:CONTAINS*1..]->(p:Knowledge {uid: $parent_uid})
            RETURN c LIMIT 1
            """,
            parent_uid=parent_uid,
            child_uid=child_uid,
        ).single()
        if cycle is not None:
            raise ValueError("Refused: this link would create a cycle in the topic graph")
    record = session.run(
        f"""
        MATCH (p:Knowledge {{uid: $parent_uid, org_uid: $org_uid}})
        MATCH (c:Knowledge {{uid: $child_uid, org_uid: $org_uid}})
        MERGE (p)-[r:{rel}]->(c)
        ON CREATE SET r.created = timestamp(), r.created_by = $acc_uid
        RETURN p.uid AS uid
        """,
        parent_uid=parent_uid,
        child_uid=child_uid,
        **_acc_params(account),
    ).single()
    return record is not None


def update_node(session: Session, uid: str, fields: dict, embedding: list[float] | None) -> bool:
    allowed = {k: v for k, v in fields.items() if k in ("title", "content") and v is not None}
    record = session.run(
        """
        MATCH (n:Knowledge {uid: $uid})
        SET n += $fields, n.updated = timestamp(),
            n.embedding = CASE WHEN $embedding IS NULL THEN n.embedding ELSE $embedding END
        RETURN n.uid AS uid
        """,
        uid=uid,
        fields=allowed,
        embedding=embedding,
    ).single()
    return record is not None


def nodes_for_reclassify(session: Session, org_uid: str) -> list[dict]:
    """All non-topic knowledge nodes with the text needed to recompute sensitivity."""
    result = session.run(
        """
        MATCH (n:Knowledge {org_uid: $org_uid})
        WHERE n.type <> 'topic'
        RETURN n.uid AS uid, n.title AS title, n.content AS content,
               coalesce(n.sensitivity, 'intern') AS sensitivity
        """,
        org_uid=org_uid,
    )
    return [dict(r) for r in result]


def nodes_brief(session: Session, org_uid: str) -> list[dict]:
    """Lightweight listing of all non-topic knowledge nodes (uid/title/type/tags) — for
    bulk operations like auto-tagging. Topic breadcrumbs are added by the caller."""
    result = session.run(
        """
        MATCH (n:Knowledge {org_uid: $org_uid})
        WHERE n.type <> 'topic' AND coalesce(n.archived, false) = false
        RETURN n.uid AS uid, n.title AS title, n.type AS type,
               coalesce(n.tags, []) AS tags
        ORDER BY n.type, n.title
        """,
        org_uid=org_uid,
    )
    return [dict(r) for r in result]


def set_sensitivity(session: Session, uid: str, value: str) -> bool:
    record = session.run(
        "MATCH (n:Knowledge {uid: $uid}) SET n.sensitivity = $v RETURN n.uid AS uid",
        uid=uid, v=value,
    ).single()
    return record is not None


def set_tags(session: Session, org_uid: str, uid: str, tags: list[str]) -> bool:
    """Replace a node's tags (stored lowercased, deduped, as a native string list)."""
    clean = sorted({t.strip().lower() for t in tags if t and t.strip()})
    record = session.run(
        "MATCH (n:Knowledge {uid: $uid, org_uid: $org_uid}) SET n.tags = $tags RETURN n.uid AS uid",
        uid=uid, org_uid=org_uid, tags=clean,
    ).single()
    return record is not None


def get_topic_by_title(session: Session, org_uid: str, title: str) -> dict | None:
    record = session.run(
        "MATCH (t:Topic {org_uid: $org_uid, title_key: toLower($title)}) "
        "RETURN t.uid AS uid, t.title AS title",
        org_uid=org_uid, title=title.strip(),
    ).single()
    return dict(record) if record else None


def reparent_all_children(session: Session, org_uid: str, src_uid: str, dst_uid: str) -> int:
    """Move every child of topic `src` under topic `dst` (used when merging topics)."""
    record = session.run(
        """
        MATCH (src:Topic {uid: $src, org_uid: $org_uid})-[r:CONTAINS]->(c:Knowledge)
        MATCH (dst:Topic {uid: $dst, org_uid: $org_uid})
        WHERE c.uid <> dst.uid
        MERGE (dst)-[:CONTAINS]->(c)
        DELETE r
        RETURN count(c) AS moved
        """,
        org_uid=org_uid, src=src_uid, dst=dst_uid,
    ).single()
    return record["moved"] if record else 0


def _relate(session: Session, account: AuthedAccount, source: str, target: str,
            kind: str, reason: str) -> bool:
    """One RELATES edge per pair. With a directed kind the edge runs source -> target (an
    existing edge the other way round is turned); without a kind an existing edge is left as is."""
    reason = (reason or "").strip()[:300]
    found = session.run(
        """
        MATCH (a:Knowledge {uid: $a, org_uid: $org_uid})
        MATCH (b:Knowledge {uid: $b, org_uid: $org_uid})
        OPTIONAL MATCH (a)-[fwd:RELATES]->(b)
        OPTIONAL MATCH (b)-[back:RELATES]->(a)
        RETURN fwd IS NOT NULL AS fwd, back IS NOT NULL AS back,
               back.created AS created, back.created_by AS created_by
        """,
        a=source, b=target, **_acc_params(account),
    ).single()
    if found is None or source == target:
        return False
    directed = bool(kind) and kind not in relations.SYMMETRIC
    if found["back"] and not found["fwd"] and not directed:
        source, target = target, source          # keep the existing edge, just type it
    elif found["back"] and directed:
        session.run(
            "MATCH (b:Knowledge {uid: $b})-[r:RELATES]->(a:Knowledge {uid: $a}) DELETE r",
            a=source, b=target)
    session.run(
        """
        MATCH (a:Knowledge {uid: $a, org_uid: $org_uid})
        MATCH (b:Knowledge {uid: $b, org_uid: $org_uid})
        MERGE (a)-[r:RELATES]->(b)
        ON CREATE SET r.created = coalesce($created, timestamp()),
                      r.created_by = coalesce($created_by, $acc_uid)
        FOREACH (_ IN CASE WHEN $kind = '' THEN [] ELSE [1] END |
            SET r.kind = $kind, r.reason = $reason, r.kind_by = $acc_uid, r.kind_at = timestamp())
        """,
        a=source, b=target, kind=kind, reason=reason,
        created=found["created"] if directed else None,
        created_by=found["created_by"] if directed else None,
        **_acc_params(account),
    )
    return True


def untyped_relations(session: Session, org_uid: str, limit: int = 50) -> list[dict]:
    """RELATES edges without a kind, between live non-topic nodes; most-used pairs first."""
    result = session.run(
        """
        MATCH (a:Knowledge {org_uid: $o})-[r:RELATES]->(b:Knowledge {org_uid: $o})
        WHERE r.kind IS NULL AND a.type <> 'topic' AND b.type <> 'topic'
          AND coalesce(a.archived, false) = false AND coalesce(b.archived, false) = false
        RETURN a.uid AS a_uid, a.title AS a_title, a.type AS a_type, a.content AS a_content,
               b.uid AS b_uid, b.title AS b_title, b.type AS b_type, b.content AS b_content
        ORDER BY coalesce(a.use_count, 0) + coalesce(b.use_count, 0) DESC, a.uid, b.uid
        LIMIT $limit
        """,
        o=org_uid, limit=limit,
    )
    return [dict(r) for r in result]


def relation_stats(session: Session, org_uid: str) -> dict:
    """How many relations carry which kind ('' = not typed yet)."""
    result = session.run(
        """
        MATCH (:Knowledge {org_uid: $o})-[r:RELATES]->(:Knowledge {org_uid: $o})
        RETURN coalesce(r.kind, '') AS kind, count(r) AS n
        """,
        o=org_uid,
    )
    by_kind = {r["kind"]: r["n"] for r in result}
    total = sum(by_kind.values())
    return {"total": total, "typed": total - by_kind.get("", 0),
            "untyped": by_kind.get("", 0), "by_kind": by_kind}


def unlink(session: Session, org_uid: str, parent_uid: str, child_uid: str) -> int:
    """Remove the CONTAINS/RELATES edge from parent to child (a specific link only, so other
    parents/relations are kept). Returns how many edges were removed."""
    record = session.run(
        """
        MATCH (p:Knowledge {uid: $p, org_uid: $org_uid})-[r:CONTAINS|RELATES]->(c:Knowledge {uid: $c})
        DELETE r
        RETURN count(r) AS n
        """,
        p=parent_uid, c=child_uid, org_uid=org_uid,
    ).single()
    return record["n"] if record else 0


def detach_topic_parents(session: Session, org_uid: str, node_uid: str) -> int:
    """Remove the CONTAINS edges from any TOPIC parents to this node (used when moving a
    node to a different topic). Non-topic CONTAINS/RELATES links are left untouched."""
    record = session.run(
        """
        MATCH (t:Topic {org_uid: $org_uid})-[r:CONTAINS]->(n:Knowledge {uid: $uid})
        DELETE r
        RETURN count(r) AS removed
        """,
        org_uid=org_uid, uid=node_uid,
    ).single()
    return record["removed"] if record else 0


def set_valid_until(session: Session, org_uid: str, uid: str, valid_until_ms: int | None) -> bool:
    """Give a node an end date (epoch ms; None clears it). Past that moment it no longer
    surfaces in search/recall and the prune scan archives it."""
    record = session.run(
        "MATCH (n:Knowledge {uid: $uid, org_uid: $org_uid}) SET n.valid_until = $v RETURN n.uid AS uid",
        uid=uid, org_uid=org_uid, v=valid_until_ms,
    ).single()
    return record is not None


def archive_node(session: Session, uid: str) -> bool:
    record = session.run(
        "MATCH (n:Knowledge {uid: $uid}) SET n.archived = true RETURN n.uid AS uid", uid=uid
    ).single()
    return record is not None


def hard_delete(session: Session, org_uid: str, uid: str) -> bool:
    """Permanently remove a node plus its attached files and any chores about it. The
    org_admin escape hatch from consensus-gated mutation."""
    record = session.run(
        """
        MATCH (n:Knowledge {uid: $uid, org_uid: $org_uid})
        OPTIONAL MATCH (n)-[:HAS_FILE]->(f:SkillFile)
        OPTIONAL MATCH (c:Pollen)-[:ABOUT]->(n)
        WITH n, collect(DISTINCT f) AS files, collect(DISTINCT c) AS chores
        FOREACH (x IN files | DETACH DELETE x)
        FOREACH (x IN chores | DETACH DELETE x)
        DETACH DELETE n
        RETURN 1 AS ok
        """,
        uid=uid,
        org_uid=org_uid,
    ).single()
    return record is not None


def set_system(session: Session, org_uid: str, uid: str, on: bool) -> bool:
    """Mark/unmark a node as a SYSTEM memory — always injected into recall (standing
    instructions), regardless of query relevance."""
    record = session.run(
        "MATCH (n:Knowledge {uid: $uid, org_uid: $org_uid}) SET n.system = $on RETURN n.uid AS uid",
        uid=uid,
        org_uid=org_uid,
        on=on,
    ).single()
    return record is not None


def list_system(session: Session, account: AuthedAccount) -> list[dict]:
    """All visible SYSTEM memories, with topic breadcrumbs. Always shown in recall."""
    result = session.run(
        f"""
        MATCH (n:Knowledge {{org_uid: $org_uid}})
        WHERE n.system = true AND coalesce(n.archived, false) = false AND {VISIBLE}
        RETURN n
        ORDER BY n.type, n.title
        """,
        **_acc_params(account),
    )
    nodes = [node_to_dict(r["n"]) for r in result]
    breadcrumbs = parent_titles(session, [n["uid"] for n in nodes])
    for n in nodes:
        n["topics"] = breadcrumbs.get(n["uid"], [])
    return nodes


def upsert_system_seed(
    session: Session, org_uid: str, seed_key: str, type_: str, title: str, content: str
) -> dict:
    """Idempotently maintain a repo-seeded SYSTEM memory for an org (always in recall).
    Keyed by `seed_key` so redeploys refresh content in place. To avoid a duplicate, a
    pre-existing hand-made system node with the same title (no seed_key yet) is adopted."""
    label = KNOWLEDGE_TYPES[type_]
    # Adopt a legacy hand-made system node with this exact title so we update it in place.
    session.run(
        """
        MATCH (n:Knowledge {org_uid: $org_uid, title: $title})
        WHERE n.system = true AND n.seed_key IS NULL
        SET n.seed_key = $seed_key
        """,
        org_uid=org_uid, title=title, seed_key=seed_key,
    )
    record = session.run(
        f"""
        MERGE (n:Knowledge {{org_uid: $org_uid, seed_key: $seed_key}})
        ON CREATE SET n.uid = randomUUID(), n.created = timestamp(), n.use_count = 0,
                      n.created_by = 'system-seed', n.created_by_model = 'repo-seed'
        SET n:{label}, n.type = $type, n.title = $title, n.content = $content,
            n.scope = 'org', n.team_uid = NULL, n.account_uid = NULL,
            n.system = true, n.archived = false, n.sensitivity = 'intern',
            n.last_used = timestamp(), n.updated = timestamp()
        RETURN n.uid AS uid, n.title AS title
        """,
        org_uid=org_uid, seed_key=seed_key, type=type_, title=title, content=content,
    ).single()
    return dict(record)


def set_scope(session: Session, uid: str, target_scope: str) -> bool:
    record = session.run(
        "MATCH (n:Knowledge {uid: $uid}) SET n.scope = $scope RETURN n.uid AS uid",
        uid=uid,
        scope=target_scope,
    ).single()
    return record is not None


def list_topics(session: Session, account: AuthedAccount) -> list[dict]:
    result = session.run(
        f"""
        MATCH (n:Topic {{org_uid: $org_uid}})
        WHERE coalesce(n.archived, false) = false AND {VISIBLE}
        OPTIONAL MATCH (n)-[:CONTAINS]->(c:Knowledge)
        RETURN n.uid AS uid, n.title AS title, count(c) AS children
        ORDER BY n.title
        """,
        **_acc_params(account),
    )
    return [dict(r) for r in result]


def topic_edges(session: Session, account: AuthedAccount) -> list[dict]:
    """CONTAINS edges between topics (for the GUI's topic overview graph)."""
    result = session.run(
        """
        MATCH (a:Topic {org_uid: $org_uid})-[:CONTAINS]->(b:Topic {org_uid: $org_uid})
        RETURN a.uid AS parent, b.uid AS child
        """,
        **_acc_params(account),
    )
    return [dict(r) for r in result]


def neighbors(session: Session, account: AuthedAccount, uid: str) -> dict:
    """A node plus its direct graph neighborhood (for click-to-expand in the GUI)."""
    result = session.run(
        f"""
        MATCH (n:Knowledge {{uid: $uid, org_uid: $org_uid}})
        WHERE {VISIBLE}
        OPTIONAL MATCH (n)-[r]-(m:Knowledge)
        WHERE type(r) IN ['CONTAINS', 'RELATES'] AND coalesce(m.archived, false) = false
          AND (m.scope = 'org' OR (m.scope = 'team' AND m.team_uid = $acc_team)
               OR (m.scope = 'account' AND m.account_uid = $acc_uid))
        RETURN n,
               collect(DISTINCT {{uid: m.uid, title: m.title, type: m.type,
                                  relation: type(r), kind: coalesce(r.kind, ''),
                                  direction: CASE WHEN startNode(r) = n THEN 'out' ELSE 'in' END}}) AS nbrs
        """,
        uid=uid,
        **_acc_params(account),
    ).single()
    if result is None:
        return {}
    node = node_to_dict(result["n"])
    node["neighbors"] = [x for x in result["nbrs"] if x["uid"] is not None]
    return node


def full_graph(session: Session, account: AuthedAccount) -> dict:
    """The whole visible mind in ONE round trip, shaped for the 3D interface:
    nodes as {id,title,type,tags,children,use_count,pagerank,lifecycle,scope} and
    links as {source,target,rel}. Browsing must not rejuvenate — read-only."""
    nodes = session.run(
        f"""
        MATCH (n:Knowledge {{org_uid: $org_uid}})
        WHERE coalesce(n.archived, false) = false AND {VISIBLE}
        OPTIONAL MATCH (n)-[:CONTAINS]->(c:Knowledge)
        WHERE c.type <> 'topic' AND coalesce(c.archived, false) = false
        RETURN n.uid AS id, n.title AS title, n.type AS type,
               coalesce(n.tags, []) AS tags, count(c) AS children,
               coalesce(n.use_count, 0) AS use_count, coalesce(n.pagerank, 0) AS pagerank,
               n.lifecycle AS lifecycle, n.scope AS scope
        """,
        **_acc_params(account),
    )
    node_rows = [dict(r) for r in nodes]
    visible = {r["id"] for r in node_rows}
    links = session.run(
        """
        MATCH (a:Knowledge {org_uid: $org_uid})-[r:CONTAINS|RELATES]->(b:Knowledge {org_uid: $org_uid})
        RETURN a.uid AS source, b.uid AS target, type(r) AS rel, coalesce(r.kind, '') AS kind
        """,
        org_uid=account.org_uid,
    )
    link_rows = [{k: v for k, v in dict(r).items() if k != "kind" or v}   # kind only when typed
                 for r in links if r["source"] in visible and r["target"] in visible]
    return {"nodes": node_rows, "links": link_rows}


def account_info(session: Session, uid: str | None) -> dict:
    if not uid:
        return {"name": None, "person": None}
    record = session.run(
        "MATCH (a:Account {uid: $uid}) RETURN a.name AS name, a.person AS person", uid=uid
    ).single()
    return dict(record) if record else {"name": None, "person": None}


def governance_rows(session: Session, account: AuthedAccount) -> list[dict]:
    """Per visible node: the classification facets for the governance dashboard."""
    result = session.run(
        f"""
        MATCH (n:Knowledge {{org_uid: $org_uid}})
        WHERE coalesce(n.archived, false) = false AND {VISIBLE}
        OPTIONAL MATCH (acc:Account {{uid: n.created_by, org_uid: $org_uid}})
        RETURN n.uid AS uid, n.title AS title, n.type AS type, n.scope AS scope,
               coalesce(n.sensitivity, 'intern') AS sensitivity,
               coalesce(n.created_by_model, '') AS model,
               acc.name AS account, coalesce(acc.person, acc.name) AS person
        """,
        **_acc_params(account),
    )
    return [dict(r) for r in result]


def chore_status_counts(session: Session, org_uid: str) -> dict:
    result = session.run(
        "MATCH (c:Pollen {org_uid: $org_uid}) RETURN c.status AS status, count(c) AS n",
        org_uid=org_uid,
    )
    return {r["status"]: r["n"] for r in result}


def list_skills(session: Session, account: AuthedAccount) -> list[dict]:
    result = session.run(
        f"""
        MATCH (n:Skill {{org_uid: $org_uid}})
        WHERE coalesce(n.archived, false) = false AND {VISIBLE}
        RETURN n.uid AS uid, n.title AS title
        ORDER BY n.title
        """,
        **_acc_params(account),
    )
    return [dict(r) for r in result]


def node_files(session: Session, account: AuthedAccount, node_uid: str) -> list[dict]:
    """Attached files of any knowledge node (skills, workflows, ...)."""
    result = session.run(
        f"""
        MATCH (n:Knowledge {{uid: $uid, org_uid: $org_uid}})
        WHERE {VISIBLE}
        MATCH (n)-[:HAS_FILE]->(f:SkillFile)
        RETURN f.path AS path, f.content AS content
        """,
        uid=node_uid,
        **_acc_params(account),
    )
    return [dict(r) for r in result]


def node_children_full(session: Session, account: AuthedAccount, node_uid: str) -> list[dict]:
    """The visible, non-archived children of a node with their type and content — what a
    skill download needs to bundle the workflows, processes and lessons hanging under it."""
    result = session.run(
        f"""
        MATCH (:Knowledge {{uid: $uid, org_uid: $org_uid}})-[:CONTAINS]->(n:Knowledge)
        WHERE coalesce(n.archived, false) = false AND {VISIBLE}
        RETURN n.uid AS uid, n.title AS title, n.type AS type, n.content AS content
        ORDER BY n.type, n.title
        """,
        uid=node_uid,
        **_acc_params(account),
    )
    return [dict(r) for r in result]


def homeless_candidates(session: Session, org_uid: str) -> list[dict]:
    """Every non-topic knowledge node with the titles of its topic parents. A node with no
    topic parent (or only generic 'Overig …' buckets) is a tidy candidate: it should be
    filed under a real topic. Returns embeddings so a caller can pick the nearest topic."""
    rows = session.run(
        """
        MATCH (n:Knowledge {org_uid: $o})
        WHERE n.type <> 'topic' AND coalesce(n.archived, false) = false
        OPTIONAL MATCH (t:Knowledge {org_uid: $o})-[:CONTAINS]->(n)
        WHERE t.type = 'topic'
        WITH n, collect(t.title) AS topics
        RETURN n.uid AS uid, n.title AS title, n.type AS type,
               n.embedding AS embedding, topics AS topics
        """,
        o=org_uid,
    )
    return [dict(r) for r in rows]


def topic_embeddings(session: Session, org_uid: str) -> list[dict]:
    """All topics with their embedding vectors (for nearest-topic matching)."""
    rows = session.run(
        """
        MATCH (t:Knowledge {org_uid: $o}) WHERE t.type = 'topic'
        RETURN t.uid AS uid, t.title AS title, t.embedding AS embedding
        """,
        o=org_uid,
    )
    return [dict(r) for r in rows]


def topic_member_embeddings(session: Session, org_uid: str) -> list[dict]:
    """(topic_uid, embedding) for every non-topic node a topic directly CONTAINS — so a caller
    can build each topic's semantic centroid (a far better 'home' signal than the title alone)."""
    rows = session.run(
        """
        MATCH (t:Knowledge {org_uid: $o})-[:CONTAINS]->(n:Knowledge {org_uid: $o})
        WHERE t.type = 'topic' AND n.type <> 'topic' AND n.embedding IS NOT NULL
        RETURN t.uid AS topic_uid, n.embedding AS embedding
        """,
        o=org_uid,
    )
    return [dict(r) for r in rows]


import re as _re


def fulltext_candidates(
    session: Session, account: AuthedAccount, query: str, k: int, allowed: list[str] | None
) -> list[tuple[dict, float]]:
    """BM25 hits from the Lucene full-text index — the sparse half of hybrid retrieval. Terms
    are OR-ed and Lucene-escaped so exact identifiers match without breaking the parser."""
    terms = _re.findall(r"\w+", query.lower())
    if not terms:
        return []
    lucene = " OR ".join(terms)
    try:
        result = session.run(
            f"""
            CALL db.index.fulltext.queryNodes('knowledge_fulltext', $q) YIELD node AS n, score
            WHERE n.org_uid = $org_uid AND coalesce(n.archived, false) = false AND {VISIBLE}
              AND ($allowed IS NULL OR n.uid IN $allowed)
            RETURN n, score ORDER BY score DESC LIMIT $k
            """,
            q=lucene, k=k, allowed=allowed, **_acc_params(account),
        )
        return [(node_to_dict(r["n"]), float(r["score"])) for r in result]
    except Exception:  # index still building / unavailable → sparse half simply contributes nothing
        return []


def supersede(session: Session, account: AuthedAccount, old_uid: str, new_uid: str) -> dict:
    """Mark `old_uid` as superseded by `new_uid`: create (new)-[:SUPERSEDES]->(old) and stamp
    the old node. Non-destructive — the old fact stays findable (audit/history) but recall
    ranks it far below the current one. Both nodes must be visible to the account."""
    record = session.run(
        f"""
        MATCH (old:Knowledge {{uid: $old, org_uid: $org_uid}}), (new:Knowledge {{uid: $new, org_uid: $org_uid}})
        WHERE {VISIBLE.replace('n.', 'old.')} AND {VISIBLE.replace('n.', 'new.')}
        MERGE (new)-[:SUPERSEDES]->(old)
        SET old.superseded_by = $new, old.superseded_at = timestamp(), old.lifecycle = 'deprecated'
        RETURN old.uid AS old_uid, old.title AS old_title, new.uid AS new_uid, new.title AS new_title
        """,
        old=old_uid, new=new_uid, **_acc_params(account),
    ).single()
    if record is None:
        return {}
    return dict(record)


_LIFECYCLE = ("captured", "validated", "mature", "deprecated")


def set_lifecycle(session: Session, org_uid: str, uid: str, state: str) -> bool:
    """Set a memory's Bloom lifecycle state (captured→validated→mature, or deprecated)."""
    if state not in _LIFECYCLE:
        raise ValueError(f"lifecycle must be one of: {', '.join(_LIFECYCLE)}")
    rec = session.run(
        "MATCH (n:Knowledge {uid: $uid, org_uid: $o}) SET n.lifecycle = $s RETURN n.uid AS uid",
        uid=uid, o=org_uid, s=state,
    ).single()
    return rec is not None


def set_importance(session: Session, org_uid: str, uid: str, value: float) -> bool:
    v = max(0.0, min(1.0, float(value)))
    r = session.run("MATCH (n:Knowledge {uid:$u, org_uid:$o}) SET n.importance=$v RETURN n.uid AS uid",
                    u=uid, o=org_uid, v=v).single()
    return r is not None


def set_half_life(session: Session, org_uid: str, uid: str, days: float | None) -> bool:
    r = session.run("MATCH (n:Knowledge {uid:$u, org_uid:$o}) SET n.half_life_days=$d RETURN n.uid AS uid",
                    u=uid, o=org_uid, d=(float(days) if days else None)).single()
    return r is not None


def record_feedback(session: Session, org_uid: str, uid: str, helped: bool) -> dict | None:
    """Outcome feedback from an agent that used a recalled memory: did it help? Feeds the
    causal 'Memory Worth' signal (pos/neg counters)."""
    field = "pos" if helped else "neg"
    r = session.run(
        f"MATCH (n:Knowledge {{uid:$u, org_uid:$o}}) SET n.{field}=coalesce(n.{field},0)+1 "
        "RETURN n.uid AS uid, coalesce(n.pos,0) AS pos, coalesce(n.neg,0) AS neg",
        u=uid, o=org_uid).single()
    if r:
        capture_example(session, org_uid, uid, 1 if helped else 0)   # feed learning-to-rank
    return dict(r) if r else None


def neighbors_for(session: Session, account: AuthedAccount, uids: list[str], limit: int = 24) -> list[dict]:
    """1-hop CONTAINS/RELATES neighbours (non-topic, visible, not archived) of the given anchor
    nodes — for multi-hop retrieval expansion (the answer often sits one edge away)."""
    if not uids:
        return []
    result = session.run(
        f"""
        MATCH (a:Knowledge) WHERE a.uid IN $uids
        MATCH (a)-[r:CONTAINS|RELATES]-(n:Knowledge)
        WHERE n.type <> 'topic' AND coalesce(n.archived,false)=false AND {VISIBLE}
          AND NOT n.uid IN $uids
        RETURN n, a.uid AS from_uid, a.title AS from_title, type(r) AS rel,
               coalesce(r.kind, '') AS kind,
               CASE WHEN startNode(r) = a THEN 'out' ELSE 'in' END AS direction
        LIMIT $pool
        """,
        uids=uids, pool=limit * 12, **_acc_params(account),
    )
    # Which neighbours make the cut is decided by the KIND of relation, not by the order the
    # database happens to return them in: a contradiction or a rationale goes before a glossary.
    rank = {u: i for i, u in enumerate(uids)}
    best: dict[str, dict] = {}
    for r in result:
        node = node_to_dict(r["n"])
        weight = relations.expansion_weight(r["kind"]) if r["rel"] == "RELATES" else 1.0
        via = {"uid": r["from_uid"], "title": r["from_title"], "kind": r["kind"],
               "weight": weight, "anchor": rank.get(r["from_uid"], 99),
               "label": (relations.label(r["kind"], r["direction"]) if r["rel"] == "RELATES"
                         else "onder hetzelfde onderwerp als" if r["direction"] == "in" else "bevat")}
        old = best.get(node["uid"])
        if old is None or (weight, -via["anchor"]) > (old["_via"]["weight"], -old["_via"]["anchor"]):
            node["_via"] = via
            best[node["uid"]] = node
    ordered = sorted(best.values(), key=lambda n: (-n["_via"]["weight"], n["_via"]["anchor"], n["uid"]))
    return ordered[:limit]


def typed_relations_for(session: Session, account: AuthedAccount, uids: list[str],
                        kinds: tuple[str, ...], per_node: int = 3) -> dict[str, list[dict]]:
    """For search results: what each node is linked to over a relation of one of `kinds`
    (visible, live nodes only) — so a hit can say 'weerspreekt X' or 'komt voort uit Y'."""
    if not uids:
        return {}
    result = session.run(
        f"""
        MATCH (a:Knowledge) WHERE a.uid IN $uids
        MATCH (a)-[r:RELATES]-(n:Knowledge)
        WHERE r.kind IN $kinds AND coalesce(n.archived,false)=false AND {VISIBLE}
        RETURN a.uid AS uid, n.uid AS other, n.title AS title, r.kind AS kind,
               CASE WHEN startNode(r) = a THEN 'out' ELSE 'in' END AS direction
        """,
        uids=uids, kinds=list(kinds), **_acc_params(account),
    )
    out: dict[str, list[dict]] = {}
    rows = sorted((dict(r) for r in result), key=lambda x: (kinds.index(x["kind"]), x["title"] or ""))
    for x in rows:
        mine = out.setdefault(x["uid"], [])
        if len(mine) < per_node:
            mine.append({"uid": x["other"], "title": x["title"], "kind": x["kind"],
                         "label": relations.label(x["kind"], x["direction"])})
    return out


def record_gap(session: Session, org_uid: str, query: str) -> None:
    """A recall that returned nothing = a knowledge gap. Aggregate by normalized query so
    repeated empty searches surface as 'what the org keeps asking but has no answer for'."""
    q = " ".join(query.lower().split())[:200]
    if len(q) < 3:
        return
    session.run(
        """
        MERGE (g:Gap {org_uid: $o, q: $q})
        ON CREATE SET g.count = 1, g.first = timestamp(), g.last = timestamp()
        ON MATCH SET g.count = coalesce(g.count,0) + 1, g.last = timestamp()
        """,
        o=org_uid, q=q,
    )


def top_gaps(session: Session, org_uid: str, limit: int = 20) -> list[dict]:
    rows = session.run(
        "MATCH (g:Gap {org_uid:$o}) RETURN g.q AS query, g.count AS count, g.last AS last "
        "ORDER BY g.count DESC, g.last DESC LIMIT $l", o=org_uid, l=limit)
    return [dict(r) for r in rows]


def analytics(session: Session, org_uid: str) -> dict:
    row = session.run(
        """
        MATCH (n:Knowledge {org_uid:$o}) WHERE n.type <> 'topic'
        RETURN count(n) AS total,
               sum(CASE WHEN coalesce(n.use_count,0)=0 THEN 1 ELSE 0 END) AS never_used,
               sum(CASE WHEN n.lifecycle='mature' THEN 1 ELSE 0 END) AS mature,
               sum(CASE WHEN n.lifecycle='validated' THEN 1 ELSE 0 END) AS validated,
               sum(CASE WHEN n.lifecycle='captured' THEN 1 ELSE 0 END) AS captured,
               sum(CASE WHEN n.lifecycle='deprecated' THEN 1 ELSE 0 END) AS deprecated
        """, o=org_uid).single()
    most = session.run(
        "MATCH (n:Knowledge {org_uid:$o}) WHERE n.type<>'topic' AND coalesce(n.use_count,0)>0 "
        "RETURN n.title AS title, n.use_count AS use_count ORDER BY n.use_count DESC LIMIT 8",
        o=org_uid).data()
    ex = session.run("MATCH (e:RankExample {org_uid:$o}) RETURN count(e) AS n", o=org_uid).single()["n"]
    rk = get_ranker_weights(session, org_uid)
    ranker = {"examples": ex, "trained": bool(rk), "trained_at": (rk or {}).get("trained_at")}
    return {**dict(row), "most_used": most, "gaps": top_gaps(session, org_uid, 12), "ranker": ranker}


def graph_for_pagerank(session: Session, org_uid: str) -> dict:
    """All knowledge-node uids + their CONTAINS/RELATES edges — the substrate for computing
    structural importance (PageRank) in-app. Small graph, so no GDS plugin needed."""
    nodes = [r["uid"] for r in session.run(
        "MATCH (n:Knowledge {org_uid:$o}) WHERE coalesce(n.archived,false)=false RETURN n.uid AS uid", o=org_uid)]
    edges = [(r["a"], r["b"]) for r in session.run(
        "MATCH (a:Knowledge {org_uid:$o})-[:CONTAINS|RELATES]->(b:Knowledge {org_uid:$o}) "
        "RETURN a.uid AS a, b.uid AS b", o=org_uid)]
    return {"nodes": nodes, "edges": edges}


def write_pagerank(session: Session, org_uid: str, scores: dict) -> None:
    session.run(
        "UNWIND $rows AS r MATCH (n:Knowledge {uid:r.uid, org_uid:$o}) SET n.pagerank = r.pr",
        rows=[{"uid": u, "pr": p} for u, p in scores.items()], o=org_uid)


# ---- Learning-to-rank storage: impressions (what was recalled) → labeled examples (via
# ---- feedback) → learned weights on the org. All local; no external ML runtime.
import json as _json


def get_ranker_weights(session: Session, org_uid: str) -> dict | None:
    r = session.run("MATCH (o:Org {uid:$o}) RETURN o.ranker_weights AS w", o=org_uid).single()
    if r and r["w"]:
        try:
            return _json.loads(r["w"])
        except (ValueError, TypeError):
            return None
    return None


def set_ranker_weights(session: Session, org_uid: str, payload: dict) -> None:
    session.run("MATCH (o:Org {uid:$o}) SET o.ranker_weights = $w", o=org_uid, w=_json.dumps(payload))


def record_impressions(session: Session, org_uid: str, items: list[dict]) -> None:
    """One (latest) impression per recalled node: its feature vector at recall time. Overwritten
    each recall; becomes a labeled training example when the agent gives feedback on that node."""
    if not items:
        return
    session.run(
        """
        UNWIND $items AS it
        MERGE (im:Impression {org_uid: $o, node_uid: it.uid})
        SET im.features = it.features, im.at = timestamp()
        """,
        o=org_uid, items=[{"uid": i["uid"], "features": _json.dumps(i["features"])} for i in items])


def capture_example(session: Session, org_uid: str, node_uid: str, label: int, cap: int = 5000) -> None:
    """When feedback lands, turn the node's latest impression into a labeled RankExample, then
    keep the example store bounded (drop the oldest beyond `cap`)."""
    session.run(
        """
        MATCH (im:Impression {org_uid: $o, node_uid: $u})
        CREATE (:RankExample {org_uid: $o, features: im.features, label: $lab, at: timestamp()})
        """,
        o=org_uid, u=node_uid, lab=int(label))
    session.run(
        """
        MATCH (e:RankExample {org_uid: $o}) WITH e ORDER BY e.at DESC SKIP $cap
        DETACH DELETE e
        """,
        o=org_uid, cap=cap)


def ranker_examples(session: Session, org_uid: str) -> list[dict]:
    rows = session.run("MATCH (e:RankExample {org_uid:$o}) RETURN e.features AS f, e.label AS label", o=org_uid)
    out = []
    for r in rows:
        try:
            out.append({"features": _json.loads(r["f"]), "label": int(r["label"])})
        except (ValueError, TypeError):
            pass
    return out


def linkpred_data(session: Session, org_uid: str) -> dict:
    """Non-archived knowledge nodes (uid/type/title/embedding) + the undirected CONTAINS/RELATES
    edge pairs — the substrate for in-app link prediction (Adamic-Adar × semantic similarity)."""
    nodes = [dict(r) for r in session.run(
        "MATCH (n:Knowledge {org_uid:$o}) WHERE coalesce(n.archived,false)=false "
        "RETURN n.uid AS uid, n.type AS type, n.title AS title, n.embedding AS embedding", o=org_uid)]
    edges = [(r["a"], r["b"]) for r in session.run(
        "MATCH (a:Knowledge {org_uid:$o})-[:CONTAINS|RELATES]-(b:Knowledge {org_uid:$o}) "
        "WHERE id(a) < id(b) RETURN a.uid AS a, b.uid AS b", o=org_uid)]
    return {"nodes": nodes, "edges": edges}


def nodes_with_embeddings(session: Session, org_uid: str) -> list[dict]:
    """Non-topic, non-archived nodes with their embedding + lifecycle/supersede state — for
    semantic pair scans (contradiction detection)."""
    return [dict(r) for r in session.run(
        "MATCH (n:Knowledge {org_uid:$o}) WHERE n.type <> 'topic' AND coalesce(n.archived,false)=false "
        "RETURN n.uid AS uid, n.title AS title, n.content AS content, n.embedding AS embedding, "
        "n.lifecycle AS lifecycle, n.superseded_by AS superseded_by", o=org_uid)]
