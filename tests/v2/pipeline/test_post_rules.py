import dataclasses
import functools
import json
import pickle
import sys
import unicodedata
from collections.abc import Sequence
from pathlib import Path

import pytest

from nameparser import (Locale, ParsedName, Parser, PolicyPatch, locales, parse,
                        parser_for)
from nameparser._lexicon import Lexicon, _normalize
from nameparser._pipeline import run
from nameparser._pipeline import _post_rules
from nameparser._pipeline._post_rules import suffix_entries
from nameparser._pipeline._vocab import suffix_as_written
from nameparser._pipeline._state import ParseState
from nameparser._policy import (FAMILY_FIRST, FAMILY_FIRST_GIVEN_LAST,
                                GIVEN_FIRST, PatronymicRule, Policy,
                                Script)
from nameparser.locales._es_given_names import GIVEN_NAMES
from nameparser._types import (FOLDED_TAG, STABLE_TAGS,
                               UNJOINED_CONJUNCTION_TAG, UNJOINED_TAG,
                               AmbiguityKind, Role)

# A reduced lexicon, the convention in every pipeline stage module: a
# stage test should not move when shipped vocabulary does. What it must
# NOT do is classify a word DIFFERENTLY from the shipped sets, which
# makes a test pass by parsing something other than the name it reads
# as -- `_assert_fixture_mirrors_shipped` below holds the line, and
# found three such words when it was written (#395): `dr` and `md` were
# absent while shipping as titles, and `la` sat in the never-given half
# while shipping as ambiguous.
_LEX = (
    Lexicon()
    .add("dr", kind="title")
    .add("mr", kind="title", after_given=True)
    .add("sir", kind="title", addresses="given")
    .add("de", "der", "la", "van", "vd", kind="particle")
    .add("ibn", kind="patronymic")
    .add("la", "van", kind="given")     # ambiguous particles
    # `씨` is a ONE-LETTER suffix word, which starts no credential run
    # (rules/S8's two-letter minimum -- any longer suffix word would,
    # an honorific included since #679), the filler a test needs where
    # a credential would now take the rest of the part
    .add("jr", kind="suffix")
    .add("씨", kind="honorific")
    # `vd` mirrors its shipped dual membership -- particle AND
    # UNAMBIGUOUS credential -- which is what puts a name on P6's
    # suffix arm below. `ma` mirrors the ambiguous class, which starts
    # no run either.
    .add("md", "vd", "ma", kind="credential")
    # and `ma` is a given name written short too (Filipino María,
    # #789), read so only period-marked at the head of the given part
    .add("ma", kind="given", same_as="maría")
    # and the surname Ma, a name reading of its own, which is what makes
    # its credential ambiguous: a given name written short marks no
    # clash (#1383)
    .add("ma", kind="family")
    # `md` is Muhammad written short as well as the credential, whose
    # reading that leaves unambiguous (#1383)
    .add("md", kind="given", same_as="muhammad")
    # `maría` is a given name written behind a particle too ('de
    # María'), which rules/O7 reads (#704)
    .add("maría", "maria", kind="given", after_particle=True)
    .add("y", kind="conjunction")
    .add("abdul", kind="bound_given", completes_any=True,
         long_names_only=True)
)


#: The non-namespaced tags a LEXICON can produce: STABLE_TAGS minus
#: the two that come from a token's SHAPE, which no lexicon controls.
#: Derived rather than listed so that a new stable tag cannot quietly
#: drop out of the comparison below -- STABLE_TAGS is itself pinned,
#: at tests/v2/test_types.py.
_VOCAB_TAGS = STABLE_TAGS - {"initial", "joined"}


def _fixture_mirrors_shipped(text: str, policy: Policy) -> str:
    """Empty unless `_LEX` classifies a word in `text` differently from
    the shipped sets. A reduced fixture is fine -- a MISCLASSIFYING one
    is not, because the test then reads one name and parses another,
    and passes for a reason its author never sees (#395; the three
    words it caught are named on `_LEX`)."""
    def vocab(lexicon: Lexicon) -> list[tuple[str, frozenset[str]]]:
        state = run(ParseState(original=text, lexicon=lexicon,
                               policy=policy))
        return [(t.text, frozenset(g for g in t.tags
                                   if g.startswith("vocab:")
                                   or g in _VOCAB_TAGS))
                for t in state.tokens]
    mine, shipped = vocab(_LEX), vocab(Lexicon.default())
    if len(mine) != len(shipped):
        return f"{text!r}: tokenizes differently under the shipped lexicon"
    return "; ".join(
        f"{word!r} is {sorted(ours) or 'plain'} here but "
        f"{theirs_word!r} {sorted(theirs) or 'plain'} in the shipped "
        f"sets" if word != theirs_word else
        f"{word!r} is {sorted(ours) or 'plain'} here but "
        f"{sorted(theirs) or 'plain'} in the shipped sets"
        for (word, ours), (theirs_word, theirs) in zip(mine, shipped)
        if (word, ours) != (theirs_word, theirs))


def _parsed(text: str, policy: Policy | None = None) -> ParseState:
    policy = policy or Policy()
    divergence = _fixture_mirrors_shipped(text, policy)
    assert not divergence, (
        f"{divergence}. Mirror the shipped classification in _LEX. A "
        f"test that needs the word classified some OTHER way builds "
        f"its own state with an explicit lexicon instead of calling "
        f"this helper, the way the vocabulary rows below do.")
    return run(ParseState(original=text, lexicon=_LEX, policy=policy))


def _by_role(state: ParseState, role: Role) -> str:
    return " ".join(t.text for t in state.tokens if t.role is role)


def test_plain_title_with_single_name_swaps_to_family() -> None:
    out = _parsed("Mr. Johnson")
    assert _by_role(out, Role.FAMILY) == "Johnson"
    assert not _by_role(out, Role.GIVEN)


def test_given_name_title_keeps_given() -> None:
    out = _parsed("Sir Bob")
    assert _by_role(out, Role.GIVEN) == "Bob"
    assert not _by_role(out, Role.FAMILY)


def test_no_swap_when_more_fields_present() -> None:
    out = _parsed("Mr. John Johnson")
    assert _by_role(out, Role.GIVEN) == "John"
    assert _by_role(out, Role.FAMILY) == "Johnson"


_ES = Policy(patronymic_rules=frozenset({PatronymicRule.EAST_SLAVIC}))
_TK = Policy(patronymic_rules=frozenset({PatronymicRule.TURKIC}))

_FF = Policy(name_order=FAMILY_FIRST)
_FFGL = Policy(name_order=FAMILY_FIRST_GIVEN_LAST)

#: Both family-first orders, since the rules claimed of a family-first
#: order are claimed of every one of them and only one was ever parsed.
#: They differ in where the given name lands behind the family, which
#: is exactly what a leading shape must not depend on; the
#: leading-particle cases below fold identically under both.
_FAMILY_FIRST = [pytest.param(_FF, id="FAMILY_FIRST"),
                 pytest.param(_FFGL, id="FAMILY_FIRST_GIVEN_LAST")]

#: What the SHIPPED 2.2.0 wheel reads as the family, per (input,
#: declared order) -- the rotation firing on the family slot whatever
#: order assign read, which under a family-first order is the FIRST
#: word. This column is the negative control: it is the reading the
#: two stand-down tests below exist to prevent, recorded as data and
#: re-measurable (`pip install nameparser==2.2.0`) rather than left in
#: a comment. The stand-down tests do not assert on it -- what they
#: assert is the expected column -- but a failure quotes it, so a
#: rotation that fires again says so in the message. The vacuity probe
#: below DOES assert on it, which is what keeps this column honest.
#: The key is (input, declared order): each input picks out its own
#: pack, `Мицкевич` being East Slavic and `oglu` Turkic, so no pack
#: identifier is needed to disambiguate a row.
_PRE_GATE_FAMILY = {
    ("Мицкевич Адам Юзеф", FAMILY_FIRST): "Адам",
    ("Мицкевич Адам Юзеф", FAMILY_FIRST_GIVEN_LAST): "Юзеф",
    ("Dr. Мицкевич Адам Юзеф", FAMILY_FIRST): "Адам",
    ("Dr. Мицкевич Адам Юзеф", FAMILY_FIRST_GIVEN_LAST): "Юзеф",
    ("oglu Ahmad Vali Ali", FAMILY_FIRST): "Ahmad",
    ("oglu Ahmad Vali Ali", FAMILY_FIRST_GIVEN_LAST): "Ali",
}


def _assert_rotation_stood_down(pack: Policy, order: Policy, text: str,
                                family: str, title: str = "") -> None:
    """The pack opted in under `order` reads `text` exactly as `order`
    alone reads it, family included."""
    out = _parsed(text, dataclasses.replace(pack,
                                            name_order=order.name_order))
    plain = _parsed(text, order)
    roles = (Role.TITLE, Role.GIVEN, Role.MIDDLE, Role.FAMILY,
             Role.SUFFIX)
    pre_gate = _PRE_GATE_FAMILY[text, order.name_order]
    assert [_by_role(out, r) for r in roles] == \
        [_by_role(plain, r) for r in roles], (
        f"the pack changed the reading; before the gate the 2.2.0 "
        f"wheel read family {pre_gate!r} here")
    assert _by_role(out, Role.FAMILY) == family
    assert _by_role(out, Role.TITLE) == title


def test_east_slavic_rotation() -> None:
    out = _parsed("Сидоров Иван Петрович", _ES)
    assert _by_role(out, Role.GIVEN) == "Иван"
    assert _by_role(out, Role.MIDDLE) == "Петрович"
    assert _by_role(out, Role.FAMILY) == "Сидоров"


def test_east_slavic_needs_one_one_one() -> None:
    # four tokens: left unchanged (v1 parity)
    out = _parsed("Anna Maria Petrova Ivanovna", _ES)
    assert _by_role(out, Role.GIVEN) == "Anna"


def test_east_slavic_skips_comma_forms() -> None:
    # v1 parity: patronymic reorder never fires on comma input --
    # the comma already established the family
    out = _parsed("Abramovich, Roman Petrovich", _ES)
    assert _by_role(out, Role.FAMILY) == "Abramovich"
    assert _by_role(out, Role.GIVEN) == "Roman"


def test_east_slavic_skips_when_middle_is_also_patronymic() -> None:
    # v1 parity: given + patronymic + patronymic-derived surname
    # (Abramovich) must not rotate
    out = _parsed("Roman Petrovich Abramovich", _ES)
    assert _by_role(out, Role.GIVEN) == "Roman"
    assert _by_role(out, Role.MIDDLE) == "Petrovich"
    assert _by_role(out, Role.FAMILY) == "Abramovich"


@pytest.mark.parametrize("text,title", [
    ("Мицкевич Адам Юзеф", ""),
    # a peeled title must not move the shape the gate is claimed of:
    # rules/O1 counts name words "titles, suffixes and nicknames
    # aside", so the rotation still reaches this input pre-gate
    # (_PRE_GATE_FAMILY records the same family as the bare form) and
    # the title has to survive the stand-down
    ("Dr. Мицкевич Адам Юзеф", "Dr."),
])
@pytest.mark.parametrize("order", _FAMILY_FIRST)
def test_east_slavic_stands_down_under_a_declared_family_first_order(
        order: Policy, text: str, title: str) -> None:
    # rules/O1's scope clause (decisions/O1, 2026-09-07, #384):
    # the rotation RESTORES the default reading a family-first listing
    # hides, so a declared family-first order supplies that reading and
    # the rotation stands down. The gate is on the order assign READ,
    # so it needs an input the rotation would otherwise fire on: under
    # a family-first order the family slot holds the FIRST word, and a
    # patronymic-DERIVED surname written first carries the ending.
    #
    # BOTH family-first orders, because the gate is claimed of the
    # order class and the two place the given name differently: the
    # rotation rewrote a different word under each (_PRE_GATE_FAMILY),
    # so one order alone would leave the other's reading unpinned.
    _assert_rotation_stood_down(_ES, order, text, "Мицкевич", title)


def test_east_slavic_off_by_default() -> None:
    out = _parsed("Сидоров Иван Петрович")
    assert _by_role(out, Role.GIVEN) == "Сидоров"


def test_turkic_rotation() -> None:
    out = _parsed("Mammadova Aygun Ali kizi", _TK)
    assert _by_role(out, Role.GIVEN) == "Aygun"
    assert _by_role(out, Role.MIDDLE) == "Ali kizi"
    assert _by_role(out, Role.FAMILY) == "Mammadova"


@pytest.mark.parametrize("order", _FAMILY_FIRST)
def test_turkic_stands_down_under_a_declared_family_first_order(
        order: Policy) -> None:
    # The other pack, gated by the same read: rules/O2 is the same
    # restoration of a hidden given-first reading, and the gate is one
    # condition covering both rotations -- so pinning only the East
    # Slavic half would leave half the gate free to come back out.
    # 'oglu' is the Turkic patronymic marker standing where a
    # family-first order puts the surname, which is what makes O2's
    # trailing-marker test see it.
    _assert_rotation_stood_down(_TK, order, "oglu Ahmad Vali Ali",
                                "oglu")


def test_the_order_gate_is_what_stands_the_rotations_down(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Reachability probe: with the gate patched back to the ungated
    condition, every stand-down input must rotate again, reading the
    family _PRE_GATE_FAMILY records from the 2.2.0 wheel. If this
    fails green-side, the stand-down rows above have gone vacuous --
    the rotation no longer reaches their inputs."""
    from nameparser._pipeline import _post_rules
    monkeypatch.setattr(
        _post_rules, "_rotations_apply",
        lambda state: state.structure is _post_rules.Structure.NO_COMMA)
    for pack, text in ((_ES, "Мицкевич Адам Юзеф"),
                       (_ES, "Dr. Мицкевич Адам Юзеф"),
                       (_TK, "oglu Ahmad Vali Ali")):
        for order in (_FF, _FFGL):
            policy = dataclasses.replace(pack,
                                         name_order=order.name_order)
            out = _parsed(text, policy)
            assert _by_role(out, Role.FAMILY) == \
                _PRE_GATE_FAMILY[text, policy.name_order], (
                f"{text!r} no longer reaches the rotation under "
                f"{policy.name_order}; the stand-down rows are vacuous")


def test_leading_never_given_particle_folds_into_family() -> None:
    # v1 handle_non_first_name_prefix: a leading particle that is never
    # a given name ('de') means the whole name is a surname
    out = _parsed("de la Vega")
    assert _by_role(out, Role.FAMILY) == "de la Vega"
    assert not _by_role(out, Role.GIVEN)


def test_leading_ambiguous_particle_stays_given() -> None:
    # 'van' is an ambiguous particle: the given reading stands (v1 parity)
    out = _parsed("van Gogh")
    assert _by_role(out, Role.GIVEN) == "van"
    assert _by_role(out, Role.FAMILY) == "Gogh"


def test_degenerate_bare_particle_stays_given() -> None:
    # v1's guard: with no middle or family, a bare 'de' keeps given='de'
    # rather than inventing a surname
    out = _parsed("de")
    assert _by_role(out, Role.GIVEN) == "de"
    assert not _by_role(out, Role.FAMILY)


# --- rule 1b under the family-first orders (#359) ---------------------
# The fold keys on POSITION, not on the GIVEN role: a never-given
# particle keeps its particle whatever name_order says.

@pytest.mark.parametrize("policy", _FAMILY_FIRST)
@pytest.mark.parametrize("text,family,given,suffix", [
    # the leading particle chains the rest of the name into the family
    ("de Mesnil", "de Mesnil", "", ""),
    ("de la Vega", "de la Vega", "", ""),
    # three pieces: the run stops at 'Mesnil' and 'Garcia' is left to
    # the order (#395). The only no-comma corpus name that reaches
    # this rule, and the one #364 was closed on twice
    ("de Mesnil Garcia", "de Mesnil", "Garcia", ""),
    # ... and the trailing suffix run is peeled before the rule looks,
    # comma or no comma (NO_COMMA and SUFFIX_COMMA both fold)
    ("de Mesnil MD", "de Mesnil", "", "MD"),
    ("De Mesnil, MD", "De Mesnil", "", "MD"),
])
def test_family_first_folds_leading_never_given_particle(
        policy: Policy, text: str, family: str, given: str,
        suffix: str) -> None:
    out = _parsed(text, policy)
    assert _by_role(out, Role.FAMILY) == family
    assert _by_role(out, Role.GIVEN) == given
    assert _by_role(out, Role.SUFFIX) == suffix


@pytest.mark.parametrize("policy", _FAMILY_FIRST)
def test_leading_piece_scan_skips_pieces_that_hold_no_name(
        policy: Policy) -> None:
    # `_leading_name_piece` walks PAST pieces carrying no name role
    # rather than reading piece 0. Without the skip the scan finds the
    # title and the name splits: family='de', given='MD'.
    #
    # An older version of this comment claimed the simpler
    # 'Mr de Mesnil' could not show the skip, its particle being
    # chained into one piece with 'Mesnil'. That was true before #367,
    # when a title displaced the particle out of the name's leading
    # position and the chain fired. It is not true now -- the pieces
    # are [Mr][de][Mesnil] and the simpler name fails the same way
    # under the same mutation. What this input adds is the narrowing
    # with a title present: the run stops after 'MD'. Not pinned here,
    # despite the scan supporting it: walking past MORE than one
    # non-name piece, which no fixture in this module produces.
    #
    # The title is deliberately UNDOTTED: a period makes any opening
    # abbreviation a title by shape (rules/H2), so a dotted one
    # would pass this test with the title vocabulary empty.
    out = _parsed("Mr de MD Mesnil", policy)
    assert _by_role(out, Role.TITLE) == "Mr"
    # 'MD' mid-name is a name word, so it is the ONE word the run
    # takes (#395); 'Mesnil' is left to the order. What the skip
    # decides is that the run is found at all -- without it the scan
    # stops on the title and the family is 'de' alone.
    assert _by_role(out, Role.FAMILY) == "de MD"
    assert _by_role(out, Role.GIVEN) == "Mesnil"
    assert not _by_role(out, Role.MIDDLE)


@pytest.mark.parametrize("policy", _FAMILY_FIRST)
@pytest.mark.parametrize("text,family,given", [
    # a title is transparent to the fold (#367 removed the title->
    # particle chain, so the pieces are [Mr.][de][Mesnil]), and with
    # one name word after the run there is nothing for the stop to
    # leave behind: wholly family under both family-first orders
    ("Mr. de Mesnil", "de Mesnil", ""),
    # a family comma has already fixed the family; the post-comma part
    # is the given name and must not be folded into it
    ("de Mesnil, Juan", "de Mesnil", "Juan"),
    # degenerate: nothing to fold, so no surname is invented, and a lone
    # word is placed by Policy.lone_name_word, given by default under
    # every order (rules/O5, #1111)
    ("de", "", "de"),
    # the leading piece is not a particle
    ("Juan de Mesnil", "Juan", "de Mesnil"),
    # a capitalized ambiguous particle is out of the rule's scope in
    # EVERY order, so a family-first order still splits at the particle
    # (#360); a lowercase one in a mixed-case name folds (#670, below)
    ("Van Gogh", "Van", "Gogh"),
])
def test_family_first_leading_particle_cases_that_do_not_fold(
        policy: Policy, text: str, family: str, given: str) -> None:
    out = _parsed(text, policy)
    assert _by_role(out, Role.FAMILY) == family
    assert _by_role(out, Role.GIVEN) == given


@pytest.mark.parametrize("policy", _FAMILY_FIRST)
@pytest.mark.parametrize("text,family,given", [
    # rules/P1's fold under a family-first order also takes an
    # ambiguous particle the writing settles: lower case in a name of
    # mixed case (#670)
    ("van den Berg Cornelia", "van den Berg", "Cornelia"),
    ("van Gogh Vincent", "van Gogh", "Vincent"),
    ("van Gogh", "van Gogh", ""),
    ("le Van Thanh", "le Van Thanh", ""),
    # capitalized, or in a name of one case, the particle keeps its
    # positional reading: the Vietnamese canaries
    ("Le Van Thanh", "Le", "Van Thanh"),
    ("Do Van Thanh", "Do", "Van Thanh"),
    ("VAN GOGH VINCENT", "VAN", None),
    # a lone word is placed by Policy.lone_name_word (rules/O5, #1111)
    ("van", "", "van"),
    # and a particle chain a title-particle lets P2 build is cut where
    # the fold cuts a lone particle's run (#828)
    ("St de Mesnil Jean", "de Mesnil", "Jean"),
    ("Freiherr von Berg Otto", "von Berg", "Otto"),
    ("St van Berg Jan", "van Berg", "Jan"),
    # the ranks #709 made title-particles, as freiherr is, reach the cut
    # too (master at e5992892 read each family 'von Berg Otto' and so on)
    ("Graf von Berg Otto", "von Berg", "Otto"),
    ("Gräfin von Dönhoff Marion", "von Dönhoff", "Marion"),
    ("Prinz von Hannover Ernst", "von Hannover", "Ernst"),
    # a chain the fold would take whole keeps its reading: H1's given
    # behind a given-name title, P5's bound given name
    ("St Sir de Mesnil", "", "de Mesnil"),
    ("St abu Bakar", "abu Bakar", ""),
    # and a chain holding a word the trailing read weighed against the
    # whole chain stands, the read and its report being the chain's
    # (#828's review): no word is stranded in the given name -- read off
    # the read's report, not the word's vocabulary
    ("St de Mesnil Jean V", "de Mesnil Jean V", ""),
    ("Freiherr von Berg Otto Junior", "von Berg Otto Junior", ""),
    ("Freiherr von Berg Otto Ing", "von Berg Otto Ing", ""),
    ("Freiherr von Bishop X.Y.Z.", "von Bishop X.Y.Z.", ""),
    # but a listed word the read took as a name word, reporting nothing,
    # is no reason to keep the chain: it is cut (the fix commit's
    # review; a vocabulary-tag test kept all four whole)
    ("St de Mesnil Junior Jean", "de Mesnil", None),
    ("Freiherr von Berg MA Hans", "von Berg", None),
    ("St de Berg MA J.", "de Berg", None),
    ("St de Mesnil Jean J. V", "de Mesnil", None),
    # and the suffix-comma shape, which reads its first part as the
    # comma-less name does
    ("St de Mesnil Jean, Jr.", "de Mesnil", None),
    ("van der Berg Jan, PhD", "van der Berg", None),
])
def test_family_first_fold_reads_the_writing_and_the_chain(
        policy: Policy, text: str, family: str, given: str | None) -> None:
    # the shipped vocabulary, the rows' words being the particles and
    # titles whose classification is the point
    out = run(ParseState(original=text, lexicon=Lexicon.default(),
                         policy=policy))
    assert _by_role(out, Role.FAMILY) == family
    if given is not None:
        assert _by_role(out, Role.GIVEN) == given


@pytest.mark.parametrize("policy", _FAMILY_FIRST)
@pytest.mark.parametrize("text,last", [
    ("St de Mesnil Jean Junior V", "V"),
    ("Freiherr von Berg Otto Junior VI", "VI"),
])
def test_a_report_behind_another_names_the_whole_chain(
        policy: Policy, text: str, last: str) -> None:
    # two words past the fold's reach the trailing read reported keep the
    # chain whole (#828), so the last one's name reading, every other word
    # read as the parse read it, joins the family -- read off the words
    # post_rules marks past the reach, which the stand-in oracle cannot
    # check here (its stand-in rereads the other report away)
    # Negative control, 2026-11-04: with post_rules' PAST_REACH_TAG write
    # removed, all four parses fail.
    out = Parser(policy=policy).parse(text)
    alt = next(a.alternative for a in out.ambiguities
               if [t.text for t in a.tokens] == [last])
    assert alt is not None and alt.role is Role.FAMILY


def test_a_lowercase_particle_the_fold_takes_is_not_reported() -> None:
    # the writing settled the fork, so no particle-or-given report
    # (#670); a capitalized one is still reported
    ff = Parser(policy=Policy(name_order=FAMILY_FIRST))
    assert not ff.parse("van Gogh Vincent").ambiguities
    assert [a.kind for a in ff.parse("Van Gogh Vincent").ambiguities] == [
        AmbiguityKind.PARTICLE_OR_GIVEN]
    # and under the default order it is still reported: the fold
    # does not fire there
    assert [a.kind for a in Parser().parse("van Gogh Vincent").ambiguities
            ] == [AmbiguityKind.PARTICLE_OR_GIVEN]


@pytest.mark.parametrize("text,title,given,middle,family,suffix", [
    ("de Mesnil", "", "", "", "de Mesnil", ""),
    ("de la Vega", "", "", "", "de la Vega", ""),
    ("de Mesnil Garcia", "", "", "", "de Mesnil Garcia", ""),
    ("Mr de MD Mesnil", "Mr", "", "", "de MD Mesnil", ""),
    ("de Mesnil MD", "", "", "", "de Mesnil", "MD"),
    ("De Mesnil, MD", "", "", "", "De Mesnil", "MD"),
    ("Mr. de Mesnil", "Mr.", "", "", "de Mesnil", ""),
    ("de Mesnil, Juan", "", "Juan", "", "de Mesnil", ""),
    ("de", "", "de", "", "", ""),
    ("Juan de Mesnil", "", "Juan", "", "de Mesnil", ""),
    ("van Gogh", "", "van", "", "Gogh", ""),
    # a family comma folds the post-comma part when IT opens with a
    # never-given particle -- long-standing behaviour, and rule 1b's
    # own doing: assign hands it the same roles in every order (the
    # comma already fixed the family), and both of 1b's sites then
    # agree, the opening piece of segment 1 and the lone given being
    # the same token. Pinned here so the re-key cannot quietly drop it
    ("Smith, de Mesnil", "", "", "", "Smith de Mesnil", ""),
    ("Smith, van Gogh", "", "van", "Gogh", "Smith", ""),
])
def test_default_order_is_unchanged_by_the_family_first_fold(
        text: str, title: str, given: str, middle: str, family: str,
        suffix: str) -> None:
    out = _parsed(text)
    assert _by_role(out, Role.TITLE) == title
    assert _by_role(out, Role.GIVEN) == given
    assert _by_role(out, Role.MIDDLE) == middle
    assert _by_role(out, Role.FAMILY) == family
    assert _by_role(out, Role.SUFFIX) == suffix


@pytest.mark.parametrize("policy", _FAMILY_FIRST)
def test_family_comma_fold_is_order_independent(policy: Policy) -> None:
    out = _parsed("Smith, de Mesnil", policy)
    assert _by_role(out, Role.FAMILY) == "Smith de Mesnil"
    assert not _by_role(out, Role.GIVEN)


@pytest.mark.parametrize("policy", _FAMILY_FIRST)
def test_lone_never_given_particle_in_given_position_is_the_given_name(
        policy: Policy) -> None:
    # The reverse of what this file asserted until #467. A particle
    # standing where the declared order puts the GIVEN name is the
    # given name: the never-given vocabulary supplies a reading where
    # position leaves the question open, and vetoes none that position
    # has already given. `Mesnil de` has two pieces under either
    # family-first order, so `de` lands in GIVEN and stays there.
    #
    # P6's no-comma site does not reach it either, and the negative
    # assertion says so: that site takes a trailing particle only out
    # of a MIDDLE, which two pieces never produce.
    out = _parsed("Mesnil de", policy)
    assert _by_role(out, Role.FAMILY) == "Mesnil"
    assert _by_role(out, Role.GIVEN) == "de"
    assert not _folded(out)


# --- P6's no-comma site (#467) ------------------------------------


def _folded(state: ParseState) -> str:
    return " ".join(t.text for t in state.tokens if FOLDED_TAG in t.tags)


@pytest.mark.parametrize("policy", _FAMILY_FIRST)
def test_trailing_particle_out_of_a_middle_joins_the_family(
        policy: Policy) -> None:
    # #467: three pieces put the trailing particle in MIDDLE under
    # FAMILY_FIRST and in GIVEN under FAMILY_FIRST_GIVEN_LAST, and the
    # slot is the whole criterion -- a middle is a further given name,
    # which a particle is not, so only that one is reinterpreted.
    out = _parsed("Mesnil Garcia de", policy)
    if policy.name_order[1] is Role.GIVEN:          # FAMILY_FIRST
        assert _by_role(out, Role.FAMILY) == "Mesnil de"
        assert _by_role(out, Role.GIVEN) == "Garcia"
        assert _folded(out) == "de"
    else:                                           # FAMILY_FIRST_GIVEN_LAST
        assert _by_role(out, Role.FAMILY) == "Mesnil"
        assert _by_role(out, Role.GIVEN) == "de"
        assert not _folded(out)


def test_the_slot_test_reads_both_traditions_without_asking_the_word() -> None:
    # The same vocabulary spells the Dutch tussenvoegsel and the
    # Vietnamese given name, and `van` is in it. A never-given test
    # here would have to lose one of these two; the declared order
    # loses neither, which is why no vocabulary test appears at that
    # site. Such a test would also have excluded every other ambiguous
    # particle -- von, di, da, del, le.
    dutch = _parsed("Beethoven Ludwig van", Policy(name_order=FAMILY_FIRST))
    assert _by_role(dutch, Role.FAMILY) == "Beethoven van"
    assert _folded(dutch) == "van"
    viet = _parsed("Nguyen Thi Van",
                   Policy(name_order=FAMILY_FIRST_GIVEN_LAST))
    assert _by_role(viet, Role.GIVEN) == "Van"
    assert not _folded(viet)


def test_the_family_the_run_joins_must_have_a_base() -> None:
    # Attaching to an all-particle family renders one particle in
    # front of another ('de van'), and R2 reads those words as
    # ordinary name words, which no rule reorders.
    #
    # FAMILY_FIRST only: under FAMILY_FIRST_GIVEN_LAST this name puts
    # `de` in GIVEN, so the run is empty for an unrelated reason and
    # the guard is never consulted. `family` is asserted as well as the
    # tag, because inverting the guard retags the run to FAMILY without
    # the tag -- which `_folded` alone cannot see.
    out = _parsed("Van Berg Jan de", Policy(name_order=FAMILY_FIRST))
    assert _by_role(out, Role.FAMILY) == "Van"
    assert _by_role(out, Role.MIDDLE) == "Jan de"
    assert not _folded(out)


def test_no_leftover_is_re_laid_out() -> None:
    # Under FAMILY_FIRST the roles run family, given, middle, middle...,
    # so dropping a trailing middle leaves every other piece where it
    # was. NOT under FAMILY_FIRST_GIVEN_LAST (family, middle..., given),
    # which is one of the two reasons the site tests the order.
    #
    # An earlier draft (#466) removed the piece and re-laid the leftover
    # out. The whole role map is asserted because that draft failed in
    # two directions: it lost a given name outright on "van Berg Jan de"
    # and promoted a post-nominal into the given slot here. A test on
    # `GIVEN != "Ma"` alone passes on an EMPTY given, which is the
    # first of those.
    #
    # The post-nominal is the ambiguous `Ma`, which stays a middle
    # name. It was `Jr.` until #602, which made a credential after the
    # name core start a run to the end of the part, taking `de` in.
    out = _parsed("Berg Jan Ma de", Policy(name_order=FAMILY_FIRST))
    assert _by_role(out, Role.GIVEN) == "Jan"
    assert _by_role(out, Role.MIDDLE) == "Ma"
    assert _by_role(out, Role.FAMILY) == "Berg de"
    assert _folded(out) == "de"


@pytest.mark.parametrize("policy", _FAMILY_FIRST)
def test_a_multi_token_run_is_taken_whole(policy: Policy) -> None:
    # `van de` and `van der` are the commonest real tussenvoegsels and
    # the shape this rule exists for, and every other fixture here runs
    # the walk for a single token -- so a walk that took only the last
    # particle passed the entire suite when review mutated it in.
    out = _parsed("Jong Anke van de", policy)
    if policy.name_order[1] is Role.GIVEN:          # FAMILY_FIRST
        assert _by_role(out, Role.FAMILY) == "Jong van de"
        assert _folded(out) == "van de"
        assert not _by_role(out, Role.MIDDLE)
    else:
        assert not _folded(out)


def test_the_run_must_end_the_name() -> None:
    # The trailing MIDDLE is not the trailing NAME word under
    # FAMILY_FIRST_GIVEN_LAST, where the given name stands behind the
    # middles. Without this test the rule hoists a particle in front of
    # a base it was written after, with a given name still following it
    # -- 366 such folds over a generated sweep, all of them shapes where
    # a conjunction stopped the particle's forward chain.
    out = _parsed("de Anke van y", Policy(name_order=FAMILY_FIRST_GIVEN_LAST))
    assert _by_role(out, Role.MIDDLE) == "van"
    assert _by_role(out, Role.FAMILY) == "de Anke"
    assert not _folded(out)


def test_the_site_reports_the_fork_it_decides() -> None:
    # decisions/P6 (#405): the attachment reports the fork it
    # decides. The state that decision fixed is the one this site
    # would otherwise recreate -- the comma writing reporting while
    # the comma-less writing decides the identical fork in silence.
    # ONE arm, since the suffix reading stands without a comma.
    ff = _parsed("Beethoven Ludwig van", Policy(name_order=FAMILY_FIRST))
    kinds = [a.kind for a in ff.ambiguities]
    assert kinds == [AmbiguityKind.PARTICLE_OR_GIVEN]
    # a never-given run overrides no live reading, so it stays silent
    quiet = _parsed("Jong Anke de", Policy(name_order=FAMILY_FIRST))
    assert not quiet.ambiguities


def test_the_default_order_is_not_reached() -> None:
    # The site reads `state.order`, which is recorded under EVERY
    # no-comma order, so the order itself must be tested -- the slot
    # does not imply it. A conjunction stops a particle's forward chain
    # and leaves it standing in a middle under the default order too:
    # measured, 52 names moved before this test was added, and the
    # differential corpus holds no instance of the shape, so the gate
    # reported none of them.
    out = _parsed("Maria Luisa y de la Cruz")
    assert _by_role(out, Role.FAMILY) == "la Cruz"
    assert not _folded(out)


def test_lone_never_given_particle_needs_no_repair_by_default() -> None:
    # the default order reaches the same rule from the other side: the
    # particle is already the family, so there is nothing to repair
    default = _parsed("Mesnil de")
    assert _by_role(default, Role.GIVEN) == "Mesnil"
    assert _by_role(default, Role.FAMILY) == "de"


# --- the whole never-given class, not just the fixture's 'de' ---------

_ALL_ORDERS = [pytest.param(Policy(), id="GIVEN_FIRST"), *_FAMILY_FIRST]


@pytest.mark.parametrize("policy", _ALL_ORDERS)
def test_no_never_given_particle_is_left_as_the_given_name(
        policy: Policy) -> None:
    """Every case above rides on the fixture lexicon's 'de'. The rule
    is claimed of the whole never-given class in every name_order, so
    sweep the live class rather than pinning another word or two of it
    -- a hardcoded handful would document those entries and catch
    nothing else in the set (AGENTS.md, "Prefer behavior tests over
    constant-content tests"). Derived from the lexicon, so an addition
    to NON_GIVEN_NAME_PARTICLES is swept the day it lands, and asserts
    nothing about which words are in the set.
    """
    lex = Lexicon.default()
    never_given = sorted(lex._sets.particles - lex._sets.particles_ambiguous)
    assert never_given, "no never-given particles to exercise"
    failures = []
    for particle in never_given:
        text = f"{particle} Mesnil"
        out = run(ParseState(original=text, lexicon=lex, policy=policy))
        given = _by_role(out, Role.GIVEN)
        family = _by_role(out, Role.FAMILY)
        if given or family != text:
            failures.append(
                f"{text!r}: given={given!r} family={family!r}")
    assert not failures, (
        f"{len(failures)} of {len(never_given)} left as a given name "
        f"or unfolded:\n" + "\n".join(failures[:15]))


def test_middle_as_family_folds_middles() -> None:
    # v1 handle_middle_name_as_last, opt-in: middles prepend to family
    out = _parsed("John Quincy Adams Smith",
                  Policy(middle_as_family=True))
    assert _by_role(out, Role.GIVEN) == "John"
    assert not _by_role(out, Role.MIDDLE)
    assert _by_role(out, Role.FAMILY) == "Quincy Adams Smith"


def test_middle_as_family_off_by_default() -> None:
    out = _parsed("John Quincy Adams Smith")
    assert _by_role(out, Role.MIDDLE) == "Quincy Adams"

@pytest.mark.parametrize("text,given,middle,family", [
    # #360's two measured misparses, now folded
    ("Mc Donald", "", "", "Mc Donald"),
    ("Ste Marie", "", "", "Ste Marie"),
    # the Spanish plural articles: 'de' leads, 'los' chains onto the
    # surname. Correct before #360 too, but by the whole-remainder sweep
    # rather than by knowing 'los' -- and the #390 fold narrowing
    # regressed it precisely because the vocabulary did not
    ("de los Santos", "", "", "de los Santos"),
    ("de las Casas", "", "", "de las Casas"),
    # 'das' mid-name chains FORWARD, which is the gain: family was
    # 'Neves' before #360, losing the particle
    ("Maria das Neves", "Maria", "", "das Neves"),
    # NEGATIVE CONTROL, and the reason C-i needs its positional
    # qualifier: 'Das' is a borne Bengali surname in TRAILING position,
    # where the leading-particle rule never reaches. Never-given 'das'
    # must leave these alone -- if this row moves, the qualifier is
    # wrong and the membership has to come back out.
    ("Anjali Das", "Anjali", "", "Das"),
    ("Bimal Das", "Bimal", "", "Das"),
])
def test_article_particles_fold_without_eating_trailing_surnames(
        text: str, given: str, middle: str, family: str) -> None:
    # The DEFAULT lexicon deliberately, not this module's reduced _LEX:
    # these rows are about which words the shipped vocabulary claims, so
    # a fixture that omits them would pass while proving nothing.
    out = run(ParseState(original=text, lexicon=Lexicon.default(),
                         policy=Policy()))
    assert _by_role(out, Role.GIVEN) == given
    assert _by_role(out, Role.MIDDLE) == middle
    assert _by_role(out, Role.FAMILY) == family


# --- #395: how far the run reaches under a family-first order -------

@pytest.mark.parametrize("policy", _FAMILY_FIRST)
@pytest.mark.parametrize("text,family,given,middle,suffix", [
    # one leftover -- where the two family-first orders still agree
    ("de la Cruz Juan", "de la Cruz", "Juan", "", ""),
    # a trailing suffix is peeled before the rule looks, so it is not
    # a leftover and cannot change where the run stops
    ("de la Cruz Juan MD", "de la Cruz", "Juan", "", "MD"),
    # ... nor can a leading title, which is not a name word either
    ("Mr de la Cruz Juan", "de la Cruz", "Juan", "", ""),
])
def test_family_first_run_stops_at_the_first_name_word(
        policy: Policy, text: str, family: str, given: str,
        middle: str, suffix: str) -> None:
    out = _parsed(text, policy)
    assert _by_role(out, Role.FAMILY) == family
    assert _by_role(out, Role.GIVEN) == given
    assert _by_role(out, Role.MIDDLE) == middle
    assert _by_role(out, Role.SUFFIX) == suffix


@pytest.mark.parametrize("policy", _FAMILY_FIRST)
@pytest.mark.parametrize("text,family,rest", [
    # the conjunction join is ONE name word (rules/P3), so the run
    # takes 'Vega y Santos' whole rather than stopping inside it
    ("de la Vega y Santos Juan", "de la Vega y Santos", "Juan"),
    # ... and the same clause applies to what is LEFT: 'Juan y Eva' is
    # one unit, so it lands in one field rather than being split
    ("de la Cruz Juan y Eva", "de la Cruz", "Juan y Eva"),
    # a bound given-name word and the word it completes are one unit
    # (rules/P5), so the fold cannot leave half of the pair behind
    ("ibn Awf abdul Rahman", "ibn Awf", "abdul Rahman"),
    # a particle in what is LEFT chains forward the same way it would
    # if the fold had never run (rules/P2). Handing its words out
    # separately would report given='van' -- a bare particle as the
    # given name, which is the reading P1 exists to forbid -- and
    # would disagree with the same tail parsed alone: 'Mesnil van
    # Berg Juan' gives given='van Berg Juan'
    ("de Mesnil van Berg Juan", "de Mesnil", "van Berg Juan"),
    # ... including a never-given particle, where the split output
    # would have been given='de'
    ("de Mesnil de Berg Juan", "de Mesnil", "de Berg Juan"),
    # ... and a two-particle chain
    ("de Mesnil van der Berg", "de Mesnil", "van der Berg"),
])
def test_the_run_counts_units_not_words(
        policy: Policy, text: str, family: str, rest: str) -> None:
    # one leftover unit, so both family-first orders put it in `given`
    out = _parsed(text, policy)
    assert _by_role(out, Role.FAMILY) == family
    assert _by_role(out, Role.GIVEN) == rest
    assert not _by_role(out, Role.MIDDLE)


def test_the_two_family_first_orders_differ_at_two_leftovers() -> None:
    # The only shape that tells them apart, and the reason
    # tests/v2/cases.py carries it: with one leftover both orders send
    # it to `given`, so nothing else in the suite distinguishes the
    # name_order argument to the leftover placement.
    ff = _parsed("de la Cruz Juan Carlos", Policy(name_order=FAMILY_FIRST))
    fgl = _parsed("de la Cruz Juan Carlos",
                  Policy(name_order=FAMILY_FIRST_GIVEN_LAST))
    assert _by_role(ff, Role.GIVEN) == "Juan"
    assert _by_role(ff, Role.MIDDLE) == "Carlos"
    assert _by_role(fgl, Role.GIVEN) == "Carlos"
    assert _by_role(fgl, Role.MIDDLE) == "Juan"
    assert _by_role(ff, Role.FAMILY) == _by_role(fgl, Role.FAMILY)


@pytest.mark.parametrize("policy", _FAMILY_FIRST)
@pytest.mark.parametrize("text,family", [
    # a capitalized AMBIGUOUS leading particle is out of the rule's
    # scope in every order: the fold never fires on it, so there is no
    # run to stop. Untouched by #395 and #670
    ("Van Gogh Jan", "Van"),
    # a family comma has already fixed the surname, so there is no
    # positional read for a declared order to narrow (state.order is
    # None on this path)
    ("Smith, de Mesnil", "Smith de Mesnil"),
])
def test_shapes_the_stop_does_not_reach(
        policy: Policy, text: str, family: str) -> None:
    # the family alone: the rows above place their remaining words by
    # order, which is not what these rows are about -- what they pin
    # is that the family is not narrowed
    out = _parsed(text, policy)
    assert _by_role(out, Role.FAMILY) == family


def test_the_fixture_guard_fires(
        monkeypatch: pytest.MonkeyPatch) -> None:
    # The guard is a correctness check on the fixture, so it needs one
    # on itself: without this, deleting its body leaves the suite green
    # -- the same inertness it exists to prevent.
    assert not _fixture_mirrors_shipped("de la Cruz Juan", Policy())
    monkeypatch.setattr(sys.modules[__name__], "_LEX",
                        _LEX.remove("de", "der", "ibn", "la", "van", "vd",
                                    kind="particle"))
    assert "'de'" in _fixture_mirrors_shipped("de la Cruz Juan",
                                              Policy())


def test_the_stop_reads_the_effective_order_not_the_policy() -> None:
    # Why ParseState.order exists. A script_orders entry overrides
    # name_order, so the two disagree -- and this is the direction that
    # matters: the policy says family-first, the SCRIPT says given-
    # first, and the read assign actually made is the given-first one.
    # Keying the stop on policy.name_order would narrow a name that was
    # never read family-first. Needs a custom lexicon (every shipped
    # particle is Latin, and Latin has no script_orders entry), so it
    # builds the state directly rather than going through _parsed.
    lex = Lexicon().add("ノ", kind="particle")
    policy = Policy(name_order=FAMILY_FIRST,
                    script_orders=((Script.KATAKANA, GIVEN_FIRST),))
    out = run(ParseState(original="ノ クルス フアン カルロス",
                         lexicon=lex, policy=policy))
    assert out.order == GIVEN_FIRST
    assert _by_role(out, Role.FAMILY) == "ノ クルス フアン カルロス"
    assert not _by_role(out, Role.GIVEN)


@pytest.mark.parametrize("policy", _FAMILY_FIRST)
def test_a_suffix_comma_still_stops_the_run(policy: Policy) -> None:
    # SUFFIX_COMMA takes a different assign branch from NO_COMMA
    # (tail = 1), while the fold still reads segment 0
    out = _parsed("de la Cruz Juan Carlos, MD", policy)
    assert _by_role(out, Role.FAMILY) == "de la Cruz"
    assert _by_role(out, Role.SUFFIX) == "MD"
    assert {_by_role(out, Role.GIVEN),
            _by_role(out, Role.MIDDLE)} == {"Juan", "Carlos"}


def test_a_maiden_name_is_not_swept_into_the_run() -> None:
    # `name_idx` is givens + middles + families, and MAIDEN is
    # deliberately not among them: a regression there moves the maiden
    # name silently into the family
    out = _parsed("de la Cruz Juan Carlos (Vega)",
                  Policy(name_order=FAMILY_FIRST,
                         maiden_delimiters=frozenset({("(", ")")})))
    assert _by_role(out, Role.FAMILY) == "de la Cruz"
    assert _by_role(out, Role.MAIDEN) == "Vega"
    assert _by_role(out, Role.GIVEN) == "Juan"


def test_middle_as_family_folds_a_middle_the_old_reach_never_left() -> None:
    # O3 now has a middle to fold, which the greedy reach never left
    # it. In TOKEN order the family is 'de la Cruz Carlos'; the field
    # renders it 'Carlos de la Cruz', the folded word prepended (R1),
    # which is why this asserts roles rather than the rendered field
    out = _parsed("de la Cruz Juan Carlos",
                  Policy(name_order=FAMILY_FIRST, middle_as_family=True))
    assert _by_role(out, Role.GIVEN) == "Juan"
    assert not _by_role(out, Role.MIDDLE)
    assert _by_role(out, Role.FAMILY) == "de la Cruz Carlos"


@pytest.mark.parametrize("policy,given,middle", [
    (Policy(name_order=FAMILY_FIRST), "van Berg", "씨 Juan"),
    (Policy(name_order=FAMILY_FIRST_GIVEN_LAST), "Juan", "van Berg 씨"),
])
def test_a_suffix_word_mid_run_ends_the_chain(
        policy: Policy, given: str, middle: str) -> None:
    # `_units` stops a particle chain at a suffix word, which is the
    # stop _group's own chain uses (`not prefix(j) and not suffix(j)`).
    # Without it the whole leftover is ONE unit and lands in one field.
    # Three leftover units here, so this is also the only place the two
    # orders are pinned apart at a count other than two. The suffix word
    # is one letter because a longer one -- a credential, or since #679
    # an honorific -- would start #602's run and take `Juan` with it
    # (rules/S8); it was `MD` until #602.
    out = _parsed("de Mesnil van Berg 씨 Juan", policy)
    assert _by_role(out, Role.FAMILY) == "de Mesnil"
    assert _by_role(out, Role.GIVEN) == given
    assert _by_role(out, Role.MIDDLE) == middle


@pytest.mark.parametrize("policy", _FAMILY_FIRST)
def test_a_bound_pair_survives_the_leading_particle_stop(
        policy: Policy) -> None:
    # The stop leaves the bound pair whole (rules/P5 via _units).
    # Asserted under a family-first order deliberately: in the DEFAULT
    # order the fold takes the whole name into the family, so the join
    # is invisible there and the assertion would pass with the join
    # broken.
    out = run(ParseState(original="de Mesnil abd Allah",
                         lexicon=Lexicon.default(), policy=policy))
    assert _by_role(out, Role.FAMILY) == "de Mesnil"
    assert _by_role(out, Role.GIVEN) == "abd Allah"


def test_a_dual_membership_word_decides_rather_than_raising() -> None:
    # P6's report has two arms, and the plan that added them (#405)
    # recorded them as disjoint by construction -- "a suffix-vocabulary
    # particle arrives suffix-roled and IS the whole run". That is true
    # of the SHIPPED vocabulary and not of the rule: `vd` and `mc` are
    # the only words in both the particle and the unambiguous suffix
    # sets, and neither is ambiguous particle vocabulary, so no shipped
    # input reaches both arms. A caller's Lexicon can put one word in
    # both, and an `assert` written on that premise DID fire here
    # before this test existed -- rules/A1 says parsing never fails
    # on any input, and an AssertionError out of a stage is exactly the
    # failure it forbids.
    #
    # So the arms are ORDERED and the suffix one wins: assign had read
    # the word as a post-nominal, so the name-word reading was never on
    # the table for the attachment to decline
    # (mechanisms.md#AMBIGUITY-AT-THE-DECISION-SITE -- report the
    # branch actually taken).
    #
    # Since 3.0's 4i-b no configuration reaches it either: the `given`
    # reading that makes a particle possibly given also gates a
    # credential beside it, so the word is an ambiguous acronym too.
    # The arms stay ordered all the same, and the sets are built here
    # by hand, so the stage's defense is still what this holds.
    lex = (_LEX.add("zz", kind="particle").add("zz", kind="given")
           .add("zz", kind="credential"))
    object.__setattr__(lex, "_sets", dataclasses.replace(
        lex._sets, suffix_acronyms_ambiguous=(
            lex._sets.suffix_acronyms_ambiguous - {"zz"})))
    out = run(ParseState(original="Berg, Jan zz", lexicon=lex,
                         policy=Policy()))
    # token order, so the attachment shows as the run joining the
    # family rather than as the family view's rendered order
    assert _by_role(out, Role.FAMILY) == "Berg zz"
    assert _by_role(out, Role.GIVEN) == "Jan"
    assert [a.kind.value for a in out.ambiguities] == ["suffix-or-name"]


def test_the_attachment_report_names_the_whole_run_it_moved() -> None:
    # Both arms' detail text and the reported token span, asserted
    # here because neither was: mutation-checked before this test
    # existed, replacing either f-string with a constant left the
    # full suite green, and so did reporting `run[:1]` instead of the
    # whole run. _types.py says PARTICLE_OR_GIVEN now has three
    # shapes and that `detail` is what tells them apart, and the two
    # older shapes DO assert their detail verbatim (test_assign.py),
    # so this one owed the same.
    #
    # A TWO-token run, so the span assertion has something to lose:
    # the report is named for `van`, the word that is ambiguous
    # vocabulary, and covers `der` with it. cases.py says "one report
    # covers the whole run" and nothing pinned it.
    #
    # The detail names the ATTACHMENT and stops there -- what P6
    # decides is that the run joins the family the comma named. It
    # deliberately does not promise how the joined words then READ,
    # which is R2's call taken later in the same stage and can go the
    # other way ("de la, Jan van" leaves an all-particle family whose
    # words every other view reads as name words).
    out = _parsed("Berg, Jan van der")
    assert _by_role(out, Role.FAMILY) == "Berg van der"
    (amb,) = out.ambiguities
    assert amb.kind is AmbiguityKind.PARTICLE_OR_GIVEN
    assert amb.detail == (
        "'van' is both a family-name particle and an ordinary given "
        "name; after a family comma 'van der' joins the family the "
        "comma named rather than standing as a name word of its own")
    assert [out.tokens[i].text for i in amb.indices] == ["van", "der"]


def test_the_suffix_arm_report_names_the_post_nominal_it_declined() -> None:
    # The other arm, verbatim for the same reason. `vd` is particle
    # AND unambiguous suffix vocabulary, so assign read the trailing
    # one as a post-nominal and the attachment overrode that reading
    # -- which is the branch the kind names (#405), and the detail
    # follows _assign.py's "written without periods" template for the
    # same fork.
    out = _parsed("Berg, Jan vd")
    assert _by_role(out, Role.FAMILY) == "Berg vd"
    (amb,) = out.ambiguities
    assert amb.kind is AmbiguityKind.SUFFIX_OR_NAME
    assert amb.detail == (
        "'vd' written without periods is both a post-nominal and a "
        "family-name particle; after a family comma it joins the "
        "family the comma named rather than standing as a "
        "post-nominal")
    assert [out.tokens[i].text for i in amb.indices] == ["vd"]


def _entry_tags(text: str, policy: Policy | None = None) -> list[tuple[str, bool]]:
    """(text, is a continuation) per SUFFIX token, after the stage.

    Read off the tokens rather than off the rendered string: the tag
    is what post_rules produces and the ", " join is _types.py's, and
    a test that read the string would pass on a stage that tagged
    nothing if the render ever stopped honoring the tag.
    """
    state = run(ParseState(original=text, lexicon=Lexicon.default(),
                           policy=policy or Policy()))
    return [(tok.text, "joined" in tok.tags)
            for i, tok in enumerate(state.tokens)
            if tok.role is Role.SUFFIX and i not in set(state.dropped)]


def test_a_space_separated_run_is_one_entry() -> None:
    """rules/R1's no-comma path, which is the whole of #436."""
    assert _entry_tags("John Smith MD PhD") == [("MD", False), ("PhD", True)]


def test_the_writers_comma_parts_two_entries() -> None:
    """The `same_part` conjunct. Drop it and 'Smith Jr., Mr. Jr.'
    renders suffix 'Jr. Jr.' -- the tag gluing a run across the
    writer's own comma, which is the inverse of the bug #429 fixed and
    the reason the bucket comparison is not optional."""
    assert _entry_tags("Smith, MD, PhD") == [("MD", False), ("PhD", False)]
    assert _entry_tags("Smith Jr., Mr. Jr.") == [("Jr.", False), ("Jr.", False)]


def test_a_run_of_three_reads_each_gap_on_its_own() -> None:
    """The pass walks CONSECUTIVE pairs, so a mixed run decides each
    gap against the post-nominal immediately before it. Measure the
    bucket against the run's FIRST suffix instead of the predecessor
    and the first assertion below reads [F, F, F]: 'FACS' loses its
    continuation because 'MD' sits in an earlier bucket than the
    'PhD' it actually follows. The mirror is the same run written the
    other way round, where that mutant agrees and only the pairwise
    reading distinguishes the two (measured 2026-09-06)."""
    assert _entry_tags("John Doe, MD, PhD FACS") == [
        ("MD", False), ("PhD", False), ("FACS", True)]
    assert _entry_tags("John Doe, MD PhD, FACS") == [
        ("MD", False), ("PhD", True), ("FACS", False)]


def test_an_interleaved_title_does_not_part_the_run() -> None:
    """A title renders into another field, so it is transparent to the
    entry: 'Smith, MD Dr. PhD' is one run, as it was when group kept
    the entry open across a piece that was not in it."""
    assert _entry_tags("Smith, MD Dr. PhD") == [("MD", False), ("PhD", True)]


def test_an_interleaved_nickname_does_not_part_the_run() -> None:
    """TITLE is not the only transparent role: a nickname renders into
    `nickname`, so it is no more in the run than a title is. Narrow
    _RENDERS_ELSEWHERE back to {TITLE} and this renders 'MD, PhD'."""
    assert _entry_tags('Smith, MD "Doc" PhD') == [("MD", False), ("PhD", True)]


def test_an_interleaved_nickname_does_not_part_a_no_comma_run() -> None:
    """The same transparency on the no-comma path #436 is about: with
    a name before it there is no family comma, and the run still has
    to survive the nickname. Narrow _RENDERS_ELSEWHERE back to
    {TITLE} and this renders 'MD, PhD'."""
    assert _entry_tags('John Smith MD "Doc" PhD') == [
        ("MD", False), ("PhD", True)]


def test_a_bracketed_maiden_clause_does_not_part_the_run() -> None:
    """MAIDEN renders into `maiden`, so the KEPT word of a maiden
    clause is transparent too. Narrow _RENDERS_ELSEWHERE back to
    {TITLE} and this renders 'MD, PhD'."""
    assert _entry_tags("Smith, MD (nee Jones) PhD") == [
        ("MD", False), ("PhD", True)]


def test_a_bare_marker_maiden_clause_does_not_part_the_run() -> None:
    """The dropped arm's other half: written without brackets the
    marker word itself is DROPPED, with no role for the transparency
    test to read. It is not a delimiter core, so it does not part the
    run either -- make the dropped arm part on any dropped index and
    this renders 'MD, PhD'. The bracketed twin above drops its marker
    too, so that mutant fails both; what separates the two tests is
    the role test, which sees 'Jones' in both and 'nee' in neither
    (measured 2026-09-06).

    Since #601 a bare marker counts only behind a name word, so the
    clause stands between two post-nominals only inside #602's
    credential run: 'Esq.' starts it and takes 'Smith' in, the marker
    standing after that name word. The fixture was 'Smith, MD nee Jones
    PhD' until then, a marker in the given part after a family comma,
    which is an ordinary word now, and 'Jr.' started the run until a
    generation word before a name word stopped starting it (S8)."""
    assert _entry_tags("Jane Doe Esq. Smith nee Jones PhD") == [
        ("Esq.", False), ("Smith", True), ("PhD", True)]


def test_a_marker_the_policy_names_as_a_delimiter_parts_the_run() -> None:
    """Where the two sites' gates differ, and the one case that
    reaches it. group drops a core only on a `tail` segment, cutting
    the segment there (#549); this pass reads `delimiter_cores` whole
    and asks by TEXT, so a dropped token the policy names as a delimiter parts the
    run whatever dropped it. A maiden marker the policy ALSO lists is
    the reachable case, and it parts by the policy's own declaration
    (measured 2026-09-06)."""
    nee = Policy(extra_suffix_delimiters=frozenset({" nee "}))
    # the fixture puts the clause inside #602's credential run, the one
    # place a bare clause stands between two post-nominals since #601
    # (the bare test above says why); it was 'John Doe, MD nee Jones
    # PhD' until then
    assert _entry_tags("Jane Doe Esq. Smith nee Jones PhD", nee) == [
        ("Esq.", False), ("Smith", True), ("PhD", False)]
    assert _entry_tags("Jane Doe Esq. Smith nee Jones PhD") == [
        ("Esq.", False), ("Smith", True), ("PhD", True)]


def test_a_dropped_core_parts_two_entries() -> None:
    """The `parted` conjunct, dropped-core half (#206). Drop it and
    'John Doe, MD | PhD | FACS' renders 'MD PhD FACS' under this
    policy. Moved here from test_group.py's
    test_extra_suffix_delimiter_splits_tail_entries with #436: the
    core is dropped in group and the entry it separates is decided
    here."""
    dash = Policy(extra_suffix_delimiters=frozenset({" | "}))
    assert _entry_tags("John Doe, MD | PhD | FACS", dash) == [
        ("MD", False), ("PhD", False), ("FACS", False)]


def test_a_surviving_name_word_parts_two_entries() -> None:
    """The `parted` conjunct, kept-core half -- the one a dropped-core
    test alone cannot reach: a name word standing between two
    post-nominals parts their entries. `abd` is suffix vocabulary that
    starts no credential run (it is bound given-name vocabulary too,
    rules/S8), so `de Jones` behind it survives as a name word before
    the credential. Drop the conjunct and this renders 'abd PhD'. The
    particle keeps `abd` from completing with the word after it
    (rules/P12, #1464), which 'abd Jones' does.

    The fixture was 'Smith, MD - PhD - FACS' until #602, whose dashes
    stood as name words between the post-nominals; a credential now
    starts a run to the end of the part, taking them in."""
    for policy in (Policy(),
                   Policy(extra_suffix_delimiters=frozenset({" | "}))):
        assert _entry_tags("Smith, Jane abd de Jones PhD", policy) == [
            ("abd", False), ("PhD", False)]


def test_the_pass_runs_after_roles_are_settled() -> None:
    """Why the pass keys on Role.SUFFIX and runs after assign: the
    same span rule asked role-blind would make 'John A B Smith' one
    middle_list element. Asserted as the middle staying two tokens,
    neither of them a continuation."""
    state = run(ParseState(original="John A B Smith",
                           lexicon=Lexicon.default(), policy=Policy()))
    middles = [tok for tok in state.tokens if tok.role is Role.MIDDLE]
    assert [tok.text for tok in middles] == ["A", "B"]
    assert not any("joined" in tok.tags for tok in middles)


# -- suffix_entries as a function of its own (#511) -------------------
#
# Parser.revise forces the named role on a sub-parse's tokens and then
# runs THIS pass over the forced state, so the pass is exercised here
# on states whose roles were set by hand rather than by assign.


def _forced(text: str, role: Role,
            policy: Policy | None = None) -> ParseState:
    """A full parse of `text` with every non-dropped token re-roled to
    `role`, which is what revise() hands the pass. The forcing keeps
    the sub-parse's tags, as revise() keeps them. Dropped tokens keep
    their role, as revise() leaves them."""
    state = run(ParseState(original=text, lexicon=Lexicon.default(),
                           policy=policy or Policy()))
    dropped = set(state.dropped)
    return dataclasses.replace(state, tokens=tuple(
        tok if i in dropped
        else dataclasses.replace(tok, role=role)
        for i, tok in enumerate(state.tokens)))


def _forced_entry_tags(text: str, role: Role,
                       policy: Policy | None = None) -> list[tuple[str, bool]]:
    state = suffix_entries(_forced(text, role, policy))
    return [(tok.text, "joined" in tok.tags)
            for i, tok in enumerate(state.tokens)
            if tok.role is role and i not in set(state.dropped)]


def test_suffix_entries_joins_a_forced_role_run() -> None:
    """A bare 'MD PhD' parses as a title and a family name, so the
    pass inside that parse marks nothing; over the FORCED state it
    reads two suffix tokens in one comma bucket and joins them."""
    assert _forced_entry_tags("MD PhD", Role.SUFFIX) == [
        ("MD", False), ("PhD", True)]


def test_suffix_entries_reads_the_values_own_comma() -> None:
    """The pass reads the comma offsets of the STATE it is handed --
    for revise() that is the value's own string, not the outer name's
    -- so a comma in the value parts the entries."""
    assert _forced_entry_tags("MD, PhD", Role.SUFFIX) == [
        ("MD", False), ("PhD", False)]


def test_suffix_entries_heals_a_spaced_credential_by_the_comma_rule() -> None:
    """The Ph. D. MERGE is a head-position rule (#371) and does not
    fire in a bare value; the ENTRY pass joins the pair anyway, for the
    reason it joins MD and PhD -- same bucket, nothing between."""
    assert _forced_entry_tags("Ph. D.", Role.SUFFIX) == [
        ("Ph.", False), ("D.", True)]


def test_suffix_entries_keys_on_the_suffix_role() -> None:
    """A forced MIDDLE value has no suffix token, so the pass writes
    nothing there: revise(middle='A B') stays two middle tokens,
    neither a continuation."""
    assert _forced_entry_tags("A B", Role.MIDDLE) == [
        ("A", False), ("B", False)]


def test_p6_declines_a_credential_lean_class_member() -> None:
    """P6 keys on VOCABULARY, not role, so assign's suffix role would
    otherwise be silently overridden -- verified by running the
    change's assign half alone, which left 'Doe, John DO' family
    'DO Doe'. Its capitals settle the credential (rules/S6, #785), which
    silences the report and must not touch the particle reading P6
    asks about: a retag did, giving family 'DO Doe' again."""
    name = parse("Doe, John DO")
    assert name.suffix == "DO"
    assert name.family == "Doe"
    assert name.ambiguities == ()
    # the Title-case twin, which no writing settles: P6 attaches it
    assert parse("Doe, John Do").family == "Do Doe"


def test_p6_still_claims_an_unambiguous_suffix_particle() -> None:
    """The condition is narrowed to AMBIGUOUS_ACRONYM_TAG, which is
    what keeps 'vd' and 'mc' -- unambiguous suffix vocabulary, also
    particles, also suffix-roled -- inside the run."""
    for text, family in (("Berg, Jan vd", "vd Berg"),
                         ("Berg, Jan mc", "mc Berg")):
        name = parse(text)
        assert name.family == family, text
        assert name.suffix == "", text


def test_p6_keeps_every_non_capital_spelling_of_the_particle_member(
) -> None:
    """Capitals decide; the particle rule keeps the rest, and each
    reports P6's own kind ONCE (decisions/S5, 2026-09-18)."""
    for text, family in (("Doe, John do", "do Doe"),
                         ("Doe, John Do", "Do Doe"),
                         ("DOE, JOHN DO", "DO DOE"),
                         ("doe, john do", "do doe")):
        name = parse(text)
        assert name.family == family, text
        assert [a.kind.value for a in name.ambiguities] == \
            ["particle-or-given"], text


def test_a_lone_connective_is_marked_as_joining_nothing() -> None:
    # rules/R3's mark (#461), decided where the parts are settled.
    r = parse("Juan de y")
    y = [t for t in r.tokens if t.text == "y"][0]
    assert UNJOINED_CONJUNCTION_TAG in y.tags
    assert UNJOINED_TAG not in y.tags


def test_a_joining_connective_carries_no_mark() -> None:
    # the recorded negative control: name words beside it, so it is
    # doing a connective's work and the mark is not written.
    r = parse("John and Jane Smith")
    conj = [t for t in r.tokens if t.text == "and"][0]
    assert UNJOINED_CONJUNCTION_TAG not in conj.tags
    # and the two-word part, where the criterion is the PART and not
    # a count
    r2 = parse("Jon Dough and")
    conj2 = [t for t in r2.tokens if t.text == "and"][0]
    assert UNJOINED_CONJUNCTION_TAG not in conj2.tags


def test_an_all_particle_part_keeps_r2s_mark_and_gains_no_other(
) -> None:
    # the `elif`'s precedence, and the reason it is an `elif`: where
    # the part is all particles R2's mark already readmits every word,
    # a word that is BOTH particle and connective included. Swapping
    # the branches moves the caller's own rows.
    p = Parser(lexicon=Lexicon.default().add("y", kind="particle"))
    r = p.parse("Juan de y")
    y = [t for t in r.tokens if t.text == "y"][0]
    assert UNJOINED_TAG in y.tags
    assert UNJOINED_CONJUNCTION_TAG not in y.tags
    assert r.initials() == "J. d. y."


def test_a_word_that_is_both_particle_and_connective_is_marked_too(
) -> None:
    # The walk sorts the part's words into three buckets and a word of
    # BOTH vocabularies belongs in the connective one, which is what
    # the second arm of the sort does. The shape that needs it: a part
    # that is not all-particle -- so R2's mark does not fire -- holding
    # a plain connective, a working particle, and a word that is both.
    # Without the arm the both-vocabulary word takes neither mark,
    # drops as an ordinary family particle, and the part's own base
    # disagrees with the view over it.
    p = Parser(lexicon=Lexicon.default().add("y", kind="particle"))
    r = p.parse("Juan de y and")
    assert r.family == "de y and"
    assert r.initials() == "J. y. a."
    tags = {t.text: t.tags for t in r.tokens if t.role is Role.FAMILY}
    assert UNJOINED_CONJUNCTION_TAG in tags["y"]
    assert UNJOINED_CONJUNCTION_TAG in tags["and"]
    # the working particle beside them takes no mark and does not
    # initial, which is what makes the criterion "nothing to join"
    # rather than "nothing else here"
    assert UNJOINED_CONJUNCTION_TAG not in tags["de"]
    assert UNJOINED_TAG not in tags["de"]


@pytest.mark.parametrize("pack, word, text, middle, family", [
    (locales.RU, "petrovich", "Sidorov Ivan Petrovich", "",
     "Petrovich Sidorov"),
    (locales.TR_AZ, "oglu", "Mammadov Ali Huseyn oglu", "Huseyn",
     "oglu Mammadov"),
])
def test_o1_and_o2_read_the_lists_after_their_own_rotation(
        pack: Locale, word: str, text: str, middle: str, family: str) -> None:
    # rules/O1's and O2's rotations put the name's last word in a middle
    # under the default order; where a caller's lexicon makes that word a
    # particle, P6 attaches it, reading the lists the rotation left. Each
    # rotation recomputes them (#359's bug shape; decisions/parse-cost,
    # #1089). Recorded negative control (2026-11-05): with both
    # recomputes dropped, the rows read middle 'Petrovich', family
    # 'Sidorov' and middle 'Huseyn oglu', family 'Mammadov'; the readings
    # below are 21a4fe15's, the tree before the recompute moved.
    base = parser_for(pack)
    parser = Parser(lexicon=base.lexicon.add(word, kind="particle"),
                    policy=base.policy)
    name = parser.parse(text)
    assert (name.middle, name.family) == (middle, family)


def test_two_family_names_declines_a_family_first_name_whose_family_is_not_first() -> None:
    # rules/O6's family-first arm takes the unit after a family standing
    # FIRST; no shipped rule leaves a family-first name otherwise
    # (searched over a 19-word grid to four words under both
    # family-first orders, #754), so the guard is pinned on a state built
    # by hand: the family moved to the end, where taking "the unit
    # after it" would take the first word of the name.
    from nameparser._pipeline._post_rules import _take_second_family_name
    from nameparser._pipeline._state import copy_with
    policy = Policy(name_order=FAMILY_FIRST, two_family_names=True)
    state = run(ParseState(original="García Ana María", lexicon=_LEX,
                           policy=Policy(name_order=FAMILY_FIRST)))
    roles = (Role.GIVEN, Role.MIDDLE, Role.FAMILY)
    tokens = [copy_with(t, role=r) for t, r in zip(state.tokens, roles)]
    moved = copy_with(state, policy=policy, tokens=tuple(tokens))
    _take_second_family_name(moved, tokens, capitals=False)
    assert [t.role for t in tokens] == list(roles)


#: rules/O6's hyphen class, written out: a member dropped from the
#: regex fails its row below, and one added there fails the roster
#: test until it is listed here (#878 review).
_O6_HYPHENS = ("-", "\u2010", "\u2011", "\u2012", "\u2013", "\u2212",
               "\ufe63", "\uff0d")


def test_two_family_names_hyphen_class_is_the_listed_one() -> None:
    assert set(_post_rules._HYPHENS.pattern[1:-1]) == set(_O6_HYPHENS)


@pytest.mark.parametrize("hyphen", _O6_HYPHENS,
                         ids=lambda h: f"U+{ord(h):04X}")
def test_two_family_names_counts_every_listed_hyphen_as_two_words(
        hyphen: str) -> None:
    # O6's hyphen clause, for each member of the class
    out = _parsed(f"Ana María García{hyphen}López",
                  Policy(two_family_names=True))
    assert _by_role(out, Role.MIDDLE) == "María"
    assert _by_role(out, Role.FAMILY) == f"García{hyphen}López"


#: rules/O6's given-name veto (#959) reads Lexicon.given_names, which
#: the default leaves empty; these rows carry the list a pack ships.
_ES_GIVEN = Lexicon.default() | Lexicon(given_names=GIVEN_NAMES)


def _roles(text: str, policy: Policy, lexicon: Lexicon) -> tuple[str, ...]:
    name = Parser(policy=policy, lexicon=lexicon).parse(text)
    return name.given, name.middle, name.family


#: Each row's reading with the switch alone and with the list beside
#: it: the second column is the veto's negative control, recorded so a
#: row the veto never reaches cannot pass as one it decides (AGENTS.md,
#: "Guard tests"). Rows whose two columns agree are the shapes the veto
#: must leave alone: a family comma, an empty head, a word the list does
#: not hold, and a taken unit that already counts as two words.
_VETO_EFFECT = [
    ("José Luis Pérez", GIVEN_FIRST,
     ("José", "", "Luis Pérez"), ("José", "Luis", "Pérez")),
    ("Jose Luis Perez", GIVEN_FIRST,
     ("Jose", "", "Luis Perez"), ("Jose", "Luis", "Perez")),
    ("JOSÉ LUIS PÉREZ", GIVEN_FIRST,
     ("JOSÉ", "", "LUIS PÉREZ"), ("JOSÉ", "LUIS", "PÉREZ")),
    ("José Lúis Pérez", GIVEN_FIRST,
     ("José", "", "Lúis Pérez"), ("José", "Lúis", "Pérez")),
    # NFD: the accent a combining mark, dropped by the key as the
    # composed one is
    ("José Luís Pérez", GIVEN_FIRST,
     ("José", "", "Luís Pérez"),
     ("José", "Luís", "Pérez")),
    ("Dr. José Luis Pérez Jr.", GIVEN_FIRST,
     ("José", "", "Luis Pérez"), ("José", "Luis", "Pérez")),
    ("José (Pepe) Luis Pérez", GIVEN_FIRST,
     ("José", "", "Luis Pérez"), ("José", "Luis", "Pérez")),
    ("José Luis Pérez, PhD", GIVEN_FIRST,
     ("José", "", "Luis Pérez"), ("José", "Luis", "Pérez")),
    ("José Luis de la Vega", GIVEN_FIRST,
     ("José", "", "Luis de la Vega"), ("José", "Luis", "de la Vega")),
    ("Pérez José Luis", FAMILY_FIRST,
     ("Luis", "", "Pérez José"), ("José", "Luis", "Pérez")),
    ("Pérez Luis José", FAMILY_FIRST_GIVEN_LAST,
     ("José", "", "Pérez Luis"), ("José", "Luis", "Pérez")),
    ("Pérez, José Luis", GIVEN_FIRST,
     ("José", "Luis", "Pérez"), ("José", "Luis", "Pérez")),
    ("Luis, José Pérez", GIVEN_FIRST,
     ("José", "Pérez", "Luis"), ("José", "Pérez", "Luis")),
    (", José Luis Pérez", GIVEN_FIRST,
     ("José", "Luis Pérez", ""), ("José", "Luis Pérez", "")),
    ("Ana Martín López", GIVEN_FIRST,
     ("Ana", "", "Martín López"), ("Ana", "", "Martín López")),
    # a hyphenated word taken counts as one, and the veto reads each
    # of its parts (#959): every part listed, it stays
    ("Ana María-Luis López", GIVEN_FIRST,
     ("Ana", "", "María-Luis López"), ("Ana", "María-Luis", "López")),
    ("Ana María-Torres López", GIVEN_FIRST,
     ("Ana", "", "María-Torres López"), ("Ana", "", "María-Torres López")),
    ("José Luis Pérez-García", GIVEN_FIRST,
     ("José", "Luis", "Pérez-García"), ("José", "Luis", "Pérez-García")),
    # a listed word behind a particle is a surname unit, taken as
    # before (the #959 review: the first draft left `de Miguel`)
    ("Ana de Miguel de la Vega", GIVEN_FIRST,
     ("Ana", "", "de Miguel de la Vega"), ("Ana", "", "de Miguel de la Vega")),
]


@pytest.mark.parametrize("text,order,switch_alone,with_list", _VETO_EFFECT,
                         ids=[row[0] for row in _VETO_EFFECT])
def test_two_family_names_leaves_a_listed_given_name(
        text: str, order: tuple[Role, Role, Role],
        switch_alone: tuple[str, ...], with_list: tuple[str, ...]) -> None:
    policy = Policy(name_order=order, two_family_names=True)
    assert _roles(text, policy, Lexicon.default()) == switch_alone
    assert _roles(text, policy, _ES_GIVEN) == with_list


def test_the_veto_counts_its_rows() -> None:
    # The table is the veto's negative control only while some row moves
    # under it and some does not, in both families of order.
    moved = [r for r in _VETO_EFFECT if r[2] != r[3]]
    assert {r[1] for r in moved} == {GIVEN_FIRST, FAMILY_FIRST,
                                     FAMILY_FIRST_GIVEN_LAST}
    assert len(moved) == 12 and len(_VETO_EFFECT) - len(moved) == 7


def test_the_veto_leaves_the_word_to_two_given_names() -> None:
    # rules/O7's precedence: O6 reads first, and a listed word it leaves
    # is the middle O7 then takes
    both = Policy(two_family_names=True, two_given_names=True)
    assert _roles("José Luis Pérez", both, Lexicon.default()) == (
        "José", "", "Luis Pérez")
    assert _roles("José Luis Pérez", both, _ES_GIVEN) == (
        "José Luis", "", "Pérez")
    # ... where it stands beside the given name: a given part of two
    # units gives O7 the first, and the listed word stays a middle
    assert _roles("Ana María Luis Pérez", both, _ES_GIVEN) == (
        "Ana María", "Luis", "Pérez")


def test_a_caller_entry_matches_as_written_and_by_its_key() -> None:
    # An entry with its accent matches the word written with it; one
    # without matches every spelling, the key dropping the accent.
    o6 = Policy(two_family_names=True)
    accented = Lexicon.default() | Lexicon(given_names={"Lúis"})
    assert _roles("José Lúis Pérez", o6, accented)[2] == "Pérez"
    assert _roles("José Luis Pérez", o6, accented)[2] == "Luis Pérez"
    bare = Lexicon.default() | Lexicon(given_names={"luis"})
    for written in ("Luis", "Lúis", "LUIS", "Luís"):
        assert _roles(f"José {written} Pérez", o6, bare)[2] == "Pérez", written


@pytest.mark.parametrize("policy", [
    pytest.param(Policy(), id="default"),
    pytest.param(Policy(two_given_names=True), id="two_given_names"),
    pytest.param(Policy(name_order=FAMILY_FIRST), id="family-first"),
])
def test_the_list_reads_nothing_without_two_family_names(
        policy: Policy) -> None:
    # Only O6 reads the field, so a lexicon carrying it parses every
    # rule example as one without it wherever O6 is off.
    corpus = Path(__file__).parents[3] / "tools" / "differential" / (
        "corpus_rules.jsonl")
    texts = [json.loads(line) for line in
             corpus.read_text(encoding="utf-8").split("\n") if line]
    plain = Parser(policy=policy)
    listed = Parser(policy=policy, lexicon=_ES_GIVEN)
    assert texts
    assert [t for t in texts
            if plain.parse(t).as_dict() != listed.parse(t).as_dict()] == []


#: rules/P10, O6 and O7 read two properties of a name reading (#704): a
#: given name written behind a particle (`after_particle`, `carmen` in
#: "María del Carmen") and a name a community gives every member
#: (`shared`, Sikh `kaur`). Each row's reading with the shipped readings
#: and with them removed, the recorded negative control (AGENTS.md,
#: "Guard tests"): rows whose two columns agree are the shapes the
#: properties must leave alone -- nothing left for the family, a family
#: comma (whose part O7 already reads whole), a word nobody listed, a
#: given name of two words, a middle between, and under the default
#: policy every shape but P10's own.
_POLICIES_704 = {
    "O7": Policy(two_given_names=True),
    "O6": Policy(two_family_names=True),
    "both": Policy(two_family_names=True, two_given_names=True),
    "family-first+O7": Policy(name_order=FAMILY_FIRST, two_given_names=True),
    "default": Policy(),
    "family-first+O6": Policy(name_order=FAMILY_FIRST, two_family_names=True),
    "family-first-given-last+O7": Policy(name_order=FAMILY_FIRST_GIVEN_LAST,
                                         two_given_names=True),
    "family-first+both": Policy(name_order=FAMILY_FIRST, two_given_names=True,
                                two_family_names=True),
    "turkic+O7": Policy(two_given_names=True,
                        patronymic_rules=frozenset({PatronymicRule.TURKIC})),
}
_BARE_704 = (Lexicon.default().remove("carmen", "mar", "ángeles", kind="given")
             .remove("kaur", "singh", kind="family"))
_EFFECT_704 = [
    ("María del Carmen García", "O7", ("María del Carmen", "", "García"), ("María", "", "del Carmen García")),
    ("María de los Ángeles López Pérez", "O7", ("María de los Ángeles", "", "López Pérez"), ("María", "", "de los Ángeles López Pérez")),
    ("Dr. María del Mar García Jr.", "O7", ("María del Mar", "", "García"), ("María", "", "del Mar García")),
    ("María del Carmen", "O7", ("María", "", "del Carmen"), ("María", "", "del Carmen")),
    ("García, María del Carmen", "O7", ("María del Carmen", "", "García"), ("María del Carmen", "", "García")),
    ("Maria da Silva Santos", "O7", ("Maria", "", "da Silva Santos"), ("Maria", "", "da Silva Santos")),
    ("María-José del Carmen García", "O7", ("María-José", "", "del Carmen García"), ("María-José", "", "del Carmen García")),
    ("Ana María del Carmen García", "O7", ("Ana María", "", "del Carmen García"), ("Ana María", "", "del Carmen García")),
    ("García María del Carmen", "family-first+O7", ("María del Carmen", "", "García"), ("María del Carmen", "", "García")),
    ("María del Carmen de la Vega", "O6", ("María", "del Carmen", "de la Vega"), ("María", "", "del Carmen de la Vega")),
    ("María del Carmen de la Vega", "both", ("María del Carmen", "", "de la Vega"), ("María", "", "del Carmen de la Vega")),
    ("María del Carmen García López", "both", ("María del Carmen", "", "García López"), ("María", "", "del Carmen García López")),
    ("María del Carmen García", "default", ("María", "del Carmen", "García"), ("María", "", "del Carmen García")),
    ("Domingo Santa María González", "default", ("Domingo", "", "Santa María González"), ("Domingo", "", "Santa María González")),
    ("Harpreet Kaur Dhillon", "O7", ("Harpreet", "Kaur", "Dhillon"), ("Harpreet Kaur", "", "Dhillon")),
    ("Harpreet Kaur Dhillon", "O6", ("Harpreet", "Kaur", "Dhillon"), ("Harpreet", "", "Kaur Dhillon")),
    ("Harpreet Simran Kaur", "O6", ("Harpreet", "Simran", "Kaur"), ("Harpreet", "", "Simran Kaur")),
    ("Dhillon, Harpreet Kaur", "O7", ("Harpreet", "Kaur", "Dhillon"), ("Harpreet Kaur", "", "Dhillon")),
    ("Harpreet Kaur", "both", ("Harpreet", "", "Kaur"), ("Harpreet", "", "Kaur")),
    ("Harpreet Kaur Dhillon", "default", ("Harpreet", "Kaur", "Dhillon"), ("Harpreet", "Kaur", "Dhillon")),
    # the #1057 review's rows: O6 declines only the shape O7 takes, not a
    # family-first unit after the family or a phrase behind a middle; O7
    # leaves no lone connective as the family, nor the father's name
    # before a Turkic marker
    ("García del Carmen María", "family-first+O6", ("María", "", "García del Carmen"), ("María", "", "García del Carmen")),
    ("Juan Antonio del Carmen de la Vega", "O6", ("Juan", "Antonio", "del Carmen de la Vega"), ("Juan", "Antonio", "del Carmen de la Vega")),
    ("María del Carmen y", "O7", ("María", "", "del Carmen y"), ("María", "", "del Carmen y")),
    ("Ali del Carmen oglu", "turkic+O7", ("Ali", "", "del Carmen oglu"), ("Ali", "", "del Carmen oglu")),
    # ... and a given name of two words, which O7 would not complete,
    # leaves O6 the phrase (the second #1057 review)
    ("María-José del Carmen de la Vega", "O6", ("María-José", "", "del Carmen de la Vega"), ("María-José", "", "del Carmen de la Vega")),
    ("abdul Rahman del Carmen de la Vega", "O6", ("abdul Rahman", "", "del Carmen de la Vega"), ("abdul Rahman", "", "del Carmen de la Vega")),
    # the #1057 test review's rows: a shared word as the given name (the
    # family-first-given-last given name is the last word), a family
    # written before the given name, the given name's own guards on the
    # phrase path, and a bound pair whose bound word is also a particle,
    # which O6's count passes over ('Abu Bakr', where 'abdul' is none)
    ("Dhillon Harpreet Kaur", "family-first-given-last+O7", ("Kaur", "Harpreet", "Dhillon"), ("Harpreet Kaur", "", "Dhillon")),
    ("Kaur Harpreet Dhillon", "O7", ("Kaur", "Harpreet", "Dhillon"), ("Kaur Harpreet", "", "Dhillon")),
    ("de los Ángeles López María", "family-first+both", ("María", "", "de los Ángeles López"), ("María", "", "de los Ángeles López")),
    ("3 del Carmen García", "O7", ("3", "", "del Carmen García"), ("3", "", "del Carmen García")),
    ("María del Carmen 3", "O7", ("María", "", "del Carmen 3"), ("María", "", "del Carmen 3")),
    ("bin del Carmen García", "O7", ("bin", "", "del Carmen García"), ("bin", "", "del Carmen García")),
    ("Kaur del Carmen García", "O7", ("Kaur", "", "del Carmen García"), ("Kaur", "", "del Carmen García")),
    ("Abu Bakr del Carmen García", "O7", ("Abu Bakr", "", "del Carmen García"), ("Abu Bakr", "", "del Carmen García")),
    ("Abu Bakr del Carmen de la Vega", "O6", ("Abu Bakr", "", "del Carmen de la Vega"), ("Abu Bakr", "", "del Carmen de la Vega")),
    ("Abu Bakr Carlos García", "O7", ("Abu Bakr", "Carlos", "García"), ("Abu Bakr", "Carlos", "García")),
    # the #1058 test review's rows: O6 takes a family a saint particle
    # opens, and P10's guards hold under the default policy it runs on,
    # a patronymic and a mark as the given name; the family comma row
    # pins the reading, the order test refusing it before the comma's
    ("Domingo Santa María de la Vega", "O6", ("Domingo", "", "Santa María de la Vega"), ("Domingo", "", "Santa María de la Vega")),
    ("del Carmen García, María", "default", ("María", "", "del Carmen García"), ("María", "", "del Carmen García")),
    ("bin del Carmen García", "default", ("bin", "", "del Carmen García"), ("bin", "", "del Carmen García")),
    ("3 del Carmen García", "default", ("3", "", "del Carmen García"), ("3", "", "del Carmen García")),
]


@pytest.mark.parametrize("text,policy,shipped,bare", _EFFECT_704,
                         ids=[f"{r[1]}:{r[0]}" for r in _EFFECT_704])
def test_p10_and_the_two_name_switches_read_particle_given_and_shared_names(
        text: str, policy: str, shipped: tuple[str, ...],
        bare: tuple[str, ...]) -> None:
    assert _roles(text, _POLICIES_704[policy], Lexicon.default()) == shipped
    assert _roles(text, _POLICIES_704[policy], _BARE_704) == bare


def test_the_704_table_counts_its_rows() -> None:
    # the table is the properties' negative control only while some rows
    # move without them and some do not
    moved = [r for r in _EFFECT_704 if r[2] != r[3]]
    assert len(moved) == 13 and len(_EFFECT_704) - len(moved) == 27


def test_a_callers_reading_reaches_the_switches() -> None:
    # a caller's add() states the property as a file does (3.0's 4i-b)
    o7 = Policy(two_given_names=True)
    mine = (Lexicon.default().add("zorba", kind="given", after_particle=True)
            .add("zeta", kind="family", shared=True))
    assert _roles("Ana del Zorba García", o7, mine) == (
        "Ana del Zorba", "", "García")
    assert _roles("Ana del Zorba García", o7, Lexicon.default()) == (
        "Ana", "", "del Zorba García")
    assert _roles("Ana Zeta García", o7, mine) == ("Ana", "Zeta", "García")
    assert _roles("Ana Zeta García", o7, Lexicon.default()) == (
        "Ana Zeta", "", "García")
    # shared on a given reading too, a name reading of either kind
    given_shared = Lexicon.default().add("zeta", kind="given", shared=True)
    assert _roles("Ana Zeta García", o7, given_shared) == (
        "Ana", "Zeta", "García")
    # and both properties survive a pickle round trip
    loaded = pickle.loads(pickle.dumps(mine))
    assert _roles("Ana del Zorba García", o7, loaded) == (
        "Ana del Zorba", "", "García")
    assert _roles("Ana Zeta García", o7, loaded) == ("Ana", "Zeta", "García")


def test_a_strict_choice_keeps_the_704_readings() -> None:
    # kaur and singh stand in mul.toml, which every choice reads, and the
    # Spanish words in es.toml, so a strict Spanish parser, whose pack
    # turns two_family_names on, keeps both (the #1057 review found the
    # first, in pa.toml, read family 'Kaur Dhillon' there)
    strict_es = parser_for(locales.ES, strict=True)
    name = strict_es.parse("Harpreet Kaur Dhillon")
    assert (name.middle, name.family) == ("Kaur", "Dhillon")
    with_o7 = parser_for(locales.ES, Locale(
        code="x", lexicon=Lexicon.empty(),
        policy=PolicyPatch(two_given_names=True)), strict=True)
    assert with_o7.parse("María del Carmen García").given == "María del Carmen"


def test_the_704_tags_reach_no_published_token() -> None:
    # SHARED_NAME_TAG and PARTICLE_GIVEN_TAG serve the post rules only,
    # dropped at assemble like the kind tags (_assemble._KIND_TAGS)
    names = [parse("Harpreet Kaur Dhillon"),
             Parser(policy=Policy(two_given_names=True)).parse(
                 "María del Carmen García")]
    published = {tag for n in names for t in n.tokens for tag in t.tags}
    assert not published & {"vocab:shared-name", "vocab:particle-given"}


@pytest.mark.parametrize("order,folded,field", [
    ("given_first", False, "family"),
    ("family_first", False, "middle"),
    ("family_first", True, "family"),
    ("family_first_given_last", False, "given"),
])
def test_a_split_backward_pair_leaves_a_later_words_alternative_right(
        order: str, folded: bool, field: str) -> None:
    # rules/P12's split of a pair holding every name word (#1072): a
    # word after it, read as the suffix, would be the THIRD name word,
    # which under FAMILY_FIRST is the middle, as the unjoined pair's
    # reading named it (review of the guard's rewrite)
    import nameparser
    policy = Policy(name_order=getattr(nameparser, order.upper()),
                    middle_as_family=folded)
    for text in ("عز الدين V", "عز الدين Junior"):
        n = Parser(policy=policy).parse(text)
        [report] = [a for a in n.ambiguities if a.kind.value == "suffix-or-name"]
        assert report.alternative is not None
        assert report.alternative.role == field, (order, folded, text)


def test_a_split_backward_pair_leaves_a_report_after_a_comma_alone() -> None:
    # a word after a suffix comma names the given name for the comma's
    # other reading, read as a family comma, which no count of units
    # moves: 'Kim Lee, Ba' names it under every order (review of the
    # alternative's fix)
    import nameparser
    for order in ("GIVEN_FIRST", "FAMILY_FIRST", "FAMILY_FIRST_GIVEN_LAST"):
        for folded in (False, True):
            p = Parser(policy=Policy(name_order=getattr(nameparser, order),
                                     middle_as_family=folded))
            for text in ("عز الدين, Ba", "عز الدين, MA", "عز الدين, Junior"):
                roles = [a.alternative.role for a in p.parse(text).ambiguities
                         if a.alternative is not None]
                assert roles == ["given"], (order, folded, text, roles)
    # one report on each side of the comma: the word before it moves,
    # the one after it does not
    n = Parser(policy=Policy(name_order=nameparser.FAMILY_FIRST)).parse(
        "عز الدين V, Ba")
    by_word = {a.tokens[0].text: a.alternative.role
               for a in n.ambiguities if a.alternative is not None}
    assert by_word == {"V": "middle", "Ba": "given"}, by_word


def test_the_1072_tags_reach_no_published_token() -> None:
    # BOUND_SECOND_TAG and the phrase tag beside it serve group and the
    # post rules only, dropped at assemble (_assemble._KIND_TAGS)
    names = [parse("سامر عز الدين"), parse("نور الدين سامر حداد"),
             Parser(policy=Policy(two_family_names=True)).parse(
                 "سامر حداد عز الدين")]
    published = {tag for n in names for t in n.tokens for tag in t.tags}
    assert not published & {"vocab:bound-second", "vocab:bound-phrase"}


def test_a_saint_particle_opens_no_given_name_phrase() -> None:
    # rules/P10's saint clause: 'Santa María' is a surname, the given
    # name phrases being written with a preposition or an article. The
    # control reads santa as a preposition, which the phrase then takes
    default = (Policy(), Lexicon.default())
    assert _roles("Domingo Santa María González", *default) == (
        "Domingo", "", "Santa María González")
    as_preposition = (Lexicon.default().remove("santa", kind="saint")
                      .add("santa", kind="preposition"))
    assert _roles("Domingo Santa María González", Policy(),
                  as_preposition) == ("Domingo", "Santa María", "González")


def test_a_report_behind_a_given_name_phrase_names_the_family() -> None:
    # a word behind a particle chain lands beside the chain's LAST word:
    # rules/P10 reads the chain's opening phrase as a middle name, and
    # the agnomen read as a name would join the family 'Cardoso Filho'
    name = parse("Jairo do Valle Cardoso Filho")
    assert (name.middle, name.family, name.suffix) == (
        "do Valle", "Cardoso", "Filho")
    assert [a.alternative.role for a in name.ambiguities
            if a.alternative is not None] == [Role.FAMILY]
    # and under rules/O6's family-first cut, which lays the chain's TAIL
    # out by the order, the head's field: middle_as_family folds the
    # tail's middle into the family, where the word lands (the first
    # fix named the tail's 'given', #1058 second review)
    folded = Parser(policy=Policy(name_order=FAMILY_FIRST,
                                  two_family_names=True,
                                  middle_as_family=True)).parse(
        "Ana de María Pérez Filho")
    assert [a.alternative.role for a in folded.ambiguities
            if a.alternative is not None] == [Role.FAMILY]


def test_a_dotted_member_keeping_a_comma_in_its_clause_is_set_apart() -> None:
    # rules/S1's set-apart pass reads a dotted member with the comma its
    # clause keeps on it left off (rules/N1), so 'M.A,' joins the suffix
    # as 'M.A' alone does; the comma's trim off the word is the test
    # below's
    name = parse("John Smith (M.A, PhD)")
    assert (name.given, name.family, name.suffix, name.nickname) == (
        "John", "Smith", "M.A, PhD", "")


#: rules/S1's comma inside a clause it sets apart, no part of the word
#: it is written against: each row's title and suffix fields and its title
#: and suffix tokens, as the pass leaves them with the comma trimmed off each
#: clause word's text and span (#792).
_SET_APART_COMMAS = {
    "John (Dr, Prof) Smith": ("Dr Prof", "", ("Dr", "Prof")),
    "John Smith (Dr., PhD)": ("Dr.", "PhD", ("Dr.", "PhD")),
    "John Smith (MD ,PhD)": ("", "MD, PhD", ("MD", "PhD")),
    "John Smith (Jr.,) III": ("", "Jr., III", ("Jr.", "III")),
    "John Smith (M.A, PhD)": ("", "M.A, PhD", ("M.A", "PhD")),
}

#: The same rows with the trim off -- `_set_apart_clauses` giving the
#: role and leaving text and span as tokenize cut them: the test's
#: negative control, recorded 2026-11-05 in a scratch copy of the tree.
#: The title keeps the comma; a suffix field reads the same where R1's
#: entry join puts the comma back, but its word still holds it.
_UNGUARDED_EFFECT = {
    "John (Dr, Prof) Smith": ("Dr, Prof", "", ("Dr,", "Prof")),
    "John Smith (Dr., PhD)": ("Dr.,", "PhD", ("Dr.,", "PhD")),
    "John Smith (MD ,PhD)": ("", "MD ,PhD", ("MD", ",PhD")),
    "John Smith (Jr.,) III": ("", "Jr., III", ("Jr.,", "III")),
    "John Smith (M.A, PhD)": ("", "M.A, PhD", ("M.A,", "PhD")),
}


@pytest.mark.parametrize("text", sorted(_SET_APART_COMMAS))
def test_a_set_apart_clause_trims_its_comma_off_the_word(text: str) -> None:
    name = parse(text)
    words = tuple(t.text for t in name.tokens
                  if t.role in (Role.TITLE, Role.SUFFIX))
    assert (name.title, name.suffix, words) == _SET_APART_COMMAS[text]
    # the span is trimmed with the text, so it still slices the word
    assert all(text[t.span.start:t.span.end] == t.text
               for t in name.tokens if t.span is not None)
    # and every row is one the trim moves
    assert _SET_APART_COMMAS[text] != _UNGUARDED_EFFECT[text]


#: rules/S1's set-apart word asks `suffix_as_written`, the question a
#: bare word is asked, so a credential S3 reads joined by a slash or a
#: hyphen is set apart in brackets after the name as its split spelling
#: is (#1088). Inside the name the initials Except decides, which the
#: two-spelling invariant below reads.
_BRACKETED_WORDS = ("PhD", "Jr.", "MD/PhD", "MD-PhD", "md/phd", "Md-PhD",
                    "MD/PhD/MPH", "M.D./Ph.D.", "M.A./PhD", "Jr/Sr",
                    "MD/Bob", "MA/PhD", "MA/MBA", "Smith-Jones", "Ae-Ra", "Np-Rn", "I-V",
                    "MD/")

#: The rows the guard moves, as the tree before #1088 read them, the
#: set-apart word asking its own copy of the unambiguous suffix sets:
#: the test's negative control, recorded 2026-11-05 from a detached
#: worktree of 4109b026 as (suffix, nickname).
_UNGUARDED_EFFECT_1088 = {
    "MD/PhD": ("", "MD/PhD"),
    "MD-PhD": ("", "MD-PhD"),
    "md/phd": ("", "md/phd"),
    "Md-PhD": ("", "Md-PhD"),
    "MD/PhD/MPH": ("", "MD/PhD/MPH"),
    "M.A./PhD": ("", "M.A./PhD"),
    "Jr/Sr": ("", "Jr/Sr"),
}

#: The grid's words S3 refuses, pinned apart from the predicate the
#: test asks, so a refusal S3 lost would not move both sides at once.
_REFUSED_JOINED = frozenset({"MD/Bob", "MA/MBA", "Smith-Jones", "Ae-Ra", "Np-Rn",
                             "I-V", "MD/"})


@pytest.mark.parametrize("word", _BRACKETED_WORDS)
def test_a_bracketed_word_is_the_suffix_where_the_bare_word_is_one(
        word: str) -> None:
    lexicon = Lexicon.default()
    suffix = suffix_as_written(_normalize(word), word, lexicon)
    assert suffix is (word not in _REFUSED_JOINED)
    name = parse(f"John Smith ({word})")
    read = (name.suffix, name.nickname)
    assert read == ((word, "") if suffix else ("", word))
    if word in _UNGUARDED_EFFECT_1088:
        assert _UNGUARDED_EFFECT_1088[word] != read


def test_the_bracketed_word_control_names_words_of_the_grid() -> None:
    # a control row outside the grid would guard nothing
    assert set(_UNGUARDED_EFFECT_1088) <= set(_BRACKETED_WORDS)
    assert len(_UNGUARDED_EFFECT_1088) == 7


def test_a_dotted_member_a_caller_lists_as_a_title_still_reports() -> None:
    # rules/S13's report asks the member's writing whatever else the
    # vocabulary reads it as: a caller listing 'm.a' as a title makes a
    # title-only clause behind a credential, which keeps its pair's
    # reading (rules/S1), and the member left the nickname still
    # reports (#1088's review: the first draft read the report off the
    # set-apart kind, which answers "title" there)
    parser = Parser(lexicon=Lexicon.default().add("m.a", kind="title"))
    for text in ("John Smith PhD (M.A)", "John Smith PhD (M.A.)"):
        name = parser.parse(text)
        assert name.nickname == text[16:-1]
        assert [a.kind for a in name.ambiguities] == [
            AmbiguityKind.SUFFIX_OR_NICKNAME], text


def test_a_member_a_caller_lists_as_a_title_is_the_title() -> None:
    # a title outranks a member in a set-apart clause, as it did before
    # #1088: unreachable with the default vocabulary, which lists no
    # member of the ambiguous class as a title
    parser = Parser(lexicon=Lexicon.default().add("aca", kind="title"))
    assert "aca" in Lexicon.default()._sets.suffix_acronyms_ambiguous
    name = parser.parse("John Smith (Aca)")
    assert (name.title, name.nickname) == ("Aca", "")


@pytest.mark.parametrize("text, suffix, reported", [
    # a member its writing leaves unsettled is settled by a credential of
    # its clause after the name (rules/S1, #1138), with a comma, a space
    # or a joiner between them
    ("John Smith (Ma, PhD)", "Ma, PhD", False),
    ("John Smith (Ma PhD)", "Ma PhD", False),
    ("JOHN SMITH (PHD, MBA)", "PHD, MBA", False),
    ("John Smith (MA/PhD)", "MA/PhD", False),
    ("Smith, John (Ma, PhD)", "Ma, PhD", False),
    # nothing settles members alone, nor a title
    ("John Smith (Ma, Ed)", "", True),
    ("John Smith (MA/MBA)", "", True),
    ("John Smith (Dr, Ma)", "", True),
    # inside the name or before it, a member stays the nickname,
    # reported, joined or written apart (rules/S13)
    ("John (Ma, PhD) Smith", "", True),
    ("John (MA/PhD) Smith", "", True),
    ("(MA/PhD) John Smith", "", True),
    ("John (M.A/PhD) Smith", "", True),
    # a member its periods make a suffix as written is no member here
    ("John (M.A./PhD) Smith", "", False),
    ("Smith (M.A./PhD), John", "M.A./PhD", False),
    # before a family comma is not after the name
    ("Smith (Ma, PhD), John", "", True),
    # the joined spelling with a hyphen, inside the name
    ("John (MA-PhD) Smith", "", True),
    ("John (M.A-PhD) Smith", "", True),
    # a credential listed whole, its member chunk no member of the word
    ("John (CPNP-PC) Smith", "CPNP-PC", False),
    # a member listed as a suffix WORD, not an acronym
    ("John Smith (Junior, PhD)", "Junior, PhD", False),
    # a member its periods settle settles another; one its capitals
    # settle does not, as no joined chunk is settled by case
    ("John Smith (M.A, Ma)", "M.A, Ma", False),
    ("John Smith (MBA, Ma)", "", True),
    ("John Smith (MA, Ed)", "", True),
    # a generation, a numeral or a title too settles nothing: 'Ed Jr'
    # is a name a person goes by
    ('Edward Smith "Ed Jr"', "", True),
    ("Edward Smith (Ed II)", "", True),
    ("John Smith (Ma, Ms)", "", True),
    ("John Smith (Ma/Ms)", "", True),
    ("John Smith (Ma, 씨)", "", True),  # an honorific neither
    # a joined word settles one where a chunk of it would
    ("John Smith (Ed, Jr/Sr)", "", True),
    ("John Smith (Ma, Ms/Jr)", "", True),
    ("John Smith (Ma, PhD/Jr)", "Ma, PhD/Jr", False),
    ("John Smith (Ma, MA/PhD)", "Ma, MA/PhD", False),
    ("John Smith (Ma, Esq)", "Ma, Esq", False),
])
def test_a_credential_settles_a_member_of_its_clause_after_the_name(
        text: str, suffix: str, reported: bool) -> None:
    name = parse(text)
    assert name.suffix == suffix
    assert (AmbiguityKind.SUFFIX_OR_NICKNAME in
            [a.kind for a in name.ambiguities]) is reported


#: rules/S1's two spellings of a credential pair, joined by a slash or a
#: hyphen and written apart with a comma, read alike in a clause, the
#: initials Except asking each chunk of the joined word (#1088, axis 11
#: of docs/design/AGENTS.md: an invariant over two inputs). The chunks
#: are credentials S1 sets apart with no other reading -- a word that
#: is a title too, or a member of the ambiguous class, reads by its own
#: rules written apart -- and the second never ends in a period, which
#: would hand the comma spelling the period escape. 'NP-C', 'OTR/L' and
#: 'CCC-SLP' are credentials the vocabulary lists whole with a joiner of
#: their own (#1103), the chunks a cut at every joiner breaks, the last
#: one whose pieces are listed too, so a cut that rebuilds a run from
#: pieces it does not list whole reads differently there.
_PAIR_CHUNKS = ("MD", "PhD", "JP", "Jr", "M.D.", "RN", "Esq", "NP-C",
                "OTR/L", "CCC-SLP")
_PAIR_SHAPES = ("John Smith ({})", "John ({}) Smith", "({}) John Smith",
                "({})", "Smith ({}), John", "Smith, John ({})",
                "JOHN ({}) SMITH", "Jack ({})", "John Smith ({}), Jr.",
                ", John ({})", "John Smith, Jr. ({})")
_PAIR_PARSERS = (Parser(), Parser(policy=Policy(name_order=FAMILY_FIRST)),
                 Parser(policy=Policy(name_order=FAMILY_FIRST_GIVEN_LAST)))

#: How many of those rows read apart with the initials Except asking
#: the whole joined word, as the first draft of #1088 did: the negative
#: control, recorded 2026-11-05 with `reads_as_initials`' chunk loop
#: switched off. Each is a joined pair inside or before a name word of
#: its comma part, set apart where its spelling written apart stays the
#: nickname. 540 over the grid before #1103 added its three chunks;
#: re-taken 2026-11-06.
_UNGUARDED_PAIRS_1088 = 918

#: How many of the same rows read apart with the joined word cut at
#: every joiner, as before #1103, recorded 2026-11-06: in-process,
#: `_vocab._joined_chunks` replaced by a function returning
#: `_JOINERS.split(text)` where every chunk counts as a suffix as
#: written and None otherwise, the rows chosen by the guarded tree's
#: `suffix_as_written` before the replacement. A pair holding a run
#: listed whole reads as a name word or a nickname where its spelling
#: written apart is the suffix. On the pre-#1103 tree itself the
#: filter admits fewer pairs, so there the row count is what fails.
_UNGUARDED_PAIRS_1103 = 1860


#: How many (pair, shape, order) rows the invariant reads, so a grid
#: trimmed to nothing cannot pass it.
_PAIRS_CHECKED = 5280


def _pair_differences() -> list[str]:
    found = []
    checked = 0
    for a in _PAIR_CHUNKS:
        for b in _PAIR_CHUNKS:
            if a == b or b.endswith("."):
                continue
            for joined in (f"{a}/{b}", f"{a}-{b}"):
                # a pair S3 reads as no suffix bare ('Jr-Esq', written as
                # a hyphenated name is) is no joined credential at all
                if not suffix_as_written(_normalize(joined), joined,
                                         Lexicon.default()):
                    continue
                for shape in _PAIR_SHAPES:
                    for parser in _PAIR_PARSERS:
                        apart = f"{a}, {b}"
                        one = {k: v.replace(joined, apart) for k, v in
                               parser.parse(shape.format(joined))
                               .as_dict().items()}
                        if one != parser.parse(shape.format(apart)).as_dict():
                            found.append(shape.format(joined))
                        checked += 1
    assert checked == _PAIRS_CHECKED
    return found


def test_a_joined_credential_reads_as_its_spelling_written_apart() -> None:
    assert _pair_differences() == []
    # the control is a share of the grid the guard reads
    assert 0 < _UNGUARDED_PAIRS_1088 < _PAIRS_CHECKED
    assert 0 < _UNGUARDED_PAIRS_1103 < _PAIRS_CHECKED


#: #1138's twin of the invariant above for a member of the ambiguous
#: class beside a credential that settles it: joined, the word is a
#: member S13 settles by position (rules/S3), and written apart the
#: credential settles the member in its clause (rules/S1), so the two
#: spellings read alike in every shape. Fields only, as above.
_MEMBERS = ("MA", "Ma", "M.A", "MBA", "Ed", "KC", "JD")
_SETTLERS = ("PhD", "MD", "RN", "Esq", "NP-C", "MS", "VC")

#: How many rows' two spellings read differently with `set_apart_kind`
#: reading a joined word holding a member as a plain suffix, the
#: position test skipped: the control, recorded 2026-11-07 in-process by
#: replacing `_vocab.joined_member` with a function returning False.
#: Each is a joined pair inside or before a name word, set apart where
#: its spelling written apart stays the nickname. 'MS' and 'RA', words
#: that are titles too, joined the settlers after the second review
#: found them settling a joined member and not a clause one; 'VC' took
#: RA's place when #1483 made ra a title only inside a phrase, which had
#: moved this control to 1632, unseen, and with VC it reads 1608 again
#: (re-taken 2026-11-21).
_UNGUARDED_MEMBER_PAIRS_1138 = 1608

#: How many (pair, shape, order) rows the member invariant reads.
_MEMBER_PAIRS_CHECKED = 4752


def _member_pair_differences() -> tuple[list[str], int]:
    found = []
    checked = 0
    for m in _MEMBERS:
        for c in _SETTLERS:
            for a, b in ((m, c), (c, m)):
                for joined in (f"{a}/{b}", f"{a}-{b}"):
                    if not suffix_as_written(_normalize(joined), joined,
                                             Lexicon.default()):
                        continue
                    apart = f"{a}, {b}"
                    for shape in _PAIR_SHAPES:
                        for parser in _PAIR_PARSERS:
                            one = {k: v.replace(joined, apart) for k, v in
                                   parser.parse(shape.format(joined))
                                   .as_dict().items()}
                            if one != parser.parse(
                                    shape.format(apart)).as_dict():
                                found.append(shape.format(joined))
                            checked += 1
    return found, checked


def test_a_joined_member_reads_as_its_spelling_written_apart() -> None:
    found, checked = _member_pair_differences()
    assert found == []
    assert checked == _MEMBER_PAIRS_CHECKED
    assert 0 < _UNGUARDED_MEMBER_PAIRS_1138 < _MEMBER_PAIRS_CHECKED


# rules/W5's surname pair (#845): a four-character Han name opening with
# two listed single surnames reads them as the family, two units of it.
_ZH = parser_for(locales.ZH)


@pytest.mark.parametrize("text", ["王李小明", "王李 小明", "王李小明先生",
                                  "王李小明 先生"])
def test_a_surname_pair_is_the_family_in_two_units(text: str) -> None:
    name = _ZH.parse(text)
    assert (name.family, name.given, name.middle) == ("王李", "小明", "")
    assert (name.surname1, name.surname2) == ("王", "李")


def test_reading_an_undivided_pair_reports_the_reading_not_taken() -> None:
    name = _ZH.parse("王李小明")
    assert [a.kind for a in name.ambiguities] == [
        AmbiguityKind.SEGMENTATION]
    assert [t.text for t in name.ambiguities[0].tokens] == ["王", "李", "小明"]
    assert "'王' + '李小明' also reads" in name.ambiguities[0].detail
    # the writer's space already said where the given name starts
    assert _ZH.parse("王李 小明").ambiguities == ()


@pytest.mark.parametrize("parser, text, fields", [
    # the pair's order is not family-first, so nothing is divided past
    # W1's own division and the name reads as before the rule (#845's
    # review): given, middle, family and the word count
    (parser_for(locales.ZH, base=Parser(policy=Policy(script_orders=()))),
     "王李小明", ("王", "", "李小明", 2)),
    (_ZH, "Amy 王李小明", ("Amy", "王", "李小明", 3)),
    (_ZH, "王李小明 Amy", ("王", "李小明", "Amy", 3)),
    (parser_for(locales.ZH,
                base=Parser(policy=Policy(two_given_names=True))),
     "王李小明 Amy", ("王李小明", "", "Amy", 3)),
])
def test_a_pair_the_order_does_not_read_is_not_divided(
        parser: Parser, text: str, fields: tuple[str, str, str, int]) -> None:
    name = parser.parse(text)
    assert (name.given, name.middle, name.family, len(name.tokens)) == fields
    assert (name.surname2, name.ambiguities) == ("", ())


@pytest.mark.parametrize("text, fields", [
    # a Latin name word beside the pair: the name is not wholly Han, so
    # the pair is not divided even under a declared family-first order.
    # The word count is asserted because R1's join renders an extra
    # division inside one field as the word it was cut from
    # (W1's own 王 + 李小明 makes four words; the pair would make five)
    ("Amy 王李小明 Amy", ("Amy", "王", "李小明 Amy", 4)),
    ("Amy Amy 王李小明", ("Amy", "Amy", "王李小明", 4)),
])
def test_a_declared_family_first_order_reads_no_pair_beside_latin(
        text: str, fields: tuple[str, str, str, int]) -> None:
    name = parser_for(locales.ZH, base=Parser(
        policy=Policy(name_order=FAMILY_FIRST))).parse(text)
    assert (name.family, name.given, name.middle,
            len(name.tokens)) == fields
    assert name.surname2 == ""


def test_hans_own_order_outranks_a_declared_one_for_the_pair() -> None:
    # Han's script_orders entry given-first, the declaration
    # family-first: assign reads the entry, so the pair is not divided
    name = parser_for(locales.ZH, base=Parser(policy=Policy(
        script_orders=((Script.HAN, GIVEN_FIRST),),
        name_order=FAMILY_FIRST))).parse("王李小明")
    assert (name.given, name.family, len(name.tokens)) == ("王", "李小明", 2)


@pytest.mark.parametrize("text, suffix", [
    ("王李小明さん", "さん"), ("王李小明씨", "씨"), ("王李小明 PhD", "PhD"),
])
def test_post_nominals_ending_the_name_leave_the_pair_read(
        text: str, suffix: str) -> None:
    # no name piece of assign's, so they key no order (#845's review)
    name = _ZH.parse(text)
    assert (name.family, name.given, name.suffix, name.surname2) == (
        "王李", "小明", suffix, "李")


def test_a_folded_middle_does_not_join_the_word_it_was_cut_from() -> None:
    # W1's 李 + 小明, the 李 folded in front by middle_as_family: the
    # fold renders first and apart, as v1 prepended it (rules/R1)
    name = parser_for(locales.ZH, base=Parser(policy=Policy(
        middle_as_family=True,
        name_order=FAMILY_FIRST_GIVEN_LAST))).parse("李小明 Amy")
    assert name.family == "小明 李"


def test_a_revised_pair_family_joins_with_a_space() -> None:
    # a revised value's words carry no spans, so the join cannot see
    # they were written together: accepted (decisions/W5, #845)
    revised = _ZH.revise(_ZH.parse("王李小明"), family="王李")
    assert (revised.family, revised.given) == ("王 李", "小明")


@pytest.mark.parametrize("text", ["王李小明", "王李 小明", "王李小明 Amy"])
def test_the_surname_pair_tag_is_never_published(text: str) -> None:
    assert all("vocab:surname-pair" not in tok.tags
               for tok in _ZH.parse(text).tokens)


def test_a_word_a_division_cut_joins_whole_in_any_field() -> None:
    # rules/R1's join is not W5's alone: W1's 김 + 민준, both given
    # names in a mixed-script name read given-first, render as written
    name = parse("김민준 John")
    assert (name.given, name.middle, name.given_names) == ("김", "민준", "김민준")


def test_a_divided_surname_pair_renders_as_written() -> None:
    assert str(_ZH.parse("王李小明")) == "王李小明"


def test_a_surname_pair_reads_the_same_with_two_family_names_on() -> None:
    p = parser_for(locales.ZH,
                   base=Parser(policy=Policy(two_family_names=True)))
    name = p.parse("王李小明")
    assert (name.family, name.given, name.surname2) == ("王李", "小明", "李")


def test_a_spaced_pair_lays_the_rest_out_by_the_order() -> None:
    name = _ZH.parse("王李 小明 美华")
    assert (name.family, name.given, name.middle) == ("王李", "小明", "美华")


@pytest.mark.parametrize("text, family, given", [
    ("歐陽小明", "歐陽", "小明"),     # a listed compound keeps its reading
    ("李林伟", "李", "林伟"),          # three characters are not reached
])
def test_a_surname_pair_leaves_its_exceptions_alone(
        text: str, family: str, given: str) -> None:
    name = _ZH.parse(text)
    assert (name.family, name.given, name.surname2) == (family, given, "")


@pytest.mark.parametrize("text, order, tagged", [
    # given-first: the order reads no family before the pair
    ("王李小明 Amy", GIVEN_FIRST, 1),
    # family-first, the tagged word not the one right after the family
    ("Amy Amy 王李小明", FAMILY_FIRST, 2),
])
def test_a_surname_pair_tag_post_rules_cannot_read_is_inert(
        text: str, order: tuple[Role, Role, Role], tagged: int) -> None:
    # script_segment tags only where post_rules will read the pair, so
    # these declines are reached by a hand-placed tag alone: they keep
    # a future drift between the two stages' order readings from
    # marking a family the order did not build (rules/W5, #845)
    from nameparser._pipeline import STAGES
    from nameparser._pipeline._post_rules import post_rules
    from nameparser._pipeline._state import (
        SURNAME_PAIR_TAG, copy_with)
    parser = parser_for(locales.ZH, base=Parser(
        policy=Policy(name_order=order)))
    state = ParseState(original=text, lexicon=parser.lexicon,
                       policy=parser.policy)
    for stage in STAGES[:-1]:
        state = stage(state)
    tokens = list(state.tokens)
    tokens[tagged] = copy_with(
        tokens[tagged], tags=tokens[tagged].tags | {SURNAME_PAIR_TAG})
    out = post_rules(copy_with(state, tokens=tuple(tokens)))
    assert not any("vocab:second-surname" in t.tags for t in out.tokens)
    assert out.ambiguities == state.ambiguities


# rules/O9, the capitals_as_family switch (#659). One row per condition
# of `_post_rules._family_in_capitals`: the reading with the condition in
# place, and the recorded negative control, the reading with it removed
# (measured 2026-11-12 by deleting each condition alone on this branch),
# so a row whose two readings agreed could not show its condition does
# anything. Each reading names the fields, the reports and, where the
# condition is what sets it, each word's reading source.
_CAPITALS_GUARDS: list[tuple[str, str, dict[str, object],
                             dict[str, object], dict[str, object]]] = [
    ("a family comma names the family", "DUPONT Mary, Ann", {},
     {"given": "Ann", "family": "DUPONT Mary"},
     {"given": "Mary Ann", "family": "DUPONT"}),
    ("only the part before the first comma", "Mary Dupont, MA", {},
     {"given": "Mary", "family": "Dupont", "suffix": "MA"},
     {"given": "Mary", "middle": "Dupont", "family": "MA"}),
    ("only a name in mixed case", "MARY DUPONT", {},
     {"given": "MARY", "family": "DUPONT"},
     {"family": "MARY DUPONT"}),
    ("a run of particles alone is no run", "Karim AL Haddadi", {},
     {"given": "Karim", "family": "AL Haddadi"},
     {"given": "Karim", "middle": "Haddadi", "family": "AL"}),
    ("a lone numeral is no run", "John Smith III", {},
     {"given": "John", "family": "Smith", "suffix": "III"},
     {"raises": "StopIteration"}),
    ("the last of two runs", "PETER Okello MUWANGA", {},
     {"given": "PETER", "middle": "Okello", "family": "MUWANGA"},
     {"given": "Okello", "middle": "MUWANGA", "family": "PETER"}),
    ("the peel only at the end of the name", "Ann DUPONT MBA Lee", {},
     {"given": "Ann", "middle": "Lee", "family": "DUPONT MBA"},
     {"given": "Ann", "middle": "Lee", "family": "DUPONT", "suffix": "MBA"}),
    ("the peel never leaves only particles", "Anna DE CARO", {},
     {"given": "Anna", "family": "DE CARO"},
     {"given": "Anna", "family": "DE", "suffix": "CARO"}),
    ("a lowercase particle before the run joins it",
     "Jean de LA FONTAINE", {},
     {"given": "Jean", "family": "de LA FONTAINE"},
     {"given": "Jean", "middle": "de", "family": "LA FONTAINE"}),
    ("runs join across a particle", "Aude BROSSARD de VILLEMONT", {},
     {"given": "Aude", "family": "BROSSARD de VILLEMONT"},
     {"given": "Aude", "middle": "BROSSARD", "family": "de VILLEMONT"}),
    ("the other words keep their units", "Abdul Rahman DUPONT", {},
     {"given": "Abdul Rahman", "family": "DUPONT"},
     {"given": "Abdul", "middle": "Rahman", "family": "DUPONT"}),
    ("a lone word's fork is settled", "Hugo LAC", {},
     {"given": "Hugo", "family": "LAC", "reports": ()},
     {"given": "Hugo", "family": "LAC", "reports": ("given-or-family",)}),
    ("a fork on a word of the run is settled", "LE GRAND Hugo", {},
     {"given": "Hugo", "family": "LE GRAND", "reports": ()},
     {"given": "Hugo", "family": "LE GRAND",
      "reports": ("particle-or-given",)}),
    ("a fork on a word outside the run stands", "Dean Mary DUPONT", {},
     {"given": "Dean", "middle": "Mary", "family": "DUPONT",
      "reports": ("title-or-name",)},
     {"given": "Dean", "middle": "Mary", "family": "DUPONT",
      "reports": ()}),
    ("a one-letter conjunction joins two runs", "Ana LOPEZ Y GARCIA", {},
     {"given": "Ana", "family": "LOPEZ Y GARCIA"},
     {"given": "Ana", "middle": "LOPEZ Y", "family": "GARCIA"}),
    ("a run does not end in a conjunction", "Mary SMITH AND Jones", {},
     {"given": "Mary", "middle": "AND Jones", "family": "SMITH"},
     {"given": "Mary", "middle": "Jones", "family": "SMITH AND"}),
    ("a run does not open with a conjunction", "Mary Ann AND SMITH", {},
     {"given": "Mary", "middle": "Ann AND", "family": "SMITH"},
     {"given": "Mary", "middle": "Ann", "family": "AND SMITH"}),
    ("a particle in Title case is a name word", "MORRISON Van", {},
     {"given": "Van", "family": "MORRISON"},
     {"given": "MORRISON", "family": "Van"}),
    ("a lowercase particle stays with its word", "de Mesnil JEAN Paul", {},
     {"given": "de Mesnil", "middle": "Paul", "family": "JEAN"},
     {"given": "Mesnil", "middle": "de Paul", "family": "JEAN"}),
    ("a joining word left by the peel leaves the run",
     "Marie DUPONT y MBA", {},
     {"given": "Marie", "middle": "y", "family": "DUPONT", "suffix": "MBA"},
     {"given": "Marie", "family": "DUPONT y", "suffix": "MBA"}),
    ("a joining word is no given name", "JEAN y Perez", {},
     {"given": "Perez", "middle": "y", "family": "JEAN"},
     {"given": "y", "middle": "Perez", "family": "JEAN"}),
    ("a particle written with a capital may be the given name",
     "De Marie DUPONT", {},
     {"given": "De", "middle": "Marie", "family": "DUPONT"},
     {"given": "Marie", "middle": "De", "family": "DUPONT"}),
    ("words a run joined are no case evidence", "JAN Van DER BERG", {},
     {"given": "JAN", "family": "Van DER BERG"},
     {"family": "JAN Van DER BERG"}),
    ("a letter with its full stop is no conjunction",
     "Ana LOPEZ Y. GARCIA", {},
     {"given": "Ana", "middle": "LOPEZ Y.", "family": "GARCIA"},
     {"given": "Ana", "family": "LOPEZ Y. GARCIA"}),
    ("a particle fork is settled for every word", "Van Mary DUPONT", {},
     {"given": "Van", "middle": "Mary", "family": "DUPONT", "reports": ()},
     {"given": "Van", "middle": "Mary", "family": "DUPONT",
      "reports": ("particle-or-given",)}),
    ("the peel comes before the run is chosen", "DUPONT Marie MBA", {},
     {"given": "Marie", "family": "DUPONT", "suffix": "MBA"},
     {"given": "DUPONT", "middle": "Marie", "family": "MBA"}),
    ("the peel passes a suffix written otherwise",
     "Marie DUPONT MBA Jr. PHD", {},
     {"given": "Marie", "family": "DUPONT", "suffix": "MBA Jr. PHD"},
     {"given": "Marie", "family": "DUPONT MBA", "suffix": "Jr. PHD"}),
    ("a joining word ends the peel", "Marie DUPONT MBA i PHD", {},
     {"given": "Marie", "middle": "i", "family": "DUPONT MBA",
      "suffix": "PHD"},
     {"given": "Marie", "middle": "i", "family": "DUPONT",
      "suffix": "MBA, PHD"}),
    ("a Turkic marker in capitals is no capitals word",
     "ALIYEV Ilham Heydar OGLU",
     {"patronymic_rules": frozenset({PatronymicRule.TURKIC})},
     {"given": "Ilham", "middle": "Heydar OGLU", "family": "ALIYEV",
      "patronymic": "Heydar OGLU"},
     {"given": "ALIYEV", "middle": "Ilham Heydar", "family": "OGLU",
      "patronymic": "Heydar OGLU"}),
    ("an East Slavic patronymic in capitals is no capitals word",
     "ИВАНОВ Иван ИВАНОВИЧ",
     {"patronymic_rules": frozenset({PatronymicRule.EAST_SLAVIC})},
     {"given": "Иван", "middle": "ИВАНОВИЧ", "family": "ИВАНОВ",
      "patronymic": "ИВАНОВИЧ"},
     {"given": "ИВАНОВ", "middle": "Иван", "family": "ИВАНОВИЧ",
      "patronymic": ""}),
    ("a marker-spelled surname with no other capitals word stays the family",
     "ABRAMOVICH Roman",
     {"patronymic_rules": frozenset({PatronymicRule.EAST_SLAVIC})},
     {"given": "Roman", "family": "ABRAMOVICH"},
     {"given": "ABRAMOVICH", "family": "Roman"}),
    ("a capitals conjunction is no word the peel must leave", "Hugo AND LAC",
     {},
     {"given": "Hugo AND", "family": "LAC"},
     {"given": "Hugo AND LAC"}),
    ("an order report after initials is settled", "Anna Q. MD", {},
     {"given": "Anna", "middle": "Q.", "family": "MD", "reports": ()},
     {"given": "Anna", "middle": "Q.", "family": "MD", "reports": ("order",)}),
    ("an order report is settled", "Kavitha S MA", {},
     {"given": "Kavitha", "middle": "S", "family": "MA", "reports": ()},
     {"given": "Kavitha", "middle": "S", "family": "MA",
      "reports": ("order",)}),
    ("a fork outside the run stands under every order", "Dean DUPONT Mary",
     {"name_order": FAMILY_FIRST},
     {"given": "Dean", "middle": "Mary", "family": "DUPONT",
      "reports": ("title-or-name",)},
     {"given": "Dean", "middle": "Mary", "family": "DUPONT", "reports": ()}),
    ("P6's patronymic attachment is cleared", "Siti AMINAH BINTI",
     {"name_order": FAMILY_FIRST},
     {"given": "Siti", "family": "AMINAH BINTI", "patronymic": ""},
     {"given": "Siti", "family": "AMINAH BINTI",
      "patronymic": "AMINAH BINTI"}),
    ("the peel takes only a word in capitals", "Marie DUPONT do MBA", {},
     {"given": "Marie", "middle": "do", "family": "DUPONT", "suffix": "MBA",
      "reports": ("suffix-or-name",)},
     {"given": "Marie", "family": "DUPONT", "suffix": "do MBA",
      "reports": ()}),
    ("a joining word the peel returns is laid out", "Marie DUPONT do MBA",
     {},
     {"given": "Marie", "middle": "do", "family": "DUPONT", "suffix": "MBA",
      "reports": ("suffix-or-name",)},
     {"given": "Marie", "family": "DUPONT", "suffix": "do MBA",
      "reports": ("suffix-or-name",)}),
    ("mixed case is read after the peel", "DUPONT Van MBA", {},
     {"given": "Van", "family": "DUPONT", "suffix": "MBA"},
     {"given": "DUPONT", "family": "Van", "suffix": "MBA"}),
    ("a title fork on a word of the run is settled", "DEAN Hugo", {},
     {"given": "Hugo", "family": "DEAN", "reports": ()},
     {"given": "Hugo", "family": "DEAN", "reports": ("title-or-name",)}),
    ("a suffix fork on a word of the run is settled", "Hugo JUNIOR", {},
     {"given": "Hugo", "family": "JUNIOR", "reports": ()},
     {"given": "Hugo", "family": "JUNIOR", "reports": ("suffix-or-name",)}),
    ("a particle in capitals is a word of the run", "Ann ROSS de LA", {},
     {"given": "Ann", "family": "ROSS de LA"},
     {"given": "Ann", "middle": "de LA", "family": "ROSS"}),
    ("a listed suffix word peels", "Mary DUPONT JR", {},
     {"given": "Mary", "family": "DUPONT", "suffix": "JR"},
     {"given": "Mary", "family": "DUPONT JR"}),
    ("a numeral peels by its shape", "Mary DUPONT VI", {},
     {"given": "Mary", "family": "DUPONT", "suffix": "VI"},
     {"given": "Mary", "family": "DUPONT VI"}),
    ("a particle after the run ends no run", "Mary DUPONT de", {},
     {"given": "Mary", "middle": "de", "family": "DUPONT"},
     {"raises": "IndexError"}),
    ("the capitals are the family's source", "Mary DUPONT", {},
     {"given": "Mary", "family": "DUPONT",
      "sources": ("position", "shape")},
     {"given": "Mary", "family": "DUPONT",
      "sources": ("position", "position")}),
    ("P6's fold mark is cleared", "Mary DUPONT LA",
     {"name_order": FAMILY_FIRST},
     {"given": "Mary", "family": "DUPONT LA", "str": "DUPONT LA Mary"},
     {"given": "Mary", "family": "LA DUPONT", "str": "LA DUPONT Mary"}),
    ("two family names stand down", "Lucie Anne MARTIN",
     {"two_family_names": True},
     {"given": "Lucie", "middle": "Anne", "family": "MARTIN"},
     {"given": "Lucie", "family": "Anne MARTIN"}),
]


def _capitals_reading(text: str, extra: dict[str, object],
                      keys: set[str]) -> dict[str, object]:
    name = Parser(policy=Policy(capitals_as_family=True, **extra)).parse(text)  # type: ignore[arg-type]
    got: dict[str, object] = {k: v for k, v in name.as_dict().items() if v}
    if "reports" in keys:
        got["reports"] = tuple(a.kind.value for a in name.ambiguities)
    if "sources" in keys:
        got["sources"] = tuple(t.reading.source.value for t in name.tokens
                               if t.reading is not None)
    if "str" in keys:
        got["str"] = str(name)
    if "patronymic" in keys:
        got["patronymic"] = name.patronymic
    return got


@pytest.mark.parametrize("guard,text,extra,guarded,unguarded",
                         _CAPITALS_GUARDS,
                         ids=[row[0] for row in _CAPITALS_GUARDS])
def test_each_capitals_condition_decides_a_recorded_name(
        guard: str, text: str, extra: dict[str, object],
        guarded: dict[str, object], unguarded: dict[str, object]) -> None:
    assert guarded != unguarded, guard
    assert _capitals_reading(text, extra, set(guarded)) == guarded


def test_the_capitals_switch_is_off_by_default() -> None:
    assert parse("DUPONT Mary").given == "DUPONT"
    assert parse("Hugo LAC").suffix == "LAC"


def test_a_conjunction_in_capitals_alone_is_no_run() -> None:
    # rules/O9's trim leaves nothing of a run that is one conjunction, so
    # the name reads as it does with the switch off
    text = "Mary AND Smith"
    on = Parser(policy=Policy(capitals_as_family=True)).parse(text)
    assert on.as_dict() == parse(text).as_dict()



def test_the_switch_moves_no_patronymic_marker_into_the_family() -> None:
    # rules/O9's marker exclusion as an invariant over a grid rather than
    # one row (#659), both ways: under every patronymic rule and order,
    # where another capitals word could be the family, a word the rule
    # in force reads as a marker or a patronymic is in the family with
    # the switch on only where it is there with the switch off; and where
    # it is the only capitals word, it is the family.
    # Not "the family and the patronymic view share no word": R9 reads a
    # Turkic marker with the word before it whatever field that word is
    # in, so they share one with the switch off too (5,648 of this
    # grid's three-word rows, measured 2026-11-12), which is R9's, not
    # this switch's
    import itertools
    from nameparser._pipeline._vocab import (has_patronymic_ending,
                                             is_capitals_word,
                                             is_patronymic_marker)
    words = ["ALIYEV", "Ilham", "Heydar", "OGLU", "oglu", "QIZI", "OĞLU",
             "ИВАНОВ", "Иван", "ИВАНОВИЧ", "Иванович", "bin", "BIN",
             "ABRAMOVICH", "АБРАМОВИЧ", "Roman"]
    rule_sets = [frozenset({PatronymicRule.TURKIC}),
                 frozenset({PatronymicRule.EAST_SLAVIC}),
                 frozenset(PatronymicRule)]

    def markers(family: str, rules: frozenset[PatronymicRule]) -> set[str]:
        return {w for w in family.split()
                if PatronymicRule.TURKIC in rules and is_patronymic_marker(w)
                or PatronymicRule.EAST_SLAVIC in rules
                and has_patronymic_ending(w)}

    pairs = [(Parser(policy=Policy(capitals_as_family=True,
                                   patronymic_rules=rules, name_order=order)),
              Parser(policy=Policy(patronymic_rules=rules,
                                   name_order=order)), rules)
             for rules in rule_sets
             for order in (GIVEN_FIRST, FAMILY_FIRST,
                           FAMILY_FIRST_GIVEN_LAST)]
    moved = []
    kept = []
    for n in (2, 3):
        for combo in itertools.permutations(words, n):
            text = " ".join(combo)
            capitals = [w for w in combo if is_capitals_word(w)]
            # mixed as the rule reads it: a lowercase particle is none
            mixed = any(any(c.islower() for c in w)
                        for w in combo if w != "bin")
            for on, off, rules in pairs:
                family = on.parse(text).family
                # where another capitals word, no marker and no particle,
                # is left to be the family, no marker enters it
                others = [w for w in capitals
                          if not markers(w, rules) and w != "BIN"]
                if others and not (markers(family, rules)
                                   <= markers(off.parse(text).family,
                                              rules)):
                    moved.append((text, on.policy))
                # the other direction: a name whose only capitals word is
                # spelled as a marker keeps it as the family, nothing
                # else being left to be one
                if (mixed and len(capitals) == 1
                        and markers(capitals[0], rules)
                        and capitals[0] not in family.split()):
                    kept.append((text, on.policy))
    assert not moved, moved[:5]
    assert not kept, kept[:5]


#: rules/O9's accepted shapes found after the rule was frozen (decisions/O9,
#: 2026-11-12 RECORDED SHAPES): each row states the reading kept, so a
#: change that moves one is seen. (pack, text, expected fields); the
#: switch on beside the pack's patronymic rule.
_CAPITALS_ACCEPTED = [
    # a marker spelling with a credential ending the name: the credential
    # counts as a capitals word left before the peel takes it
    (locales.RU, "ABRAMOVICH Roman MBA",
     {"given": "ABRAMOVICH", "middle": "Roman", "family": "MBA",
      "suffix": ""}),
    # the boundary: a comma before it, or a surname no rule reads
    (locales.RU, "ABRAMOVICH Roman, MBA",
     {"given": "Roman", "family": "ABRAMOVICH", "suffix": "MBA"}),
    (locales.RU, "IVANOV Roman MBA",
     {"given": "Roman", "family": "IVANOV", "suffix": "MBA"}),
    # O2's three-word reading yields to the capitals
    (locales.TR_AZ, "Aidai MEDERBEK kyzy",
     {"given": "Aidai", "middle": "kyzy", "family": "MEDERBEK",
      "patronymic": "MEDERBEK kyzy"}),
    (locales.TR_AZ, "Aidai Mederbek KYZY",
     {"given": "Aidai", "middle": "Mederbek", "family": "KYZY",
      "patronymic": "Mederbek KYZY"}),
    # the four-word shape the parliaments write is unchanged
    (locales.TR_AZ, "ALIYEV Ali Ahmad oglu",
     {"given": "Ali", "middle": "Ahmad oglu", "family": "ALIYEV",
      "patronymic": "Ahmad oglu"}),
]


@pytest.mark.parametrize("pack, text, fields", _CAPITALS_ACCEPTED)
def test_the_capitals_switch_keeps_its_accepted_readings(
        pack: Locale, text: str, fields: dict[str, str]) -> None:
    on = Locale(code="capitals", lexicon=Lexicon.empty(),
                policy=PolicyPatch(capitals_as_family=True))
    got = parser_for(pack, on).parse(text)
    assert {f: getattr(got, f) for f in fields} == fields


#: rules/O2's three-word reading (#1187): each condition of the rule
#: with a row that reads the father's name and the marker as the family
#: where it holds and a row it fails on, so dropping any condition from
#: the rule fails one of the "positional" rows. (text, policy patch
#: beside TR_AZ's, expected family)
_TURKIC_THREE = [
    # the rule: three name words, the marker last, no comma, given first
    ("Бекмырза Чолпонбай уулу", None, "Чолпонбай уулу"),
    ("Dr. Aidai Mederbek kyzy Jr.", None, "Mederbek kyzy"),
    # the marker's spellings: one case, and decomposed (read NFC, #1316)
    ("AIDAI MEDERBEK KYZY", None, "MEDERBEK KYZY"),
    ("Ali Ahmad og\u0306lu", None, "Ahmad og\u0306lu"),
    ("Aidai “Ai” Mederbek kyzy", None, "Mederbek kyzy"),
    # three name words: two and five keep the marker alone
    ("Mederbek kyzy", None, "kyzy"),
    ("Aidai Bek Asel Mederbek kyzy", None, "kyzy"),
    # name words, not name units: a bound given name (rules/P5) is two
    ("Abdul Rahman Ahmad oglu", None, "oglu"),
    # the marker last: a marker in the middle leaves the family last
    ("Aidai kyzy Mederbek", None, "Mederbek"),
    # the family one word: a connective joins the family after the marker
    ("Ali Ahmad oglu y Vali", None, "oglu y Vali"),
    # no comma: a suffix comma and a family comma keep their reading
    ("Aidai Mederbek kyzy, PhD", None, "kyzy"),
    ("Mederbek, Aidai Asel kyzy", None, "Mederbek"),
    ("kyzy, Aidai Mederbek", None, "kyzy"),
    ("Asanov Bekov, Aidai Mederbek kyzy", None, "Asanov Bekov"),
    (", Aidai Mederbek kyzy", None, ""),
    # the given-first order: a declared family-first one stands (O1's scope)
    ("Aidai Mederbek kyzy", PolicyPatch(name_order=FAMILY_FIRST), "Aidai"),
    ("Aidai Mederbek kyzy", PolicyPatch(name_order=FAMILY_FIRST_GIVEN_LAST),
     "Aidai"),
    # the rows the gate decides: the marker in the family slot
    ("kyzy Mederbek Aidai", PolicyPatch(name_order=FAMILY_FIRST), "kyzy"),
    ("kyzy Aidai Mederbek", PolicyPatch(name_order=FAMILY_FIRST_GIVEN_LAST),
     "kyzy"),
]


@pytest.mark.parametrize("text, patch, family", _TURKIC_THREE)
def test_o2_three_words_ending_in_a_marker(text: str, patch: PolicyPatch | None,
                                           family: str) -> None:
    packs = [locales.TR_AZ] + ([Locale(code="order", lexicon=Lexicon.empty(),
                                       policy=patch)] if patch else [])
    assert parser_for(*packs).parse(text).family == family


def test_o2_three_words_reads_the_marker_last_after_o1() -> None:
    # with both rules on, O1 rotates a marker-first name; the three-word
    # reading must not then fold the patronymic into that family
    both = parser_for(locales.TR_AZ, locales.RU)
    for text, family, patronymic in (
            ("Уулу Аскар Бакытович", "Уулу", "Бакытович"),
            ("Kyzy Aigul Bakytovna", "Kyzy", "Bakytovna")):
        got = both.parse(text)
        assert (got.family, got.patronymic) == (family, patronymic), text
    assert both.parse("Бекмырза Чолпонбай уулу").family == "Чолпонбай уулу"


def test_o2_three_words_needs_the_turkic_rule() -> None:
    # the rule off: the default reads the marker alone as the family
    assert parse("Aidai Mederbek kyzy").family == "kyzy"
    # and the East Slavic rule alone does not read it
    assert parser_for(locales.RU).parse("Aidai Mederbek kyzy").family == "kyzy"


# -- one division for both writings (rules/O6, #1456, #1479) ------------

#: The family heads the two writings are compared over, each written
#: as the words before a family comma: a plain pair, a particle-led
#: family (P2's chain), a particle inside, two particle units, a saint
#: particle opening a unit (one surname, the vocabulary chaining it),
#: a hyphenated family of one word and a hyphen in either unit, a
#: connective (left whole, decisions/R10),
#: three words, an initial, a name a community gives every member, a
#: listed given name as the first word, a bound given-name word and
#: the word it completes (P5, P12), and one word.
_DIVISION_HEADS = (
    "García Márquez", "Vega Ruiz",
    "de la Vega Ruiz", "del Río Pérez", "van der Berg Smith",
    "Ruiz de la Vega", "Pérez del Valle",
    "de Miguel de la Vega",
    "Santa María López", "San Martín Pérez", "de la Santa Cruz",
    "García-López", "Sánchez-Cid Torres", "Torres Sánchez-Cid",
    "Ortega y Gasset",
    "García Márquez López", "de la Vega Ruiz Soto",
    "García M.", "Kaur Dhillon",
    "Martín López", "Jorge Flores",
    "عبد الله حسن", "حسن عبد الله", "Abu Bakr Siddiq", "abdul Rahman Khan",
    "bin Abd Rahman",
    "García",
)
#: The given names: plain, two words, behind a title, and the given
#: names rules/P10 completes behind a particle.
_DIVISION_GIVENS = ("Juan", "Ana María", "Dr. Juan", "María del Carmen",
                    "María de los Ángeles")
_DIVISION_CONFIGS = {
    f"{label}-{order_name}": Parser(lexicon=base.lexicon,
                                    policy=dataclasses.replace(
                                        base.policy, name_order=order))
    for label, base in (("switch", Parser(policy=Policy(
                            two_family_names=True))),
                        ("es", parser_for(locales.ES)))
    for order_name, order in (("gf", GIVEN_FIRST), ("ff", FAMILY_FIRST),
                              ("ffgl", FAMILY_FIRST_GIVEN_LAST))
}


#: The spellings each pair is written in: as listed, wholly in
#: capitals, and decomposed (NFD), the spelling and encoding sweeps.
_DIVISION_SPELLINGS = (lambda text: text, str.upper,
                       lambda text: unicodedata.normalize("NFD", text))


def _division_pairs() -> list[tuple[str, str, str]]:
    """(config, comma writing, comma-less writing) for every head,
    given name and spelling: the comma-less writing puts the family
    where the config's order puts it, given-first at the end, else
    first."""
    pairs = []
    for config, parser in _DIVISION_CONFIGS.items():
        given_first = parser.policy.name_order[0] is Role.GIVEN
        for head in _DIVISION_HEADS:
            for given in _DIVISION_GIVENS:
                plain = (f"{given} {head}" if given_first
                         else f"{head} {given}")
                for spell in _DIVISION_SPELLINGS:
                    pairs.append((config, spell(f"{head}, {given}"),
                                  spell(plain)))
    return pairs


#: Each head's division where its two writings read the same family:
#: the surname units, or None where the family is left whole. Every
#: head is compared at least once, so none drops out of the grid.
_DIVISION_UNITS: dict[str, tuple[str, str] | None] = {
    "García Márquez": ("García", "Márquez"),
    "Vega Ruiz": ("Vega", "Ruiz"),
    "de la Vega Ruiz": ("de la Vega", "Ruiz"),
    "del Río Pérez": ("del Río", "Pérez"),
    "van der Berg Smith": ("van der Berg", "Smith"),
    "Ruiz de la Vega": ("Ruiz", "de la Vega"),
    "Pérez del Valle": ("Pérez", "del Valle"),
    "de Miguel de la Vega": ("de Miguel", "de la Vega"),
    "Santa María López": ("Santa María", "López"),
    "San Martín Pérez": ("San Martín", "Pérez"),
    "de la Santa Cruz": None,
    "García-López": None,
    "Sánchez-Cid Torres": ("Sánchez-Cid", "Torres"),
    "Torres Sánchez-Cid": ("Torres", "Sánchez-Cid"),
    "Ortega y Gasset": None,
    "García Márquez López": None,
    "de la Vega Ruiz Soto": None,
    "García M.": ("García", "M."),
    "Kaur Dhillon": None,
    "Martín López": ("Martín", "López"),
    "Jorge Flores": ("Jorge", "Flores"),
    # a bound given-name word counts with the word it completes, a P12
    # phrase with or without the tag group keeps where it joined, and
    # whether or not the bound word is also a particle
    "عبد الله حسن": ("عبد الله", "حسن"),
    "حسن عبد الله": ("حسن", "عبد الله"),
    "Abu Bakr Siddiq": ("Abu Bakr", "Siddiq"),
    "abdul Rahman Khan": ("abdul Rahman", "Khan"),
    # a particle the suffix word behind it stops ('abd') is no first unit
    "bin Abd Rahman": None,
    "García": None,
}


_DivisionReading = tuple[str, str, str, ParsedName, ParsedName]


def _read_division_pairs() -> list[_DivisionReading]:
    """Every pair of `_division_pairs`, both writings parsed."""
    readings = []
    for config, comma, plain in _division_pairs():
        parser = _DIVISION_CONFIGS[config]
        readings.append((config, comma, plain,
                         parser.parse(comma), parser.parse(plain)))
    return readings


@functools.cache
def _division_readings() -> tuple[_DivisionReading, ...]:
    """The grid parsed once, for the tests that read it unpatched; the
    negative control parses it again, under its patch."""
    return tuple(_read_division_pairs())


def _nfc_casefold(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


#: Comma heads the grid above cannot judge, each a refusal or a reading
#: whose comma-less twin reads another family, so the grid passes it
#: by: (parser, text, surname1, surname2). The refused rows read whole
#: on 6560abde too, the widened-check rule's rows; the dividing ones
#: are new (#1456).
def _switch(**policy: object) -> Parser:
    return Parser(policy=Policy(two_family_names=True, **policy))  # type: ignore[arg-type]


_COMMA_HEAD_ROWS = [
    # a word joined to the family from after the comma: P1's fold, P6
    (_switch(), "Smith, de Mesnil", "Smith de Mesnil", ""),
    (_switch(), "García López, Juan van", "van García López", ""),
    # a part whose script reads another order than the declared one
    # (W4) is left whole; where the two agree, or no order is keyed, it
    # divides; a Cyrillic part divides unless a pack keys its order
    (_switch(), "王 李, 小明", "王 李", ""),
    (_switch(), "김 이, 민준", "김 이", ""),
    (_switch(name_order=FAMILY_FIRST), "王 李, 小明", "王", "李"),
    (_switch(name_order=FAMILY_FIRST), "김 이, 민준", "김", "이"),
    (_switch(script_orders={}), "王 李, 小明", "王", "李"),
    (_switch(), "Иванов Петров, Иван", "Иванов", "Петров"),
    (parser_for(locales.MN, base=_switch()), "Батболд Дорж, Энх",
     "Батболд Дорж", ""),
    # a 间隔号 marks a transcription, so the script sets no order there
    (_switch(), "王·李, 小明", "王", "李"),
    # a unit of particles alone: two particles left whole, one ending
    # the family its second unit, as comma-less (`Juan García de`)
    (_switch(), "Smith van der, Juan", "Smith van der", ""),
    (_switch(name_order=FAMILY_FIRST), "Beethoven van, Ludwig",
     "Beethoven", "van"),
    # a bound word counts with the word it completes, but a unit holding
    # two name words besides is none (`named > 1`): the bound word
    # joined to a particle surname
    (_switch(), "Ahmad Abdul Rahman, Ali", "Ahmad", "Abdul Rahman"),
    (_switch(), "abdul de la Vega Pérez, Juan", "abdul de la Vega Pérez",
     ""),
    # a bound pair behind a particle is the particle's one word, so the
    # unit holds three (dcca25f4 left it whole)
    (_switch(), "de Umm Ali Hasan, Smith", "de Umm Ali", "Hasan"),
    # a particle a suffix-tagged word stops is no first unit (dcca25f4
    # read 'de' | 'V')
    (_switch(), "de V, Ali", "de V", ""),
    (_switch(), "García Márquez López, Ana", "García Márquez López", ""),
    # titles, a title/suffix dual, a suffix and a title-particle head
    (_switch(), "Dr. Sr. García López, Ana", "García", "López"),
    (_switch(), "García Márquez Jr., Juan", "García", "Márquez"),
    (_switch(), "García Márquez, Juan, Jr.", "García", "Márquez"),
    (_switch(), "Freiherr von Berg Schmidt, Hans", "Freiherr von Berg",
     "Schmidt"),
    (_switch(), "St. John Smith, Mary", "St. John", "Smith"),
    # the CS pack turns the switch on as ES does
    (parser_for(locales.CS), "Novák Svoboda, Jan", "Novák", "Svoboda"),
]


@pytest.mark.parametrize("parser,text,surname1,surname2", _COMMA_HEAD_ROWS,
                         ids=[row[1] for row in _COMMA_HEAD_ROWS])
def test_a_comma_head_divides_or_stays_whole(
        parser: Parser, text: str, surname1: str, surname2: str) -> None:
    name = parser.parse(text)
    assert (name.surname1, name.surname2) == (surname1, surname2)


def test_each_head_divides_as_recorded_in_both_writings() -> None:
    assert tuple(_DIVISION_UNITS) == _DIVISION_HEADS
    read: dict[str, set[tuple[str, str] | None]] = {}
    for _, comma, _, a, b in _division_readings():
        if a.family != b.family:
            continue
        seen = read.setdefault(_nfc_casefold(comma.split(",")[0]), set())
        for name in (a, b):
            seen.add((_nfc_casefold(name.surname1),
                      _nfc_casefold(name.surname2))
                     if name.surname2 else None)
    expected: dict[str, set[tuple[str, str] | None]] = {}
    for head, units in _DIVISION_UNITS.items():
        expected[head.casefold()] = {
            None if units is None
            else (units[0].casefold(), units[1].casefold())}
    assert read == expected


def _division_disagreements(readings: Sequence[_DivisionReading],
                            ) -> tuple[int, list[tuple[str, ...]]]:
    """How many pairs read the same family in both writings, and those
    whose surname views differ there."""
    same = 0
    differ: list[tuple[str, ...]] = []
    for config, comma, plain, a, b in readings:
        if a.family != b.family:
            continue
        same += 1
        if (a.surname1, a.surname2) != (b.surname1, b.surname2):
            differ.append((config, comma, a.surname1, a.surname2,
                           plain, b.surname1, b.surname2))
    return same, differ


#: The pairs whose two writings read one family, and, the negative
#: control, how many of them disagree with the family comma's division
#: switched off (`_divide_comma_family` a no-op): the comma-less side
#: still divides, so every pair it divides disagrees. Measured on the
#: tree that added the division (#1456, #1479); on 6560abde, before
#: it, the same grid disagreed in 941 pairs, the comma-less side of a
#: particle-led and a P10 family undivided too (a dated figure). Re-take
#: the first two when the grid moves. 1659 and 1241 until #1464, whose
#: Latin bound pair joined past the first name word (rules/P12) read 18
#: more pairs' two writings one family, each divided where the comma
#: divides it.
_DIVISION_SAME_FAMILY = 1677
_DIVISION_UNGUARDED = 1259


def test_both_writings_of_one_family_read_the_same_units() -> None:
    """O6 (two family names): the two writings of one family give the
    same units, with and without a family comma, wherever they read the same
    family, over every head, given name, spelling, order and the bare
    switch and locales.ES (#1456, #1479)."""
    same, differ = _division_disagreements(_division_readings())
    assert same == _DIVISION_SAME_FAMILY
    assert differ == []


def test_both_writings_disagree_with_the_comma_division_off(
        monkeypatch: pytest.MonkeyPatch) -> None:
    # the recorded negative control for the test above
    monkeypatch.setattr(_post_rules, "_divide_comma_family",
                        lambda state, tokens, family, turkic: None)
    same, differ = _division_disagreements(_read_division_pairs())
    assert (same, len(differ)) == (_DIVISION_SAME_FAMILY,
                                   _DIVISION_UNGUARDED)
