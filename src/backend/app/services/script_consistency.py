"""One word, one script: a letter of another Unicode script inside a word is a typing defect."""

import unicodedata
from collections.abc import Iterable
from itertools import groupby


def _scripts(word: str) -> list[str]:
    return [unicodedata.name(letter, "").split(" ")[0] for letter in word]


def _words(text: str) -> list[str]:
    return ["".join(chars) for is_word, chars in groupby(text, key=str.isalpha) if is_word]


def stable_for_preview(text: str) -> bool:
    """Later vocabulary can change a mixed-script word during final rendering."""
    return not any(unicodedata.category(char) in {"Cn", "Co", "Cs"} for char in text) and not any(
        len(set(_scripts(word))) > 1 for word in _words(text)
    )


def consistent_script(text: str, names: Iterable[str] = ()) -> str:
    """Replace a mixed-script word with the one single-script word of the same text or of a cast
    name that it equals letter by letter, the other-script letters aside («Eгор» → «Егор»)."""
    vocabulary = {w.casefold() for w in [*_words(text), *_words(" ".join(names))]
                  if len(set(_scripts(w))) == 1}

    def fixed(word: str) -> str:
        scripts = _scripts(word)
        if len(set(scripts)) < 2:
            return word
        major = max(set(scripts), key=scripts.count)
        matches = [w for w in vocabulary if len(w) == len(word) and _scripts(w)[0] == major and all(
            s != major or a.casefold() == b for a, b, s in zip(word, w, scripts, strict=True))]
        if len(matches) != 1:
            return word
        return "".join(b.upper() if a.isupper() else b for a, b in zip(word, matches[0], strict=True))

    # Unassigned, private-use and surrogate code points are never text (REPORT14 p7 U+5F7D9).
    text = "".join(char for char in text or "" if unicodedata.category(char) not in {"Cn", "Co", "Cs"})
    return "".join(fixed(part) if part.isalpha() else part
                   for _, chars in groupby(text, key=str.isalpha) for part in ["".join(chars)])


def foreign_script_intrusions(text: str, references: Iterable[str] = ()) -> list[str]:
    """Report words using scripts unsupported by the current scene and campaign context."""
    allowed = {script for reference in references for word in _words(reference)
               for script in _scripts(word)}
    return sorted({
        word for word in _words(text or "") if allowed and not set(_scripts(word)) <= allowed
    })
