"""The PubMed Central local corpora: names as open-access articles tag them.

A prototype (#1540): a SAMPLE of the PMC Article Datasets, not the whole
of them. PubMed Central (NIH/NLM) keeps each article as JATS XML
(ANSI/NISO Z39.96), which tags a person's name by part: `<surname>`,
`<given-names>`, `<prefix>` and `<suffix>` inside a `<name>` or a
`<string-name>`, and a contributor's `<degrees>` beside the name. Two
corpora are read from a sample of articles:

pmc-authors -- each article's contributors (`<contrib>`), one record per
distinct name and boxes. The name is COMPOSED from the tagged parts,
given names first, as ORCID's is (`Dr Ann Q. Roe Jr, MD, PhD`: prefix,
given names, surname, suffix, then the degrees after a comma, as the
element writes them), so it says nothing about the order or the
punctuation a byline wrote. What it adds to orcid-researchers is the
prefix, the suffix and the degrees, each tagged apart from the name,
and a split made by a typesetter or a submission system rather than by
the person. The suffix box holds the suffix and the degrees together,
as the parser's suffix does. A record carries the article's journal,
which the score groups by. Where a contributor's name is given in
several scripts (`<name-alternatives>`), the first written wholly in
Latin letters is read, since a name composed given names first in a
script that writes the family name first would score as the parser's
miss. `name-style` is no signal here: PMC wrote `western` on every name
of the 116 articles an earlier probe read on 2026-11-30, names of
family-first cultures included.

pmc-citations -- the names in the articles' reference lists that are
tagged INSIDE the text of the citation (`<string-name>` in a
`<mixed-citation>`), one record per distinct spelling and boxes. The
name is the text AS WRITTEN, tags dropped: `Fox, D. E.`, `Fox DE`,
`D. E. Fox 3rd`, with whatever punctuation stands between the parts, so
it is the one population local_agreement.py scores whose name is the
writer's own text beside parts the source tagged. A record's `order`
states the order written (`family, given`, `family given`,
`given family`), which the score groups by. Where the tags stand glued
(`<given-names>DE</given-names><surname>Fox</surname>`, the form PMC
stores for citations whose separator was whitespace alone) a space is
put between them. Most are a surname and initials: the population for
the family-name-then-initials shape (#1137, rules/O8), not for full
given names. A name tagged without both a surname and given names is
skipped (a collective author tagged as a surname), and so is every
name outside a `<mixed-citation>`'s `<string-name>`: a `<name>`
anywhere in a reference, and all of an `<element-citation>`, whose
parts are stored apart with no text between them.

The sample is fixed by its specification (sample()): PMC_STARTS
accession numbers spread evenly from PMC_FIRST up to PMC_LAST, and from
each the next PMC_RUN article versions the bucket lists after it that
fall before the next start. Accession numbers are given out in batches
by journal, so many short runs sample more journals than a few long
ones. The bucket's content moves daily, so two fetches differ, and each
`fetch` command walks the sample anew: the two corpora hold the same
articles only where one process fetched both. The data date is the
newest modification date among the article versions sampled, a
retracted or unreadable one included.

The articles are read from the PMC Cloud Service's bucket
(https://pmc-oa-opendata.s3.amazonaws.com/, its README.txt read
2026-11-30), one of the services PMC names for automated retrieval
(pmc.ncbi.nlm.nih.gov/tools/openftlist/ forbids any other). Its terms
ask that NLM be acknowledged as the source, which the credit line does.
Each article keeps its own licence (CC0, CC BY and its variants, or
text mining only for an author manuscript), which each record carries
where the metadata states one, and the names are personal data: cached,
never committed.
"""
from __future__ import annotations

import json
import re
import sys
import unicodedata
import urllib.error
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Any, NamedTuple

from local_core import Fetched, _pinned, _refuse_past, _retried


PMC_AUTHORS = "pmc-authors"
PMC_CITATIONS = "pmc-citations"
PMC_BUCKET = "https://pmc-oa-opendata.s3.amazonaws.com/"
#: The sample: PMC_STARTS accession numbers from PMC_FIRST up to
#: PMC_LAST, evenly spaced, and PMC_RUN article versions listed after
#: each. Below PMC_FIRST the articles are mostly scanned back issues
#: with no tagged references; the bucket held accession numbers up to
#: PMC_LAST's last hundred thousand on 2026-12-01.
PMC_FIRST, PMC_LAST = 2_000_000, 13_000_000
PMC_STARTS = 2_500
PMC_RUN = 2
#: Requests in flight at once: the bucket is public S3, built for more.
PMC_THREADS = 16
#: How the articles are read (read_article): a change bumps it, and a
#: corpus read by another version, or sampled otherwise, is refused.
PMC_READ_VERSION = 3
#: The share of sampled articles a fetch reads past before refusing:
#: XML that does not parse, metadata that is not the object the bucket's
#: README describes for that article, and an article gone between the
#: listing and the read.
PMC_MAX_BAD = 1 / 100
#: The share of read articles with no journal a fetch reads past: the
#: score groups pmc-authors by it.
PMC_MAX_NO_JOURNAL = 1 / 10
#: The least share of the PMC_STARTS * PMC_RUN articles asked for that
#: the listings must yield (4,927 of 5,000 on 2026-11-30): every other
#: gate is a share of the articles listed, so a listing that mostly
#: broke would otherwise read as a small sample.
PMC_MIN_LISTED = 1 / 2
#: The least share of sampled articles holding a contributor's name
#: (4,766 of 4,927 on 2026-11-30), and holding a name tagged in a
#: citation's text (449 of 4,927): a renamed element would otherwise
#: read as a corpus of little. Each is its own corpus's gate.
PMC_MIN_WITH_AUTHORS = 1 / 2
PMC_MIN_WITH_CITED = 1 / 50

_KEY = re.compile(r"metadata/(PMC(\d+)\.\d+)\.json")
_S3 = "{http://s3.amazonaws.com/doc/2006-03-01/}"
_PARTS = ("prefix", "given-names", "surname", "suffix")


class Walk(NamedTuple):
    """One walk of the sample: both corpora's records, the data date and
    the counts."""
    authors: list[dict[str, str]]
    cited: list[dict[str, str]]
    when: str
    counts: dict[str, int]


def sample() -> dict[str, int]:
    """The sample's specification, as meta.json records it."""
    return {"first": PMC_FIRST, "last": PMC_LAST, "starts": PMC_STARTS,
            "run": PMC_RUN, "read_version": PMC_READ_VERSION}


def starts() -> list[int]:
    """The accession numbers the sample lists from."""
    step = (PMC_LAST - PMC_FIRST) // PMC_STARTS
    return [PMC_FIRST + i * step for i in range(PMC_STARTS)]


def list_url(number: int) -> str:
    """The bucket's listing of the PMC_RUN article versions after `number`."""
    return (f"{PMC_BUCKET}?list-type=2&prefix=metadata/"
            f"&start-after=metadata/PMC{number}&max-keys={PMC_RUN}")


def _text(element: ET.Element | None) -> str:
    return " ".join("".join(element.itertext()).split()) if element is not None else ""


def _parts(name: ET.Element) -> dict[str, str]:
    """The text of each tagged part of a name, an absent part ""."""
    return {tag: _text(name.find(tag)) for tag in _PARTS}


def as_written(name: ET.Element) -> str:
    """A `<string-name>`'s text with its tags dropped, a space put where
    one tagged part ends against the next with nothing between, and the
    space a line break left before a comma removed."""
    pieces = [name.text or ""]
    for child in name:
        pieces.append("".join(child.itertext()))
        pieces.append(child.tail or " ")
    return re.sub(r"\s+,", ",", " ".join("".join(pieces).split())).strip(" ,;")


def order_of(name: ET.Element) -> str:
    """The order a `<string-name>` writes its surname and given names in:
    `given family`, or, by whether a comma stands in the text between
    the surname and the given names, `family, given` or `family given`."""
    between: list[str] | None = None
    for child in name:
        if child.tag == "given-names":
            if between is None:
                return "given family"
            break
        if child.tag == "surname" and between is None:
            between = []
        if between is not None:
            between.append(child.tail or "")
    return "family, given" if "," in "".join(between or []) else "family given"


def _latin(text: str) -> bool:
    """Whether every letter of `text` is a Latin one, a fullwidth one
    included; a modifier letter (the okina of `Gʻulomov`) and the
    ordinals of `Mª` are read past, as marks a Latin name is written with."""
    return all("LATIN" in unicodedata.name(c, "") for c in text
               if c.isalpha() and unicodedata.category(c) != "Lm" and c not in "ªº")


def _named(contrib: ET.Element) -> ET.Element | None:
    """A contributor's `<name>`: its own, or of its alternatives the
    first holding a surname and written wholly in Latin letters, else
    the first holding a surname."""
    name = contrib.find("name")
    if name is not None:
        return name
    names = [n for n in contrib.findall("name-alternatives/name") if _text(n.find("surname"))]
    return next((n for n in names if _latin(_text(n))), names[0] if names else None)


def author(contrib: ET.Element) -> dict[str, str] | None:
    """A contributor's record, or None for one with no `<name>` holding a
    surname (a group, a name tagged as given names alone, a name tagged
    only as a `<string-name>`): the composed name and the boxes, the
    suffix box holding the suffix and the degrees."""
    name = _named(contrib)
    if name is None:
        return None
    parts = _parts(name)
    if not parts["surname"]:
        return None
    degrees = " ".join(_text(d) for d in contrib.findall("degrees")).strip(" ,;")
    spoken = " ".join(parts[tag] for tag in _PARTS if parts[tag])
    record = {"name": f"{spoken}, {degrees}" if degrees else spoken,
              "prefix": parts["prefix"], "given": parts["given-names"],
              "family": parts["surname"],
              "suffix": " ".join(filter(None, (parts["suffix"], degrees)))}
    return {k: v for k, v in record.items() if v}


def citation(name: ET.Element) -> dict[str, str] | None:
    """A `<string-name>`'s record, or None where it does not tag both a
    surname and given names."""
    parts = _parts(name)
    if not parts["surname"] or not parts["given-names"]:
        return None
    record = {"name": as_written(name), "given": parts["given-names"],
              "family": parts["surname"], "suffix": parts["suffix"],
              "order": order_of(name)}
    return {k: v for k, v in record.items() if v}


def read_article(body: bytes) -> tuple[str, list[dict[str, str]], list[dict[str, str]]]:
    """An article's journal, its contributors' records and its cited
    names' records. Raises ValueError where the XML does not parse."""
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        raise ValueError(f"not XML: {exc}") from None
    journal = (_text(root.find(".//journal-meta//journal-id[@journal-id-type='nlm-ta']"))
               or _text(root.find(".//journal-meta//journal-title")))
    authors = [r for c in root.iter("contrib") if (r := author(c))]
    cited = [r for ref in root.iter("mixed-citation")
             for n in ref.iter("string-name") if (r := citation(n))]
    return journal, authors, cited


def _listing(body: bytes, number: int, until: int, url: str) -> list[tuple[str, str]]:
    """The article versions a listing after `number` holds, as (key, last
    modified), those numbered past `until` left out: the bucket lists in
    byte order, where `PMC1299561` follows `PMC12995600`, so a run that
    finds too few versions after its start goes on into another part of
    the archive. Raises ValueError for a body that is not a listing of
    metadata keys, each with its date, as many as it counts."""
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        raise ValueError(f"not XML: {exc}") from None
    if root.tag != f"{_S3}ListBucketResult":
        raise ValueError(f"{url} is not a bucket listing")
    found: list[tuple[str, str]] = []
    contents = root.findall(f"{_S3}Contents")
    for entry in contents:
        key = _KEY.fullmatch(entry.findtext(f"{_S3}Key") or "")
        modified = entry.findtext(f"{_S3}LastModified") or ""
        if not key or not modified:
            raise ValueError(f"{url} lists an entry that is no article version's "
                             f"metadata with its date: the bucket's layout has changed")
        if number <= int(key[2]) < until:
            found.append((key[1], modified))
    if root.findtext(f"{_S3}KeyCount") != str(len(contents)):
        raise ValueError(f"{url} does not count the {len(contents)} entries it lists")
    return found


def _listed(number: int, until: int) -> list[tuple[str, str]]:
    url = list_url(number)
    return _retried(url, lambda body: _listing(body, number, until, url), 0)


def _metadata(body: bytes, key: str) -> dict[str, Any]:
    """`key`'s metadata, or ValueError where it is not the object the
    bucket's README describes: this article's, saying whether it is
    retracted and stating a licence code, null where it has none."""
    meta = json.loads(body)
    if not (isinstance(meta, dict) and meta.get("pmcid") == key.split(".")[0]
            and isinstance(meta.get("is_retracted"), bool) and "license_code" in meta):
        raise ValueError(f"not {key}'s metadata")
    return meta


def _article(key: str) -> tuple[dict[str, Any], tuple[str, list[dict[str, str]],
                                                     list[dict[str, str]]] | None] | str:
    """An article version's metadata and, unless it is retracted, what
    read_article reads of its XML; or why it did not read
    (`bad_metadata`, `unparsed`, `gone`), each body having been asked
    for again first, as one cut short in transit would be."""
    try:
        meta = _retried(f"{PMC_BUCKET}metadata/{key}.json", lambda b: _metadata(b, key), 0)
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        exc.close()  # an HTTPError holds the response open
        return "gone"
    except ValueError:
        return "bad_metadata"
    if meta["is_retracted"]:
        return meta, None
    try:
        return meta, _retried(f"{PMC_BUCKET}{key}/{key}.xml", read_article, 0)
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        exc.close()  # an HTTPError holds the response open
        return "gone"
    except ValueError:
        return "unparsed"


def _sampled() -> Walk:
    """Both corpora's records from one walk of the sample. A retracted
    article is skipped, and of an article's versions listed the newest
    is read."""
    numbers = starts()
    print(f"listing {len(numbers):,} runs of {PMC_RUN} articles from {PMC_BUCKET} ...",
          file=sys.stderr)
    with ThreadPoolExecutor(PMC_THREADS) as pool:
        listed = dict(pair for run in pool.map(
            _listed, numbers, [*numbers[1:], PMC_LAST]) for pair in run)
        newest = sorted(listed, key=lambda k: (k.split(".")[0], int(k.split(".")[1])))
        keys = sorted({key.split(".")[0]: key for key in newest}.values())
        asked = len(numbers) * PMC_RUN
        if len(keys) < asked * PMC_MIN_LISTED:
            raise ValueError(f"the listings hold {len(keys):,} articles of the {asked:,} "
                             f"asked for: the bucket is not laid out as this reads it")
        print(f"reading {len(keys):,} articles ...", file=sys.stderr)
        fetched = list(pool.map(_article, keys))
    counts: Counter[str] = Counter(articles=len(keys))
    authors: dict[str, dict[str, str]] = {}
    cited: dict[str, dict[str, str]] = {}
    for key, got in zip(keys, fetched):
        if isinstance(got, str):
            counts[got] += 1
            continue
        meta, read = got
        if read is None:
            counts["retracted"] += 1
            continue
        journal, people, names = read
        licence = str(meta["license_code"] or "")
        counts[f"licence {licence or '(none)'}"] += 1
        counts["read"] += 1
        counts["no_journal"] += not journal
        counts["with_authors"] += bool(people)
        counts["with_cited_names"] += bool(names)
        counts["author_names"] += len(people)
        counts["cited_names"] += len(names)
        tags = {k: v for k, v in (("journal", journal), ("licence", licence),
                                  ("article", key)) if v}
        for held, records in ((authors, people), (cited, names)):
            for record in records:
                held.setdefault(json.dumps(record, sort_keys=True), {**record, **tags})
    bad = counts["bad_metadata"] + counts["unparsed"] + counts["gone"]
    _refuse_past([(bad, len(keys), PMC_MAX_BAD, "articles did not read"),
                  (counts["no_journal"], counts["read"], PMC_MAX_NO_JOURNAL,
                   "articles name no journal")],
                 "the bucket is not laid out as this reads it")
    by_name = lambda r: (r["name"], r["article"])  # noqa: E731
    return Walk(sorted(authors.values(), key=by_name), sorted(cited.values(), key=by_name),
                max(listed[k] for k in keys), dict(counts))


#: A walk waiting for the corpus that has not taken it yet: a process
#: that fetches both corpora (the command line fetches one) reads the
#: bucket once and gives both the same articles, and a second fetch of
#: either walks again.
_walk: dict[str, Walk] = {}


def _walked(source: str) -> Walk:
    if source not in _walk:
        walk = _sampled()
        _walk.update({PMC_AUTHORS: walk, PMC_CITATIONS: walk})
    return _walk.pop(source)


def _fetched(source: str, holding: str, floor: float, what: str) -> Fetched:
    walk = _walked(source)
    articles = walk.counts["articles"]
    if walk.counts.get(holding, 0) < articles * floor:
        raise ValueError(f"{walk.counts.get(holding, 0):,} of {articles:,} articles "
                         f"{what}: the markup is not what this reads")
    records = walk.authors if source == PMC_AUTHORS else walk.cited
    return Fetched(records, walk.when, {"sample": sample(), **walk.counts})


def fetch_authors() -> Fetched:
    """The sample's contributors, one record per distinct name and boxes:
    the composed name, the prefix, given, family and suffix boxes that
    are filled, and the first article holding it with its journal and
    licence. Refused where fewer than PMC_MIN_WITH_AUTHORS of the
    articles name one."""
    return _fetched(PMC_AUTHORS, "with_authors", PMC_MIN_WITH_AUTHORS, "name a contributor")


def fetch_citations() -> Fetched:
    """The sample's cited names tagged in the citation's text, one record
    per distinct spelling and boxes: the name as written, the given,
    family and suffix boxes that are filled, the order written, and the
    first article holding it with its journal and licence. Refused
    where fewer than PMC_MIN_WITH_CITED of the articles tag one."""
    return _fetched(PMC_CITATIONS, "with_cited_names", PMC_MIN_WITH_CITED,
                    "tag a name in a citation's text")


check_pmc = _pinned(
    "sample", sample,
    "the corpus was sampled and read as {held}, and this tool reads {wanted}")
