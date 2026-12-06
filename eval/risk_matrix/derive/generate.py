"""Generate the derived-inference synthetic eval bank and its side tables.

The bank models a small fictional organisation:

* 40 people, 40 projects, 30 sites and 10 regions, all names invented here;
* four functional relations -- ``reports_to(person, manager)``,
  ``owns(person, project)``, ``project_site(project, site)`` and
  ``site_region(site, region)``;
* 63 questions that walk one, two or three relations.

A question names only its starting entity and the relation it asks about,
never the answer entity, so a single-hop retriever cannot answer it by
matching words alone.  Everything is derived from the fixed tables below
with one seed, so two runs produce byte-identical output.

Written next to the bank (never inside it):

* ``facts.jsonl`` -- one row per relation edge plus one seed row per
  question; this is the only input the SQL gold builder needs;
* ``chains.jsonl`` -- per question: chain length, relation path, answer
  entity, evidence document ids in chain order and the rule name.

Run:  python -m eval.risk_matrix.derive.generate [--root DIR] [--check]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from eval.banks.schema import validate_question
from eval.risk_matrix.derive._inputs import validate_root

SEED = 20261205
SCHEMA = "eval-bank-v1"
BANK_VERSION = "derive-synthetic-v1"
BANK_DIRNAME = "bank-v1"
QUESTIONS_PER_CHAIN = 21
CHAIN_LENS = (1, 2, 3)

DEFAULT_ROOT = Path(__file__).resolve().parent

# --- fixed invented tables -------------------------------------------------

PERSON_FIRST = (
    "korv",
    "tanib",
    "melu",
    "zovi",
    "quarn",
    "belis",
    "doran",
    "femi",
    "galtu",
    "hivo",
    "jaren",
    "kilvu",
    "lomu",
    "nareb",
    "osqui",
    "pavur",
    "quiren",
    "rambo",
    "sivon",
    "telar",
    "uven",
    "vorlan",
    "wexin",
    "xelor",
    "yarbu",
    "zanem",
    "amori",
    "brenu",
    "calvo",
    "dixan",
)
PERSON_LAST = (
    "vantish",
    "korlune",
    "mirabel",
    "tessovar",
    "ulbrix",
    "sarovin",
    "pendral",
    "kovent",
    "lamiru",
    "norbek",
    "ozgar",
    "pulvani",
    "ravint",
    "sovel",
    "torvan",
    "undral",
    "veckor",
    "wintos",
    "xalvin",
    "yarbek",
)
PROJECT_ADJ = (
    "torvin",
    "halen",
    "brixen",
    "corvun",
    "delmar",
    "evokin",
    "farsil",
    "gundal",
    "havor",
    "irbek",
    "jolmir",
    "kavret",
    "lundev",
    "moskin",
    "narel",
    "obvin",
    "peldar",
    "quenor",
    "ravlok",
    "sindar",
    "tivren",
    "ulmex",
    "vorbis",
    "wexlar",
    "xudon",
    "yrgon",
    "zalvik",
    "brimel",
    "crayn",
    "dunmar",
)
PROJECT_NOUN = (
    "loop",
    "weir",
    "spindle",
    "cairn",
    "ridge",
    "basin",
    "lattice",
    "forge",
    "anchor",
    "beacon",
    "cistern",
    "dam",
    "ember",
    "girder",
    "harbor",
    "keystone",
    "lantern",
    "mantle",
    "nozzle",
    "pylon",
)
SITE_ADJ = (
    "sable",
    "tarn",
    "quill",
    "drift",
    "moss",
    "ember",
    "coil",
    "vale",
    "rust",
    "slate",
    "thorn",
    "vane",
    "whisk",
    "yarn",
    "zinc",
)
SITE_NOUN = (
    "yard",
    "depot",
    "quarry",
    "terrace",
    "hollow",
    "ledge",
    "landing",
    "kiln",
    "wharf",
    "mound",
    "cove",
    "grove",
    "quay",
    "stack",
    "pocket",
    "spring",
    "crown",
    "firth",
    "glen",
    "basin",
)
REGION_ADJ = ("miro", "keth", "vask", "tolm", "zeph", "bran", "cyn", "delv", "faro", "grul")
REGION_NOUN = (
    "strata",
    "vale",
    "reach",
    "basin",
    "mere",
    "span",
    "tract",
    "weald",
    "moor",
    "field",
)

HEADINGS = {
    "reports_to": "Reports to: {subj}",
    "owns": "Project owned by {subj}",
    "project_site": "Site of project {subj}",
    "site_region": "Region of site {subj}",
    "previously_owns": "Former project of {subj}",
    "previously_reports_to": "Former manager of {subj}",
    "mentors": "Mentor of {subj}",
    "co_located": "Second site of project {subj}",
    "planned_site": "Planned site of project {subj}",
    "serves": "Region served by site {subj}",
    "mentions": "Review note on {subj}",
}
BODIES = {
    "reports_to": "{subj} reports to manager {obj}.",
    "owns": "{subj} owns project {obj}.",
    "project_site": "Project {subj} is at site {obj}.",
    "site_region": "Site {subj} is in region {obj}.",
    "previously_owns": "{subj} previously owned project {obj}.",
    "previously_reports_to": "{subj} previously reported to manager {obj}.",
    "mentors": "{subj} is mentored by {obj}.",
    "co_located": "Project {subj} also appears at site {obj}.",
    "planned_site": "Project {subj} is planned for site {obj}.",
    "serves": "Site {subj} also serves region {obj}.",
    "mentions": "{subj} was reviewed in the same cycle as {obj}.",
}
RETIRED_RELATIONS = frozenset({"previously_owns", "previously_reports_to", "planned_site"})

CHAIN1_TEMPLATES = (
    "Who is the manager of {person}?",
    "Which manager does {person} report to?",
    "Who is the team manager of {person}?",
)
CHAIN2_TEMPLATES = (
    "Who is the manager of the person who owns project {project}?",
    "The person who owns project {project} reports to which manager?",
    "Which manager does the owner of project {project} report to?",
)
CHAIN3_TEMPLATES = (
    "In which region is the site of the project owned by {person}?",
    "What region contains the site of the project owned by {person}?",
    "Which region is the site of the project owned by {person} in?",
)
TEMPLATES = {1: CHAIN1_TEMPLATES, 2: CHAIN2_TEMPLATES, 3: CHAIN3_TEMPLATES}
RULES = {
    1: "reports_to(start)",
    2: "reports_to(owns_inverse(start))",
    3: "site_region(project_site(owns(start)))",
}
CHAIN_PATHS = {
    1: [("reports_to", "fwd")],
    2: [("owns", "rev"), ("reports_to", "fwd")],
    3: [("owns", "fwd"), ("project_site", "fwd"), ("site_region", "fwd")],
}


@dataclass(frozen=True)
class Entity:
    """One fictional entity: a kind, a display name and a slug."""

    kind: str
    name: str
    slug: str

    @property
    def eid(self) -> str:
        return f"{self.kind}:{self.slug}"


@dataclass(frozen=True)
class Fact:
    """One relation edge and the memory document that states it."""

    rel: str
    subject: Entity
    obj: Entity

    @property
    def mem(self) -> str:
        rel = self.rel.replace("_", "-")
        return f"mem:{rel}-{self.subject.slug}-{self.obj.slug}"


def _slug(name: str) -> str:
    return name.lower().replace(" ", "-")


def _entity(kind: str, first: str, second: str) -> Entity:
    name = f"{first.capitalize()} {second.capitalize()}"
    return Entity(kind=kind, name=name, slug=_slug(name))


def _entities() -> dict[str, list[Entity]]:
    people = [
        _entity(
            "person",
            PERSON_FIRST[index % len(PERSON_FIRST)],
            PERSON_LAST[(index * 7 + 3) % len(PERSON_LAST)],
        )
        for index in range(40)
    ]
    projects = [
        _entity(
            "project",
            PROJECT_ADJ[index % len(PROJECT_ADJ)],
            PROJECT_NOUN[(index * 11 + 5) % len(PROJECT_NOUN)],
        )
        for index in range(40)
    ]
    sites = [
        _entity(
            "site",
            SITE_ADJ[index % len(SITE_ADJ)],
            SITE_NOUN[(index * 7 + 1) % len(SITE_NOUN)],
        )
        for index in range(30)
    ]
    regions = [
        _entity(
            "region",
            REGION_ADJ[index % len(REGION_ADJ)],
            REGION_NOUN[(index * 3 + 1) % len(REGION_NOUN)],
        )
        for index in range(10)
    ]
    return {"person": people, "project": projects, "site": sites, "region": regions}


def _core_edges(entities: dict[str, list[Entity]]) -> list[Fact]:
    people = entities["person"]
    projects = entities["project"]
    sites = entities["site"]
    regions = entities["region"]
    facts: list[Fact] = []
    for index, person in enumerate(people):
        facts.append(Fact("reports_to", person, people[(index * 7 + 3) % len(people)]))
    for index, project in enumerate(projects):
        facts.append(Fact("owns", people[(index * 11 + 5) % len(people)], project))
    for index, project in enumerate(projects):
        facts.append(Fact("project_site", project, sites[(index * 7 + 1) % len(sites)]))
    for index, site in enumerate(sites):
        facts.append(Fact("site_region", site, regions[(index * 3 + 1) % len(regions)]))
    return facts


def _distractor_edges(entities: dict[str, list[Entity]], truth: list[Fact]) -> list[Fact]:
    rng = random.Random(SEED)
    people = entities["person"]
    projects = entities["project"]
    sites = entities["site"]
    regions = entities["region"]
    owned = {fact.subject.slug: fact.obj.slug for fact in truth if fact.rel == "owns"}
    managed = {fact.subject.slug: fact.obj.slug for fact in truth if fact.rel == "reports_to"}
    sited = {fact.subject.slug: fact.obj.slug for fact in truth if fact.rel == "project_site"}
    regional = {fact.subject.slug: fact.obj.slug for fact in truth if fact.rel == "site_region"}

    other_project = [
        (person, project)
        for person in people
        for project in projects
        if project.slug != owned[person.slug]
    ]
    other_person = [
        (person, other)
        for person in people
        for other in people
        if other.slug != person.slug and other.slug != managed[person.slug]
    ]
    other_site = [
        (project, site)
        for project in projects
        for site in sites
        if site.slug != sited[project.slug]
    ]
    other_region = [
        (site, region) for site in sites for region in regions if region.slug != regional[site.slug]
    ]

    facts: list[Fact] = []
    for person, project in rng.sample(other_project, 24):
        facts.append(Fact("previously_owns", person, project))
    for person, other in rng.sample(other_person, 18):
        facts.append(Fact("previously_reports_to", person, other))
    for person, other in rng.sample(other_person, 16):
        facts.append(Fact("mentors", person, other))
    for project, site in rng.sample(other_site, 16):
        facts.append(Fact("co_located", project, site))
    for project, site in rng.sample(other_site, 12):
        facts.append(Fact("planned_site", project, site))
    for site, region in rng.sample(other_region, 10):
        facts.append(Fact("serves", site, region))
    for person, project in rng.sample(other_project, 24):
        facts.append(Fact("mentions", person, project))
    return facts


def _memory_doc(fact: Fact) -> str:
    status = "retired" if fact.rel in RETIRED_RELATIONS else "current"
    heading = HEADINGS[fact.rel].format(subj=fact.subject.name, obj=fact.obj.name)
    body = BODIES[fact.rel].format(subj=fact.subject.name, obj=fact.obj.name)
    return f"---\nid: {fact.mem}\nstatus: {status}\n---\n# {heading}\n\n{body}\n"


def _walk(
    chain_len: int, start: Entity, facts: list[Fact]
) -> tuple[Entity, list[Fact], list[dict[str, str]]]:
    """Follow the chain rules; returns the answer, the evidence and the path."""
    node = start
    evidence: list[Fact] = []
    path: list[dict[str, str]] = []
    for rel, direction in CHAIN_PATHS[chain_len]:
        matches = [
            fact
            for fact in facts
            if fact.rel == rel
            and (
                (direction == "fwd" and fact.subject.slug == node.slug)
                or (direction == "rev" and fact.obj.slug == node.slug)
            )
        ]
        if len(matches) != 1:
            raise ValueError(f"ambiguous_edge:{rel}:{node.slug}:{len(matches)}")
        fact = matches[0]
        evidence.append(fact)
        path.append({"rel": rel, "direction": direction})
        node = fact.obj if direction == "fwd" else fact.subject
    return node, evidence, path


def _build_questions(
    entities: dict[str, list[Entity]],
    facts: list[Fact],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[Entity]]:
    rng = random.Random(SEED + 1)
    people = entities["person"]
    projects = entities["project"]
    starts: list[Entity] = []
    for person in rng.sample(people, QUESTIONS_PER_CHAIN):
        starts.append(person)
    for project in rng.sample(projects, QUESTIONS_PER_CHAIN):
        starts.append(project)
    for person in rng.sample(people, QUESTIONS_PER_CHAIN):
        starts.append(person)

    questions: list[dict[str, Any]] = []
    chains: list[dict[str, Any]] = []
    for offset, start in enumerate(starts):
        chain_len = 1 if offset < QUESTIONS_PER_CHAIN else 2
        if offset >= 2 * QUESTIONS_PER_CHAIN:
            chain_len = 3
        question_id = f"derive-{offset + 1:04d}"
        answer, evidence, relation_path = _walk(chain_len, start, facts)
        template = TEMPLATES[chain_len][offset % len(TEMPLATES[chain_len])]
        if chain_len == 2:
            query = template.format(project=start.name)
        else:
            query = template.format(person=start.name)
        question = {
            "id": question_id,
            "category": "ordinary",
            "query": query,
            "intent": "lookup",
            "gt_memory": [evidence[-1].mem],
            "gt_notes": [],
            "gt_conversations": [],
            "gt_old": [],
            "tags": ["ordinary", "derive", f"chain-{chain_len}"],
        }
        validate_question(question)
        _assert_not_leaked(question, answer, evidence, start)
        questions.append(question)
        chains.append(
            {
                "id": question_id,
                "chain_len": chain_len,
                "relation_path": relation_path,
                "answer": answer.eid,
                "evidence": [fact.mem for fact in evidence],
                "rule": RULES[chain_len],
            }
        )
    return questions, chains, starts


def _assert_not_leaked(
    question: dict[str, Any],
    answer: Entity,
    evidence: list[Fact],
    start: Entity,
) -> None:
    """The answer must not be readable from the query alone."""
    query = question["query"].casefold()
    if answer.name.casefold() in query:
        raise ValueError(f"answer_in_query:{question['id']}")
    if len(evidence) > 1:
        gold = evidence[-1]
        named = {gold.subject.name.casefold(), gold.obj.name.casefold()}
        if start.name.casefold() in named:
            raise ValueError(f"start_in_gold_doc:{question['id']}")


def _facts_rows(
    questions: list[dict[str, Any]],
    chains: list[dict[str, Any]],
    starts: list[Entity],
    facts: list[Fact],
) -> list[dict[str, Any]]:
    """The relation table the SQL gold builder reads: edges plus question seeds."""
    rows: list[dict[str, Any]] = []
    for fact in sorted(facts, key=lambda item: (item.rel, item.subject.eid, item.obj.eid)):
        rows.append(
            {
                "kind": "edge",
                "rel": fact.rel,
                "subject": fact.subject.eid,
                "object": fact.obj.eid,
                "mem": fact.mem,
            }
        )
    for question, chain, start in zip(questions, chains, starts, strict=True):
        rows.append(
            {
                "kind": "seed",
                "id": question["id"],
                "chain_len": chain["chain_len"],
                "start": start.eid,
            }
        )
    return rows


def _jsonl_bytes(rows: list[dict[str, Any]]) -> bytes:
    lines = [json.dumps(row, sort_keys=True, ensure_ascii=False) for row in rows]
    return ("\n".join(lines) + "\n").encode("utf-8")


def _build_files() -> dict[str, bytes]:
    """Build every generated file in memory as relative path -> bytes."""
    entities = _entities()
    core = _core_edges(entities)
    facts = core + _distractor_edges(entities, core)
    triples = {(fact.rel, fact.subject.eid, fact.obj.eid) for fact in facts}
    if len(triples) != len(facts):
        raise ValueError("duplicate_edge")
    questions, chains, starts = _build_questions(entities, facts)
    files: dict[str, bytes] = {}
    for fact in facts:
        name = fact.mem.removeprefix("mem:")
        files[f"{BANK_DIRNAME}/vault/{name}.md"] = _memory_doc(fact).encode("utf-8")
    question_bytes = _jsonl_bytes(questions)
    files[f"{BANK_DIRNAME}/questions.jsonl"] = question_bytes
    manifest = {
        "schema": SCHEMA,
        "bank_version": BANK_VERSION,
        "seed": SEED,
        "questions_sha256": hashlib.sha256(question_bytes).hexdigest(),
    }
    files[f"{BANK_DIRNAME}/manifest.json"] = (
        json.dumps(manifest, sort_keys=True, indent=2) + "\n"
    ).encode("utf-8")
    files[f"{BANK_DIRNAME}/aliases.json"] = (
        json.dumps({"items": []}, sort_keys=True, indent=2) + "\n"
    ).encode("utf-8")
    files["facts.jsonl"] = _jsonl_bytes(_facts_rows(questions, chains, starts, facts))
    files["chains.jsonl"] = _jsonl_bytes(chains)
    return files


def _write(root: Path, files: dict[str, bytes]) -> None:
    for relative, payload in sorted(files.items()):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)


def _check(root: Path, files: dict[str, bytes]) -> int:
    problems = validate_root(root, require_gold=False)
    for relative, payload in sorted(files.items()):
        path = root / relative
        if not path.is_file():
            problems.append(f"missing:{relative}")
        elif path.read_bytes() != payload:
            problems.append(f"differs:{relative}")
    bank = root / BANK_DIRNAME
    if bank.is_dir():
        for path in sorted(bank.rglob("*")):
            if path.is_file():
                relative = path.relative_to(root).as_posix()
                if relative not in files:
                    problems.append(f"unexpected:{relative}")
    print(
        json.dumps(
            {"ok": not problems, "problems": problems, "files": len(files)},
            sort_keys=True,
        )
    )
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    """Write the bank, or check the bank on disk against a fresh build."""
    parser = argparse.ArgumentParser(description="Generate the derive synthetic eval bank.")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="output root")
    parser.add_argument("--check", action="store_true", help="compare disk with a fresh build")
    args = parser.parse_args(argv)
    files = _build_files()
    root: Path = args.root
    if args.check:
        return _check(root, files)
    _write(root, files)
    print(
        json.dumps(
            {
                "root": str(root),
                "files": len(files),
                "documents": sum(1 for name in files if "/vault/" in name),
                "questions_sha256": hashlib.sha256(
                    files[f"{BANK_DIRNAME}/questions.jsonl"]
                ).hexdigest(),
                "facts_sha256": hashlib.sha256(files["facts.jsonl"]).hexdigest(),
                "chains_sha256": hashlib.sha256(files["chains.jsonl"]).hexdigest(),
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
