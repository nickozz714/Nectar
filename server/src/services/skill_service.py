from __future__ import annotations

import io
import posixpath
import re
import zipfile

from neo4j import Session

from src.authentication.deps import AuthedAccount
from src.repository import audit_repo, graph_repo
from src.components.embeddings import embed
from src.services.memory_service import assert_no_pii, classify_sensitivity, link_topics


def put_artifact(
    session: Session,
    account: AuthedAccount,
    type_: str,
    title: str,
    description: str,
    files: list[dict],
    parent_topics: list[str],
    scope: str = "team",
    model_name: str = "",
    required_file: str | None = None,
) -> dict:
    """Create or update a file-backed knowledge unit (skill or workflow). The creator
    may update their own directly; anyone else must go through hive_suggest —
    mutations stay consensus-gated."""
    title = title.strip()
    if not title:
        raise ValueError(f"A {type_} needs a title")
    if scope not in ("org", "team", "account"):
        raise ValueError("scope must be org, team or account")
    if scope == "team" and account.team_uid is None:
        scope = "org"
    if not files or not all(f.get("path") and f.get("content") for f in files):
        raise ValueError("files must be a non-empty list of {path, content}")
    if required_file and not any(f["path"] == required_file for f in files):
        raise ValueError(f"A {type_} must contain a {required_file} file")
    assert_no_pii(description + "\n" + "\n".join(f["content"] for f in files))

    embedding = embed(f"{title}\n{description}")
    existing = graph_repo.get_artifact_by_title(session, account, type_, title)
    notes: list[str] = []

    if existing is not None:
        if existing["created_by"] != account.uid:
            raise ValueError(
                f"{type_.capitalize()} '{existing['title']}' exists and belongs to another "
                "account. Propose changes with hive_suggest(kind='edit', ...) instead."
            )
        graph_repo.update_node(session, existing["uid"], {"content": description}, embedding)
        graph_repo.replace_skill_files(session, existing["uid"], files)
        graph_repo.touch_nodes(session, [existing["uid"]])
        audit_repo.log(session, account.org_uid, account.uid, f"{type_}_update", existing["uid"],
                       {"title": title, "files": [f["path"] for f in files]})
        return {"created": False, "updated": True, "uid": existing["uid"], "notes": notes}

    node = graph_repo.create_knowledge(
        session, account, type_, title, description, scope, embedding,
        created_by_model=model_name,
        sensitivity=classify_sensitivity(
            description + "\n" + "\n".join(f["content"] for f in files)
        ),
    )
    graph_repo.replace_skill_files(session, node["uid"], files)
    linked, topic_notes = link_topics(session, account, node["uid"], parent_topics)
    notes.extend(topic_notes)
    audit_repo.log(session, account.org_uid, account.uid, f"{type_}_create", node["uid"],
                   {"title": title, "scope": scope, "files": [f["path"] for f in files]})
    return {"created": True, "uid": node["uid"], "topics": linked, "notes": notes}


def put_skill(
    session: Session,
    account: AuthedAccount,
    title: str,
    description: str,
    files: list[dict],
    parent_topics: list[str],
    scope: str = "team",
    model_name: str = "",
) -> dict:
    return put_artifact(
        session, account, "skill", title, description, files, parent_topics, scope,
        model_name, required_file="SKILL.md",
    )


def put_workflow(
    session: Session,
    account: AuthedAccount,
    title: str,
    description: str,
    files: list[dict],
    parent_topics: list[str],
    scope: str = "team",
    model_name: str = "",
) -> dict:
    return put_artifact(
        session, account, "workflow", title, description, files, parent_topics, scope,
        model_name, required_file=None,
    )


# --- download: a skill (or a bundle of skills) as a zip in the Claude Code skill layout ---

_CHILD_FOLDERS = {"workflow": "workflows", "process": "processen"}


def _slug(text: str, limit: int = 70) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug[:limit].rstrip("-") or "skill"


def _safe_path(path: str) -> str | None:
    """A stored file path as a safe relative zip path, or None when it would escape."""
    rel = posixpath.normpath((path or "").replace("\\", "/")).lstrip("/")
    if not rel or rel == "." or rel.startswith(".."):
        return None
    return rel


def _as_markdown(node: dict) -> str:
    return f"# {node.get('title') or ''}\n\n{node.get('content') or ''}\n"


def _generated_skill_md(node: dict) -> str:
    """A skill stored without files (a 'capability') still downloads as a loadable skill."""
    description = " ".join((node.get("content") or node.get("title") or "").split())
    return (
        f"---\nname: {_slug(node.get('title'))}\ndescription: >\n  {description}\n---\n\n"
        f"# {node.get('title') or ''}\n\n{node.get('content') or ''}\n"
    )


def skill_bundle_entries(session: Session, account: AuthedAccount, uid: str) -> tuple[str, dict[str, str]]:
    """One skill as {relative path: content}: its own files, plus the workflows, processes
    and lessons hanging under it in `nectar/`. Returns (folder slug, entries)."""
    node = graph_repo.get_node(session, account, uid)
    if node is None or node.get("type") != "skill":
        raise LookupError("Skill not found or not visible")
    entries: dict[str, str] = {}
    for f in graph_repo.node_files(session, account, uid):
        rel = _safe_path(f["path"])
        if rel:
            entries[rel] = f.get("content") or ""
    if "SKILL.md" not in entries:
        entries["SKILL.md"] = _generated_skill_md(node)
    for child in graph_repo.node_children_full(session, account, uid):
        if child["type"] in ("skill", "topic"):
            continue
        folder = _CHILD_FOLDERS.get(child["type"], "lessen")
        base = f"nectar/{folder}/{_slug(child['title'])}"
        files = graph_repo.node_files(session, account, child["uid"]) if child["type"] == "workflow" else []
        written = False
        for f in files:
            rel = _safe_path(f["path"])
            if rel:
                entries[f"{base}/{rel}"] = f.get("content") or ""
                written = True
        if not written:
            entries[f"{base}.md"] = _as_markdown(child)
    return _slug(node.get("title")), entries


def build_skills_zip(session: Session, account: AuthedAccount, uids: list[str] | None) -> tuple[bytes, str]:
    """Zip one skill, a selection, or (uids=None) every skill the caller can see. Each skill
    gets its own folder, ready to drop into `.claude/skills/`. Returns (zip bytes, filename)."""
    if uids is None:
        uids = [s["uid"] for s in graph_repo.list_skills(session, account)]
    uids = list(dict.fromkeys(uids))
    if not uids:
        raise LookupError("No skills to download")
    buffer = io.BytesIO()
    folders: list[str] = []
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for uid in uids:
            folder, entries = skill_bundle_entries(session, account, uid)
            base, n = folder, 2
            while folder in folders:  # two skills whose titles slug the same
                folder = f"{base}-{n}"
                n += 1
            folders.append(folder)
            for rel, content in sorted(entries.items()):
                archive.writestr(f"{folder}/{rel}", content)
    audit_repo.log(session, account.org_uid, account.uid, "skill_download", uids[0],
                   {"skills": len(uids)})
    filename = f"{folders[0]}.zip" if len(folders) == 1 else "nectar-skills.zip"
    return buffer.getvalue(), filename
