"""O2 stage 5: copying a build into the analysis graph (no Neo4j needed: a stand-in records
the Cypher and rows)."""

import datetime as dt
import re
from pathlib import Path

from f.dhr.O2 import neo4j_copy as nc

ROOT = Path(__file__).resolve().parents[1]
IID = "wiki-20261201-010000-ab12"


def sample() -> dict:
    return {
        "instance": {
            "instance_id": IID,
            "name": "Pilot build",
            "created_by": "rshields",
            "created_at": dt.datetime(2026, 12, 1, 1, 0, tzinfo=dt.UTC),
            "dataset": "DHRC-100",
            "reviews": "pilot",
            "model": "qwen-27b-bf16-graphs",
            "status": "built",
            "finished_at": None,
        },
        "documents": [("Mary - Bromley",), ("Betty - Ceredigion",)],
        "nodes": [
            ("Mary - Bromley", "Adult A", ["Kind: person", "The victim"], 4),
            (
                "Mary - Bromley",
                "Metropolitan Police Service",
                ["Kind: agency", "Type: Police force"],
                3,
            ),
            (
                "Mary - Bromley",
                "Assault on the stairs",
                ["Kind: event", "Date: 2017-04-02", "Adult B pushed Adult A"],
                1,
            ),
            ("Betty - Ceredigion", "Adult A", ["Kind: person"], 2),
            (
                "Betty - Ceredigion",
                "Metropolitan Police Service",
                ["Kind: agency", "Type: Police force"],
                1,
            ),
        ],
        "relations": [
            ("Mary - Bromley", "Adult A", "Metropolitan Police Service", "Referred to"),
            ("Betty - Ceredigion", "Adult A", "Metropolitan Police Service", "Referred to"),
            ("Mary - Bromley", "Adult A", "Assault on the stairs", "Involved in"),
            ("Mary - Bromley", "Adult A", "Nobody", "Referred to"),  # unknown end: left out
        ],
        "pages": [
            (
                "metropolitan-police-service",
                "Metropolitan Police Service",
                "entity",
                "ok",
                "The police force",
                "Text",
                '["The Met"]',
                '["Agencies"]',
                3,
                None,
            ),
            ("mary-bromley", "Mary - Bromley", "summary", "ok", "", "Text", "[]", "[]", 0, None),
        ],
        "links": [
            ("mary-bromley", "metropolitan-police-service"),
            ("mary-bromley", "missing-page"),
        ],
        "sources": [
            ("metropolitan-police-service", "Mary - Bromley"),
            ("metropolitan-police-service", "Betty - Ceredigion"),
            ("mary-bromley", "Mary - Bromley"),
        ],
    }


def entity(payload, name):
    found = [e["props"] for e in payload["entities"] if e["props"]["name"] == name]
    return found


def test_relation_names_become_safe_relationship_types():
    assert nc.rel_type("Shared information with") == "SHARED_INFORMATION_WITH"
    assert nc.rel_type("Is a") == "IS_A"
    assert nc.rel_type("") == "RELATED_TO"
    assert nc.rel_type("2nd contact") == "R_2ND_CONTACT"
    assert nc.rel_type("x`) DETACH DELETE (n") == "X_DETACH_DELETE_N"


def test_named_organisations_join_across_reviews_but_people_stay_apart():
    p = nc.build_payload(sample())
    police = entity(p, "Metropolitan Police Service")
    assert len(police) == 1 and police[0]["n_reviews"] == 2 and police[0]["shared"]
    adults = entity(p, "Adult A")
    assert len(adults) == 2 and all(a["n_reviews"] == 1 for a in adults)
    labels = {e["props"]["name"]: e["label"] for e in p["entities"]}
    assert labels["Metropolitan Police Service"] == "Agency"
    assert labels["Adult A"] == "Person"
    assert "OrganisationType" in labels.values()


def test_events_keep_their_date_and_relationships_keep_their_reviews():
    p = nc.build_payload(sample())
    assert entity(p, "Assault on the stairs")[0]["date"] == "2017-04-02"
    referred = [r for r in p["relations"] if r["rel"] == "REFERRED_TO"]
    assert len(referred) == 2  # two different Adult As to one police force
    assert all(r["props"]["type"] == "Referred to" for r in referred)
    is_a = [r for r in p["relations"] if r["rel"] == "IS_A"]
    assert len(is_a) == 1 and is_a[0]["props"]["reviews"] == [
        "Betty - Ceredigion",
        "Mary - Bromley",
    ]


def test_wiki_pages_links_and_entity_pages():
    p = nc.build_payload(sample())
    assert {pg["slug"] for pg in p["pages"]} == {"metropolitan-police-service", "mary-bromley"}
    assert p["pages"][0]["aliases"] == ["The Met"]
    assert len(p["links"]) == 1 and p["broken_links"] == 1
    assert len(p["page_reviews"]) == 3
    assert len(p["about"]) == 1 and p["about"][0]["p"].endswith("metropolitan-police-service")


def test_every_uid_is_unique_and_belongs_to_the_build():
    p = nc.build_payload(sample())
    uids = [r["uid"] for r in p["reviews"] + p["pages"]] + [
        e["props"]["uid"] for e in p["entities"]
    ]
    assert len(uids) == len(set(uids))
    assert all(u.startswith(IID + "|") for u in uids)


class FakeTx:
    def __init__(self, log):
        self.log = log

    def run(self, cypher, **params):
        self.log.append((cypher, params))
        return self

    def consume(self):
        return None


class FakeSession(FakeTx):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute_write(self, fn, *args):
        return fn(FakeTx(self.log), *args)


class FakeDriver:
    def __init__(self):
        self.log = []

    def session(self):
        return FakeSession(self.log)


def test_writing_replaces_the_old_copy_then_marks_it_complete():
    driver = FakeDriver()
    counts = nc.write_build(driver, nc.build_payload(sample()), log=lambda m: None)
    cyphers = [c for c, _ in driver.log]
    first_create = next(i for i, c in enumerate(cyphers) if "CREATE (b:Build)" in c)
    deletes = [i for i, c in enumerate(cyphers) if "DETACH DELETE" in c]
    assert deletes and max(deletes) < first_create
    assert all(p.get("id") == IID for c, p in driver.log if "DETACH DELETE" in c)
    assert "complete = true" in cyphers[-1]
    assert counts["pages"] == 2 and counts["page links"] == 1
    # Labels and relationship types put into Cypher are only ever safe words.
    for c in cyphers:
        for word in re.findall(r"CREATE \(e:([^)]+)\)|\[x:([^\]]+)\]", c):
            assert re.fullmatch(r"[A-Za-z0-9_:]+", "".join(word))


def test_one_neo4j_serves_weknora_and_the_browser_behind_caddy():
    compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert "analysis-neo4j" not in compose
    service = compose.split("\n  weknora-neo4j:\n    image:", 1)[1].split("\n\n", 1)[0]
    assert "ports:" not in service  # reached only through Caddy and the Docker network
    assert "neo4j.${DOMAIN}" in service
    caddy = (ROOT / "caddy" / "Caddyfile").read_text(encoding="utf-8")
    assert "neo4j.{$DOMAIN}" in caddy and "weknora-neo4j:7687" in caddy


def test_the_copy_only_deletes_its_own_labels():
    for cypher in nc.delete_statements():
        assert re.match(r"MATCH \(n:(Entity|Page|Review|Build) \{instance_id: \$id\}\)", cypher)


def test_the_browser_opens_ready_to_connect_with_the_team_login():
    caddy = (ROOT / "caddy" / "Caddyfile").read_text(encoding="utf-8")
    block = caddy.split("://neo4j.{$DOMAIN} {", 1)[1]
    assert "redir @page /browser/?connectURL={neo4j_scheme}%3A%2F%2Fteam%40" in block
    assert "https neo4j%2Bs 443" in block  # encrypted over HTTPS; "+" written as %2B
    assert "header Accept *text/html*" in block  # drivers' JSON discovery isn't redirected
    compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert 'NEO4J_browser_retain__connection__credentials: "true"' in compose
    assert 'NEO4J_browser_credential__timeout: "0"' in compose


def test_team_sync_makes_the_shared_login_without_passwords_on_the_command_line():
    team = (ROOT / "server" / "team.sh").read_text(encoding="utf-8")
    assert "ensure_graph_login" in team and "add_graph_login" in team
    assert "CREATE USER team SET PLAINTEXT PASSWORD \\$pw CHANGE NOT REQUIRED" in team
    shell = team.split("graph_shell() {", 1)[1].split("\n}", 1)[0]
    assert "read -r NEO4J_PASSWORD" in shell and " -p " not in shell
    assert "NEO4J_TEAM_PASSWORD:12" in (ROOT / "server" / "weknora.sh").read_text(encoding="utf-8")
    for example in (".env.example", ".env.local.example"):
        assert "NEO4J_TEAM_PASSWORD=" in (ROOT / example).read_text(encoding="utf-8")
