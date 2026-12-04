"""O2 stages 1-3, shared: the knowledge graph WeKnora builds beside each wiki.

Rowan, 25 Nov 2026: turn on WeKnora's knowledge graph for every build. This is not the
wiki's page-link graph (the O2 app's Graph tab). For every chunk of every uploaded file,
the model lists the people, agencies, places and events in it with their details, and the
relationships between them, chosen from RELATION_TYPES. WeKnora keeps them in its graph
database (weknora-neo4j in compose.yaml), and shows them in the knowledge base's graph view.

WeKnora's prompt teaches the task by one worked example: EXAMPLE_TEXT and the nodes and
relations it should give (EXAMPLE_NODES, EXAMPLE_RELATIONS). The example is made up, in the
style of a DHR, and names nobody real. To change which relationships are kept, change
RELATION_TYPES and the example together: the prompt tells the model to use only the listed
types, so an example using others would contradict it.

Fix (25 Nov 2026, problem review "O2 knowledge graph split by review"): Problem: the graph
was one island per review, because WeKnora keeps each file's entities apart, and agencies
were named differently from review to review ("the police", "the Met", "Police"). Why: WeKnora
saves an entity under its name and its file (apoc.merge.node on name and kg), which no prompt
can change, and the prompt didn't say how to name agencies. Solution: the model now starts
each entity's details with its kind ("Kind: person", "Kind: agency", ...) and each agency's
with its type ("Type: Community Safety Partnership"), so the O2 app and the analysis can join
a named organisation across reviews, group organisations of one type under a node for that
type (Wiltshire and Bromley CSPs stay two), and never join people (f/dhr/O2/entities.py). It
names each agency in full, with its area, or by its type alone when the review gives no name,
so the same agency matches and different ones don't. Builds made before this have no kinds
or types; for those, f/dhr/O2/entities.py goes by the name.

Change (29 Nov 2026, Rowan: "fix these settings"): Problem: events were linked only to a
date node and a place, so nothing said who took part, and a date such as "March 2017" can't
be sorted into a timeline (O3). The example also linked an event to a person ("Took place at"
the GP) and never showed a GP practice as an agency, the homicide or criminal-justice events,
or a parent. Solution: every event carries "Date: YYYY-MM-DD" (or YYYY-MM, YYYY: as precise
as the text) and links by "Involved in" to everyone who took part; four more relationship
types ("Involved in", "Shared information with", "Discussed at", "Arrested") and "Parent of"
(so a parent and a child can be told apart); the instructions say which way round to write a
relationship; and the example shows all of these. "Date:" details are ignored by
f/dhr/O2/entities.py, like any detail other than Kind and Type. Only builds started after
this change have them.

It costs a model call per chunk (one per chunk_size characters, about 250 for a median
review at WeKnora's default 512), on top of the wiki's own calls, so bigger chunks make the
graph much cheaper (f/dhr/O2/kb_settings.py).
"""

from __future__ import annotations

# The relationships the model may record (WeKnora's "tags"). Written as a reader would say
# them, as WeKnora's own examples are. Each reads from the first entity to the second.
RELATION_TYPES = [
    "Partner of",
    "Former partner of",
    "Parent of",
    "Family member of",
    "Lives with",
    "Abused",
    "Killed",
    "Disclosed abuse to",
    "Contacted",
    "Referred to",
    "Assessed",
    "Supported",
    "Shared information with",
    "Discussed at",
    "Arrested",
    "Works for",
    "Involved in",
    "Took place at",
    "Happened on",
]

EXAMPLE_TEXT = """\
In March 2017 Adult A told her GP at Riverside Surgery that her partner, Adult B, had \
pushed her down the stairs at their home in Northtown. The GP referred her to the local \
domestic abuse service, Safe Steps, whose IDVA assessed her as high risk using the DASH \
checklist. In April 2017 the IDVA shared the assessment with Northshire Police, and Adult \
A's case was discussed at the Northtown MARAC. Northshire Police arrested Adult B on 2 May \
2017. Adult A's mother, Adult C, lived nearby. Adult B was later convicted of her murder in \
2018.
"""

EXAMPLE_NODES = [
    {
        "name": "Adult A",
        "attributes": [
            "Kind: person",
            "The victim",
            "Disclosed being pushed down the stairs in March 2017",
        ],
    },
    {
        "name": "Adult B",
        "attributes": [
            "Kind: person",
            "Partner of Adult A",
            "Convicted of Adult A's murder in 2018",
        ],
    },
    {
        "name": "Adult C",
        "attributes": ["Kind: person", "Adult A's mother", "Lived near Adult A"],
    },
    {
        "name": "GP at Riverside Surgery",
        "attributes": ["Kind: professional", "Adult A's GP", "Referred her to Safe Steps"],
    },
    {
        "name": "Riverside Surgery",
        "attributes": ["Kind: agency", "Type: GP practice", "Adult A's GP practice"],
    },
    {
        "name": "Safe Steps",
        "attributes": [
            "Kind: agency",
            "Type: Domestic abuse service",
            "Local domestic abuse service",
        ],
    },
    {
        "name": "IDVA at Safe Steps",
        "attributes": [
            "Kind: professional",
            "Assessed Adult A as high risk using the DASH checklist",
        ],
    },
    {
        "name": "Northshire Police",
        "attributes": ["Kind: agency", "Type: Police force", "Arrested Adult B"],
    },
    {
        "name": "Northtown Multi-Agency Risk Assessment Conference",
        "attributes": ["Kind: agency", "Type: MARAC", "Discussed Adult A's case in April 2017"],
    },
    {
        "name": "Home in Northtown",
        "attributes": [
            "Kind: place",
            "Where Adult A and Adult B lived",
            "Where the assault happened",
        ],
    },
    {
        "name": "Assault on Adult A",
        "attributes": ["Kind: event", "Adult B pushed Adult A down the stairs"],
    },
    {
        "name": "Disclosure to GP",
        "attributes": ["Kind: event", "Date: 2017-03", "Adult A told her GP about the assault"],
    },
    {
        "name": "MARAC discussion of Adult A",
        "attributes": ["Kind: event", "Date: 2017-04", "Adult A's case discussed at the MARAC"],
    },
    {
        "name": "Arrest of Adult B",
        "attributes": ["Kind: event", "Date: 2017-05-02", "Northshire Police arrested Adult B"],
    },
    {
        "name": "Conviction of Adult B",
        "attributes": ["Kind: event", "Date: 2018", "Adult B convicted of Adult A's murder"],
    },
    {"name": "March 2017", "attributes": ["Kind: date", "When Adult A told her GP"]},
    {"name": "April 2017", "attributes": ["Kind: date", "When the MARAC discussed Adult A"]},
    {"name": "2 May 2017", "attributes": ["Kind: date", "When Adult B was arrested"]},
    {"name": "2018", "attributes": ["Kind: date", "When Adult B was convicted"]},
]

EXAMPLE_RELATIONS = [
    {"node1": "Adult B", "node2": "Adult A", "type": "Partner of"},
    {"node1": "Adult A", "node2": "Adult B", "type": "Lives with"},
    {"node1": "Adult C", "node2": "Adult A", "type": "Parent of"},
    {"node1": "Adult B", "node2": "Adult A", "type": "Abused"},
    {"node1": "Adult B", "node2": "Adult A", "type": "Killed"},
    {"node1": "Adult A", "node2": "GP at Riverside Surgery", "type": "Disclosed abuse to"},
    {"node1": "GP at Riverside Surgery", "node2": "Riverside Surgery", "type": "Works for"},
    {"node1": "GP at Riverside Surgery", "node2": "Safe Steps", "type": "Referred to"},
    {"node1": "IDVA at Safe Steps", "node2": "Safe Steps", "type": "Works for"},
    {"node1": "IDVA at Safe Steps", "node2": "Adult A", "type": "Assessed"},
    {
        "node1": "IDVA at Safe Steps",
        "node2": "Northshire Police",
        "type": "Shared information with",
    },
    {
        "node1": "Adult A",
        "node2": "Northtown Multi-Agency Risk Assessment Conference",
        "type": "Discussed at",
    },
    {"node1": "Northshire Police", "node2": "Adult B", "type": "Arrested"},
    {"node1": "Adult B", "node2": "Assault on Adult A", "type": "Involved in"},
    {"node1": "Adult A", "node2": "Assault on Adult A", "type": "Involved in"},
    {"node1": "Assault on Adult A", "node2": "Home in Northtown", "type": "Took place at"},
    {"node1": "Adult A", "node2": "Disclosure to GP", "type": "Involved in"},
    {"node1": "GP at Riverside Surgery", "node2": "Disclosure to GP", "type": "Involved in"},
    {"node1": "Disclosure to GP", "node2": "Riverside Surgery", "type": "Took place at"},
    {"node1": "Disclosure to GP", "node2": "March 2017", "type": "Happened on"},
    {"node1": "Adult A", "node2": "MARAC discussion of Adult A", "type": "Involved in"},
    {
        "node1": "Northtown Multi-Agency Risk Assessment Conference",
        "node2": "MARAC discussion of Adult A",
        "type": "Involved in",
    },
    {"node1": "MARAC discussion of Adult A", "node2": "April 2017", "type": "Happened on"},
    {"node1": "Northshire Police", "node2": "Arrest of Adult B", "type": "Involved in"},
    {"node1": "Adult B", "node2": "Arrest of Adult B", "type": "Involved in"},
    {"node1": "Arrest of Adult B", "node2": "2 May 2017", "type": "Happened on"},
    {"node1": "Adult B", "node2": "Conviction of Adult B", "type": "Involved in"},
    {"node1": "Conviction of Adult B", "node2": "2018", "type": "Happened on"},
]

INSTRUCTIONS = """\
These are Domestic Homicide Reviews (DHRs) from England and Wales. Keep the people \
(by the pseudonym or role the review uses, e.g. "Adult A", "the victim's son"), the \
agencies and professionals (e.g. "GP", "Police", "IDVA", "MARAC"), the places, and the \
dated events: contacts, disclosures, referrals, risk assessments, incidents, arrests, \
charges, convictions and the homicide. Start each entity's details with its kind, exactly \
one of "Kind: person", "Kind: agency", "Kind: professional", "Kind: place", "Kind: event" \
or "Kind: date" (an agency is an organisation or service; a professional is a person in a \
role). For an agency, add its general type next, e.g. "Type: Police force", "Type: \
Community Safety Partnership", "Type: GP practice", "Type: Local authority", "Type: \
Domestic abuse service". Name each agency by its full official name, in full rather than \
abbreviated, with its area where the review gives it (e.g. "Wiltshire Police", "Bromley \
Community Safety Partnership", "Crown Prosecution Service"; not "the police" or "the \
CSP"), and an agency the review doesn't name by its type alone (e.g. "Police force", "GP \
practice"), so the same agency has the same name in every review and different ones never \
share a name. Never add a review's pseudonyms to an agency's name. Give each person one \
name: use the review's pseudonym rather than a role wherever the text links them. For each \
event, add its date next as "Date: YYYY-MM-DD", "Date: YYYY-MM" or "Date: YYYY", only as \
precise as the text gives it (no Date when the text gives none), link it to its date with \
"Happened on", and link every person and agency that took part to it with "Involved in". \
Write each relationship from the one who acts or holds the role: "Adult C Parent of Adult \
A", "Northshire Police Arrested Adult B". Record only what the text states; do not infer \
abuse, relationships, dates or risk that it does not describe. Ignore the review's own \
procedure (panel members, terms of reference, report writing) unless it describes the case.
"""


def extract_config(instructions: str = "") -> dict:
    """WeKnora's extract_config for a knowledge base with the graph on."""
    text = instructions.strip() or INSTRUCTIONS
    if len(text.encode("utf-8")) > 4000:
        raise ValueError("graph_instructions are over WeKnora's 4,000-byte limit")
    return {
        "enabled": True,
        "text": EXAMPLE_TEXT,
        "tags": list(RELATION_TYPES),
        "nodes": EXAMPLE_NODES,
        "relations": EXAMPLE_RELATIONS,
        "custom_instructions": text,
    }
