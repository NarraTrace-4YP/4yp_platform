"""The final link pass: every page of a finished wiki linked into the rest of it.

Rowan, 20 Dec 2026: "I sort of want a final pass at the end that checks the wiki to ensure no
missing links". WeKnora links pages only right after each batch is written, by matching page
names exactly (our patch, server/weknora-app/README.md item 2), so a page whose name is
written differently elsewhere ("the police" for "Police", an alias, a plural), or that names
nothing itself, ends up with no links at all. Nothing later in a build fixed that.

The pass, run by f/dhr/O2/link_wiki once WeKnora has finished:

1. Names (no model). Wherever a page mentions another page by its title or one of its
   aliases, in any letter case and also in the plural, and the two aren't linked yet, the
   first mention becomes a link ([[slug|text]], WeKnora's own form).
2. The model, for pages still missing a link in either direction (no page links to them, or
   they link to none). The build's own model is shown the page and up to 40 likely pages
   (pages from the same reviews first, then those sharing the most words) and picks the
   ones it is directly about or connected to. Each pick is linked both ways, under a
   "Related pages" heading at the end of each page. If the model picks none (or can't be
   asked), the page is linked to the summary page of its own review instead.

At the end every page except the wiki's index has at least one link to it and one from it,
unless the wiki has nothing to link it to. Only links are added: no page text is changed or
removed. Edits go through WeKnora's own page update, which refreshes both pages' link lists,
and are guarded by the page's version, so an edit made meanwhile is never overwritten.
"""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor

LINK = re.compile(r"\[\[([^\]|]+)(?:\|[^\]]*)?\]\]")
RELATED = "## Related pages"
MIN_NAME = 3  # shorter names are never matched (initials, "GP" is 2: left to WeKnora)
ANY_CASE_FROM = 5  # names this long match in any letter case; shorter ones exactly
MAX_CANDIDATES = 40
MAX_PICKS = 5
WORD = re.compile(r"[a-z][a-z'-]{2,}")
STOPWORDS = set(
    "the and for with that this from was were has had have not but are their they them"
    " his her him she who what when where which while into onto upon over under about after"
    " before between during also any all can could would should may might been being its"
    " review domestic homicide page".split()
)


def is_index(page: dict) -> bool:
    return (page.get("page_type") or "") == "index"


def norm(slug: str) -> str:
    """WeKnora's slug normalising (normalizeSlug): lower case, spaces to hyphens."""
    return slug.strip().lower().replace(" ", "-")


def linked_slugs(content: str) -> set[str]:
    return {norm(m.group(1)) for m in LINK.finditer(content or "")}


# --- 1. names ---------------------------------------------------------------------------


def names(page: dict) -> list[str]:
    """The ways a page can be mentioned: its title, the title without a bracketed part
    ("Multi-Agency Risk Assessment Conference (MARAC)" -> also "MARAC" and the long form),
    and its aliases."""
    found = []
    title = (page.get("title") or "").strip()
    for name in [title, *(page.get("aliases") or [])]:
        name = str(name).strip()
        if not name:
            continue
        found.append(name)
        bracket = re.match(r"^(.*?)\s*\(([^()]+)\)\s*$", name)
        if bracket:
            found.extend(part.strip() for part in bracket.groups())
    return [n for n in dict.fromkeys(found) if len(n) >= MIN_NAME and "[" not in n]


def _forbidden(content: str) -> list[tuple[int, int]]:
    """Spans no new link may touch: existing links, markdown links, code, headings, URLs."""
    spans = [m.span() for m in re.finditer(r"```.*?```", content, re.DOTALL)]
    for pattern in (
        r"`[^`\n]*`",
        r"\[\[[^\]]*\]\]",
        r"\[[^\]\n]*\]\([^)\n]*\)",
        r"(?m)^#.*$",
        r"https?://\S+",
    ):
        spans.extend(m.span() for m in re.finditer(pattern, content))
    return sorted(spans)


def _free(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    return all(end <= a or start >= b for a, b in spans)


def _pattern(name: str) -> re.Pattern:
    flags = re.IGNORECASE if len(name) >= ANY_CASE_FROM else 0
    plural = "(?:s|es)?" if name[-1:].isalpha() else ""
    return re.compile(rf"(?<![\w-]){re.escape(name)}{plural}(?![\w-])", flags)


def make_refs(pages: list[dict]) -> list[tuple[str, str, re.Pattern]]:
    """(slug, name, pattern) for every way each page (not the index) can be mentioned,
    longest names first, so "Metropolitan Police" wins over "Police"."""
    refs = [(p["slug"], n) for p in pages if not is_index(p) for n in names(p)]
    refs.sort(key=lambda r: -len(r[1]))
    return [(slug, name, _pattern(name)) for slug, name in refs]


def link_names(content: str, refs: list, self_slug: str) -> tuple[str, list[str]]:
    """Links the first free mention of each page in refs (make_refs) not linked from content
    yet. Returns the new content and the slugs linked."""
    already = linked_slugs(content) | {self_slug}
    lowered, spans, added = content.lower(), _forbidden(content), []
    for slug, name, pattern in refs:
        if slug in already or name.lower() not in lowered:
            continue
        for match in pattern.finditer(content):
            start, end = match.span()
            if _free(start, end, spans):
                content = f"{content[:start]}[[{slug}|{match.group(0)}]]{content[end:]}"
                lowered, spans = content.lower(), _forbidden(content)
                already.add(slug)
                added.append(slug)
                break
    return content, added


# --- 2. the model -----------------------------------------------------------------------

PROMPT = """This is a page from a wiki built from Domestic Homicide Reviews (England and Wales). \
No other page is linked to it yet, or it links to none. From the list of other pages below, \
pick the ones this page is directly about or connected to: the same person, family member, \
agency, professional, place, event or idea, or the review it comes from. Pick between 1 and \
{max_picks}, best first. Pick only pages from the list, by their slug exactly as written.

THE PAGE
Title: {title}
Type: {page_type}
Summary: {summary}
Text:
{text}

OTHER PAGES (slug | title | type | summary)
{candidates}

Answer with JSON only."""

SCHEMA = {
    "type": "object",
    "properties": {
        "related": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"slug": {"type": "string"}},
                "required": ["slug"],
            },
        }
    },
    "required": ["related"],
}


def words(text: str) -> set[str]:
    return {w for w in WORD.findall((text or "").lower()) if w not in STOPWORDS}


def sources(page: dict) -> set[str]:
    return {str(r).partition("|")[0] for r in page.get("source_refs") or [] if r}


def candidates(page: dict, pages: list[dict], limit: int = MAX_CANDIDATES) -> list[dict]:
    """The pages most likely to belong with `page`: same review first, then most words in
    common (title and summary count more than the text)."""
    mine = sources(page)
    own = words(page.get("title")) | words(page.get("summary")) | words(page.get("content"))

    def score(other: dict) -> tuple:
        theirs = words(other.get("title")) | words(other.get("summary"))
        return (bool(mine & sources(other)), len(own & theirs), other.get("title") or "")

    others = [p for p in pages if p["slug"] != page["slug"] and not is_index(p)]
    return sorted(others, key=score, reverse=True)[:limit]


def build_prompt(page: dict, choices: list[dict]) -> str:
    lines = "\n".join(
        f"{c['slug']} | {c.get('title') or c['slug']} | {c.get('page_type') or 'page'} |"
        f" {' '.join((c.get('summary') or '').split())[:160]}"
        for c in choices
    )
    return PROMPT.format(
        max_picks=MAX_PICKS,
        title=page.get("title") or page["slug"],
        page_type=page.get("page_type") or "page",
        summary=" ".join((page.get("summary") or "").split())[:600] or "(none)",
        text=(page.get("content") or "")[:4000],
        candidates=lines,
    )


def parse_picks(answer: str, choices: list[dict]) -> list[str]:
    """The slugs the model picked that are in the list, in its order (at most MAX_PICKS)."""
    allowed = {c["slug"] for c in choices}
    text = (answer or "").strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json").strip()
    try:
        picked = json.loads(text).get("related") or []
    except (ValueError, AttributeError):
        return []
    found = []
    for item in picked:
        slug = norm(str(item.get("slug") if isinstance(item, dict) else item))
        if slug in allowed and slug not in found:
            found.append(slug)
    return found[:MAX_PICKS]


def fallback(page: dict, pages: list[dict], choices: list[dict]) -> list[str]:
    """When the model picks nothing: the summary page of the page's own review, else the
    best candidate."""
    mine = sources(page)
    summaries = [
        p["slug"]
        for p in pages
        if p.get("page_type") == "summary" and p["slug"] != page["slug"] and mine & sources(p)
    ]
    if summaries:
        return summaries[:1]
    return [choices[0]["slug"]] if choices else []


def add_related(content: str, targets: list[tuple[str, str]]) -> str:
    """Adds [[slug|title]] lines under the page's "Related pages" heading (made at the end
    if missing), skipping pages it already links to."""
    have = linked_slugs(content)
    lines = [f"- [[{slug}|{title}]]" for slug, title in targets if slug not in have]
    if not lines:
        return content
    block = "\n".join(lines)
    at = content.find(RELATED)
    if at < 0:
        return f"{content.rstrip()}\n\n{RELATED}\n\n{block}\n"
    end = content.find("\n#", at + len(RELATED))  # the next heading, if any
    end = len(content) if end < 0 else end
    section, rest = content[at:end].rstrip(), content[end:].lstrip("\n")
    return f"{content[:at]}{section}\n{block}\n" + (f"\n{rest}" if rest else "")


# --- the plan ---------------------------------------------------------------------------


def missing(pages: list[dict], contents: dict[str, str]) -> list[str]:
    """Slugs of pages (not the index) with no link from another page, or none to another,
    counting only links between pages that exist, the index left out."""
    slugs = {p["slug"] for p in pages}
    index = {p["slug"] for p in pages if is_index(p)}
    outs = {s: (linked_slugs(c) & slugs) - index - {s} for s, c in contents.items()}
    ins: dict[str, set[str]] = {s: set() for s in slugs}
    for source, targets in outs.items():
        if source in index:
            continue
        for target in targets:
            ins[target].add(source)
    return [s for s in sorted(slugs - index) if not outs.get(s) or not ins.get(s)]


def plan(pages: list[dict], ask=None, workers: int = 8, log=print) -> dict:
    """What the pass changes. ask(prompt) -> the model's answer (None: names only).
    Returns {"contents": {slug: new content} (changed pages only), "by_name": n links,
    "by_model": n pages linked by the model, "by_fallback": n, "still_missing": [slugs],
    "related": {slug: [(slug, title)]}}."""
    pages = [p for p in pages if p.get("slug")]
    by_slug = {p["slug"]: p for p in pages}
    refs = make_refs(pages)
    contents = {p["slug"]: p.get("content") or "" for p in pages}
    by_name = 0
    for p in pages:
        if is_index(p):
            continue
        contents[p["slug"]], added = link_names(contents[p["slug"]], refs, p["slug"])
        by_name += len(added)
    log(f"Names: {by_name:,} new links")

    lonely = missing(pages, contents)
    log(f"{len(lonely):,} page(s) still missing a link in or out")
    related: dict[str, list[tuple[str, str]]] = {}
    counts = {"model": 0, "fallback": 0}

    def choose(slug: str) -> tuple[str, list[str], str]:
        page = {**by_slug[slug], "content": contents[slug]}
        choices = candidates(page, pages)
        picks = []
        if ask is not None and choices:
            try:
                picks = parse_picks(ask(build_prompt(page, choices)), choices)
            except Exception as error:  # noqa: BLE001 - fall back, and say so
                log(f"  {slug}: the model couldn't be asked ({error}); using its review's summary")
        if picks:
            return slug, picks, "model"
        return slug, fallback(page, pages, choices), "fallback"

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for slug, picks, how in pool.map(choose, lonely):
            if not picks:
                continue
            counts[how] += 1
            for target in picks:
                title_of = lambda s: by_slug[s].get("title") or s  # noqa: E731
                related.setdefault(slug, []).append((target, title_of(target)))
                related.setdefault(target, []).append((slug, title_of(slug)))
    for slug, targets in related.items():
        contents[slug] = add_related(contents[slug], targets)

    changed = {s: c for s, c in contents.items() if c != (by_slug[s].get("content") or "")}
    still = missing(pages, contents)
    log(
        f"Model: {counts['model']:,} page(s) linked, review summary for {counts['fallback']:,};"
        f" {len(changed):,} page(s) to update; {len(still):,} still missing a link"
    )
    return {
        "contents": changed,
        "related": related,
        "refs": refs,
        "by_name": by_name,
        "by_model": counts["model"],
        "by_fallback": counts["fallback"],
        "still_missing": still,
    }


def redo(page: dict, refs: list, related: list[tuple[str, str]]) -> str:
    """The pass's edits applied again to a page that changed meanwhile (after a version
    conflict): names linked afresh, then its related pages."""
    content, _ = link_names(page.get("content") or "", refs, page["slug"])
    return add_related(content, related)
