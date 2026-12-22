from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from neo4j import Session

from collections import Counter

from pydantic import BaseModel

from src.authentication.deps import AuthedAccount, has_role, require_account
from src.components.db import get_graph
from src.repository import audit_repo, governance_repo, graph_repo, tenancy_repo
from src.models.core import ChoreDecision
from src.services import curation_service, governance_service, memory_service, search_service

router = APIRouter(prefix="/graph", tags=["graph"])


@router.get("/me")
def me(
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    return {
        "name": account.name,
        "person": graph_repo.account_info(session, account.uid).get("person"),
        "role": account.role,
        "org_uid": account.org_uid,
        "team_uid": account.team_uid,
        "can_maintain": has_role(account, "maintainer"),
        "can_review": has_role(account, "org_admin"),
        "can_resolve": has_role(account, "member"),   # any Swarm member may pick up ready Pollen
        "ready_chores": governance_repo.ready_count(session, account),
    }


@router.get("/full")
def full(
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """The whole visible mind in one response — feeds the 3D 'mind' interface.
    Read-only: browsing the map must not rejuvenate memories."""
    return graph_repo.full_graph(session, account)


@router.get("/topics")
def topics(
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    return {
        "topics": graph_repo.list_topics(session, account),
        "edges": graph_repo.topic_edges(session, account),
    }


@router.get("/search")
def search(
    q: str,
    tags: str = "",
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    # Browsing in the GUI should not rejuvenate memories — only actual use does.
    tag_list = [t.strip() for t in tags.split(",") if t.strip()]
    results = search_service.search(session, account, q, limit=12, touch=False, tags=tag_list)
    return [
        {"uid": n["uid"], "title": n["title"], "type": n["type"],
         "scope": n.get("scope"), "topics": n.get("topics", []), "tags": n.get("tags", [])}
        for n in results
    ]


class TopicCreate(BaseModel):
    title: str
    parent_topic: str = ""


class NodeMove(BaseModel):
    to_topic: str
    keep_others: bool = False


class TopicMerge(BaseModel):
    from_topic: str
    into_topic: str


class TagEdit(BaseModel):
    add: list[str] = []
    remove: list[str] = []
    replace: list[str] | None = None


class RememberBody(BaseModel):
    type: str = "memory"
    title: str
    content: str
    parent_topics: list[str] = []
    tags: list[str] = []
    scope: str = "team"
    parent_node: str = ""
    force: bool = False
    valid_until: str = ""   # 'YYYY-MM-DD' or '30d' — end date for time-bound knowledge


@router.post("/remember")
def remember(
    body: RememberBody,
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """Create a knowledge node from the GUI/HTTP (same write-gate as the MCP hive_remember)."""
    try:
        return memory_service.remember(
            session, account, body.type, body.title, body.content, body.parent_topics,
            body.scope, "gui", body.force, body.tags, body.parent_node, body.valid_until,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


class ImportanceBody(BaseModel):
    uid: str
    value: float   # 0..1, 0.5 = neutral


@router.post("/importance")
def set_importance(
    body: ImportanceBody,
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """Pin a memory's importance (0..1) so recall ranks it higher/lower. Maintainer."""
    from src.authentication.deps import assert_role
    try:
        assert_role(account, "maintainer", "Setting importance")
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    if not graph_repo.set_importance(session, account.org_uid, body.uid, body.value):
        raise HTTPException(status_code=404, detail="Node not found")
    return {"uid": body.uid, "importance": max(0.0, min(1.0, body.value))}


class DecayBody(BaseModel):
    uid: str
    half_life_days: float | None = None   # None = use the global default


@router.post("/decay")
def set_decay(
    body: DecayBody,
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """Override a memory's decay half-life in days (fast for volatile knowledge). Maintainer."""
    from src.authentication.deps import assert_role
    try:
        assert_role(account, "maintainer", "Setting decay")
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    if not graph_repo.set_half_life(session, account.org_uid, body.uid, body.half_life_days):
        raise HTTPException(status_code=404, detail="Node not found")
    return {"uid": body.uid, "half_life_days": body.half_life_days}


class FeedbackBody(BaseModel):
    node_uid: str
    helped: bool


@router.post("/feedback")
def feedback(
    body: FeedbackBody,
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """An agent reports whether a recalled memory actually helped — the causal 'Memory Worth'
    signal that makes decay outcome-based. Any member."""
    res = graph_repo.record_feedback(session, account.org_uid, body.node_uid, body.helped)
    if res is None:
        raise HTTPException(status_code=404, detail="Node not found")
    return res


class LifecycleBody(BaseModel):
    uid: str
    state: str   # captured | validated | mature | deprecated


@router.post("/lifecycle")
def set_lifecycle(
    body: LifecycleBody,
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """Set a memory's Bloom lifecycle (captured→validated→mature, or deprecated). Maintainer."""
    from src.authentication.deps import assert_role
    try:
        assert_role(account, "maintainer", "Setting lifecycle")
        ok = graph_repo.set_lifecycle(session, account.org_uid, body.uid, body.state)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not ok:
        raise HTTPException(status_code=404, detail="Node not found")
    return {"uid": body.uid, "lifecycle": body.state}


class SupersedeBody(BaseModel):
    old_uid: str
    new_uid: str


@router.post("/supersede")
def supersede(
    body: SupersedeBody,
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """Record that `new_uid` supersedes `old_uid` (a newer fact replaces an older one). The old
    node stays findable but recall ranks it far below the current truth. Maintainer role."""
    from src.authentication.deps import assert_role
    try:
        assert_role(account, "maintainer", "Superseding a memory")
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    result = graph_repo.supersede(session, account, body.old_uid, body.new_uid)
    if not result:
        raise HTTPException(status_code=404, detail="One of the nodes was not found or not visible")
    return result


class RelateBody(BaseModel):
    parent_uid: str
    child_uid: str
    relation: str = "contains"   # contains (hierarchy) or relates (cross-link)
    kind: str = ""               # for relates: what the relation is (components.relations)
    reason: str = ""


@router.post("/relate")
def relate(
    body: RelateBody,
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """Link two nodes: contains (parent→child hierarchy) or relates (cross-reference). Lets
    you build parent→child→child chains. Maintainer role; cycle-checked for contains."""
    from src.authentication.deps import assert_role
    assert_role(account, "maintainer", "Linking nodes")
    try:
        if body.kind and body.relation != "relates":
            raise ValueError("A kind only applies to relation='relates'")
        if not graph_repo.link(session, account, body.parent_uid, body.child_uid, body.relation,
                               body.kind, body.reason):
            raise HTTPException(status_code=404, detail="One of the nodes was not found")
        return {"linked": True, "relation": body.relation, "kind": body.kind}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/unlink")
def unlink(
    body: RelateBody,
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """Remove a specific parent→child link (keeps other parents/relations). Maintainer role."""
    from src.authentication.deps import assert_role
    assert_role(account, "maintainer", "Unlinking nodes")
    return {"removed": graph_repo.unlink(session, account.org_uid, body.parent_uid, body.child_uid)}


@router.post("/topics")
def create_topic(
    body: TopicCreate,
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    try:
        return curation_service.create_topic(session, account, body.title, body.parent_topic)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/node/{uid}/move")
def move_node(
    uid: str,
    body: NodeMove,
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    try:
        return curation_service.move_node(session, account, uid, body.to_topic, body.keep_others)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/topics/merge")
def merge_topics(
    body: TopicMerge,
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    try:
        return curation_service.merge_topics(session, account, body.from_topic, body.into_topic)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/nodes-brief")
def nodes_brief(
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """All non-topic nodes (uid, title, type, topics, tags) — for bulk curation."""
    return curation_service.list_nodes_brief(session, account)


class BulkTags(BaseModel):
    items: list[dict]  # [{uid, tags}]


@router.post("/tags/bulk")
def bulk_tags(
    body: BulkTags,
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    try:
        return curation_service.bulk_set_tags(session, account, body.items)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/reclassify-sensitivity")
def reclassify_sensitivity(
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    try:
        return curation_service.reclassify_sensitivity(session, account)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/reindex")
def reindex(
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """Recompute contextual embeddings for this org's knowledge (org_admin). Run after
    enabling contextual embeddings or switching the embedding model."""
    from src.authentication.deps import assert_role
    from src.services import reindex_service
    try:
        assert_role(account, "org_admin", "Reindexing embeddings")
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    return reindex_service.reembed(session, account.org_uid)


class ThinkResolveBody(BaseModel):
    pollen_uid: str
    decision: str   # ADD | UPDATE | DELETE | NOOP
    merged_title: str = ""
    merged_content: str = ""
    note: str = ""


@router.post("/think/resolve")
def resolve_think(
    body: ThinkResolveBody,
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """Resolve an op_route think-Pollen (swarm decides ADD/UPDATE/DELETE/NOOP/REPLACE for a
    near-duplicate). UPDATE/DELETE/REPLACE require a different account than the one who wrote the
    new memory (org_admin may always resolve). REPLACE = the new memory supersedes the existing one."""
    try:
        return governance_service.resolve_think(
            session, account, body.pollen_uid, body.decision,
            body.merged_title, body.merged_content, body.note)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


class MergeRequestBody(BaseModel):
    pollen_uid: str
    note: str = ""


@router.post("/think/request-merge")
def request_merge(
    body: MergeRequestBody,
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """Flag an op_route think-Pollen as 'merge wanted' — it stays open for the Swarm to perform the
    actual merge. Lets a human queue a merge without hand-typing the combined text."""
    try:
        return governance_service.request_merge(session, account, body.pollen_uid, body.note)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/analytics")
def analytics(
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """Insight into the mind: totals by lifecycle, most-used memories, never-used (archive
    candidates), and knowledge gaps (repeated empty recalls). Any member."""
    return graph_repo.analytics(session, account.org_uid)


@router.post("/topic-summaries")
def topic_summaries(
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """(Re)build the deterministic per-topic summaries. Maintainer."""
    try:
        return curation_service.build_topic_summaries(session, account)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/train-ranker")
def train_ranker(
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """Train the learning-to-rank model from accumulated recall feedback. Maintainer."""
    from src.services import ltr_service
    try:
        return ltr_service.train(session, account)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/contradiction-scan")
def contradiction_scan(
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """Find highly-similar memory pairs and file contradiction-check think-Pollen. Maintainer."""
    try:
        return curation_service.contradiction_scan(session, account)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


class ContradictionBody(BaseModel):
    pollen_uid: str
    verdict: str            # contradiction | compatible
    current: str = ""
    outdated: str = ""
    note: str = ""


@router.post("/contradiction/resolve")
def resolve_contradiction(
    body: ContradictionBody,
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """Resolve a contradiction-check think-Pollen (compatible, or contradiction → supersede)."""
    try:
        return governance_service.resolve_contradiction(
            session, account, body.pollen_uid, body.verdict, body.current, body.outdated, body.note)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/relation-kinds")
def relation_kinds(
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """The fixed relation kinds, and how many relations carry which kind."""
    from src.components import relations
    return {"kinds": relations.catalogue(),
            "stats": graph_repo.relation_stats(session, account.org_uid)}


@router.post("/reltype-scan")
def reltype_scan(
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """Offer untyped relations to the swarm as relation-type think-Pollen. Maintainer."""
    try:
        return curation_service.relation_type_scan(session, account)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


class RelationTypeBody(BaseModel):
    pollen_uid: str
    kind: str
    source: str = ""
    target: str = ""
    reason: str = ""
    note: str = ""


@router.post("/relation/resolve")
def resolve_relation(
    body: RelationTypeBody,
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """Resolve a relation-type think-Pollen: record the kind (and direction) of an existing link."""
    try:
        return governance_service.resolve_relation_type(
            session, account, body.pollen_uid, body.kind, body.source, body.target,
            body.reason, body.note)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/linkpred-scan")
def linkpred_scan(
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """Propose RELATES links between probably-related memories as suggestion-Pollen. Maintainer."""
    try:
        return curation_service.link_prediction_scan(session, account)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/pagerank-scan")
def pagerank_scan(
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """Recompute structural importance (PageRank) over the knowledge graph. Maintainer."""
    try:
        return curation_service.pagerank_scan(session, account)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/staleness-scan")
def staleness_scan(
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """Surface stale-but-relied-upon knowledge as review Pollen ('still correct?'). Maintainer."""
    try:
        return curation_service.staleness_scan(session, account)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/prune-scan")
def prune_scan(
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """Archive (reversibly) knowledge past its end date and research output nobody ever
    recalled. Maintainer."""
    try:
        return curation_service.prune_scan(session, account)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


class ValidUntilBody(BaseModel):
    valid_until: str = ""   # 'YYYY-MM-DD' or '30d'; empty clears the end date


@router.post("/node/{uid}/valid-until")
def set_valid_until(
    uid: str,
    body: ValidUntilBody,
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """Give existing knowledge an end date (or clear it). Maintainer."""
    try:
        return curation_service.set_valid_until(session, account, uid, body.valid_until)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/tidy-scan")
def tidy_scan(
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """Housekeeping scan: file loose knowledge under the nearest topic by opening (safe,
    non-destructive) promotion chores. Part of the recurring tidy/re-organise loop."""
    try:
        return curation_service.tidy_scan(session, account)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/node/{uid}/tags")
def set_tags(
    uid: str,
    body: TagEdit,
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    try:
        return curation_service.set_tags(session, account, uid, body.add, body.remove, body.replace)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/node/{uid}")
def node(
    uid: str,
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    data = graph_repo.get_node(session, account, uid)
    if data is None:
        raise HTTPException(status_code=404, detail="Node not found or not visible")
    files = graph_repo.node_files(session, account, uid)
    if files:
        data["files"] = files
    return data


@router.get("/neighbors/{uid}")
def node_neighbors(
    uid: str,
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    data = graph_repo.neighbors(session, account, uid)
    if not data:
        raise HTTPException(status_code=404, detail="Node not found or not visible")
    return data


@router.get("/chores")
def chores(
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    import time

    from src.components.config import get_settings

    open_ch = governance_repo.open_chores(session, account, limit=25)
    done_ch = governance_repo.resolved_chores(session, account, limit=25)
    for c in open_ch + done_ch:
        c["view"] = governance_service.build_pollen_view(session, account, c)
    # "Who picked this up?" — map claimer/resolver uids to account names for the queue.
    names = tenancy_repo.account_names(
        session, account.org_uid,
        [c.get("claimed_by") for c in open_ch] + [c.get("resolved_by") for c in done_ch])
    claim_ttl_ms = get_settings().CLAIM_TTL_MIN * 60_000
    now_ms = int(time.time() * 1000)
    for c in open_ch:
        if c.get("claimed_by"):
            c["claimed_by_name"] = names.get(c["claimed_by"], "onbekend")
            c["claim_active"] = bool(c.get("claimed_at") and c["claimed_at"] > now_ms - claim_ttl_ms)
    for c in done_ch:
        if c.get("resolved_by"):
            c["resolved_by_name"] = names.get(c["resolved_by"], "onbekend")
    return {
        "ready": governance_repo.ready_count(session, account),
        "chores": open_ch,
        "resolved": done_ch,
    }


@router.get("/lineage/{uid}")
def lineage(
    uid: str,
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """Purview-style lineage for one knowledge node: who (person) via which account and
    model created it, and every governance event that touched it since."""
    node = graph_repo.get_node(session, account, uid)
    if node is None:
        raise HTTPException(status_code=404, detail="Node not found or not visible")
    creator = graph_repo.account_info(session, node.get("created_by"))
    return {
        "uid": uid,
        "title": node.get("title"),
        "created_at": node.get("created"),
        "created_by_account": creator.get("name"),
        "created_by_person": creator.get("person"),
        "created_by_model": node.get("created_by_model") or "onbekend",
        "sensitivity": node.get("sensitivity", "intern"),
        "scope": node.get("scope"),
        "use_count": node.get("use_count", 0),
        "events": audit_repo.events_for_target(session, account.org_uid, uid),
    }


@router.delete("/node/{uid}")
def delete_node(
    uid: str,
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """org_admin: permanently delete a knowledge node (escape hatch from consensus)."""
    try:
        return governance_service.admin_delete(session, account, uid)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/governance")
def governance(
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """Purview-style transparency: what lives in the mind, how it is classified, who/what
    wrote it, and where governance work stands. Visible to every member — the hive must
    be open about itself."""
    rows = graph_repo.governance_rows(session, account)
    # Provenance chain: which model wrote it, via which account (= token holder), coupled to
    # which person. Grouped and human-readable — no uids.
    origin = Counter(
        (r["model"] or "onbekend", r["account"] or "systeem/seed", r["person"] or "—")
        for r in rows
    )
    by_origin = [
        {"model": m, "account": a, "person": p, "count": c}
        for (m, a, p), c in sorted(origin.items(), key=lambda kv: -kv[1])
    ]
    return {
        "nodes_total": len(rows),
        "by_scope": dict(Counter(r["scope"] for r in rows)),
        "by_type": dict(Counter(r["type"] for r in rows)),
        "by_sensitivity": dict(Counter(r["sensitivity"] for r in rows)),
        "by_model": dict(Counter(r["model"] or "onbekend" for r in rows)),
        "by_origin": by_origin,
        "sensitive_nodes": [
            {"uid": r["uid"], "title": r["title"], "type": r["type"]}
            for r in rows if r["sensitivity"] == "gevoelig"
        ],
        "chores": graph_repo.chore_status_counts(session, account.org_uid),
    }


@router.get("/audit")
def audit(
    limit: int = 100,
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """Append-only audit trail (org_admin): every write, mutation and secret access."""
    if not has_role(account, "org_admin"):
        raise HTTPException(status_code=403, detail="org_admin role required")
    return audit_repo.recent(session, account.org_uid, min(limit, 500))


class SuggestBody(BaseModel):
    kind: str
    node_uid: str
    payload: dict = {}
    rationale: str = ""
    model_name: str = ""


@router.post("/suggest")
def suggest(
    body: SuggestBody,
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """File a mutation suggestion from the GUI (same consensus path as the MCP tool)."""
    try:
        return governance_service.suggest(
            session, account, body.kind, body.node_uid, body.payload,
            body.rationale, body.model_name,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/chores/{chore_uid}/resolve")
def resolve_chore(
    chore_uid: str,
    body: ChoreDecision,
    action: str = "apply",
    direct: bool = False,
    account: AuthedAccount = Depends(require_account),
    session: Session = Depends(get_graph),
):
    """Resolve a chore. `direct=true` is the org_admin bypass for chores that never reached
    consensus ('open'); otherwise a maintainer resolves a 'ready' chore the normal way."""
    try:
        if direct:
            return governance_service.admin_resolve(session, account, chore_uid, action, body.note)
        return governance_service.resolve(session, account, chore_uid, action, body.note)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
