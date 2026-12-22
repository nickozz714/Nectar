"""The small, fixed vocabulary of relation kinds between knowledge nodes.

A `RELATES` edge used to say only "these two have something to do with each other". A kind says
WHAT: a learning that came out of a decision, a workflow that applies a convention, two memories
that contradict. Deliberately a short list and not an ontology: a kind is optional, a relation
without one stays valid, and nothing has to be modelled before knowledge can be written down.

Hierarchy (`CONTAINS`) and succession (`SUPERSEDES`) keep their own edge types; they are not kinds.
"""
from __future__ import annotations

# key -> label (nl), what it means read from source to target, the label read the other way round
# (None = symmetric: direction carries no meaning), and the group it belongs to.
KINDS: dict[str, dict] = {
    "supports": {
        "label": "onderbouwt", "inverse": "wordt onderbouwd door", "group": "kennis",
        "meaning": "source is the evidence, reason or measurement behind target",
    },
    "contradicts": {
        "label": "weerspreekt", "inverse": None, "group": "kennis",
        "meaning": "the two say something incompatible about the same subject",
    },
    "example_of": {
        "label": "is een voorbeeld van", "inverse": "heeft als voorbeeld", "group": "kennis",
        "meaning": "source is a concrete case of the general rule or concept in target",
    },
    "applies": {
        "label": "past toe", "inverse": "wordt toegepast in", "group": "structuur",
        "meaning": "source (a workflow, skill or process) carries out target (a convention or decision)",
    },
    "depends_on": {
        "label": "bouwt voort op", "inverse": "is de basis van", "group": "structuur",
        "meaning": "source only makes sense, or only works, given target",
    },
    "derived_from": {
        "label": "komt voort uit", "inverse": "leidde tot", "group": "herkomst",
        "meaning": "source (a learning, decision or convention) was drawn from target (an incident, "
                   "an earlier decision, a piece of research)",
    },
    "explains": {
        "label": "legt een begrip uit in", "inverse": "gebruikt het begrip", "group": "kennis",
        "meaning": "source (usually a glossary) explains a term or concept that target uses",
    },
    "alternative_to": {
        "label": "is een alternatief voor", "inverse": None, "group": "kennis",
        "meaning": "two ways to reach the same goal; neither replaces the other",
    },
    "related": {
        "label": "hangt samen met", "inverse": None, "group": "kennis",
        "meaning": "looked at and none of the kinds above fits; a plain association",
    },
}

SYMMETRIC = {k for k, v in KINDS.items() if v["inverse"] is None}

# How much a neighbour reached over a relation of this kind is worth when search expands from a
# hit to what is linked to it (1.0 = an untyped link or topic membership, as before kinds).
# A conflict, the reasoning behind something and what it rests on are the answers that sit "one
# edge away"; a glossary that merely explains a term the hit uses is background and comes last.
EXPANSION: dict[str, float] = {
    "contradicts": 1.6, "supports": 1.35, "derived_from": 1.35, "depends_on": 1.3,
    "applies": 1.3, "example_of": 1.25, "alternative_to": 1.2,
    "related": 0.8, "explains": 0.55,
}
# Kinds worth showing next to a search result ("⚠ weerspreekt: …"). Not 'explains'/'related':
# every memory uses a handful of terms, that list would be noise.
SHOWN = ("contradicts", "alternative_to", "derived_from", "supports", "depends_on", "applies", "example_of")


def expansion_weight(kind: str | None) -> float:
    return EXPANSION.get(kind or "", 1.0)


def normalize(kind: str | None) -> str:
    """'' for no kind; the key for a known kind. Raises with the valid list for anything else."""
    k = (kind or "").strip().lower().replace("-", "_").replace(" ", "_")
    if not k:
        return ""
    if k not in KINDS:
        raise ValueError(f"Unknown relation kind '{kind}'. Valid: {', '.join(KINDS)}")
    return k


def label(kind: str | None, direction: str = "out") -> str:
    """How to read a relation from the node you are looking at ('out' = it is the source)."""
    spec = KINDS.get(kind or "")
    if spec is None:
        return "gerelateerd"
    return spec["label"] if direction == "out" or spec["inverse"] is None else spec["inverse"]


def catalogue() -> list[dict]:
    return [{"kind": k, "label": v["label"], "inverse": v["inverse"], "group": v["group"],
             "symmetric": v["inverse"] is None, "meaning": v["meaning"]} for k, v in KINDS.items()]
