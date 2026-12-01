"""Offline checks on tools/differential/local_pmc.py, the pmc-authors
and pmc-citations local corpora.

Every name here is invented: the articles' names are personal data and
each article keeps its own licence, so not one of them may reach the
repository. What these pin is how a name is read off JATS markup (the
composed contributor, the cited name as written, its order), what the
fetch keeps, skips and counts, and its refusals. The network is a stub
answering by URL.
"""
import importlib
import json
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path

import pytest

from ._differential_fixtures import _Response, load_tool, own_cache

local = load_tool("local_corpora")
agreement = load_tool("local_agreement")
# The module the fetch reads its constants from, by name: a patch set on
# a second load by path would reach nothing (test_local_corpora.py).
core = importlib.import_module("local_core")
pmc = importlib.import_module("local_pmc")


@pytest.fixture(autouse=True)
def _own_cache(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> Path:
    # A walk waits for the corpus that has not taken it, so each test starts with none.
    monkeypatch.setattr(pmc, "_walk", {})
    return own_cache(monkeypatch, tmp_path_factory)


def _article(contribs: str = "", refs: str = "", journal: str = "J Invented") -> bytes:
    return (f'<article><front><journal-meta><journal-id journal-id-type="nlm-ta">{journal}'
            f"</journal-id></journal-meta><article-meta><contrib-group>{contribs}"
            f"</contrib-group></article-meta></front><back><ref-list>{refs}</ref-list>"
            f"</back></article>").encode()


_ROE = ('<contrib contrib-type="author"><name name-style="western"><surname>Roe</surname>'
        '<given-names initials="JQ">Jane Q.</given-names><prefix>Dr</prefix>'
        "<suffix>Jr</suffix></name><degrees>MD, PhD</degrees></contrib>")
_WU = "<contrib><name><surname>Wu</surname><given-names>Bo</given-names></name></contrib>"
_REFS = ('<ref><mixed-citation><string-name><surname>Fox</surname>, <given-names>D. E.'
         "</given-names></string-name>, <string-name><given-names>CY</given-names>"
         "<surname>Lee</surname></string-name>, <string-name><surname>Van Poe</surname> "
         "<given-names>AB</given-names> <suffix>3rd</suffix></string-name>. A title."
         "</mixed-citation></ref>")


@pytest.mark.parametrize(("markup", "name", "order"), [
    ("<surname>Fox</surname>, <given-names>D. E.</given-names>", "Fox, D. E.", "family, given"),
    ("<surname>Fox</surname> <given-names>DE</given-names>", "Fox DE", "family given"),
    # Tags stored glued, as PMC stores a separator that was whitespace alone.
    ("<surname>Fox</surname><given-names>DE</given-names>", "Fox DE", "family given"),
    ("<given-names>DE</given-names><surname>Fox</surname>", "DE Fox", "given family"),
    ("\n<given-names>D. E.</given-names>\n<surname>Fox</surname>\n<suffix>III</suffix>\n",
     "D. E. Fox III", "given family"),
    ("<surname>Fox</surname> <given-names>DE</given-names>, <suffix>Jr</suffix>",
     "Fox DE, Jr", "family given"),
    # The comma may stand after a suffix written between the two parts.
    ("<surname>Fox</surname> <suffix>Jr</suffix>, <given-names>DE</given-names>",
     "Fox Jr, DE", "family, given"),
    # Text before the first tag and after the last, the edge punctuation dropped.
    ("and <surname>Fox</surname>, <given-names>D. E.</given-names>;", "and Fox, D. E.",
     "family, given"),
    # A line break before the comma leaves no space before it.
    ("<surname>Fox</surname>\n , <given-names>DE</given-names>", "Fox, DE", "family, given"),
    # A prefix ahead of the given names does not make the name family-first.
    ("<prefix>Dr</prefix> <given-names>DE</given-names> <surname>Fox</surname>", "Dr DE Fox",
     "given family"),
    # Markup nested inside a part.
    ("<surname>Fox</surname> <given-names>D<sup>E</sup></given-names>", "Fox DE",
     "family given"),
    # A tail holding text takes no space.
    ("<given-names>DE</given-names>-<surname>Fox</surname>", "DE-Fox", "given family"),
])
def test_a_cited_name_is_its_text_as_written_with_its_order(
        markup: str, name: str, order: str) -> None:
    record = pmc.citation(ET.fromstring(f"<string-name>{markup}</string-name>"))
    assert record is not None
    assert (record["name"], record["order"]) == (name, order)
    assert (record["family"], record["given"].replace(".", "").replace(" ", "")) == ("Fox", "DE")


@pytest.mark.parametrize("markup", [
    "<surname>The Invented Consortium</surname>",
    "<given-names>Cy</given-names>",
    "Fox DE",
])
def test_a_cited_name_without_both_parts_tagged_is_skipped(markup: str) -> None:
    assert pmc.citation(ET.fromstring(f"<string-name>{markup}</string-name>")) is None


def test_a_contributor_is_composed_given_first_with_the_degrees_in_the_suffix_box() -> None:
    assert pmc.author(ET.fromstring(_ROE)) == {
        "name": "Dr Jane Q. Roe Jr, MD, PhD", "prefix": "Dr", "given": "Jane Q.",
        "family": "Roe", "suffix": "Jr MD, PhD"}
    assert pmc.author(ET.fromstring(_WU)) == {"name": "Bo Wu", "given": "Bo", "family": "Wu"}
    several = ("<contrib><name><surname>Wu</surname><given-names>Bo\n  Li</given-names></name>"
               "<degrees>MD,</degrees><degrees>PhD;</degrees></contrib>")
    assert pmc.author(ET.fromstring(several)) == {
        "name": "Bo Li Wu, MD, PhD", "given": "Bo Li", "family": "Wu", "suffix": "MD, PhD"}


@pytest.mark.parametrize("names", [
    '<name xml:lang="zh"><surname>吴</surname><given-names>波</given-names></name>{latin}',
    '{latin}<name xml:lang="zh"><surname>吴</surname><given-names>波</given-names></name>',
], ids=["Han first", "Latin first"])
def test_of_a_contributor_s_alternatives_the_latin_name_is_read(names: str) -> None:
    # Composed given names first, the Han name would score as a miss of
    # the parser, which reads a wholly-Han name family first.
    latin = "<name><surname>Wú</surname><given-names>Bo</given-names></name>"
    contrib = f"<contrib><name-alternatives>{names.format(latin=latin)}</name-alternatives></contrib>"
    assert pmc.author(ET.fromstring(contrib)) == {"name": "Bo Wú", "given": "Bo", "family": "Wú"}
    han = contrib.replace(latin, "")
    assert pmc.author(ET.fromstring(han)) == {"name": "波 吴", "given": "波", "family": "吴"}
    # An alternative with no surname is no candidate, though it holds no
    # letter that is not Latin.
    empty = contrib.replace("<name-alternatives>", "<name-alternatives><name><surname/></name>")
    assert pmc.author(ET.fromstring(empty)) == {"name": "Bo Wú", "given": "Bo", "family": "Wú"}


@pytest.mark.parametrize(("text", "latin"), [
    ("Bo Wú", True), ("Bo Wu\u0301", True), ("Gʻulomov Bo", True), ("Oʼroe", True),
    ("Mª Roe", True), ("Ｗｕ", True), ("O'Roe-Fox 3", True),
    ("吴 波", False), ("Иван Roe", False), ("Wu 波", False),
])
def test_a_name_is_latin_by_its_letters(text: str, latin: bool) -> None:
    assert pmc._latin(text) is latin


@pytest.mark.parametrize("contrib", [
    "<contrib><collab>The Invented Group</collab></contrib>",
    "<contrib><name><given-names>Cy</given-names></name></contrib>",
    "<contrib><string-name><surname>Wu</surname> <given-names>Bo</given-names></string-name>"
    "</contrib>",
    # A group's members are contributors of their own, never the group's name.
    "<contrib><collab>Group<contrib-group>" + _WU + "</contrib-group></collab></contrib>",
])
def test_a_contributor_with_no_name_of_its_own_holding_a_surname_is_skipped(
        contrib: str) -> None:
    assert pmc.author(ET.fromstring(contrib)) is None


def test_the_journal_falls_back_to_its_title_and_only_a_mixed_citation_s_names_are_read() -> None:
    body = (b"<article><front><journal-meta><journal-id journal-id-type='publisher-id'>jinv"
            b"</journal-id><journal-title-group><journal-title>Journal of Invention"
            b"</journal-title></journal-title-group></journal-meta></front><back><ref-list>"
            b"<ref><element-citation><string-name><surname>Fox</surname><given-names>DE"
            b"</given-names></string-name></element-citation></ref><ref><mixed-citation>"
            b"<name><surname>Roe</surname><given-names>A</given-names></name></mixed-citation>"
            b"</ref></ref-list></back><sub-article><front-stub><string-name><surname>Poe"
            b"</surname> <given-names>A</given-names></string-name></front-stub></sub-article>"
            b"</article>")
    assert pmc.read_article(body) == ("Journal of Invention", [], [])
    both = body.replace(b"</journal-id>", b"</journal-id><journal-id "
                        b"journal-id-type='nlm-ta'>J Invent</journal-id>", 1)
    assert pmc.read_article(both)[0] == "J Invent"


def _listing(keys: list[str], *, count: int | None = None, between: str = "") -> bytes:
    """A bucket listing of `keys`' metadata, dated a day apart in order."""
    entries = "".join(
        f"<Contents><Key>{key if '/' in key else f'metadata/{key}.json'}</Key>{between}"
        f"<LastModified>2026-11-{i + 1:02d}T00:00:00.000Z</LastModified></Contents>"
        for i, key in enumerate(keys))
    return (f'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><KeyCount>'
            f"{len(keys) if count is None else count}</KeyCount>{entries}"
            f"</ListBucketResult>").encode()


def _serve(monkeypatch: pytest.MonkeyPatch, articles: dict[str, bytes], *,
           retracted: frozenset[str] = frozenset(),
           answers: dict[str, list[bytes]] | None = None, floor: bool = False) -> list[str]:
    """Answer the bucket from `articles` (key -> XML), numbered from
    PMC100 up to PMC1099: the sample's first start lists every key and
    its second none. `answers` gives a URL's bodies in turn, ahead of
    the stub's own, _LIST standing for the first start's listing; a 404
    answers anything else. The floor on the articles listed is off
    unless `floor`, the sample asking for twice the keys served. Returns
    the URLs asked."""
    for name, value in (("PMC_FIRST", 100), ("PMC_LAST", 2100), ("PMC_STARTS", 2),
                        ("PMC_RUN", len(articles)), ("PMC_THREADS", 1)):
        monkeypatch.setattr(pmc, name, value)
    if not floor:
        monkeypatch.setattr(pmc, "PMC_MIN_LISTED", 0)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    queued = {pmc.list_url(100) if url == _LIST else url: list(bodies)
              for url, bodies in (answers or {}).items()}
    asked: list[str] = []

    def urlopen(request: urllib.request.Request, timeout: int) -> _Response:
        url = request.full_url
        asked.append(url)
        if queued.get(url):
            return _Response(queued[url].pop(0))
        if url == pmc.list_url(100):
            return _Response(_listing(sorted(articles)))
        if url == pmc.list_url(1100):
            return _Response(_listing([]))
        key = url.rsplit("/", 1)[1].rsplit(".", 1)[0]
        if url == _meta_url(key) and key in articles:
            return _Response(json.dumps({
                "pmcid": key.split(".")[0], "license_code": "CC BY",
                "is_retracted": key in retracted}).encode())
        if url == _xml_url(key) and key in articles:
            return _Response(articles[key])
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)  # type: ignore[arg-type]
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return asked


_LIST = "the first start's listing"


def _meta_url(key: str) -> str:
    return f"{pmc.PMC_BUCKET}metadata/{key}.json"


def _xml_url(key: str) -> str:
    return f"{pmc.PMC_BUCKET}{key}/{key}.xml"


def test_one_walk_of_the_sample_fills_both_corpora(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _serve(monkeypatch, {
        "PMC100.1": _article(_ROE + _WU, _REFS),
        # The same contributor again, an older version of one article and
        # a retracted article: none adds a record.
        "PMC101.1": _article(_WU, journal="J Other"), "PMC101.2": _article(_WU + _ROE),
        "PMC102.1": _article(_ROE.replace("Roe", "Gone"))},
        retracted=frozenset({"PMC102.1"}))
    authors = local.fetch(pmc.PMC_AUTHORS)
    cited = local.fetch(pmc.PMC_CITATIONS)
    tags = {"journal": "J Invented", "licence": "CC BY"}
    assert authors.records == [
        {"name": "Bo Wu", "given": "Bo", "family": "Wu", **tags, "article": "PMC100.1"},
        {"name": "Dr Jane Q. Roe Jr, MD, PhD", "prefix": "Dr", "given": "Jane Q.",
         "family": "Roe", "suffix": "Jr MD, PhD", **tags, "article": "PMC100.1"}]
    assert cited.records == [
        {"name": "CY Lee", "given": "CY", "family": "Lee", "order": "given family",
         **tags, "article": "PMC100.1"},
        {"name": "Fox, D. E.", "given": "D. E.", "family": "Fox", "order": "family, given",
         **tags, "article": "PMC100.1"},
        {"name": "Van Poe AB 3rd", "given": "AB", "family": "Van Poe", "suffix": "3rd",
         "order": "family given", **tags, "article": "PMC100.1"}]
    # The newest date sampled is the retracted article's.
    assert authors.meta["data_date"] == cited.meta["data_date"] == "2026-11-04T00:00:00.000Z"
    assert authors.meta["detail"] == cited.meta["detail"] == {
        "sample": pmc.sample(), "articles": 3, "retracted": 1, "read": 2, "licence CC BY": 2,
        "no_journal": 0, "with_authors": 2, "with_cited_names": 1, "author_names": 4,
        "cited_names": 3}
    # The second fetch read nothing more; the older version was never
    # read, nor the retracted article's XML.
    assert len(asked) == 2 + 3 + 2
    assert not any("PMC101.1" in url for url in asked)
    assert _xml_url("PMC102.1") not in asked


def test_a_second_fetch_of_one_corpus_walks_the_sample_again(
        monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _serve(monkeypatch, {"PMC100.1": _article(_WU, _REFS)})
    local.fetch(pmc.PMC_AUTHORS)
    local.fetch(pmc.PMC_AUTHORS)
    local.fetch(pmc.PMC_CITATIONS)
    assert asked.count(pmc.list_url(100)) == 2


def test_of_an_article_s_versions_the_highest_number_is_read(
        monkeypatch: pytest.MonkeyPatch) -> None:
    # .10 sorts before .2 and .9 as text, the order the stub lists in.
    asked = _serve(monkeypatch, {
        "PMC100.2": _article(_WU), "PMC100.10": _article(_ROE), "PMC100.9": _article(_WU)})
    assert [r["article"] for r in local.fetch(pmc.PMC_AUTHORS).records] == ["PMC100.10"]
    assert _meta_url("PMC100.2") not in asked and _meta_url("PMC100.9") not in asked


def test_one_spelling_tagged_two_ways_is_two_records(monkeypatch: pytest.MonkeyPatch) -> None:
    refs = ("<ref><mixed-citation><string-name><surname>Van Poe</surname> <given-names>AB"
            "</given-names></string-name> <string-name><given-names>Van</given-names> "
            "<surname>Poe AB</surname></string-name></mixed-citation></ref>")
    _serve(monkeypatch, {"PMC100.1": _article(_WU, refs)})
    cited = local.fetch(pmc.PMC_CITATIONS).records
    assert sorted((r["name"], r["family"]) for r in cited) == [
        ("Van Poe AB", "Poe AB"), ("Van Poe AB", "Van Poe")]


def test_the_sample_is_spread_over_the_range_and_pinned_whole(
        monkeypatch: pytest.MonkeyPatch) -> None:
    assert set(pmc.sample()) == {"first", "last", "starts", "run", "read_version"}
    for name, value in (("PMC_FIRST", 100), ("PMC_LAST", 210), ("PMC_STARTS", 4),
                        ("PMC_RUN", 7)):
        monkeypatch.setattr(pmc, name, value)
    assert pmc.sample() == {"first": 100, "last": 210, "starts": 4, "run": 7,
                            "read_version": pmc.PMC_READ_VERSION}
    assert pmc.starts() == [100, 127, 154, 181]
    assert pmc.list_url(123).endswith("&start-after=metadata/PMC123&max-keys=7")


def test_a_run_keeps_the_versions_numbered_before_the_next_start() -> None:
    # The bucket lists in byte order, so after PMC12995600 a run that
    # finds too few versions goes on to PMC1299561.
    body = _listing(["PMC12995600.1", "PMC1299561.1", "PMC12995999.2", "PMC12996000.1"])
    assert pmc._listing(body, 12995600, 12996000, "URL") == [
        ("PMC12995600.1", "2026-11-01T00:00:00.000Z"),
        ("PMC12995999.2", "2026-11-03T00:00:00.000Z")]


@pytest.mark.parametrize(("body", "why"), [
    (b"<html>a notice naming metadata/PMC100.1.json</html>", "is not a bucket listing"),
    (b"<ListBucketResult", "not XML"),
    (_listing(["PMC100.1"], count=2), "does not count the 1 entries it lists"),
    (_listing(["metadata/README.txt"]), "no article version's metadata with its date"),
    (_listing(["PMC100.1"]).replace(b"LastModified", b"Modified"),
     "no article version's metadata with its date"),
], ids=["another document", "cut", "a count that disagrees", "another key", "no date"])
def test_a_listing_of_another_shape_is_refused(
        monkeypatch: pytest.MonkeyPatch, body: bytes, why: str) -> None:
    _serve(monkeypatch, {"PMC100.1": _article(_WU)},
           answers={_LIST: [body] * core.RETRIES})
    with pytest.raises(ValueError, match=why):
        local.fetch(pmc.PMC_AUTHORS)


def test_a_listing_with_an_element_between_the_key_and_its_date_still_reads() -> None:
    body = _listing(["PMC100.1"], between="<ETag>x</ETag>")
    assert [key for key, _ in pmc._listing(body, 100, 200, "URL")] == ["PMC100.1"]


def test_listings_yielding_few_of_the_articles_asked_for_are_refused(
        monkeypatch: pytest.MonkeyPatch) -> None:
    articles = {f"PMC{100 + i}.1": _article(_WU) for i in range(4)}
    _serve(monkeypatch, articles, floor=True,
           answers={_LIST: [_listing(sorted(articles)[:3])]})
    with pytest.raises(ValueError, match="hold 3 articles of the 8 asked for"):
        local.fetch(pmc.PMC_AUTHORS)
    # At the share itself the sample is kept: 4 of 8.
    _serve(monkeypatch, articles, floor=True)
    assert local.fetch(pmc.PMC_AUTHORS).meta["detail"]["articles"] == 4


@pytest.mark.parametrize("meta", [
    b'["not", "an object"]', b'{"pmcid": "PMC999", "is_retracted": false, "license_code": null}',
    b'{"pmcid": "PMC101", "license_code": "CC BY"}',
    b'{"pmcid": "PMC101", "is_retracted": "no", "license_code": "CC BY"}',
    b'{"pmcid": "PMC101", "is_retracted": false}', b'{"pmcid": "PMC1',
], ids=["no object", "another article's", "no is_retracted", "is_retracted no bool",
        "no license_code", "cut"])
def test_metadata_that_is_not_the_article_s_counts_toward_the_refusal(
        monkeypatch: pytest.MonkeyPatch, meta: bytes) -> None:
    asked = _serve(monkeypatch, {"PMC100.1": _article(_WU), "PMC101.1": _article(_WU)},
                   answers={_meta_url("PMC101.1"): [meta] * core.RETRIES})
    with pytest.raises(ValueError, match="1 of 2 articles did not read"):
        local.fetch(pmc.PMC_AUTHORS)
    # Asked for again each time, as a body cut in transit, and its XML never.
    assert asked.count(_meta_url("PMC101.1")) == core.RETRIES
    assert _xml_url("PMC101.1") not in asked


def test_a_body_cut_in_transit_is_asked_for_again(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = _serve(monkeypatch, {"PMC100.1": _article(_WU)}, answers={
        _meta_url("PMC100.1"): [b'{"pmcid": "PMC1'], _xml_url("PMC100.1"): [b"<article><fro"]})
    assert [r["name"] for r in local.fetch(pmc.PMC_AUTHORS).records] == ["Bo Wu"]
    assert asked.count(_meta_url("PMC100.1")) == asked.count(_xml_url("PMC100.1")) == 2


def test_a_licence_the_metadata_states_as_null_is_kept_without_one(
        monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, {"PMC100.1": _article(_WU)}, answers={_meta_url("PMC100.1"): [
        b'{"pmcid": "PMC100", "is_retracted": false, "license_code": null}']})
    corpus = local.fetch(pmc.PMC_AUTHORS)
    assert "licence" not in corpus.records[0]
    assert corpus.meta["detail"]["licence (none)"] == 1


def test_the_refusals_stand_at_their_shipped_shares(monkeypatch: pytest.MonkeyPatch) -> None:
    # Of 200 articles, 2 unparsed (1/100), 100 naming a contributor (1/2)
    # and 4 tagging a cited name (1/50) are each kept, and one more
    # unparsed or one fewer of the others is refused.
    def serve(**replaced: bytes) -> None:
        articles = {f"PMC{100 + i}.1": _article(_WU if i < 100 else "", _REFS if i < 4 else "")
                    for i in range(198)}
        articles |= {"PMC298.1": b"<article>", "PMC299.1": b"<article>"}
        monkeypatch.setattr(pmc, "_walk", {})
        _serve(monkeypatch, {**articles, **replaced})
    serve()
    detail = local.fetch(pmc.PMC_AUTHORS).meta["detail"]
    assert (detail["articles"], detail["unparsed"], detail["with_authors"],
            detail["with_cited_names"]) == (200, 2, 100, 4)
    assert local.fetch(pmc.PMC_CITATIONS).records
    serve(**{"PMC297.1": b"<article>"})
    with pytest.raises(ValueError, match="3 of 200 articles did not read"):
        local.fetch(pmc.PMC_AUTHORS)
    serve(**{"PMC199.1": _article("")})
    with pytest.raises(ValueError, match="99 of 200 articles name a contributor"):
        local.fetch(pmc.PMC_AUTHORS)
    # Each corpus has its own floor: the citations' does not refuse the authors.
    serve(**{"PMC100.1": _article(_WU)})
    assert local.fetch(pmc.PMC_AUTHORS).records
    with pytest.raises(ValueError, match="3 of 200 articles tag a name in a citation"):
        local.fetch(pmc.PMC_CITATIONS)


def _failing(monkeypatch: pytest.MonkeyPatch, asked: list[str], url: str, code: int) -> None:
    """Answer `url` with an HTTP error of `code`, and the rest as before."""
    inner = urllib.request.urlopen

    def urlopen(request: urllib.request.Request, timeout: int) -> _Response:
        if request.full_url == url:
            asked.append(url)
            raise urllib.error.HTTPError(url, code, "Refused", {}, None)  # type: ignore[arg-type]
        return inner(request, timeout=timeout)
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)


@pytest.mark.parametrize("url_of", [_meta_url, _xml_url], ids=["metadata", "XML"])
def test_an_article_gone_since_the_listing_counts_toward_the_refusal(
        monkeypatch: pytest.MonkeyPatch, url_of: Callable[[str], str]) -> None:
    asked = _serve(monkeypatch, {"PMC100.1": _article(_WU), "PMC101.1": _article(_WU)})
    _failing(monkeypatch, asked, url_of("PMC101.1"), 404)
    with pytest.raises(ValueError, match="1 of 2 articles did not read"):
        local.fetch(pmc.PMC_AUTHORS)
    assert asked.count(url_of("PMC101.1")) == 1


@pytest.mark.parametrize("url_of", [_meta_url, _xml_url], ids=["metadata", "XML"])
@pytest.mark.parametrize("code", [403, 500])
def test_an_article_the_bucket_refuses_fails_the_fetch(
        monkeypatch: pytest.MonkeyPatch, url_of: Callable[[str], str], code: int) -> None:
    # Only a 404 is an article gone: any other error, once retried, is
    # the fetch's, never one more article under the share read past.
    asked = _serve(monkeypatch, {f"PMC{100 + i}.1": _article(_WU) for i in range(200)})
    _failing(monkeypatch, asked, url_of("PMC101.1"), code)
    with pytest.raises(urllib.error.HTTPError) as raised:
        local.fetch(pmc.PMC_AUTHORS)
    assert raised.value.code == code
    raised.value.close()  # an HTTPError holds the response open


def test_a_run_reaching_the_next_start_s_stretch_leaves_it_to_that_start(
        monkeypatch: pytest.MonkeyPatch) -> None:
    # The stub's first start lists every key; PMC1100.1 belongs to the
    # second start, whose listing here is empty, so it is never read.
    asked = _serve(monkeypatch, {"PMC100.1": _article(_WU), "PMC1100.1": _article(_ROE)})
    corpus = local.fetch(pmc.PMC_AUTHORS)
    assert [r["article"] for r in corpus.records] == ["PMC100.1"]
    assert corpus.meta["detail"]["articles"] == 1
    assert _meta_url("PMC1100.1") not in asked


def test_the_data_date_is_the_newest_among_the_versions_sampled(
        monkeypatch: pytest.MonkeyPatch) -> None:
    # Listed in text order, the older version PMC100.9 is dated last.
    _serve(monkeypatch, {"PMC100.10": _article(_WU), "PMC100.9": _article(_WU)})
    assert local.fetch(pmc.PMC_AUTHORS).meta["data_date"] == "2026-11-01T00:00:00.000Z"


def test_articles_naming_no_journal_are_refused_past_their_share(
        monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, {"PMC100.1": _article(_WU), "PMC101.1": _article(_WU, journal="")})
    with pytest.raises(ValueError, match="1 of 2 articles name no journal"):
        local.fetch(pmc.PMC_AUTHORS)


@pytest.mark.parametrize("constant", ["PMC_FIRST", "PMC_LAST", "PMC_STARTS", "PMC_RUN",
                                      "PMC_READ_VERSION"])
def test_a_corpus_of_another_sample_is_refused_on_load(
        monkeypatch: pytest.MonkeyPatch, constant: str) -> None:
    _serve(monkeypatch, {"PMC100.1": _article(_WU, _REFS)})
    local.fetch(pmc.PMC_CITATIONS)
    assert local.load(pmc.PMC_CITATIONS).records
    monkeypatch.setattr(pmc, constant, getattr(pmc, constant) + 1)
    with pytest.raises(ValueError, match="sampled and read as"):
        local.load(pmc.PMC_CITATIONS)


def test_both_corpora_are_scored_by_their_boxes() -> None:
    assert agreement.FIELDED[pmc.PMC_AUTHORS].group == "journal"
    assert agreement.FIELDED[pmc.PMC_CITATIONS].group == "order"
    parser = agreement.parser_of("")
    listed = agreement._title_words(parser.lexicon)
    for source, record in ((pmc.PMC_AUTHORS, pmc.author(ET.fromstring(_ROE))),
                           (pmc.PMC_CITATIONS, pmc.citation(ET.fromstring(
                               "<string-name><surname>Fox</surname>, <given-names>D. E."
                               "</given-names></string-name>")))):
        assert record is not None
        assert agreement.read(record, agreement.FIELDED[source], parser, listed).got == {}
