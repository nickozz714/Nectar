from __future__ import annotations

import json

from neo4j import Session

from src.components import relations
from src.authentication.deps import AuthedAccount, assert_role, has_role
from src.components.config import get_settings
from src.repository import audit_repo, governance_repo, graph_repo, tenancy_repo
from src.components.embeddings import embed


def suggest(
    session: Session,
    account: AuthedAccount,
    chore_type: str,
    node_uid: str,
    payload: dict,
    rationale: str,
    model_name: str,
) -> dict:
    if chore_type not in governance_repo.POLLEN_TYPES:
        raise ValueError(f"kind must be one of: {', '.join(sorted(governance_repo.POLLEN_TYPES))}")
    result = governance_repo.suggest(
        session, account, chore_type, node_uid, payload, rationale, model_name,
        threshold=tenancy_repo.get_consensus_threshold(
            session, account.org_uid, get_settings().CONSENSUS_THRESHOLD),
    )
    if result is None:
        raise ValueError("Node not found or not visible to this account")
    audit_repo.log(session, account.org_uid, account.uid, "suggest", node_uid,
                   {"kind": chore_type, "chore": result["uid"]})
    return result


def resolve(
    session: Session, account: AuthedAccount, chore_uid: str, action: str, note: str
) -> dict:
    """A bee resolves a 'ready' chore — maintainer role required, so upkeep is
    delegated deliberately instead of open to everyone. scope_widening never passes
    through here — that is the one mutation reserved for a human reviewer."""
    assert_role(account, "member", "Resolving Pollen")   # any Swarm member may pick up ready Pollen
    chore = governance_repo.get_chore(session, account.org_uid, chore_uid)
    if chore is None:
        raise ValueError("Chore not found")
    if chore["status"] != "ready":
        raise ValueError(f"Chore is '{chore['status']}', only 'ready' chores can be resolved by the swarm")
    if chore["type"] == "scope_widening":
        raise ValueError("scope_widening is decided by a human via the admin review queue")
    if action == "reject":
        governance_repo.close_chore(session, chore_uid, "rejected", account.uid, note)
        return {"status": "rejected"}
    if action != "apply":
        raise ValueError("action must be apply or reject")

    payload = json.loads(chore["payload"] or "{}")
    applied = _apply(session, account, chore, payload)
    governance_repo.close_chore(session, chore_uid, "resolved", account.uid, note or applied)
    audit_repo.log(session, account.org_uid, account.uid, "resolve_chore", chore_uid,
                   {"kind": chore["type"], "node": chore["node_uid"], "result": applied})
    return {"status": "resolved", "applied": applied}


def admin_resolve(
    session: Session, account: AuthedAccount, chore_uid: str, action: str, note: str
) -> dict:
    """org_admin escape hatch: resolve a chore that has NOT reached consensus ('open') or is
    'ready', directly — for small/solo orgs where the 2-vote threshold never triggers.
    Audited as a bypass. scope_widening still goes through the human review queue."""
    assert_role(account, "org_admin", "Directly resolving chores")
    chore = governance_repo.get_chore(session, account.org_uid, chore_uid)
    if chore is None:
        raise ValueError("Chore not found")
    if chore["status"] not in ("open", "ready"):
        raise ValueError(f"Chore is '{chore['status']}' — already handled")
    if chore["type"] == "scope_widening":
        raise ValueError("scope_widening is decided by a human via the admin review queue")
    if action == "reject":
        governance_repo.close_chore(session, chore_uid, "rejected", account.uid, note or "org_admin afgewezen")
        audit_repo.log(session, account.org_uid, account.uid, "admin_resolve_chore", chore_uid,
                       {"kind": chore["type"], "action": "reject", "bypass": "consensus"})
        return {"status": "rejected"}
    if action != "apply":
        raise ValueError("action must be apply or reject")

    payload = json.loads(chore["payload"] or "{}")
    applied = _apply(session, account, chore, payload)
    governance_repo.close_chore(session, chore_uid, "resolved", account.uid, note or applied)
    audit_repo.log(session, account.org_uid, account.uid, "admin_resolve_chore", chore_uid,
                   {"kind": chore["type"], "node": chore["node_uid"], "result": applied,
                    "bypass": "consensus"})
    return {"status": "resolved", "applied": applied}


def _apply(session: Session, account: AuthedAccount, chore: dict, payload: dict) -> str:
    kind, node_uid = chore["type"], chore["node_uid"]
    if kind == "cognition":
        raise ValueError("a cognition-Pollen is research work — a swarm agent resolves it via "
                         "hive_resolve_cognition (reject it to dismiss the task)")
    if kind == "relation_type":
        raise ValueError("a relation-type Pollen needs an answer, not a yes — resolve it via "
                         "hive_resolve_relation (reject it to stop asking)")
    if kind == "edit":
        content = payload.get("content")
        embedding = embed(f"{payload.get('title', '')}\n{content}") if content else None
        graph_repo.update_node(session, node_uid, payload, embedding)
        graph_repo.set_lifecycle(session, account.org_uid, node_uid, "validated")  # reviewed edit
        return "node updated"
    if kind == "invalidate":
        graph_repo.archive_node(session, node_uid)
        graph_repo.set_lifecycle(session, account.org_uid, node_uid, "deprecated")
        return "node archived (never hard-deleted)"
    if kind == "promotion":
        target = payload.get("target_topic")
        if not target:
            raise ValueError("promotion payload needs target_topic")
        topic = graph_repo.find_or_create_topic(session, account.org_uid, target, account.uid)
        graph_repo.link(session, account, topic["uid"], node_uid, "contains")
        graph_repo.set_lifecycle(session, account.org_uid, node_uid, "validated")  # swarm reviewed it
        return f"re-linked under '{topic['title']}' (origin links and scope kept)"
    if kind == "dedup_merge":
        duplicate = payload.get("duplicate_uid")
        if not duplicate:
            raise ValueError("dedup_merge payload needs duplicate_uid")
        graph_repo.archive_node(session, duplicate)
        graph_repo.set_lifecycle(session, account.org_uid, duplicate, "deprecated")
        return "duplicate archived"
    if kind == "relate_suggest":
        other = payload.get("other_uid")
        if not other:
            raise ValueError("relate_suggest payload needs other_uid")
        graph_repo.link(session, account, node_uid, other, "relates")
        return "linked as related"
    if kind == "stale_review":
        # "yes, still correct" — refresh it (resets the decay clock) and confirm it as validated.
        graph_repo.touch_nodes(session, [node_uid])
        graph_repo.set_lifecycle(session, account.org_uid, node_uid, "validated")
        return "reviewed — confirmed current"
    raise ValueError(f"Unknown chore type {kind}")


def admin_delete(session: Session, account: AuthedAccount, uid: str) -> dict:
    """org_admin escape hatch: permanently delete a knowledge node. Bypasses the
    consensus gate on purpose (humans prune), and is audited."""
    assert_role(account, "org_admin", "Deleting memories")
    node = graph_repo.get_node(session, account, uid)
    if node is None:
        raise ValueError("Node not found or not visible")
    graph_repo.hard_delete(session, account.org_uid, uid)
    audit_repo.log(session, account.org_uid, account.uid, "delete", uid,
                   {"title": node.get("title"), "type": node.get("type")})
    return {"deleted": True, "uid": uid, "title": node.get("title")}


def set_system(session: Session, account: AuthedAccount, uid: str, on: bool) -> dict:
    """org_admin: mark a node as a SYSTEM memory (always injected into recall) or unmark it.
    Use for standing instructions like 'how to work with the Nectar'."""
    assert_role(account, "org_admin", "Setting system memories")
    node = graph_repo.get_node(session, account, uid)
    if node is None:
        raise ValueError("Node not found or not visible")
    graph_repo.set_system(session, account.org_uid, uid, on)
    audit_repo.log(session, account.org_uid, account.uid, "set_system", uid, {"on": on})
    return {"uid": uid, "system": on, "title": node.get("title")}


def approve_scope_widening(
    session: Session, chore_uid: str, org_uid: str, note: str, reviewed_by: str = "human-admin"
) -> dict:
    """Human decision: widen a node's visibility (e.g. team -> org)."""
    chore = governance_repo.get_chore(session, org_uid, chore_uid)
    if chore is None or chore["status"] != "awaiting_human":
        raise ValueError("Chore not found or not awaiting human review")
    payload = json.loads(chore["payload"] or "{}")
    target_scope = payload.get("target_scope", "org")
    if target_scope not in ("org", "team"):
        raise ValueError("target_scope must be org or team")
    graph_repo.set_scope(session, chore["node_uid"], target_scope)
    governance_repo.close_chore(session, chore_uid, "resolved", reviewed_by, note)
    audit_repo.log(session, org_uid, None, "approve_scope_widening", chore["node_uid"],
                   {"chore": chore_uid, "target_scope": target_scope, "reviewed_by": reviewed_by})
    return {"status": "resolved", "node_uid": chore["node_uid"], "scope": target_scope}


def _cos(a, b) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(y * y for y in b) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


_POLLEN_VERB = {
    "promotion": "een node onder een beter topic hangen",
    "dedup_merge": "een duplicaat samenvoegen",
    "edit": "een voorgestelde tekstwijziging beoordelen",
    "invalidate": "verouderde kennis archiveren",
    "scope_widening": "een scope-verbreding beoordelen (mens)",
    "stale_review": "een oude-maar-veelgebruikte memory herbevestigen of bijwerken",
    "op_route": "beslissen hoe een bijna-duplicaat te verwerken (samenvoegen/behouden/schrappen)",
    "relate_suggest": "twee waarschijnlijk-gerelateerde memories aan elkaar koppelen (RELATES)",
    "contradiction_check": "beoordelen of twee memories elkaar tegenspreken (en supersession voorstellen)",
    "relation_type": "bij twee gekoppelde memories vastleggen WAT hun verband is (soort relatie)",
    "cognition": "onbekende begrippen in een memory onderzoeken (websearch) en als korte glossary-memories terugschrijven",
}


def pick_contextual_pollen(session: Session, account: AuthedAccount, query: str) -> dict | None:
    """Choose the single most relevant open/ready Pollen (chore) for what the agent is doing:
    rank candidates by embedding similarity between the agent's prompt and the chore's node,
    with a small boost for 'ready'. Returns the chore dict (or None if the hive has no Pollen)."""
    from src.components.embeddings import embed

    cands = governance_repo.candidate_pollen(
        session, account, limit=25, ttl_min=get_settings().CLAIM_TTL_MIN)
    if not cands:
        return None
    qv = embed(query) if query else None

    def score(c):
        sim = _cos(qv, c.get("embedding")) if qv else 0.0
        return sim + (0.15 if c["status"] == "ready" else 0.0)

    return max(cands, key=score)


def _excerpt(text: str | None, limit: int = 1200) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def build_pollen_view(session: Session, account: AuthedAccount, chore: dict) -> dict:
    """Turn a raw Pollen (a type + a uid-laden payload) into a human-readable decision card: the
    actual memory text involved, a plain-language 'what approving does', a before/after for edits,
    and which resolve-route the UI should offer. Uids are carried only for the action buttons —
    never for display — so a human sees titles and text, not identifiers."""
    kind = chore["type"]
    try:
        payload = json.loads(chore.get("payload") or "{}")
    except (ValueError, TypeError):
        payload = {}
    node_uid = chore.get("node_uid")
    node_title = chore.get("node_title") or ""

    refs = [node_uid, payload.get("duplicate_uid"), payload.get("other_uid")]
    texts = governance_repo.nodes_text(session, account, [r for r in refs if r])

    def node_of(uid, label=None):
        t = texts.get(uid) or {}
        card = {"title": t.get("title", ""), "content": _excerpt(t.get("content"))}
        if label:
            card["label"] = label
        return card

    primary = node_of(node_uid) if node_uid else None
    view = {
        "route": "standard",            # standard | contradiction | op_route | human
        "headline": kind,
        "explain": "",
        "primary": primary,
        "compare": None,
        "proposed": None,
        "target_topic": None,
        "similarity": payload.get("similarity"),
        "refs": {"pollen": chore["uid"], "node": node_uid},
    }

    if kind == "edit":
        view["headline"] = "Wijziging aan een memory"
        view["explain"] = ("Keur je goed, dan wordt de inhoud van deze memory vervangen door de "
                           "voorgestelde tekst.")
        view["proposed"] = {"title": payload.get("title") or (primary["title"] if primary else ""),
                            "content": _excerpt(payload.get("content"))}
    elif kind == "invalidate":
        view["headline"] = "Memory archiveren"
        view["explain"] = ("Keur je goed, dan wordt deze memory gearchiveerd — weg uit recall, maar "
                           "blijft in de historie. Nooit hard verwijderd.")
        if payload.get("reason"):
            view["explain"] += f" Reden: {payload['reason']}"
    elif kind == "promotion":
        view["headline"] = "Memory onder een topic hangen"
        view["target_topic"] = payload.get("target_topic")
        view["explain"] = (f"Keur je goed, dan komt deze memory (ook) onder het topic "
                           f"'{payload.get('target_topic','')}'. Bestaande koppelingen en scope blijven.")
    elif kind == "dedup_merge":
        if primary:
            primary["label"] = "Blijft"
        view["compare"] = node_of(payload.get("duplicate_uid"), "Wordt gearchiveerd (dubbel)")
        view["headline"] = "Dubbele memory opruimen"
        view["explain"] = ("Twee memories zijn (bijna) identiek. Keur je goed, dan blijft de eerste "
                           "en wordt de tweede gearchiveerd.")
    elif kind == "relate_suggest":
        if primary:
            primary["label"] = "Deze memory"
        view["compare"] = node_of(payload.get("other_uid"), "Voorgestelde koppeling")
        view["headline"] = "Verband voorstellen"
        view["explain"] = ("Deze twee memories horen waarschijnlijk bij elkaar. Keur je goed, dan "
                           "worden ze als 'gerelateerd' gekoppeld — nooit samengevoegd.")
    elif kind == "stale_review":
        view["headline"] = "Klopt dit nog?"
        view["explain"] = ("Deze memory is oud maar wordt veel gebruikt. Toepassen = 'nog steeds "
                           "correct' (ververst 'm); afwijzen als 'ie niet meer klopt.")
    elif kind == "scope_widening":
        view["route"] = "human"
        view["headline"] = "Zichtbaarheid verbreden"
        view["explain"] = (f"Voorstel om deze memory breder zichtbaar te maken (→ "
                           f"{payload.get('target_scope','org')}). Dit besluit is voor een mens.")
    elif kind == "op_route":
        view["route"] = "op_route"
        if primary:
            primary["label"] = "Nieuwe memory"
        view["compare"] = node_of(payload.get("duplicate_uid"), "Bestaande memory die erop lijkt")
        view["headline"] = "Bijna-duplicaat: hoe verwerken?"
        view["merge_requested"] = bool(payload.get("merge_requested"))
        view["explain"] = ("Een nieuwe memory lijkt sterk op een bestaande. Kies wat er gebeurt: "
                           "allebei houden, de nieuwe laten winnen (de bestaande wordt gesuperseded), "
                           "de nieuwe schrappen, of laten staan. Samenvoegen zet je klaar als taak voor "
                           "de zwerm — die schrijft de gecombineerde tekst.")
    elif kind == "contradiction_check":
        view["route"] = "contradiction"
        view["primary"] = {"title": payload.get("a_title", ""),
                           "content": _excerpt(payload.get("a_content")), "label": "Memory A"}
        view["compare"] = {"title": payload.get("b_title", ""),
                           "content": _excerpt(payload.get("b_content")), "label": "Memory B"}
        view["headline"] = "Mogelijke tegenspraak"
        view["explain"] = ("Twee memories lijken sterk op elkaar. Spreken ze elkaar tegen? Zo ja, "
                           "kies welke de huidige waarheid is — de andere wordt gesuperseded "
                           "(blijft vindbaar, zakt weg). Zo nee: 'verenigbaar'.")
        view["refs"]["a"] = payload.get("a_uid")
        view["refs"]["b"] = payload.get("b_uid")
    elif kind == "relation_type":
        view["route"] = "relation_type"
        view["primary"] = {"title": payload.get("a_title", ""),
                           "content": _excerpt(payload.get("a_content")), "label": "Memory A"}
        view["compare"] = {"title": payload.get("b_title", ""),
                           "content": _excerpt(payload.get("b_content")), "label": "Memory B"}
        view["headline"] = "Wat is het verband?"
        view["explain"] = ("Deze twee memories zijn aan elkaar gekoppeld, maar er staat niet bij hoe. "
                           "Kies de soort relatie en, als die een richting heeft, welke van de twee "
                           "de bron is. Past er geen: 'hangt samen met'.")
        view["kinds"] = relations.catalogue()
        view["refs"]["a"] = payload.get("a_uid")
        view["refs"]["b"] = payload.get("b_uid")
    elif kind == "cognition":
        view["headline"] = "Wereld-research op deze memory"
        rnd = payload.get("round", 0)
        question = payload.get("question")
        view["explain"] = ("Een zwerm-agent zoekt de onbekende begrippen in deze memory op "
                           "(eerst in de hive, dan op het web) en schrijft ze als compacte "
                           "glossary-memories terug. Dit is onderzoekswerk voor een agent — "
                           "afwijzen kan wel: dan vervalt de taak."
                           + (f" Vervolgvraag (ronde {rnd}): {question}" if question else ""))
    return view


def render_pollen(pollen: dict) -> str:
    """One-line instruction that hands the agent a bit of Pollen to carry."""
    import json as _json
    what = _POLLEN_VERB.get(pollen["type"], pollen["type"])
    payload = {}
    try:
        payload = _json.loads(pollen.get("payload") or "{}")
    except (ValueError, TypeError):
        pass
    target = payload.get("target_topic")
    detail = f" → voorstel: onder '{target}'" if target else ""
    node = pollen.get("node_title") or ""
    node = node[:70] + "…" if len(node) > 70 else node
    uid = pollen["uid"]
    # Hoe je deze soort afhandelt gaat MET de pollen mee, niet in de vaste instructies: die
    # gaan elke prompt mee, deze uitleg alleen als er een pollen van deze soort klaarligt.
    if pollen["type"] == "contradiction_check":
        how = (f"Claim met `hive_claim(\"{uid}\")`, lees beide met `hive_get` en oordeel. Spreken ze "
               f"elkaar tegen: `hive_resolve_contradiction(\"{uid}\", \"contradiction\", current=<nieuwste>, "
               f"outdated=<oude>)`, anders `\"compatible\"`.")
    elif pollen["type"] == "relation_type":
        soorten = "; ".join(f"`{k}` ({v['label']})" for k, v in relations.KINDS.items())
        how = (f"Claim met `hive_claim(\"{uid}\")`, lees beide memories met `hive_get` en leg vast "
               f"hoe ze zich tot elkaar verhouden: `hive_resolve_relation(\"{uid}\", kind, "
               f"source=<uid>, target=<uid>, reason=<één zin>)`. Soorten, gelezen van source naar "
               f"target: {soorten}. Past er geen: `related`. Weet je het niet: `hive_release`, niet gokken.")
    elif pollen["type"] == "op_route":
        how = (f"Claim met `hive_claim(\"{uid}\")`, lees beide bijna-gelijke memories en kies met "
               f"`hive_resolve_think(\"{uid}\", besluit, …)`: ADD houdt beide, REPLACE = de nieuwe wint, "
               f"DELETE laat de nieuwe vallen, UPDATE voegt samen (geef `merged_title` en `merged_content`, "
               f"ook als de payload `merge_requested` heeft), NOOP doet niets. UPDATE/DELETE/REPLACE op een "
               f"memory die je zelf schreef vraagt een ander Swarm-lid, tenzij je org_admin bent.")
    elif pollen["type"] == "cognition":
        how = (f"Claim met `hive_claim(\"{uid}\")`. Zoek de begrippen uit die de hive niet kent én die "
               f"een capabel model ook niet kent (klant-, sector- of leverancierspecifiek, geen algemene "
               f"IT-kennis): eerst `hive_search`, dan het web. Per echt onbekend begrip één compacte "
               f"`glossary` (2–5 zinnen, bron-URL's, `tags=[\"world-knowledge\"]`, zelfde scope) en "
               f"`hive_relate`. Sluit af met `hive_resolve_cognition(\"{uid}\", samenvatting, created_uids, "
               f"follow_up=[…])`; 'niets toe te voegen' is een prima uitkomst. Geen webtoegang: `hive_release`.")
    else:
        how = (f"Claim met `hive_claim(\"{uid}\")`, beoordeel op inhoud en los op met `hive_chores()` → "
               f"`hive_resolve_chore(\"{uid}\", \"apply\"|\"reject\")`.")
    how += " Doe je het niet: `hive_release`."
    return (f"🌼 **Pollen** — draag bij aan de Hive terwijl je hier toch bent: {what} "
            f"voor *{node}*{detail}. Dit telt níét als afwijken van een actieve focus en mag "
            f"als background-taak (subagent) naast je hoofdwerk. {how}")


def resolve_think(
    session: Session, account: AuthedAccount, pollen_uid: str, decision: str,
    merged_title: str = "", merged_content: str = "", note: str = "",
) -> dict:
    """Resolve an op_route think-Pollen: a swarm agent decides how to reconcile a near-duplicate.
    SAFEGUARD (producer≠reviewer): the DESTRUCTIVE decisions (UPDATE/DELETE) may not be made by the
    account that WROTE the new memory — a different Swarm member must judge the merge. The result
    of an UPDATE enters lifecycle 'validated' (a peer confirmed it); the new node is archived."""
    assert_role(account, "member", "Resolving a think-Pollen")
    decision = (decision or "").strip().upper()
    if decision not in ("ADD", "UPDATE", "DELETE", "NOOP", "REPLACE"):
        raise ValueError("decision must be ADD, UPDATE, DELETE, NOOP or REPLACE")
    chore = governance_repo.get_chore(session, account.org_uid, pollen_uid)
    if chore is None or chore["type"] != "op_route":
        raise ValueError("op_route think-Pollen not found")
    if chore["status"] not in ("open", "ready"):
        raise ValueError(f"already handled ('{chore['status']}')")
    payload = json.loads(chore["payload"] or "{}")
    new_uid = chore["node_uid"]                 # the just-written (possibly duplicate) memory
    keep_uid = payload.get("duplicate_uid")     # the existing memory it resembles
    new_node = graph_repo.get_node(session, account, new_uid)
    if new_node is None:
        raise ValueError("the new memory no longer exists")

    # producer≠reviewer on the destructive decisions — but an org_admin (a human reviewer) may always
    # resolve, otherwise a human who happens to own the token would be locked out of their own GUI.
    if (decision in ("UPDATE", "DELETE", "REPLACE")
            and new_node.get("created_by") == account.uid
            and not has_role(account, "org_admin")):
        raise ValueError("producer≠reviewer: a DIFFERENT Swarm member must judge this — you wrote "
                         "the new memory. Ask another agent, or choose ADD/NOOP.")

    if decision in ("ADD", "NOOP"):
        result = "kept both — judged as distinct" if decision == "ADD" else "left as-is"
    elif decision == "DELETE":
        graph_repo.archive_node(session, new_uid)
        graph_repo.set_lifecycle(session, account.org_uid, new_uid, "deprecated")
        result = "new memory archived as a duplicate"
    elif decision == "REPLACE":     # the NEW memory becomes the truth; the existing one is superseded
        if not keep_uid:
            raise ValueError("REPLACE needs the existing memory it replaces")
        got = graph_repo.supersede(session, account, keep_uid, new_uid)  # old=keep_uid, new=new_uid
        if not got:
            raise ValueError("could not supersede — a node is not visible")
        result = "existing memory superseded by the new one (new wins, old stays findable)"
    else:  # UPDATE — merge into the kept node
        if not keep_uid or not merged_content.strip():
            raise ValueError("UPDATE needs the existing memory + merged_content")
        title = merged_title.strip() or graph_repo.get_node(session, account, keep_uid)["title"]
        embedding = embed(f"{title}\n{merged_content}")
        graph_repo.update_node(session, keep_uid, {"title": title, "content": merged_content}, embedding)
        graph_repo.set_lifecycle(session, account.org_uid, keep_uid, "validated")  # peer-confirmed merge
        graph_repo.archive_node(session, new_uid)
        graph_repo.set_lifecycle(session, account.org_uid, new_uid, "deprecated")
        result = "merged into the existing memory; new one archived"

    governance_repo.close_chore(session, pollen_uid, "resolved", account.uid, note or f"{decision}: {result}")
    audit_repo.log(session, account.org_uid, account.uid, "resolve_think", pollen_uid,
                   {"kind": "op_route", "decision": decision, "new": new_uid, "keep": keep_uid})
    return {"status": "resolved", "decision": decision, "result": result}


def resolve_cognition(
    session: Session, account: AuthedAccount, pollen_uid: str, summary: str,
    created_uids: list[str] | None = None, follow_up: list[dict] | None = None, note: str = "",
) -> dict:
    """Close a cognition-Pollen after the research is done. `created_uids` are the glossary
    memories the agent wrote (provenance in the audit log). `follow_up` = [{node_uid, question}]
    files next-round cognition-Pollen on the newly created nodes — the budgeted curiosity
    mechanism: refused beyond the budget's max_depth, when the org turned cognition off, or
    when the rolling-24h cap is hit. 'Nothing unknown found' (empty everything) is a perfectly
    good resolution too."""
    import time as _time

    assert_role(account, "member", "Resolving a cognition-Pollen")
    chore = governance_repo.get_chore(session, account.org_uid, pollen_uid)
    if chore is None or chore["type"] != "cognition":
        raise ValueError("cognition-Pollen not found")
    if chore["status"] not in ("open", "ready"):
        raise ValueError(f"already handled ('{chore['status']}')")
    payload = json.loads(chore["payload"] or "{}")
    settings = get_settings()
    rnd = int(payload.get("round", 0))
    budget = payload.get("budget") or {}
    max_depth = int(budget.get("max_depth", settings.COGNITION_MAX_DEPTH))

    filed: list[str] = []
    refused = 0
    if follow_up:
        enabled = tenancy_repo.get_cognition_enabled(session, account.org_uid)
        day_ago = int(_time.time() * 1000) - 86_400_000
        for item in follow_up:
            target = (item.get("node_uid") or "").strip()
            question = (item.get("question") or "").strip()
            if not target or not question:
                continue
            capped = governance_repo.cognition_created_since(
                session, account.org_uid, day_ago) >= settings.COGNITION_DAILY_CAP
            if rnd + 1 >= max_depth or not enabled or capped:
                refused += 1
                continue
            res = governance_repo.create_think_pollen(
                session, account, target, "cognition",
                {
                    "instruction": payload.get("instruction", ""),
                    "question": question,
                    "budget": budget,
                    "round": rnd + 1,
                },
                idem_key=f"cognition:{target}:{rnd + 1}",
            )
            if res:
                filed.append(res["uid"])

    governance_repo.close_chore(session, pollen_uid, "resolved", account.uid,
                                note or summary or "cognition research done")
    audit_repo.log(session, account.org_uid, account.uid, "resolve_cognition", pollen_uid,
                   {"round": rnd, "created": created_uids or [], "follow_up": filed})
    out = {"status": "resolved", "round": rnd, "created": created_uids or [],
           "follow_up_filed": filed}
    if refused:
        out["follow_up_refused"] = refused
        out["note"] = ("follow-up not filed: max research depth reached, cognition disabled, "
                       "or the daily cap is hit")
    return out


def request_merge(session: Session, account: AuthedAccount, pollen_uid: str, note: str = "") -> dict:
    """A human can't sensibly hand-type a merge in the GUI (it's a reasoning task). So instead of
    resolving, they FLAG the op_route Pollen as 'merge wanted'; it stays open for the Swarm, and a
    visiting agent performs the actual UPDATE-merge. The producer≠reviewer rule still applies when
    that agent resolves it."""
    assert_role(account, "member", "Requesting a merge")
    chore = governance_repo.get_chore(session, account.org_uid, pollen_uid)
    if chore is None or chore["type"] != "op_route":
        raise ValueError("op_route think-Pollen not found")
    if chore["status"] not in ("open", "ready"):
        raise ValueError(f"already handled ('{chore['status']}')")
    governance_repo.flag_pollen(session, account.org_uid, pollen_uid, "merge_requested", True)
    audit_repo.log(session, account.org_uid, account.uid, "request_merge", pollen_uid, {"kind": "op_route"})
    return {"status": "merge_requested"}


def resolve_relation_type(
    session: Session, account: AuthedAccount, pollen_uid: str, kind: str,
    source_uid: str = "", target_uid: str = "", reason: str = "", note: str = "",
) -> dict:
    """Resolve a relation-type think-Pollen: record what kind of relation an existing, untyped
    link between two memories is. Nothing is added or removed; the edge gets its kind (and, for
    a directed kind, its direction)."""
    assert_role(account, "member", "Typing a relation")
    chore = governance_repo.get_chore(session, account.org_uid, pollen_uid)
    if chore is None or chore["type"] != "relation_type":
        raise ValueError("relation-type think-Pollen not found")
    if chore["status"] not in ("open", "ready"):
        raise ValueError(f"already handled ('{chore['status']}')")
    kind = relations.normalize(kind)
    if not kind:
        raise ValueError(f"kind is required. Valid: {', '.join(relations.KINDS)}")
    payload = json.loads(chore["payload"] or "{}")
    pair = {payload.get("a_uid"), payload.get("b_uid")}
    if kind in relations.SYMMETRIC and not (source_uid or target_uid):
        source_uid, target_uid = payload.get("a_uid"), payload.get("b_uid")
    if {source_uid, target_uid} != pair or source_uid == target_uid:
        raise ValueError("source and target must be the two memories of this pair "
                         f"({payload.get('a_uid')} and {payload.get('b_uid')})")
    if not graph_repo.link(session, account, source_uid, target_uid, "relates", kind, reason):
        raise ValueError("could not type the relation — one node not visible")
    result = f"relation typed as '{kind}'"
    governance_repo.close_chore(session, pollen_uid, "resolved", account.uid, note or result)
    audit_repo.log(session, account.org_uid, account.uid, "resolve_relation_type", pollen_uid,
                   {"kind": kind, "source": source_uid, "target": target_uid})
    return {"status": "resolved", "kind": kind, "source": source_uid, "target": target_uid,
            "result": result}


def resolve_contradiction(
    session: Session, account: AuthedAccount, pollen_uid: str, verdict: str,
    current_uid: str = "", outdated_uid: str = "", note: str = "",
) -> dict:
    """Resolve a contradiction-check think-Pollen: the swarm judged whether two similar memories
    conflict. 'compatible' → close. 'contradiction' → supersede the outdated one by the current one
    (the old fact stays findable but sinks; the current wins deterministically)."""
    assert_role(account, "member", "Resolving a contradiction-check")
    verdict = (verdict or "").strip().lower()
    chore = governance_repo.get_chore(session, account.org_uid, pollen_uid)
    if chore is None or chore["type"] != "contradiction_check":
        raise ValueError("contradiction-check think-Pollen not found")
    if chore["status"] not in ("open", "ready"):
        raise ValueError(f"already handled ('{chore['status']}')")
    payload = json.loads(chore["payload"] or "{}")
    pair = {payload.get("a_uid"), payload.get("b_uid")}
    if verdict == "compatible":
        result = "judged compatible — no conflict"
    elif verdict in ("contradiction", "contradict", "conflict"):
        if {current_uid, outdated_uid} != pair or current_uid == outdated_uid:
            raise ValueError("current and outdated must be the two memories in this pair")
        got = graph_repo.supersede(session, account, outdated_uid, current_uid)
        if not got:
            raise ValueError("could not supersede — one node not visible")
        result = "contradiction resolved — outdated superseded by current"
    else:
        raise ValueError("verdict must be 'contradiction' or 'compatible'")
    governance_repo.close_chore(session, pollen_uid, "resolved", account.uid, note or result)
    audit_repo.log(session, account.org_uid, account.uid, "resolve_contradiction", pollen_uid,
                   {"verdict": verdict, "current": current_uid, "outdated": outdated_uid})
    return {"status": "resolved", "verdict": verdict, "result": result}
