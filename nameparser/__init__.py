from nameparser._version import VERSION as VERSION
from nameparser._version import __version__ as __version__
__author__ = "Derek Gulbranson"
__author_email__ = 'derek73@gmail.com'
__license__ = "LGPL"
__url__ = "https://github.com/derek73/python-nameparser"

import importlib
from typing import TYPE_CHECKING

from nameparser._lexicon import Lexicon, LexiconReading
from nameparser._locale import Locale
from nameparser._parser import Parser, parse, parser_for
from nameparser._policy import (
    DEFAULT_NICKNAME_DELIMITERS,
    DEFAULT_SCRIPT_ORDERS,
    FAMILY_FIRST,
    FAMILY_FIRST_GIVEN_LAST,
    GIVEN_FIRST,
    UNSET,
    CapsSuffixes,
    PatronymicRule,
    Policy,
    PolicyPatch,
    Script,
)
from nameparser._types import (
    STABLE_TAGS,
    Ambiguity,
    AmbiguityKind,
    ParsedName,
    Reading,
    ReadingKind,
    ReadingSource,
    Role,
    Segmentation,
    Segmenter,
    Span,
    Token,
)

if TYPE_CHECKING:
    from nameparser._match import (
        CrossRoleMatch,
        MatchResult,
        Matching,
        Outcome,
        RoleMatch,
        Side,
    )
    from nameparser._suggest import (
        NameEvidence,
        SettingEvidence,
        Signal,
        Suggestion,
    )

#: The names of name matching and of the group suggester, each with the
#: module that holds it. No parse reads either module, so each loads at
#: the first use of one of its names (PEP 562) and not when the package
#: is imported (#1552): `Parser.matching` and `Parser.suggest` import
#: theirs at call time for the same reason.
_ON_FIRST_USE = {
    "CrossRoleMatch": "nameparser._match",
    "MatchResult": "nameparser._match",
    "Matching": "nameparser._match",
    "Outcome": "nameparser._match",
    "RoleMatch": "nameparser._match",
    "Side": "nameparser._match",
    "NameEvidence": "nameparser._suggest",
    "SettingEvidence": "nameparser._suggest",
    "Signal": "nameparser._suggest",
    "Suggestion": "nameparser._suggest",
}


if not TYPE_CHECKING:
    # hidden from a type checker, which reads the imports above: a
    # module __getattr__ it could see would type every misspelled
    # attribute of the package as `object` where it reports an error now
    def __getattr__(name: str) -> object:
        module_name = _ON_FIRST_USE.get(name)
        if module_name is None:
            raise AttributeError(
                f"module {__name__!r} has no attribute {name!r}")
        value: object = getattr(importlib.import_module(module_name), name)
        # cache: the next access skips __getattr__. Two threads racing
        # here bind the same object from the same module, so either
        # write stands.
        globals()[name] = value
        return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_ON_FIRST_USE))


__all__ = [
    "Span", "Role", "Token", "Ambiguity", "AmbiguityKind", "Reading",
    "ReadingKind", "ReadingSource", "ParsedName",
    "STABLE_TAGS", "Segmentation", "Segmenter",
    "Lexicon", "LexiconReading", "Policy", "PolicyPatch", "PatronymicRule", "Script", "UNSET",
    "CapsSuffixes",
    "GIVEN_FIRST", "FAMILY_FIRST", "FAMILY_FIRST_GIVEN_LAST",
    "DEFAULT_NICKNAME_DELIMITERS", "DEFAULT_SCRIPT_ORDERS", "Locale",
    "Parser", "parse", "parser_for",
    "Matching", "MatchResult", "RoleMatch", "CrossRoleMatch", "Outcome",
    "Side",
    "Suggestion", "NameEvidence", "SettingEvidence", "Signal",
]
