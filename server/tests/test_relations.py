"""Typed relations: a RELATES edge can say WHAT the relation is, existing untyped edges are
offered to the swarm as relation-type Pollen, and a backup keeps the kind."""
from __future__ import annotations

import pytest

from src.components import relations
from src.repository import backup_repo, graph_repo
from src.services import curation_service, governance_service, memory_service


def _mem(graph, acc, title, content, kind="memory"):
    return memory_service.remember(graph, acc, kind, title, content, ["Relaties"],
                                   scope="org", force=True)["uid"]


def _edges(graph, a, b):
    return [dict(r) for r in graph.run(
        "MATCH (x:Knowledge)-[r:RELATES]-(y:Knowledge) WHERE x.uid = $a AND y.uid = $b "
        "RETURN startNode(r).uid AS src, r.kind AS kind, r.reason AS reason", a=a, b=b)]


@pytest.fixture
def pair(graph, account):
    admin = account("nick", role="org_admin")
    a = _mem(graph, admin, "Les uit de storing van de nachtelijke verwerking in maart",
             "De verwerking liep vast omdat de index niet in het geheugen paste.", "learning")
    b = _mem(graph, admin, "Besluit de zoekindex gecomprimeerd op schijf te zetten",
             "De index staat voortaan gecomprimeerd op schijf en wordt per vraag gelezen.", "decision")
    return admin, a, b


def test_untyped_relation_still_works(graph, pair):
    admin, a, b = pair
    assert graph_repo.link(graph, admin, a, b, "relates")
    rel = graph_repo.get_node(graph, admin, a)["related"]
    assert [(r["uid"], r["kind"], r["label"]) for r in rel] == [(b, "", "gerelateerd")]


def test_kind_is_stored_and_read_from_both_sides(graph, pair):
    admin, a, b = pair
    graph_repo.link(graph, admin, b, a, "relates", "derived_from", "het besluit volgde op de storing")
    from_b = graph_repo.get_node(graph, admin, b)["related"][0]
    from_a = graph_repo.get_node(graph, admin, a)["related"][0]
    assert (from_b["kind"], from_b["direction"], from_b["label"]) == ("derived_from", "out", "komt voort uit")
    assert (from_a["kind"], from_a["direction"], from_a["label"]) == ("derived_from", "in", "leidde tot")
    assert from_a["reason"] == "het besluit volgde op de storing"


def test_typing_an_existing_relation_keeps_one_edge_and_turns_it(graph, pair):
    admin, a, b = pair
    graph_repo.link(graph, admin, a, b, "relates")                       # a -> b, no kind
    graph_repo.link(graph, admin, b, a, "relates", "derived_from")       # really b -> a
    assert _edges(graph, a, b) == [{"src": b, "kind": "derived_from", "reason": ""}]
    graph_repo.link(graph, admin, a, b, "relates", "contradicts")        # symmetric: no turning
    assert _edges(graph, a, b) == [{"src": b, "kind": "contradicts", "reason": ""}]
    graph_repo.link(graph, admin, a, b, "relates")                       # no kind: nothing changes
    assert _edges(graph, a, b) == [{"src": b, "kind": "contradicts", "reason": ""}]


def test_unknown_kind_is_refused_with_the_valid_list(graph, pair):
    admin, a, b = pair
    with pytest.raises(ValueError, match="supports"):
        graph_repo.link(graph, admin, a, b, "relates", "veroorzaakt")
    assert _edges(graph, a, b) == []
    assert relations.normalize("Derived-From") == "derived_from"


def test_scan_offers_untyped_relations_and_resolving_types_them(graph, pair):
    admin, a, b = pair
    graph_repo.link(graph, admin, a, b, "relates")
    res = curation_service.relation_type_scan(graph, admin)
    assert (res["opened"], res["untyped"], res["typed"]) == (1, 1, 0)
    assert curation_service.relation_type_scan(graph, admin)["opened"] == 0      # not offered twice
    chore = res["pairs"][0]["chore"]

    with pytest.raises(ValueError, match="source and target"):                    # a direction is needed
        governance_service.resolve_relation_type(graph, admin, chore, "derived_from")
    with pytest.raises(ValueError, match="needs an answer"):                      # not a yes/no task
        governance_service.admin_resolve(graph, admin, chore, "apply", "ok")
    out = governance_service.resolve_relation_type(
        graph, admin, chore, "derived_from", source_uid=b, target_uid=a, reason="volgde op de storing")
    assert out["status"] == "resolved"
    assert _edges(graph, a, b) == [{"src": b, "kind": "derived_from", "reason": "volgde op de storing"}]
    after = curation_service.relation_type_scan(graph, admin)
    assert (after["opened"], after["untyped"], after["by_kind"]) == (0, 0, {"derived_from": 1})
    with pytest.raises(ValueError, match="already handled"):
        governance_service.resolve_relation_type(graph, admin, chore, "related")


def test_a_rejected_relation_task_is_not_offered_again(graph, pair):
    admin, a, b = pair
    graph_repo.link(graph, admin, a, b, "relates")
    chore = curation_service.relation_type_scan(graph, admin)["pairs"][0]["chore"]
    governance_service.admin_resolve(graph, admin, chore, "reject", "niet nodig")
    assert curation_service.relation_type_scan(graph, admin)["opened"] == 0
    assert _edges(graph, a, b) == [{"src": a, "kind": None, "reason": None}]      # the link stays


def test_symmetric_kind_needs_no_direction(graph, pair):
    admin, a, b = pair
    graph_repo.link(graph, admin, a, b, "relates")
    chore = curation_service.relation_type_scan(graph, admin)["pairs"][0]["chore"]
    governance_service.resolve_relation_type(graph, admin, chore, "alternative_to")
    assert _edges(graph, a, b)[0]["kind"] == "alternative_to"


def test_scan_is_for_maintainers(graph, account):
    with pytest.raises(Exception):
        curation_service.relation_type_scan(graph, account("lid", role="member"))


def test_backup_keeps_the_kind(graph, pair):
    admin, a, b = pair
    graph_repo.link(graph, admin, a, b, "relates", "supports", "meting")
    dump = backup_repo.export_all(graph, admin.org_uid)
    backup_repo.wipe(graph, admin.org_uid)
    backup_repo.import_all(graph, admin.org_uid, dump)
    assert _edges(graph, a, b) == [{"src": a, "kind": "supports", "reason": "meting"}]
    old = {"nodes": dump["nodes"], "attachments": [],                              # a dump from before kinds
           "relationships": [{"a": r["a"], "b": r["b"], "t": r["t"]} for r in dump["relationships"]]}
    backup_repo.wipe(graph, admin.org_uid)
    backup_repo.import_all(graph, admin.org_uid, old)
    assert _edges(graph, a, b) == [{"src": a, "kind": None, "reason": None}]


def test_relate_over_http_and_kinds_catalogue(graph, pair, client):
    admin, a, b = pair
    from src.repository import tenancy_repo
    token = tenancy_repo.create_token(graph, admin.uid, "toets", None)["token"]
    h = {"Authorization": f"Bearer {token}"}
    r = client.post("/graph/relate", headers=h, json={"parent_uid": a, "child_uid": b,
                                                      "relation": "relates", "kind": "supports"})
    assert r.status_code == 200, r.text
    r = client.post("/graph/relate", headers=h, json={"parent_uid": a, "child_uid": b,
                                                      "relation": "relates", "kind": "onzin"})
    assert r.status_code == 400
    k = client.get("/graph/relation-kinds", headers=h).json()
    assert {x["kind"] for x in k["kinds"]} == set(relations.KINDS)
    assert k["stats"]["by_kind"] == {"supports": 1}


def test_the_tools_set_and_resolve_a_kind(graph, pair, monkeypatch):
    """hive_relate with a kind (also as shorthand in `relation`), and hive_resolve_relation."""
    from contextlib import contextmanager
    from src.tools import registry
    admin, a, b = pair

    @contextmanager
    def authed():
        yield graph, admin
    monkeypatch.setattr(registry, "_authed", authed)
    call = lambda tool, *args, **kw: getattr(tool, "fn", tool)(*args, **kw)

    assert call(registry.hive_relate, a, b, "relates") == {"linked": True, "relation": "relates", "kind": ""}
    chore = curation_service.relation_type_scan(graph, admin)["pairs"][0]["chore"]
    assert call(registry.hive_relate, a, b, "supports")["kind"] == "supports"          # shorthand
    with pytest.raises(ValueError, match="only applies"):
        call(registry.hive_relate, a, b, "contains", kind="supports")
    out = call(registry.hive_resolve_relation, chore, "derived_from", source=b, target=a, reason="x")
    assert out["kind"] == "derived_from"
    assert _edges(graph, a, b) == [{"src": b, "kind": "derived_from", "reason": "x"}]


# ── Search uses the kind ────────────────────────────────────────────────────────────────────

def test_expansion_orders_neighbours_by_kind_not_by_chance(graph, account):
    """With more neighbours than fit, the ones a hit contradicts or rests on win from the
    glossaries that merely explain a term in it."""
    admin = account("nick", role="org_admin")
    hit = _mem(graph, admin, "Besluit de nachtelijke verwerking als los proces te draaien",
               "De verwerking draait voortaan als eigen proces, een keer per nacht.", "decision")
    why = _mem(graph, admin, "Meting van het geheugen van de werker voor de splitsing",
               "De werker hield vijf gigabyte vast door de index in het geheugen.", "learning")
    clash = _mem(graph, admin, "Ouder besluit om alles in een enkel proces te houden",
                 "Alles blijft in een proces zodat er minder onderdelen zijn.", "decision")
    terms = [_mem(graph, admin, f"Begrip nummer {i} uit de uitleg over werkgeheugen",
                  f"Uitleg van begrip {i} dat in het besluit voorkomt.", "glossary") for i in range(6)]
    for t in terms:
        graph_repo.link(graph, admin, t, hit, "relates", "explains")
    graph_repo.link(graph, admin, why, hit, "relates", "supports")
    graph_repo.link(graph, admin, clash, hit, "relates", "contradicts")

    got = graph_repo.neighbors_for(graph, admin, [hit], limit=3)
    assert [n["uid"] for n in got[:2]] == [clash, why]
    assert got[0]["_via"]["label"] == "weerspreekt" and got[1]["_via"]["label"] == "wordt onderbouwd door"
    assert got[2]["_via"]["kind"] == "explains" and got[2]["_via"]["weight"] < 1 < got[1]["_via"]["weight"]


def test_search_result_says_what_it_is_linked_to(graph, account):
    from src.services import search_service
    admin = account("nick", role="org_admin")
    new = _mem(graph, admin, "Besluit zoekindex gecomprimeerd op schijf bewaren voor de werker",
               "De zoekindex wordt gecomprimeerd op schijf bewaard en per vraag gelezen.", "decision")
    old = _mem(graph, admin, "Afspraak dat tabellen in het geheugen blijven staan tijdens de nacht",
               "Tabellen blijven tijdens de nacht in het geheugen voor de snelheid.", "decision")
    term = _mem(graph, admin, "Productkwantisatie als manier om vectoren kleiner te maken",
                "Productkwantisatie splitst een vector in stukken en bewaart per stuk een code.", "glossary")
    graph_repo.link(graph, admin, new, old, "relates", "contradicts", "schijf tegenover geheugen")
    graph_repo.link(graph, admin, term, new, "relates", "explains")

    res = search_service.search(graph, admin, "zoekindex gecomprimeerd op schijf bewaren", touch=False)
    top = next(n for n in res if n["uid"] == new)
    assert [(r["kind"], r["uid"]) for r in top["relations"]] == [("contradicts", old)]   # no glossary noise
    text = search_service.render_results(res)
    assert "⚠ weerspreekt: 'Afspraak dat tabellen in het geheugen blijven staan" in text
    via = next(n for n in res if n["uid"] == old).get("via")
    if via:                                    # the old decision only surfaced through the link
        assert via["label"] == "weerspreekt" and "gevonden via een verband" in text
    assert all("_via" not in n for n in res)
