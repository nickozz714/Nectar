"""HTTP access to shared skills — the transport the installer/helper uses to load a skill
into a project's .claude/skills/ without needing the MCP connection."""
from __future__ import annotations


def _token_for(graph, account_obj):
    from src.repository import tenancy_repo

    return tenancy_repo.create_token(graph, account_obj.uid, "test", None,
                                     role=account_obj.role)["token"]


def test_list_and_get_skill_over_http(client, graph, account):
    from src.services import skill_service

    admin = account("nick", role="org_admin")
    files = [{"path": "SKILL.md", "content": "# Demo\nDo the thing."},
             {"path": "resources/helper.py", "content": "print('hi')"}]
    put = skill_service.put_skill(graph, admin, "Demo Skill", "A demo", files, [], scope="org")
    uid = put["uid"]
    headers = {"Authorization": f"Bearer {_token_for(graph, admin)}"}

    listing = client.get("/skills", headers=headers).json()
    assert any(s["uid"] == uid and s["title"] == "Demo Skill" for s in listing)

    got = client.get(f"/skills/{uid}", headers=headers)
    assert got.status_code == 200
    body = got.json()
    assert body["title"] == "Demo Skill"
    paths = {f["path"]: f["content"] for f in body["files"]}
    assert paths["SKILL.md"].startswith("# Demo")
    assert paths["resources/helper.py"] == "print('hi')"


def test_get_non_skill_returns_404(client, graph, account):
    from src.services import memory_service

    admin = account("nick", role="org_admin")
    mem = memory_service.remember(graph, admin, "memory", "Some memory title here",
                                  "body content long enough to pass the gate", [])
    headers = {"Authorization": f"Bearer {_token_for(graph, admin)}"}

    # a memory uid is not a skill -> 404
    assert client.get(f"/skills/{mem['uid']}", headers=headers).status_code == 404
    assert client.get("/skills/does-not-exist", headers=headers).status_code == 404


def test_skills_requires_auth(client):
    # no bearer at all -> rejected (422 missing header); a bogus bearer -> 401
    assert client.get("/skills").status_code in (401, 403, 422)
    assert client.get("/skills", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_put_skill_over_http(client, graph, account):
    admin = account("nick", role="org_admin")
    headers = {"Authorization": f"Bearer {_token_for(graph, admin)}"}
    body = {
        "title": "Published Skill",
        "description": "made via HTTP",
        "parent_topics": ["Fabric werkwijzen"],
        "scope": "org",
        "files": [
            {"path": "SKILL.md", "content": "# Published\nGeneric, client-agnostic."},
            {"path": "run.py", "content": "import os\nprint(os.getenv('X',''))"},
        ],
    }
    r = client.post("/skills", headers=headers, json=body)
    assert r.status_code == 200, r.text
    uid = r.json()["uid"]
    got = client.get(f"/skills/{uid}", headers=headers).json()
    assert got["title"] == "Published Skill"
    assert {f["path"] for f in got["files"]} == {"SKILL.md", "run.py"}


def test_put_skill_requires_skill_md(client, graph, account):
    admin = account("nick", role="org_admin")
    headers = {"Authorization": f"Bearer {_token_for(graph, admin)}"}
    r = client.post("/skills", headers=headers, json={
        "title": "No Manifest", "files": [{"path": "run.py", "content": "print(1)"}]})
    assert r.status_code == 400


def _zip_names(response):
    import io
    import zipfile

    return zipfile.ZipFile(io.BytesIO(response.content))


def test_download_skill_zip_with_children(client, graph, account):
    from src.repository import graph_repo
    from src.services import memory_service, skill_service

    admin = account("nick", role="org_admin")
    files = [{"path": "SKILL.md", "content": "# Demo\nDo the thing."},
             {"path": "scripts/run.py", "content": "print('hi')"},
             {"path": "../escape.txt", "content": "nope"}]
    uid = skill_service.put_skill(graph, admin, "Demo Skill", "A demo", files, [], scope="org")["uid"]
    wf = skill_service.put_workflow(graph, admin, "Guided Deploy", "steps",
                                    [{"path": "workflow.md", "content": "1. go"}], [], scope="org")["uid"]
    proc = memory_service.remember(graph, admin, "process", "Validate the primary key first",
                                   "count the rows per key before anything else, so duplicates surface early", [])["uid"]
    graph_repo.link(graph, admin, uid, wf, "contains")
    graph_repo.link(graph, admin, uid, proc, "contains")
    headers = {"Authorization": f"Bearer {_token_for(graph, admin)}"}

    r = client.get(f"/skills/{uid}/download", headers=headers)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/zip"
    assert 'filename="demo-skill.zip"' in r.headers["content-disposition"]
    z = _zip_names(r)
    names = set(z.namelist())
    assert {"demo-skill/SKILL.md", "demo-skill/scripts/run.py",
            "demo-skill/nectar/workflows/guided-deploy/workflow.md",
            "demo-skill/nectar/processen/validate-the-primary-key-first.md"} <= names
    assert not any("escape" in n for n in names)
    assert z.read("demo-skill/scripts/run.py").decode() == "print('hi')"


def test_download_bundle_and_missing(client, graph, account):
    from src.services import memory_service, skill_service

    admin = account("nick", role="org_admin")
    one = [{"path": "SKILL.md", "content": "# One\nfirst skill body"}]
    two = [{"path": "SKILL.md", "content": "# Two\nsecond and different"}]
    a = skill_service.put_skill(graph, admin, "Alpha Loader", "loads alpha", one, [], scope="org")["uid"]
    b = skill_service.put_skill(graph, admin, "Beta Checker", "checks beta", two, [], scope="org")["uid"]
    mem = memory_service.remember(graph, admin, "memory", "Some memory title here",
                                  "body content long enough to pass the gate", [])["uid"]
    headers = {"Authorization": f"Bearer {_token_for(graph, admin)}"}

    everything = client.get("/skills/download", headers=headers)
    assert everything.status_code == 200
    assert 'filename="nectar-skills.zip"' in everything.headers["content-disposition"]
    assert {"alpha-loader/SKILL.md", "beta-checker/SKILL.md"} <= set(_zip_names(everything).namelist())

    picked = client.get(f"/skills/download?uids={b}", headers=headers)
    assert set(_zip_names(picked).namelist()) == {"beta-checker/SKILL.md"}

    # a memory is not a skill, an unknown uid neither -> 404, also inside a selection
    assert client.get(f"/skills/{mem}/download", headers=headers).status_code == 404
    assert client.get(f"/skills/download?uids={a},nope", headers=headers).status_code == 404
    assert client.get(f"/skills/{a}/download").status_code in (401, 403, 422)
