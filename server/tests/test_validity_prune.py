"""Temporal validity, the prune scan and once-per-session standing instructions."""
from __future__ import annotations

import time

import pytest

from src.repository import graph_repo
from src.services import curation_service, memory_service, recall_service, search_service


def _mem(graph, acc, title, content, **kw):
    return memory_service.remember(graph, acc, kw.pop("type_", "memory"), title, content,
                                   ["T"], scope="org", **kw)


def test_parse_valid_until():
    now = time.time() * 1000
    assert memory_service.parse_valid_until("") is None
    assert 29 * 86_400_000 < memory_service.parse_valid_until("30d") - now <= 30 * 86_400_000
    assert memory_service.parse_valid_until("2999-01-01") > now
    for bad in ("morgen", "2020-01-01", "0d"):
        with pytest.raises(ValueError):
            memory_service.parse_valid_until(bad)


def test_expired_knowledge_leaves_search_and_is_pruned(graph, account):
    acc = account("nick", role="org_admin")
    r = _mem(graph, acc, "Registerstand Zeta pijplijn week 40",
             "Stand van het Zeta register: drie open meldingen in de pijplijn deze week.",
             valid_until="30d")
    assert any("valid until" in n for n in r["notes"])
    keep = _mem(graph, acc, "Hoe het Zeta register is opgebouwd en bijgewerkt wordt",
                "Het Zeta register is een blijvende beschrijving van opbouw en werkwijze hier.")
    hits = {n["uid"] for n in search_service.search(graph, acc, "Zeta register", touch=False)}
    assert r["uid"] in hits

    # the end date passes
    graph_repo.set_valid_until(graph, acc.org_uid, r["uid"], int(time.time() * 1000) - 1000)
    hits = {n["uid"] for n in search_service.search(graph, acc, "Zeta register", touch=False)}
    assert r["uid"] not in hits and keep["uid"] in hits

    out = curation_service.prune_scan(graph, acc)
    assert out["expired"] == 1 and out["unused_world_knowledge"] == 0
    row = graph.run("MATCH (n:Knowledge {uid:$u}) RETURN n.archived AS a, n.archived_reason AS r",
                    u=r["uid"]).single()
    assert row["a"] is True and row["r"] == "expired"
    assert curation_service.prune_scan(graph, acc)["expired"] == 0   # idempotent


def test_prune_archives_only_old_never_used_world_knowledge(graph, account):
    acc = account("nick", role="org_admin")
    old = int(time.time() * 1000) - 90 * 86_400_000

    def gl(title, body, tags, created=old, used=0):
        r = _mem(graph, acc, title, body, type_="glossary", tags=tags)
        graph.run("MATCH (n:Knowledge {uid:$u}) SET n.created=$c, n.use_count=$n",
                  u=r["uid"], c=created, n=used)
        return r["uid"]

    unused = gl("Alfa protocol voor berichtenverkeer tussen systemen",
                "Alfa is een algemeen protocol dat berichten uitwisselt tussen systemen.", ["world-knowledge"])
    used = gl("Beta standaard voor identificatie van zorgaanbieders",
              "Beta is een landelijke code waarmee zorgaanbieders worden geidentificeerd.", ["world-knowledge"], used=4)
    fresh = gl("Gamma bibliotheek om afbeeldingen te bewerken in code",
               "Gamma is een bibliotheek waarmee afbeeldingen worden bewerkt en opgeslagen.", ["world-knowledge"],
               created=int(time.time() * 1000))
    own = gl("Delta begrip uit het eigen domein van de klantorganisatie",
             "Delta is een begrip dat alleen binnen deze klantorganisatie zo wordt gebruikt.", ["klant"])

    out = curation_service.prune_scan(graph, acc)
    assert out["unused_world_knowledge"] == 1
    arch = {r["uid"]: r["a"] for r in graph.run(
        "MATCH (n:Knowledge) WHERE n.uid IN $u RETURN n.uid AS uid, coalesce(n.archived,false) AS a",
        u=[unused, used, fresh, own])}
    assert arch == {unused: True, used: False, fresh: False, own: False}


def test_prune_scan_needs_maintainer(graph, account):
    with pytest.raises(ValueError):
        curation_service.prune_scan(graph, account("lid", role="member"))


def test_standing_instructions_in_full_once_per_session(graph, account, monkeypatch):
    acc = account("nick", role="org_admin")
    r = _mem(graph, acc, "Vaste werkinstructie voor iedere verbonden agent",
             "UNIEKE-INSTRUCTIETEKST: schrijf herbruikbare kennis altijd terug naar de hive.",
             type_="convention")
    graph.run("MATCH (n:Knowledge {uid:$u}) SET n.system = true", u=r["uid"])
    recall_service._session_prompts.clear()
    monkeypatch.setattr(recall_service.get_settings(), "RECALL_SYSTEM_EVERY", 3, raising=False)

    def ctx(session_id):
        return recall_service.recall(graph, acc, "iets over deploys", session_id=session_id)["context"]

    full = [("UNIEKE-INSTRUCTIETEKST" in ctx("s1")) for _ in range(7)]
    assert full == [True, False, False, True, False, False, True]
    # the reminder still names the instruction, so the model knows it applies
    assert "Vaste werkinstructie" in ctx("s1")
    # another session starts fresh; a caller without a session id always gets the full text
    assert "UNIEKE-INSTRUCTIETEKST" in ctx("s2")
    assert all("UNIEKE-INSTRUCTIETEKST" in ctx("") for _ in range(3))


def test_standing_instructions_mode_vol_and_geen(graph, account, monkeypatch):
    """LabX rebuilds its context every turn: it asks for the instructions in full each time
    ('vol'); a client that keeps them itself asks for none ('geen')."""
    acc = account("nick", role="org_admin")
    r = _mem(graph, acc, "Vaste werkinstructie voor iedere verbonden agent",
             "UNIEKE-INSTRUCTIETEKST: schrijf herbruikbare kennis altijd terug naar de hive.",
             type_="convention")
    graph.run("MATCH (n:Knowledge {uid:$u}) SET n.system = true", u=r["uid"])
    recall_service._session_prompts.clear()

    def ctx(mode):
        return recall_service.recall(graph, acc, "iets over deploys", session_id="s1",
                                     instructions=mode)["context"]

    assert all("UNIEKE-INSTRUCTIETEKST" in ctx("vol") for _ in range(4))
    geen = ctx("geen")
    assert "UNIEKE-INSTRUCTIETEKST" not in geen and "Vaste werkinstructie" not in geen


def test_scheduler_prunes_each_org_once_per_interval(graph, account):
    from src.components import scheduler
    acc = account("nick", role="org_admin")
    r = _mem(graph, acc, "Registerstand Theta pijplijn van deze week",
             "Stand van het Theta register: twee open meldingen in de pijplijn deze week.",
             valid_until="30d")
    graph_repo.set_valid_until(graph, acc.org_uid, r["uid"], int(time.time() * 1000) - 1000)

    first = scheduler.run_due_once()
    mine = [x for x in first if x["org_uid"] == acc.org_uid]
    assert mine and mine[0]["expired"] == 1
    assert graph.run("MATCH (n:Knowledge {uid:$u}) RETURN n.archived AS a", u=r["uid"]).single()["a"] is True
    # the audit trail shows the scheduler did it, not an account
    row = graph.run(
        "MATCH (e:Audit {action:'prune_scan', org_uid:$o}) "
        "OPTIONAL MATCH (a:Account)-[:DID]->(e) RETURN e.detail AS d, a.uid AS acc", o=acc.org_uid).single()
    assert row["acc"] is None and '"by": "scheduler"' in row["d"]

    # same day: nothing is due, so nothing runs again
    assert [x for x in scheduler.run_due_once() if x["org_uid"] == acc.org_uid] == []

    # a day later it is due again
    graph.run("MATCH (o:Org {uid:$o}) SET o.last_prune = timestamp() - 25*3600*1000", o=acc.org_uid)
    assert [x for x in scheduler.run_due_once() if x["org_uid"] == acc.org_uid]
