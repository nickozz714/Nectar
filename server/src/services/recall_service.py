from __future__ import annotations

import time

from neo4j import Session

from src.authentication.deps import AuthedAccount
from src.repository import focus_repo, governance_repo, graph_repo
from src.components.config import get_settings
from src.services import governance_service, search_service

# How many prompts each client session has had its recall composed for: (account, session) ->
# (count, last seen). In-process on purpose — losing it on a restart only means the standing
# instructions are sent in full once more.
_session_prompts: dict[tuple[str, str], tuple[int, float]] = {}
_SESSION_TTL_S = 12 * 3600


def _full_instructions_due(account_uid: str, session_id: str) -> bool:
    """True when this prompt should carry the standing instructions in full: always without a
    session id (on-demand MCP callers), on a session's first prompt, and then every
    RECALL_SYSTEM_EVERY-th prompt so they survive context compaction."""
    if not session_id:
        return True
    every = max(1, get_settings().RECALL_SYSTEM_EVERY)
    now = time.time()
    if len(_session_prompts) > 5000:
        for key in [k for k, (_, seen) in _session_prompts.items() if now - seen > _SESSION_TTL_S]:
            _session_prompts.pop(key, None)
    count, seen = _session_prompts.get((account_uid, session_id), (0, 0.0))
    if now - seen > _SESSION_TTL_S:
        count = 0
    _session_prompts[(account_uid, session_id)] = (count + 1, now)
    return count % every == 0


def recall(
    session: Session,
    account: AuthedAccount,
    query: str,
    anchors: list[str] | None = None,
    project: str = "",
    limit: int = 8,
    session_id: str = "",
    instructions: str = "auto",
) -> dict:
    """Compose the full recall context for a task — the same block the Claude Code hook injects
    automatically, now shared so ANY MCP client can pull it on demand via the hive_recall tool:
    the active focus, the standing (system) instructions, the top-ranked memories, and one
    contextually-matched Pollen. Client-agnostic — the brain speaks plain MCP."""
    results = search_service.search(session, account, query, anchors=anchors or None, limit=limit)
    if not results:
        # A recall that found nothing is a knowledge gap — aggregate it so repeated
        # unanswered questions surface as capture prompts (self-improving loop).
        graph_repo.record_gap(session, account.org_uid, query)

    # System memories: standing instructions always injected, on top, regardless of query.
    system = graph_repo.list_system(session, account)
    seen = {n["uid"] for n in system}
    results = [n for n in results if n["uid"] not in seen]
    # Anti context-rot: inject only a few, highly-relevant memories, strongest at the ends.
    results = search_service.cap_and_order(results)
    # Log what was actually shown (with its ranking features) as an impression — becomes a
    # labeled training example for learning-to-rank once the agent gives feedback on it.
    graph_repo.record_impressions(session, account.org_uid,
                                  [{"uid": n["uid"], "features": n["_feat"]} for n in results if n.get("_feat")])

    ready = governance_repo.ready_count(session, account)
    parts: list[str] = []
    # Active focus first: the current task/plan/guardrails, kept in the high-attention zone.
    # Resolved per LANE: with a session id the caller sees ITS OWN focus, so several sessions can
    # work different tasks in one project without overwriting each other. No lane of its own ->
    # the project-wide focus (lane ""), the original behaviour.
    token = focus_repo.session_token(session_id)
    focus = focus_repo.get_focus(session, account, project=project or "", session_id=session_id)
    if focus and focus.get("goal"):
        head = "## ▶ Actieve taak — blijf hierbij"
        lane_name = focus.get("label") or (focus["lane"] if focus["lane"] else "")
        if lane_name:
            head += f" (baan: {lane_name})"
        parts.append(head + "\n" + search_service.render_focus(focus, session_token=token))
        if token:
            focus_repo.touch(session, account, project or "", focus["lane"])
    elif token and project:
        # No focus yet: hand the session its lane token so the focus it sets is ITS OWN and a
        # parallel session in this project can't overwrite it.
        parts.append(
            f"_Sessiebaan `{token}` (project `{project}`) — leg een taak met meerdere stappen "
            f"vast met `focus_set(..., session=\"{token}\")`, dan houdt elke parallelle sessie "
            "in dit project zijn eigen focus._")
    if token:
        focus_repo.prune_stale(session, account)
    if system:
        # auto: voluit bij de eerste prompt van een sessie en elke RECALL_SYSTEM_EVERY-ste, anders
        # een herinnering (een client die de context in zijn GESPREK bewaart, zoals de hook van
        # Claude Code). vol: altijd voluit (een client die de context elke beurt opnieuw
        # opbouwt, zoals LabX). geen: weglaten (de client houdt ze zelf bij).
        if instructions == "geen":
            pass
        elif instructions == "vol" or _full_instructions_due(account.uid, session_id):
            parts.append("## Nectar — vaste instructies (altijd van toepassing)\n"
                         + search_service.render_system(system))
        else:
            titles = "; ".join(f"'{n.get('title')}'" for n in system)
            parts.append(
                "_Nectar — de vaste instructies gelden onverkort ("
                + titles + "); ze stonden eerder in deze sessie voluit in de context. Niet meer "
                "in beeld (bv. na een samenvatting)? Haal ze op met `hive_recall`._")
    if results:
        parts.append("## Nectar recall\n" + search_service.render_results(results))
    pollen = governance_service.pick_contextual_pollen(session, account, query)
    if pollen:
        parts.append(governance_service.render_pollen(pollen))

    return {"context": "\n\n".join(parts), "result_count": len(results), "ready_chores": ready}
