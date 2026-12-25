# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 flxk1
"""A stdlib-only, deterministic recursive-descent parser for one English
prose sentence, compiled from and kept in sync with
``artifacts/grammar/deontic.ebnf`` (the ``modal_frame`` production appended
there for Phase 1).

    modal_frame = subject, modal_head, interposed*, negation?, action ;

``condition`` and ``exception`` are sibling constituents of the frame, never
nested inside it (``statement`` in the grammar). This module replaces the
regex "modal cue" table :mod:`deontic.prose` used to walk (Round 5 and
earlier): the productions are table-driven — every language-specific surface
(modal lexemes, interposed phrases, negation adverbs, condition/exception
leads, the exception content markers) is a JSON gazetteer under
``artifacts/gazetteer/``, not a hard-coded pattern. Regex is used only to
tokenise (:data:`_TOKEN_RE`); every decision after that — where the modal
head sits, what counts as interposed material, whether a negation adverb
follows, where the action span begins and ends, whether an exception clause
is present and how it classifies — is a walk over the token list against a
loaded table, never a compiled pattern search.

The single truth table the grammar dispatches into for the operator is
:data:`_NEGATED_MODAL`: ``(lexeme, negated) -> operator``. Mutating one cell
of that table changes the operator a matching sentence lowers to — the
mutation the conformance suite exercises (``tests/test_prose_grammar_dispatch.py``
and ``tests/test_prose_grammar_phrases.py``).

Every emitted field — operator, bearer, action, condition, exception_status —
carries a certainty in ``{CERTAIN, INFERRED, AMBIGUOUS}`` (:data:`CERTAINTY`).
A sentence the parser cannot ground abstains (accepted=False) with a typed
reason code (:data:`ABSTAIN_REASONS`); it never guesses. An exception clause
that is found but not resolvable to a local text (a cross-reference to
another article, or to law/statute outside the instrument) does not abstain
the whole sentence — only its own field carries the unresolved status: no
cross-reference resolver is built (out of scope), so ``EXCEPTION_XREF_UNRESOLVED``
/ ``EXCEPTION_EXTERNAL_UNRESOLVED`` are terminal, published statuses, not a
promise of a future resolution.

Standard library only.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .artifacts import load_json

__all__ = [
    "CERTAIN", "INFERRED", "AMBIGUOUS", "CERTAINTY",
    "ACTION_IMPLICIT", "NO_MODAL", "AMBIGUOUS_NEGATION", "AMBIGUOUS_SUBJECT",
    "ACTION_HEAD_INDETERMINATE",
    "EXCEPTION_XREF_UNRESOLVED", "EXCEPTION_EXTERNAL_UNRESOLVED",
    "CONDITION_ADVERBIAL_AMBIGUOUS", "SCOPE_STATEMENT", "ABSTAIN_REASONS",
    "NONE_DETECTED", "INTERNAL_PARSED", "EXCEPTION_STATUSES",
    "ProseFrame", "analyze", "classify_exception_status",
]

# ── certainty vocabulary ──────────────────────────────────────────────
CERTAIN = "CERTAIN"
INFERRED = "INFERRED"
AMBIGUOUS = "AMBIGUOUS"
CERTAINTY = (CERTAIN, INFERRED, AMBIGUOUS)

# ── typed abstention reason codes (per field) ──────────────────────────
ACTION_IMPLICIT = "ACTION_IMPLICIT"
NO_MODAL = "NO_MODAL"
AMBIGUOUS_NEGATION = "AMBIGUOUS_NEGATION"
AMBIGUOUS_SUBJECT = "AMBIGUOUS_SUBJECT"
EXCEPTION_XREF_UNRESOLVED = "EXCEPTION_XREF_UNRESOLVED"
EXCEPTION_EXTERNAL_UNRESOLVED = "EXCEPTION_EXTERNAL_UNRESOLVED"
CONDITION_ADVERBIAL_AMBIGUOUS = "CONDITION_ADVERBIAL_AMBIGUOUS"
ACTION_HEAD_INDETERMINATE = "ACTION_HEAD_INDETERMINATE"
SCOPE_STATEMENT = "SCOPE_STATEMENT"
ABSTAIN_REASONS = frozenset({
    ACTION_IMPLICIT, NO_MODAL, AMBIGUOUS_NEGATION, AMBIGUOUS_SUBJECT,
    EXCEPTION_XREF_UNRESOLVED, EXCEPTION_EXTERNAL_UNRESOLVED,
    CONDITION_ADVERBIAL_AMBIGUOUS, ACTION_HEAD_INDETERMINATE, SCOPE_STATEMENT,
})

# ── exception_status vocabulary (stored on the deontic coordinate, next to
#    the operator — see deontic.plane.claim_for / deontic.plane.read_polarity) ─
NONE_DETECTED = "none_detected"
INTERNAL_PARSED = "internal_parsed"
EXCEPTION_STATUSES = (NONE_DETECTED, INTERNAL_PARSED,
                      EXCEPTION_XREF_UNRESOLVED, EXCEPTION_EXTERNAL_UNRESOLVED)

# ── the grammar's one and only truth table: (lexeme, negated) -> operator ──
# The grammar dispatches into this table; it is not derived from a pattern.
_NEGATED_MODAL: dict[tuple[str, bool], str] = {
    ("shall", False): "O", ("shall", True): "F",
    ("must", False): "O", ("must", True): "F",
    ("may", False): "P", ("may", True): "F",
}

# ── tokeniser: the ONLY regex in this module; used for tokenisation only ──
# Digits are word tokens too (e.g. "Article 6"): a bare number embedded in a
# condition/exception span must not fall out of the token stream and truncate
# the slice that reconstructs the surface text.
_TOKEN_RE = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ0-9]+|[,;:()]")
_TRAIL = " \t\r\n.;:!?,"
_MAX_BEARER_WORDS = 6


@dataclass(frozen=True)
class Token:
    text: str
    start: int
    end: int
    is_word: bool

    @property
    def lower(self) -> str:
        return self.text.lower()


def _tokenize(text: str) -> list[Token]:
    out = []
    for m in _TOKEN_RE.finditer(text):
        t = m.group(0)
        out.append(Token(t, m.start(), m.end(), t[0].isalpha()))
    return out


def _load_gazetteer(name: str) -> dict:
    return load_json("gazetteer", f"{name}.json")


def _phrase_words(phrase: str) -> list[str]:
    return phrase.lower().split()


def _sorted_phrases(entries: list[dict], phrase_key: str = "phrase") -> list[tuple[list[str], dict]]:
    """Entries as (words, entry), longest phrase (most words) first."""
    out = [(_phrase_words(e[phrase_key]), e) for e in entries]
    out.sort(key=lambda pair: -len(pair[0]))
    return out


def _match_words_at(tokens: list[Token], i: int, words: list[str]) -> int | None:
    """``i + len(words)`` when ``tokens[i:]`` spells ``words`` (word tokens,
    case-insensitive, contiguous over word-kind tokens only); ``None`` else."""
    j = i
    for w in words:
        if j >= len(tokens) or not tokens[j].is_word or tokens[j].lower != w:
            return None
        j += 1
    return j


def _match_longest(tokens: list[Token], i: int,
                    ranked: list[tuple[list[str], dict]]) -> tuple[int, dict] | None:
    for words, entry in ranked:
        end = _match_words_at(tokens, i, words)
        if end is not None:
            return end, entry
    return None


def _has_verb_complement(tokens: list[Token], start: int, limit: int,
                          complement: dict) -> bool:
    """True iff ``tokens[start:limit]`` opens on an infinitival verb phrase:
    the first word token at or after ``start`` is, case-insensitively, a
    member of the closed ``complement["verbs"]`` positive list (see
    ``artifacts/gazetteer/complement_verbs.json``'s own ``describes`` field
    for the list and how it was derived), AND the SECOND word token (if
    any) is not one of the noun-marker words that signal the matched word's
    homograph NOUN reading instead ("entitled to TRANSFER OF the data",
    "entitled to ACCESS TO the file" — ``complement["noun_markers"]``
    plus the per-verb extras in ``complement["verb_specific_noun_markers"]``;
    same file, same field). A POSITIVE check, not a stoplist: an English
    infinitive complement is always the bare verb form, so a gerund
    ("receiving compensation"), a past participle ("paid annual leave") or
    a plain noun/adjective ("fair compensation", "data portability", "its
    own investigative powers") is rejected by construction — it is simply
    never spelled like a member of this list — rather than by a separate
    rule trying to recognise it. One bare word is enough ("to INTERVENE.",
    "to OBJECT.") when that word is itself a listed verb; no minimum word
    count is imposed."""
    word_idxs = [k for k in range(start, limit) if tokens[k].is_word]
    if not word_idxs:
        return False
    verb = tokens[word_idxs[0]].lower
    if verb not in complement["verbs"]:
        return False
    if len(word_idxs) < 2:
        return True
    following = tokens[word_idxs[1]].lower
    markers = set(complement["noun_markers"]) | set(
        complement["verb_specific_noun_markers"].get(verb, []))
    return following not in markers


def _match_longest_filtered(tokens: list[Token], i: int,
                             ranked: list[tuple[list[str], dict]],
                             complement: dict) -> tuple[int, dict] | None:
    """Like :func:`_match_longest`, but an entry carrying
    ``requires_verb_complement: true`` is only accepted when
    :func:`_has_verb_complement` holds for the span right after it;
    otherwise the search falls through to the next (shorter) ranked
    alternative at the SAME token position — the gazetteer's own
    longest-match-first dispatch, minus a match this entry's own semantics
    cannot support — UNLESS that entry also carries
    ``abstain_if_no_verb_complement: true`` ("shall have the power to"
    only), in which case the whole search at this position fails outright
    (``None``, no further ranked alternative tried): that entry's own
    shorter fallback ("shall" alone) does not abstain on its own terms the
    way the other five entries' fallbacks do, so falling through to it
    would reach a wrong accepted O/duty reading instead of abstaining. Used
    for modal_head matching only (interposed/exception/condition leads
    carry no such flag and are unaffected)."""
    for words, entry in ranked:
        end = _match_words_at(tokens, i, words)
        if end is None:
            continue
        if entry.get("requires_verb_complement") and not _has_verb_complement(
                tokens, end, len(tokens), complement):
            if entry.get("abstain_if_no_verb_complement"):
                return None
            continue
        return end, entry
    return None


def _skip_delimiters(tokens: list[Token], i: int) -> int:
    while i < len(tokens) and not tokens[i].is_word:
        i += 1
    return i


def _slice(text: str, tokens: list[Token], i: int, j: int) -> str:
    """The original substring spanning ``tokens[i:j]`` (inclusive start,
    exclusive end); ``""`` for an empty range."""
    if i >= j or i >= len(tokens) or j <= 0:
        return ""
    return text[tokens[i].start:tokens[j - 1].end].strip(_TRAIL).strip()


@dataclass(frozen=True)
class ProseFrame:
    """The parser's full result for one sentence: accepted fields with
    per-field certainty, or a typed abstention. Never a guess.

    Abstention is **per field**, not only per sentence: ``field_reasons`` maps
    a field name (``"operator"``, ``"bearer"``, ``"action"``, ``"action_head"``,
    ``"exception_status"``) to the typed reason that field could not be
    resolved, for exactly the fields that failed — a field absent from
    ``field_reasons`` is published with a real value. A sentence with a clear
    modal but an unclear bearer still yields ``operator`` (with
    ``field_reasons == {"bearer": AMBIGUOUS_SUBJECT}``): coverage is
    maximised per field, never collapsed to a single sentence-level guess.

    ``accepted`` stays the whole-frame predicate existing consumers already
    rely on (:mod:`deontic.prose`, :mod:`deontic.ledger`): ``True`` only when
    ``operator``, ``bearer`` and ``action`` all resolved (the three fields a
    :class:`~deontic.formula.DeonticFormula` requires); ``reason`` is then the
    first of those three field reasons found (operator, then bearer, then
    action — the same priority the pre-per-field grammar used), for a caller
    that only wants one code. A caller that wants every field's own outcome
    reads ``field_reasons`` directly, always populated regardless of
    ``accepted``.

    ``action_head`` is the governing verb's lemma (stdlib rule-based,
    deterministic — see ``deontic.prose_grammar._action_head``), published
    alongside ``action`` (the full span, unchanged); it abstains into
    ``field_reasons["action_head"]`` (reusing ``action``'s own reason when
    ``action`` itself abstained, or :data:`ACTION_HEAD_INDETERMINATE` when
    ``action`` resolved but no governing verb could be identified in it)
    rather than guess.
    """

    accepted: bool
    reason: str = ""
    operator: str = ""
    modal_lexeme: str = ""
    bearer: str = ""
    action: str = ""
    action_head: str = ""
    condition: str = ""
    exception: str = ""
    exception_status: str = NONE_DETECTED
    negated: bool = False
    certainty: dict[str, str] = field(default_factory=dict)
    field_reasons: dict[str, str] = field(default_factory=dict)


def classify_exception_status(exception_text: str) -> str:
    """The exception_status a clause's own text implies — a pure function of
    the text, so it agrees whether the clause came from the parser or from a
    published conformance vector. No cross-reference is resolved: an
    ``Article N`` / ``law`` marker only classifies the clause as unresolved.
    """
    if not (exception_text or "").strip():
        return NONE_DETECTED
    gaz = _load_gazetteer("exception")
    words = {w.lower() for w in re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿ§]+", exception_text)}
    if any(marker.rstrip(".") in words or marker in exception_text.lower()
           for marker in gaz["xref_markers"]):
        return EXCEPTION_XREF_UNRESOLVED
    if any(term in words for term in gaz["external_terms"]):
        return EXCEPTION_EXTERNAL_UNRESOLVED
    return INTERNAL_PARSED


def _suffix_lemma(word: str) -> str:
    """A deterministic, stdlib suffix-stripping fallback lemma for a surface
    verb form not in ``verb_lemma.json``'s ``lemma_exceptions`` table. Regular
    inflections only (3rd-person -s/-es, -ing gerund, -ed past), restoring a
    dropped silent 'e' and undoing a doubled final consonant where the plain
    suffix strip would otherwise leave a non-word; not general morphology —
    an irregular or unlisted verb falls back to itself unchanged rather than
    being guessed at further."""
    w = word.lower()
    vowels = "aeiou"

    def _restore_e(stem: str) -> str:
        if len(stem) >= 2 and stem[-1] == stem[-2] and stem[-1] not in vowels:
            return stem[:-1]
        if stem and stem[-1] not in vowels and len(stem) >= 2 and stem[-2] in vowels \
                and not stem.endswith(("ss", "ll", "ff", "ck", "ng", "sh", "ch", "x")):
            return stem + "e"
        return stem

    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    if w.endswith("ing") and len(w) > 5:
        return _restore_e(w[:-3])
    if w.endswith("ed") and len(w) > 4:
        return _restore_e(w[:-2])
    if w.endswith("es") and len(w) > 4 and w[:-2].endswith(("s", "x", "z", "ch", "sh")):
        return w[:-2]
    if w.endswith("s") and len(w) > 3 and not w.endswith("ss"):
        return w[:-1]
    return w


def _action_head(action_text: str) -> tuple[str, str]:
    """The governing verb's lemma for a resolved ``action`` span, or an
    abstention reason. Stdlib rule-based and deterministic: skip a leading run
    of fixed manner/temporal adverbs (``verb_lemma.json``'s ``skip_leading`` —
    not a compiled pattern), then take the first remaining word token as the
    governing verb (the action span always opens on the matrix verb — a
    subordinate clause's own verb, e.g. the ``is disclosed`` inside ``ensure
    that the data is disclosed``, is never the head: the production never
    walks into the complement). A two-word phrasal lead ("carries out",
    "sets out") is tried before the single word. Returns ``("", reason)``
    when no word token opens the (possibly adverb-trimmed) span, or when the
    resolved lemma is itself a closed-class function word
    (``function_words.json``'s ``stoplist``) — a defensive backstop, kept
    independent of the grammar productions that are meant to keep such a word
    from ever opening the action span in the first place: this fallback never
    publishes a determiner/negator/coordinator/copula as if it were a
    governing verb."""
    gaz = _load_gazetteer("verb_lemma")
    skip = set(w.lower() for w in gaz["skip_leading"])
    exceptions = gaz["lemma_exceptions"]
    stoplist = set(w.lower() for w in _load_gazetteer("function_words")["stoplist"])
    words = [w for w in re.findall(r"[A-Za-zÀ-ÖØ-öø-ÿ]+", action_text)]
    i = 0
    while i < len(words) and words[i].lower() in skip:
        i += 1
    if i >= len(words):
        return "", ACTION_HEAD_INDETERMINATE
    if i + 1 < len(words):
        two = f"{words[i].lower()} {words[i + 1].lower()}"
        if two in exceptions:
            lemma = exceptions[two]
            return ("", ACTION_HEAD_INDETERMINATE) if lemma in stoplist else (lemma, "")
    head = words[i].lower()
    lemma = exceptions[head] if head in exceptions else _suffix_lemma(head)
    if lemma in stoplist:
        return "", ACTION_HEAD_INDETERMINATE
    return lemma, ""


def _find_condition_lead(text: str, tokens: list[Token]) -> tuple[str, int]:
    """A sentence-initial condition clause up to the first top-level comma.

    Returns ``(condition_text, token_index_after_comma)``; ``("", 0)`` when
    no condition lead opens the sentence. Most leads are stripped from the
    published condition ("if X," -> condition "X" — condition.json's default,
    ``keep_lead`` absent/false); a lead marked ``keep_lead: true`` publishes
    its own words AS PART OF the condition, because the lead itself carries
    content a stripped reading would lose or leave empty (see
    ``artifacts/gazetteer/condition.json``'s ``describes`` for why: "at the
    request of"/"upon the request of" name a request, not only the party;
    "in such a case" is anaphoric and would otherwise publish an empty
    condition indistinguishable from an unconditional duty).
    """
    if not tokens:
        return "", 0
    gaz = _load_gazetteer("condition")
    ranked = _sorted_phrases(gaz["lead_phrases"])
    m = _match_longest(tokens, 0, ranked)
    if m is None:
        return "", 0
    lead_end, entry = m
    start = 0 if entry.get("keep_lead") else lead_end
    for k in range(lead_end, len(tokens)):
        if tokens[k].text == ",":
            cond = _slice(text, tokens, start, k)
            return cond, k + 1
    return "", 0


def _find_condition_tail(text: str, tokens: list[Token], start: int, end: int) -> tuple[int, str, bool]:
    """A trailing condition clause within ``tokens[start:end]`` (the action
    span). Returns ``(new_end, condition, ambiguous)``: ``ambiguous=True``
    means the tail is present but not safely a condition (abstain rather
    than guess), matching the whole-frame abstention this always causes.
    """
    gaz = _load_gazetteer("condition")
    leads = {w for p in gaz["tail_leads"] for w in [p.split()[0]]}
    embedded_markers = set(_load_gazetteer("lexicon")["embedded_markers"])
    clause_verbs = set(_load_gazetteer("lexicon")["clause_verbs"])
    for k in range(start, end):
        if tokens[k].is_word and tokens[k].lower in leads:
            tail_words = {t.lower for t in tokens[k:end] if t.is_word}
            before_words = {t.lower for t in tokens[start:k] if t.is_word}
            if not (tail_words & clause_verbs) or (before_words & embedded_markers):
                return end, "", True
            cond = _slice(text, tokens, k, end)
            return k, cond, False
    return end, "", False


def analyze(sentence: str) -> ProseFrame:
    """Parse one English sentence to a :class:`ProseFrame`.

    Deterministic and pure: no I/O, no randomness. Abstains (``accepted=False``)
    rather than emit a guess, per the shapes documented on :mod:`deontic.prose`.
    """
    if not isinstance(sentence, str):
        return ProseFrame(accepted=False, reason=NO_MODAL)
    text = sentence.strip().rstrip(_TRAIL)
    if not text:
        return ProseFrame(accepted=False, reason=NO_MODAL)

    tokens = _tokenize(text)

    condition, after_cond = _find_condition_lead(text, tokens)

    modal_gaz = _sorted_phrases(_load_gazetteer("modal_lexemes")["phrases"])
    complement_cue = _load_gazetteer("complement_verbs")
    complement = {
        "verbs": frozenset(w.lower() for w in complement_cue["verbs"]),
        "noun_markers": frozenset(w.lower() for w in complement_cue["noun_markers"]),
        "verb_specific_noun_markers": {
            k.lower(): frozenset(w.lower() for w in v)
            for k, v in complement_cue["verb_specific_noun_markers"].items()
        },
    }

    # earliest modal_head match over the (post-condition) token stream. An
    # entry carrying requires_verb_complement (e.g. "shall be entitled to")
    # whose complement does not pass _has_verb_complement is skipped in
    # favour of the next (shorter) ranked alternative at this SAME position
    # (or the whole position fails outright for "shall have the power to" —
    # see _match_longest_filtered's own docstring for why), so a position
    # with no acceptable match at all still moves the scan rightward exactly
    # as _match_longest did.
    found = None
    for i in range(after_cond, len(tokens)):
        m = _match_longest_filtered(tokens, i, modal_gaz, complement)
        if m is not None:
            end, entry = m
            found = (i, end, entry["lexeme"], entry.get("operator"), bool(entry.get("negates")))
            break
    if found is None:
        return ProseFrame(accepted=False, reason=NO_MODAL,
                          certainty={"operator": AMBIGUOUS})
    modal_start, modal_end, lexeme, forced_operator, forced_negates = found

    subject = _slice(text, tokens, after_cond, modal_start)

    # exception is a sibling constituent: locate it first over the whole
    # remainder, so the action span excludes it regardless of the frame walk.
    exception_gaz = _load_gazetteer("exception")
    exc_ranked = _sorted_phrases([{"phrase": p} for p in exception_gaz["lead_phrases"]])
    exc_start = len(tokens)
    for i in range(modal_end, len(tokens)):
        m = _match_longest(tokens, i, exc_ranked)
        if m is not None:
            exc_start = i
            break
    frame_end = exc_start
    exception = _slice(text, tokens, exc_start, len(tokens)) if exc_start < len(tokens) else ""
    if exception:
        # drop the lead phrase itself from the published exception text
        m = _match_longest(tokens, exc_start, exc_ranked)
        lead_end, _entry = m
        exception = _slice(text, tokens, lead_end, len(tokens))

    # interposed* and negation? — a mixed run of gazetteer interposed phrases,
    # single-word negation adverbs, and comma/paren delimiters, in whichever
    # order the surface holds them; the loop stops at the first token that
    # matches neither (that token opens `action`).
    interposed_gaz = _sorted_phrases(_load_gazetteer("interposed")["phrases"])
    negation_gaz = _load_gazetteer("negation")
    # 'adverbs' (Gate F's sync probe, tools/check_extraction.py, covers this
    # key against extraction.json) plus 'coordinated_negators' ("neither"
    # opening "neither disclose nor sell ..."), kept as a separate gazetteer
    # key on purpose — see negation.json's describes field.
    negation_adverbs = set(negation_gaz["adverbs"]) | set(negation_gaz.get("coordinated_negators", []))
    pos = modal_end
    negated = False
    negation_count = 0
    saw_interposed = False
    while pos < frame_end:
        skip = _skip_delimiters(tokens, pos)
        if skip > pos:
            pos = skip
            continue
        m = _match_longest(tokens, pos, interposed_gaz)
        if m is not None:
            end, entry = m
            if entry.get("negating"):
                negated = True
                negation_count += 1
            saw_interposed = True
            pos = end
            continue
        if tokens[pos].is_word and tokens[pos].lower in negation_adverbs:
            negated = True
            negation_count += 1
            pos += 1
            continue
        break

    # Scope/effect statement (constitutive, not a duty): a scope verb phrase
    # ("apply to", "apply where", "affect", "preclude", "be without prejudice
    # to", ... — artifacts/gazetteer/scope_verbs.json, the sole source of this
    # list) opening exactly where `action` would otherwise start. Such a
    # sentence states what an instrument/provision does or covers, not a
    # bearer's duty: operator, bearer, action and action_head all abstain
    # SCOPE_STATEMENT rather than lower the subject/verb surface into a
    # (misleading) O/F claim. Checked directly against the token stream at
    # `pos`, independent of whatever the exception-lead scan already did to
    # `frame_end` ("be without prejudice to" is also an exception.json lead
    # phrase; a scope match here always wins).
    scope_gaz = _load_gazetteer("scope_verbs")
    scope_ranked = _sorted_phrases([{"phrase": p} for p in scope_gaz["phrases"]])
    scope_match = _match_longest(tokens, pos, scope_ranked)
    if scope_match is not None:
        scope_end = scope_match[0]
        reasons = {
            "operator": SCOPE_STATEMENT, "bearer": SCOPE_STATEMENT,
            "action": SCOPE_STATEMENT, "action_head": SCOPE_STATEMENT,
        }
        # The exception scan above stays authoritative, except where the lead
        # it matched is the scope phrase itself ("be without prejudice to"
        # opening the scope verb): that span is the statement, not an exception.
        scope_exception = "" if pos <= exc_start < scope_end else exception
        scope_status = classify_exception_status(scope_exception)
        if scope_status not in (NONE_DETECTED, INTERNAL_PARSED):
            reasons["exception_status"] = scope_status
        return ProseFrame(
            accepted=False, reason=SCOPE_STATEMENT, operator="", modal_lexeme=lexeme,
            bearer="", action="", action_head="", condition=condition,
            exception=scope_exception, exception_status=scope_status, negated=False,
            certainty={
                "operator": AMBIGUOUS, "bearer": AMBIGUOUS, "action": AMBIGUOUS,
                "action_head": AMBIGUOUS, "condition": CERTAIN,
                "exception_status": CERTAIN if scope_status in (NONE_DETECTED, INTERNAL_PARSED)
                else AMBIGUOUS,
            },
            field_reasons=reasons,
        )

    action_end = frame_end
    new_end, tail_condition, ambiguous = _find_condition_tail(text, tokens, pos, action_end)
    if ambiguous:
        return ProseFrame(accepted=False, reason=CONDITION_ADVERBIAL_AMBIGUOUS,
                          certainty={"condition": AMBIGUOUS})
    if tail_condition:
        condition = f"{condition}; {tail_condition}" if condition else tail_condition
        action_end = new_end

    action = _slice(text, tokens, pos, action_end)

    lexicon = _load_gazetteer("lexicon")
    negative_determiner = lexicon["negative_determiner"]
    determiners = set(lexicon["determiners"])
    clause_markers = set(lexicon["clause_markers"])
    non_bearer = set(lexicon["non_bearer_subjects"])
    state_prefixes = [tuple(p) for p in lexicon["state_action_prefixes"]]

    # Abstention from here on is PER FIELD (operator, bearer, action —
    # action_head and exception_status besides), never a single sentence-wide
    # guess: a clear modal still yields `operator` even when the bearer or the
    # action cannot be grounded, each unresolved field recorded in
    # `field_reasons` with its own typed reason, so a consumer reading one
    # field never has to throw away another the sentence did answer.
    field_reasons: dict[str, str] = {}
    subject_words = subject.split()

    # A negative-quantifier subject lead ("none of", "neither" [the "Neither
    # X nor Y ..." coordination], "nobody", "no one" — negation.json's
    # subject_leads, longest phrase first) forces F exactly like a bare "no"
    # does, but never resolves to a bearer: unlike "No X ...", none of these
    # names a single noun phrase (a quantified set, an unresolved two-way
    # coordination, or a subject with no remaining noun phrase at all) — the
    # bearer field abstains (AMBIGUOUS_SUBJECT) rather than guess one side of
    # a coordination or a quantified set as if it were the bearer.
    subject_leads = sorted(
        negation_gaz.get("subject_leads", []),
        key=lambda e: -len(_phrase_words(e["phrase"])),
    )
    quantified_negative_subject = False
    for entry in subject_leads:
        lead_words = _phrase_words(entry["phrase"])
        if (len(subject_words) >= len(lead_words)
                and [w.lower() for w in subject_words[:len(lead_words)]] == lead_words):
            quantified_negative_subject = True
            break

    forced_prohibition = False
    if quantified_negative_subject:
        forced_prohibition = True
    elif subject_words and subject_words[0].lower() == negative_determiner:
        subject = " ".join(subject_words[1:])
        subject_words = subject.split()
        forced_prohibition = True

    bearer = ""
    if quantified_negative_subject:
        field_reasons["bearer"] = AMBIGUOUS_SUBJECT
    elif not subject:
        field_reasons["bearer"] = AMBIGUOUS_SUBJECT
    elif any(w.lower() in clause_markers for w in subject_words):
        field_reasons["bearer"] = AMBIGUOUS_SUBJECT
    elif subject.lower() in non_bearer:
        field_reasons["bearer"] = AMBIGUOUS_SUBJECT
    else:
        candidate = subject
        candidate_words = candidate.split()
        if candidate_words and candidate_words[0].lower() in determiners:
            candidate = " ".join(candidate_words[1:])
        if not candidate or len(candidate.split()) > _MAX_BEARER_WORDS:
            field_reasons["bearer"] = AMBIGUOUS_SUBJECT
        else:
            bearer = candidate

    action_words = [w.lower() for w in action.split()] if action else []
    action_is_state = any(
        tuple(action_words[:len(prefix)]) == prefix for prefix in state_prefixes
    ) if action_words else False
    if not action or action_is_state:
        field_reasons["action"] = ACTION_IMPLICIT
        published_action = ""
    else:
        published_action = action

    # Negation is counted from every source the surface can carry it in, not
    # just the adverb/interposed run between modal and action: a negative
    # determiner on the subject ("No processor ...") and a modal phrase that
    # itself already lexicalises a negated modal ("is prohibited from", "is
    # not permitted to" — any modal_lexemes.json entry with "negates": true)
    # each count as one negator too. Two or more negators in one frame ("shall
    # never not disclose ...", "is prohibited from not disclosing ...", "No
    # processor shall never ...") do not cancel to an affirmative by
    # convention here: the double negation is ambiguous on its face, so the
    # operator field abstains rather than collapsing to either polarity. This
    # check runs before any forced-operator assignment below — abstention
    # never gets pre-empted by a forced F/P dispatch.
    total_negators = negation_count
    if forced_negates:
        total_negators += 1
    if forced_prohibition:
        total_negators += 1

    operator = ""
    if total_negators >= 2:
        field_reasons["operator"] = AMBIGUOUS_NEGATION
    else:
        if forced_prohibition:
            operator = "F"
        elif forced_operator:
            operator = forced_operator
        else:
            operator = _NEGATED_MODAL.get((lexeme, negated))
        if operator is None:
            operator = ""
            field_reasons["operator"] = AMBIGUOUS_NEGATION

    if published_action:
        action_head, action_head_reason = _action_head(published_action)
    else:
        action_head, action_head_reason = "", field_reasons["action"]
    if action_head_reason:
        field_reasons["action_head"] = action_head_reason

    exception_status = classify_exception_status(exception)
    if exception_status not in (NONE_DETECTED, INTERNAL_PARSED):
        field_reasons["exception_status"] = exception_status

    # `accepted` is the whole-frame predicate pre-per-field consumers already
    # rely on: True only when the three fields a DeonticFormula requires
    # (operator, bearer, action) all resolved. `reason` is then the first of
    # those three field reasons, in the same operator > bearer > action
    # priority the grammar used before per-field abstention existed.
    accepted = not ({"operator", "bearer", "action"} & set(field_reasons))
    if accepted:
        reason = ""
    elif "operator" in field_reasons:
        reason = field_reasons["operator"]
    elif "bearer" in field_reasons:
        reason = field_reasons["bearer"]
    else:
        reason = field_reasons["action"]

    # Certainty is computed, not a hard-coded constant: a field is CERTAIN only
    # when its value came straight off a cue anchor (the subject immediately
    # before the modal head; a condition matched by a sentence-initial lead
    # phrase); a field reached by a weaker, non-anchoring route (the bearer
    # after stripping a negative determiner that itself carried the semantics
    # of the whole clause; a condition assembled from a trailing adverbial
    # lead rather than a sentence-initial cue) is INFERRED instead; a field
    # that could not be resolved at all is AMBIGUOUS.
    certainty = {
        "operator": AMBIGUOUS if "operator" in field_reasons else CERTAIN,
        "bearer": (AMBIGUOUS if "bearer" in field_reasons
                   else (INFERRED if forced_prohibition else CERTAIN)),
        "action": AMBIGUOUS if "action" in field_reasons else CERTAIN,
        "action_head": AMBIGUOUS if "action_head" in field_reasons else CERTAIN,
        "condition": INFERRED if tail_condition else CERTAIN,
        "exception_status": CERTAIN if exception_status in (NONE_DETECTED, INTERNAL_PARSED)
                            else AMBIGUOUS,
    }
    return ProseFrame(
        accepted=accepted, reason=reason, operator=operator, modal_lexeme=lexeme,
        bearer=bearer, action=published_action, action_head=action_head,
        condition=condition, exception=exception, exception_status=exception_status,
        negated=False, certainty=certainty, field_reasons=dict(field_reasons),
    )
