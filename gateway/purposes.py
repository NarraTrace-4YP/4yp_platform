"""What a model call is for, from its prompt: the step of WeKnora's wiki build that sent it.

WeKnora doesn't say why it calls the model, and our builds can't change its prompts (they
are compiled into its image). But each step uses its own fixed prompt, so a phrase from it
names the step. The phrases are from WeKnora v0.9.0 (internal/agent/prompts_wiki.go,
config/config.yaml extract_graph, config/prompt_templates/*.yaml); WeKnora's own name for
each step (wikiPromptPurpose in internal/application/service/wiki_ingest.go) is in brackets.
A newer WeKnora with reworded prompts gives "other" until a phrase here is updated.

Our own scripts say what a call is for in the X-NarraTrace-Purpose header instead (e.g. the
folder repair in f/dhr/O2/folders.py), which wins.
"""

from __future__ import annotations

# (purpose, what it is in plain words, phrase). Checked in this order, so a phrase that
# appears inside another step's prompt must come after that step.
STEPS = [
    (
        "page_write",  # wiki_page_modify
        "writing or updating a wiki page",
        "<page_metadata>",
    ),
    (
        "citations",  # wiki_chunk_citation
        "linking pages to the passages they come from",
        "You are a precise citation system",
    ),
    (
        "candidates",  # wiki_candidate_slug
        "listing the people, agencies and ideas in a review",
        "as a lightweight candidate set",
    ),
    (
        "extraction",  # wiki_knowledge_extract
        "extracting entities and concepts from a review",
        "extract all significant entities AND key concepts",
    ),
    (
        "summary_page",  # wiki_summary
        "writing a review's summary page",
        "create a structured wiki summary page",
    ),
    (
        "folders",  # wiki_taxonomy_plan
        "filing pages into folders",
        "into a navigation directory",
    ),
    (
        "deduplication",  # wiki_deduplication
        "merging pages about the same thing",
        "You are a strict deduplication system",
    ),
    (
        "index",  # wiki_index_intro
        "writing the wiki's index introduction",
        "introduction for a wiki knowledge base index page",
    ),
    (
        "index",
        "writing the wiki's index introduction",
        "Update the introduction section of a wiki index page",
    ),
    (
        "graph",  # knowledge graph extraction (our instructions: f/dhr/O2/graph.py)
        "extracting the knowledge graph",
        "complete the information extraction task following these steps",
    ),
    (
        "document_profile",  # document_summary
        "profiling a review (short summary)",
        "You are a precise document profiling expert",
    ),
    (
        "kb_description",  # knowledge_base_description
        "describing the knowledge base",
        "You describe a knowledge base for two readers",
    ),
]
OTHER = "other"
DESCRIPTIONS = {purpose: words for purpose, words, _ in STEPS} | {
    "folder_translation": "translating Chinese folder names (our folder repair)",
    OTHER: "anything else (e.g. a question asked in WeKnora, or llm_chat)",
}
LOOK_AT = 6000  # characters from the start of each message: every phrase is near the top


def _texts(messages) -> list[str]:
    texts = []
    for message in messages or []:
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str):
            texts.append(content[:LOOK_AT])
        elif isinstance(content, list):  # [{"type": "text", "text": ...}, ...]
            texts.extend(
                (part.get("text") or "")[:LOOK_AT] for part in content if isinstance(part, dict)
            )
    return texts


def purpose(body: dict, given: str | None = None) -> str:
    """The step a chat-completions body is for (one of DESCRIPTIONS' keys, or what our own
    code said in the header)."""
    if given and given.strip():
        return given.strip()[:40]
    texts = _texts(body.get("messages"))
    for name, _, phrase in STEPS:
        if any(phrase in text for text in texts):
            return name
    return OTHER
