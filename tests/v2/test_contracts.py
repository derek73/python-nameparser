"""Stable-string contract tests: every enum member and
stable tag has a canonical triggering input, parametrized by iterating
the registries -- a new member without an entry here fails loudly."""
import pytest

from nameparser import Parser, Policy, parse
from nameparser._policy import PatronymicRule
from nameparser._types import STABLE_TAGS, AmbiguityKind

_AMBIGUITY_TRIGGERS: dict[AmbiguityKind, str | None] = {
    AmbiguityKind.PARTICLE_OR_GIVEN: "Van Johnson",
    # #479 row 1, all-upper: 'E' is a marked single-letter connective
    # and the name's one case says nothing about which reading is meant
    AmbiguityKind.CONJUNCTION_OR_INITIAL: "JOSE E MARIA SANTOS",
    AmbiguityKind.UNBALANCED_DELIMITER: 'Jon "Nick Smith',
    AmbiguityKind.COMMA_STRUCTURE: "Smith, John, Extra, Jr.",
    AmbiguityKind.SUFFIX_OR_NICKNAME: "JEFFREY (JD) BRICKEN",
    # Title case: capitals in a name of mixed case settle the word and
    # report nothing (rules/S6, #785)
    AmbiguityKind.SUFFIX_OR_NAME: "John Smith Ma",
    AmbiguityKind.GIVEN_OR_FAMILY: "Andrew",
    AmbiguityKind.TITLE_OR_NAME: "Lord Chancellor",
    # one name word and initials, read given-first by default (#1254)
    AmbiguityKind.ORDER: "Kavitha S",
    # 남 and 남궁 are both shipped surnames, so longest-first picks
    # between two vocabulary-supported splits
    AmbiguityKind.SEGMENTATION: "남궁민수",
}


@pytest.mark.parametrize("kind", [
    # the per-entry comment above says WHY each None is None (no
    # emitter yet, or an emitter no default parse can reach)
    pytest.param(k, marks=pytest.mark.xfail(
        strict=True, reason=f"{k.value}: no trigger registered yet"))
    if k in _AMBIGUITY_TRIGGERS and _AMBIGUITY_TRIGGERS[k] is None else k
    for k in AmbiguityKind
])
def test_every_ambiguity_kind_has_a_registered_trigger(
        kind: AmbiguityKind) -> None:
    assert kind in _AMBIGUITY_TRIGGERS, (
        f"new AmbiguityKind {kind.value!r} needs a canonical trigger "
        f"(or an explicit None with its planned emitter)")
    trigger = _AMBIGUITY_TRIGGERS[kind]
    assert trigger is not None  # None triggers are strict-xfail marked
    kinds = {a.kind for a in parse(trigger).ambiguities}
    assert kind in kinds


_PATRONYMIC_TRIGGERS: dict[PatronymicRule, tuple[str, str]] = {
    # rule -> (input, expected given)
    PatronymicRule.EAST_SLAVIC: ("Сидоров Иван Петрович", "Иван"),
    PatronymicRule.TURKIC: ("Mammadova Aygun Ali kizi", "Aygun"),
}


@pytest.mark.parametrize("rule", list(PatronymicRule))
def test_every_patronymic_rule_has_a_trigger(rule: PatronymicRule) -> None:
    assert rule in _PATRONYMIC_TRIGGERS
    text, expected_given = _PATRONYMIC_TRIGGERS[rule]
    p = Parser(policy=Policy(patronymic_rules=frozenset({rule})))
    assert p.parse(text).given == expected_given


_TAG_TRIGGERS: dict[str, tuple[str, str]] = {
    # tag -> (input, token text carrying the tag)
    "particle": ("Juan de la Vega", "de"),
    "conjunction": ("Mr. and Mrs. John Smith", "and"),
    "initial": ("John A. Smith", "A."),
    "joined": ("John Ph. D.", "D."),
}


@pytest.mark.parametrize("tag", sorted(STABLE_TAGS))
def test_every_stable_tag_has_a_trigger(tag: str) -> None:
    assert tag in _TAG_TRIGGERS
    text, token_text = _TAG_TRIGGERS[tag]
    pn = parse(text)
    tagged = next(t for t in pn.tokens if t.text == token_text)
    assert tag in tagged.tags


def test_every_guarded_config_module_is_imported() -> None:
    """Import-time asserts only run if the module is imported.

    Since the vocabulary moved to nameparser/vocab/*.toml, whose
    compiler checks it (tests/v2/test_vocab.py), the asserts left are
    on data still written in Python -- ``_ko_surnames`` today, which is
    lazy (imported inside ``_default_lexicon``), so its
    guard fires only incidentally, whenever some other test happens to
    build a default Lexicon. Importing them all here makes every guard
    unconditional.

    The roster is DERIVED from the source tree, not listed: a
    hand-written tuple fails open, silently skipping the next guarded
    module nobody remembers to add.
    """
    import importlib
    import pathlib

    import nameparser.config

    config_dir = pathlib.Path(nameparser.config.__file__).parent
    # _invariants excluded: it DEFINES the guard (the substring hits its
    # own def) and holds no vocabulary of its own. Every module here is
    # private since 3.0, so a privacy filter would leave nothing
    guarded = sorted(
        p.stem for p in config_dir.glob("*.py")
        if p.stem != "_invariants"
        and "assert_normalized(" in p.read_text(encoding="utf-8"))
    assert guarded, (
        f"no guarded config module found in {config_dir} -- the "
        f"derivation broke, and an empty roster asserts nothing")
    for name in guarded:
        importlib.import_module(f"nameparser.config.{name}")


def test_every_vocabulary_constant_is_frozen() -> None:
    """A module vocabulary constant must not be mutable (#293).

    ``Lexicon.default()`` is ``functools.cache``d and reads these sets
    once, at its first call, so a runtime ``TITLES.add("dean")`` would
    reach the default ``Lexicon`` only when it landed before the first
    parse -- after that the cache is already built and the same edit is
    invisible. Through 2.x the v1 ``Constants`` also copied the sets at
    every construction, so the two APIs could disagree about their own
    defaults by construction order. Frozen makes that unrepresentable:
    the mutation raises where it is written.

    It also carries more than it did. ``_default_lexicon()`` used to
    wrap every constant in ``frozenset(...)`` on the way into the
    ``Lexicon``; #293 dropped the wraps because the sources are frozen,
    which makes this test the only thing anywhere that checks they
    still are. The vocabulary build's checks (tools/vocab/build.py)
    cover normalization and subset relations, never mutability.

    The roster is DERIVED from the source tree for the same reason the
    guarded-module roster above is: a hand-written list fails open on
    the next module or the next constant. ``rglob``, not ``glob``, so a
    future ``config/`` subpackage is in scope from the day it lands
    rather than from the day someone notices.

    Scope stops at ``nameparser/config``, which is where the hazard is:
    the constants are module-level, reachable by callers (``surnames``
    publicly, ``_compiled`` by its private name) as well as read by the
    cached ``Lexicon.default()``, so a mutable one lets a caller's copy
    and the default disagree. A locale pack has one consumer and one
    moment -- the ``Lexicon(...)`` in its own module body, whose fields
    are frozen copies -- so ``locales/zh.py``'s ``_SURNAMES`` could not desync
    anything even as a plain ``set``. It is a ``frozenset`` anyway.
    """
    import importlib
    import pathlib

    import nameparser.config

    # The mapping constants, EXEMPT and named rather than dropped by the
    # isinstance filter without comment (REGEXES, the other until 3.0,
    # left with its module, #1008). CAPITALIZATION_EXCEPTIONS is
    # vocabulary-shaped and is a decided, in-scope exemption, which
    # means the hazard the freeze closes is STILL LIVE for it -- an edit
    # after the first parse misses the cached Lexicon.default(). Written
    # down here and in AGENTS.md so it does not read as covered.
    exempt_mappings = {
        "_compiled.CAPITALIZATION_EXCEPTIONS",
        # group -> word -> full forms, private since it compiled, read
        # once into each Lexicon's own frozen `_same_as`: the same live
        # hazard, recorded beside the other in AGENTS.md
        "_compiled.SAME_AS",
        # group -> the words of SAME_AS that are a name of their own too,
        # read once into each Lexicon's `_same_as_named` beside it
        "_compiled.SAME_AS_NAMED",
        # a familiar form -> the given names it stands for, read once
        # into each Lexicon's `_familiar` beside them, by the match alone
        "_compiled.FAMILIAR",
        # a given name -> the given names it is another spelling of,
        # read once into each Lexicon's `_alternate` beside them
        "_compiled.ALTERNATE_SPELLINGS",
    }

    config_dir = pathlib.Path(nameparser.config.__file__).parent
    checked = []
    offenders = []
    exempt_seen = set()
    for path in sorted(config_dir.rglob("*.py")):
        relative = path.relative_to(config_dir).with_suffix("")
        # every module but the package's own: all of them are private
        # since 3.0 (#1007, #1077), so a privacy filter would skip a new
        # data module by default; _index, _rules and _invariants hold no
        # upper-case set or mapping, and pass through unchecked
        if relative.parts[-1] == "__init__":
            continue
        stem = ".".join(relative.parts)
        module = importlib.import_module(f"nameparser.config.{stem}")
        for name, value in sorted(vars(module).items()):
            if not name.isupper():
                continue
            qualified = f"{stem}.{name}"
            if isinstance(value, dict):
                assert qualified in exempt_mappings, (
                    f"{qualified} is a mutable mapping constant with no "
                    f"recorded exemption; freeze it, or add it to "
                    f"exempt_mappings with the reason it stays mutable")
                exempt_seen.add(qualified)
                continue
            if not isinstance(value, (set, frozenset)):
                continue
            checked.append(qualified)
            if not isinstance(value, frozenset):
                offenders.append(qualified)
    assert exempt_seen == exempt_mappings, (
        f"exempt_mappings names {sorted(exempt_mappings - exempt_seen)}, "
        f"which the sweep never found -- a stale exemption hides the "
        f"next mutable mapping that inherits the name")
    # A FLOOR, not a presence check: `assert checked` is satisfied by
    # one surviving constant, so a filter or a path change that quietly
    # dropped most of them would still read as a pass. 24 constants:
    # _compiled's 23 sets and _ko_surnames.KOREAN_SURNAMES (measured
    # 2026-11-02, when 3.0 removed the modules that re-exported
    # _compiled's, #1007). Raise this when a constant is added; a drop is
    # the regression.
    assert len(checked) >= 24, (
        f"only {len(checked)} vocabulary set constants found under "
        f"{config_dir} ({checked}) -- the derivation shrank, and a "
        f"roster that shrinks silently stops guarding silently")
    assert not offenders, (
        f"vocabulary constants must be frozensets (#293): {offenders}")


def test_the_documented_replacements_for_an_in_place_edit_work() -> None:
    """``docs/migrate.rst``'s recipe, as behavior (#293).

    It lived there as a ``::`` literal block, which ``sphinx -b
    doctest`` never runs -- so the page that tells a 1.x caller what to
    do INSTEAD of ``TITLES.add("dean")`` was the one claim about the
    freeze with nothing checking it. "dean" is the canonical example
    for this: a common academic title and a common given name, so it is
    deliberately not a title outside a title phrase in the shipped
    vocabulary, and a caller who wants it everywhere has to say so.
    """
    import importlib

    from nameparser import Lexicon, Parser, parse

    # what the freeze retired, and since 3.0 the module that exposed it
    # (#1007)
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("nameparser.config.titles")
    assert parse("Dean Smith").title == ""

    # the recipe: a configured Lexicon. "dean" holds a title reading
    # and a given one, so it reads as a title only inside a title
    # phrase (rules/H9); removing the given reading makes it a title
    # everywhere
    parser = Parser(lexicon=Lexicon.default().remove("dean", kind="given"))
    assert parser.parse("Dean Smith").title == "Dean"


@pytest.mark.parametrize("code", [
    "import nameparser",
    "from nameparser import *",
    "from nameparser import Lexicon; Lexicon.default().surnames",
    "from nameparser import parse; parse('John Smith')",
])
def test_imports_and_the_core_stay_quiet(code: str) -> None:
    import subprocess
    import sys

    # a fresh interpreter, since this one has imported everything
    result = subprocess.run(
        [sys.executable, "-W", "error", "-c", code],
        capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


#: What a caller who only parses does, written for a fresh interpreter:
#: the import, a parse on the default and on a pack, the renderings and
#: an edit. None of it matches two names or reads a group.
_PARSING_ONLY = """
import sys
import nameparser
from nameparser import Lexicon, Parser, locales, parse, parser_for
name = parse("Dr. Juan Q. Xavier de la Vega III")
str(name), name.initials(), name.capitalized(), name.as_dict()
parser_for(locales.ES).parse("María del Carmen García López")
parser = Parser(lexicon=Lexicon.default().add("zzdean", kind="title"))
parser.revise(parser.parse("Zzdean John Smith"), family="Jones")
print(*sorted(m for m in sys.modules if m.startswith("nameparser")))
"""


def _modules_loaded_by(code: str) -> set[str]:
    import subprocess
    import sys

    # a fresh interpreter, since this one has imported everything
    result = subprocess.run([sys.executable, "-c", code],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    return set(result.stdout.split())


#: The modules of the package a bare `import nameparser` loads.
_LOADED_AT_IMPORT = {
    "nameparser",
    "nameparser._lexicon",
    "nameparser._locale",
    "nameparser._parser",
    "nameparser._pipeline",
    "nameparser._pipeline._assemble",
    "nameparser._pipeline._assign",
    "nameparser._pipeline._classify",
    "nameparser._pipeline._comma",
    "nameparser._pipeline._extract",
    "nameparser._pipeline._group",
    "nameparser._pipeline._pieces",
    "nameparser._pipeline._post_rules",
    "nameparser._pipeline._script_segment",
    "nameparser._pipeline._segment",
    "nameparser._pipeline._state",
    "nameparser._pipeline._tokenize",
    "nameparser._pipeline._vocab",
    "nameparser._policy",
    "nameparser._reading_index",
    "nameparser._types",
    "nameparser._version",
}


def test_a_bare_import_loads_a_known_set_of_modules() -> None:
    """Importing the package loads these modules of it and no other, so
    a module that joins the import is seen here, by name (#1552): add
    it to the set if every caller must pay for it at import, and import
    it where it is first used if not. The vocabulary's compiled sets
    and the renderer are not in the set: the first parse and the first
    rendering load them."""
    loaded = _modules_loaded_by(
        "import sys\n"
        "import nameparser\n"
        "print(*(m for m in sys.modules if m.startswith('nameparser')))\n")
    assert loaded == _LOADED_AT_IMPORT, sorted(loaded ^ _LOADED_AT_IMPORT)


def test_parsing_loads_neither_matching_nor_the_suggester() -> None:
    """Importing the package and parsing with it leave name matching,
    the group suggester and the suggester's tables unloaded: no parse
    reads them, and loading them was about a quarter of the import
    (#1552). The control is the same script after it names one of
    their classes, which loads the module holding it."""
    unread = {"nameparser._match", "nameparser._suggest",
              "nameparser.config._order_names"}
    loaded = _modules_loaded_by(_PARSING_ONLY)
    assert "nameparser._parser" in loaded
    assert not unread & loaded
    last = _PARSING_ONLY.splitlines()[-1]
    for name, module in (("Matching", "nameparser._match"),
                         ("Suggestion", "nameparser._suggest")):
        code = _PARSING_ONLY.replace(last, f"nameparser.{name}\n{last}")
        assert module in _modules_loaded_by(code)


def test_dir_lists_a_name_before_its_first_use() -> None:
    """dir() of the package lists the names it has yet to bind. Asked in
    a fresh interpreter, where none is bound: in this one an earlier
    test may have read them all, and dir() would list them unaided."""
    _modules_loaded_by(
        "import nameparser\n"
        "unbound = set(nameparser._ON_FIRST_USE)\n"
        "assert not unbound & set(vars(nameparser))\n"
        "assert unbound <= set(dir(nameparser))\n")


def test_every_name_loaded_on_first_use_is_its_modules_own() -> None:
    """A name the package binds on first use is exported and is the
    object its module holds, and the lookup that binds it still refuses
    a name nobody exports."""
    import importlib

    import nameparser

    assert set(nameparser._ON_FIRST_USE) <= set(nameparser.__all__)
    for name, module in nameparser._ON_FIRST_USE.items():
        assert getattr(nameparser, name) is getattr(
            importlib.import_module(module), name)
    for name in nameparser.__all__:
        assert getattr(nameparser, name) is not None
    with pytest.raises(AttributeError, match="no attribute 'Matcher'"):
        nameparser.Matcher  # type: ignore[attr-defined]  # noqa: B018

