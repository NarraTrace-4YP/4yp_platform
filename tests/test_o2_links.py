"""The final link pass (f/dhr/O2/links.py): every wiki page linked to and from the rest."""

import json

from f.dhr.O2.links import (
    RELATED,
    add_related,
    candidates,
    link_names,
    linked_slugs,
    make_refs,
    missing,
    parse_picks,
    plan,
    redo,
)


def page(slug, title, content="", page_type="entity", aliases=(), sources=("k1|Review A",)):
    return {
        "slug": slug,
        "title": title,
        "content": content,
        "page_type": page_type,
        "aliases": list(aliases),
        "summary": f"About {title}.",
        "source_refs": list(sources),
        "version": 3,
    }


def test_names_are_linked_in_any_case_plural_and_by_alias():
    pages = [
        page("entity/police", "Police"),
        page("entity/met", "Metropolitan Police"),
        page("concept/marac", "Multi-Agency Risk Assessment Conference (MARAC)"),
        page("entity/idva", "Independent Domestic Violence Advisor", aliases=["IDVA"]),
    ]
    refs = make_refs(pages)
    text = (
        "# Police contact\nThe metropolitan police were called. Later the police came again."
        " She was referred to MARAC and saw two Independent Domestic Violence Advisors."
        " An IDVA helped. See [[entity/other|police]] and `Police` in code."
    )
    linked, added = link_names(text, refs, "entity/victim")
    assert "[[entity/met|metropolitan police]]" in linked  # longest name first, any case
    assert "[[entity/police|police]] came again" in linked  # not inside the longer link
    assert "[[concept/marac|MARAC]]" in linked  # the bracketed short form
    assert "[[entity/idva|Independent Domestic Violence Advisors]]" in linked  # plural
    assert linked.startswith("# Police contact")  # headings are left alone
    assert "`Police`" in linked and "[[entity/other|police]]" in linked
    assert set(added) == {"entity/met", "entity/police", "concept/marac", "entity/idva"}
    # Only the first mention of each; a second run adds nothing.
    assert linked.count("[[entity/police|") == 1
    assert link_names(linked, refs, "entity/victim") == (linked, [])


def test_short_names_match_only_in_their_own_case_and_whole_words():
    refs = make_refs([page("entity/ali", "Ali"), page("entity/gp", "GP")])
    linked, added = link_names("Ali spoke to all of them; ali is a word; Alison too.", refs, "x")
    assert linked == "[[entity/ali|Ali]] spoke to all of them; ali is a word; Alison too."
    assert added == ["entity/ali"]  # "GP" is too short to match at all


def test_a_page_never_links_to_itself():
    refs = make_refs([page("entity/police", "Police")])
    assert link_names("The Police did.", refs, "entity/police") == ("The Police did.", [])


def test_related_pages_go_under_one_heading():
    once = add_related("Text.", [("entity/a", "A")])
    assert once == f"Text.\n\n{RELATED}\n\n- [[entity/a|A]]\n"
    twice = add_related(once, [("entity/b", "B"), ("entity/a", "A")])
    assert twice == f"Text.\n\n{RELATED}\n\n- [[entity/a|A]]\n- [[entity/b|B]]\n"
    middle = add_related(f"Text.\n\n{RELATED}\n\n- [[entity/a|A]]\n\n## Sources\n\nx", [("c", "C")])
    assert middle == f"Text.\n\n{RELATED}\n\n- [[entity/a|A]]\n- [[c|C]]\n\n## Sources\n\nx"


def test_missing_counts_links_both_ways_and_leaves_the_index_out():
    pages = [
        page("index", "Index", "[[a]] [[b]] [[c]]", page_type="index"),
        page("a", "A", "[[b|B]]"),
        page("b", "B", "[[a|A]] [[gone|Gone]]"),
        page("c", "C", "[[a|A]]"),  # links out, but nothing links to it but the index
    ]
    contents = {p["slug"]: p["content"] for p in pages}
    assert missing(pages, contents) == ["c"]


def test_the_model_picks_from_the_list_only():
    choices = [{"slug": "entity/a"}, {"slug": "entity/b"}]
    answer = json.dumps(
        {"related": [{"slug": "Entity/A"}, {"slug": "entity/zzz"}, {"slug": "entity/a"}]}
    )
    assert parse_picks(answer, choices) == ["entity/a"]
    assert parse_picks("```json\n" + json.dumps({"related": ["entity/b"]}) + "\n```", choices) == [
        "entity/b"
    ]
    assert parse_picks("not json", choices) == []


def test_candidates_put_the_same_review_first():
    me = page("entity/son", "The son", "The son lived with his mother in Leeds.")
    same_review = page("entity/x", "Unrelated title", sources=("k1|Review A",))
    other_review = page("entity/mother", "Mother in Leeds", sources=("k2|Review B",))
    index = page("index", "Index", page_type="index")
    found = candidates(me, [me, other_review, same_review, index])
    assert [c["slug"] for c in found] == ["entity/x", "entity/mother"]


def test_the_plan_links_every_page_both_ways():
    pages = [
        page("index", "Index", "[[summary/a]]", page_type="index"),
        page("summary/a", "Review A summary", "The victim and Police.", page_type="summary"),
        page("entity/police", "Police", "Officers attended."),
        page("entity/victim", "The victim", "She lived alone."),
        page("concept/isolation", "Isolation", "Nothing names anything here."),
        page("entity/lonely", "Lonely page", "No one mentions this.", sources=("k9|Review Z",)),
    ]
    asked = []

    def ask(prompt):
        asked.append(prompt)
        if "Title: Isolation" in prompt:
            return json.dumps({"related": [{"slug": "entity/victim"}]})
        return json.dumps({"related": []})  # nothing picked: fall back

    found = plan(pages, ask=ask, workers=2, log=lambda m: None)
    contents = {p["slug"]: found["contents"].get(p["slug"], p["content"]) for p in pages}
    assert found["by_name"] >= 2  # the summary names the victim and the police
    assert "[[entity/police|Police]]" in contents["summary/a"]
    assert found["still_missing"] == []
    assert missing(pages, contents) == []
    assert "[[entity/victim|The victim]]" in contents["concept/isolation"]
    assert "[[concept/isolation|Isolation]]" in contents["entity/victim"]  # both ways
    assert found["by_model"] >= 1 and found["by_fallback"] >= 1
    assert "index" not in found["contents"]  # the index is never edited
    assert all("Text:" in p for p in asked)


def test_without_the_model_pages_get_their_review_s_summary():
    pages = [
        page("summary/a", "Review A summary", "Short.", page_type="summary"),
        page("entity/x", "Somebody", "Says nothing of note."),
    ]
    found = plan(pages, ask=None, log=lambda m: None)
    assert "[[summary/a|Review A summary]]" in found["contents"]["entity/x"]
    assert "[[entity/x|Somebody]]" in found["contents"]["summary/a"]
    assert found["by_fallback"] >= 1 and found["still_missing"] == []


def test_a_page_edited_meanwhile_gets_the_pass_again():
    pages = [page("entity/police", "Police")]
    refs = make_refs(pages)
    fresh = page("entity/v", "V", "Newer text: the police came.")
    again = redo(fresh, refs, [("entity/police", "Police")])
    assert "Newer text" in again and linked_slugs(again) == {"entity/police"}
    assert RELATED not in again  # already linked by name: nothing more added
