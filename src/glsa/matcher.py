import html
import re
from dataclasses import dataclass, field

from rapidfuzz import fuzz, process

STORE_URL = "https://store.steampowered.com"

# Threshold floor for very short normalized names. Token-sort ratios over short
# strings inflate (one-char diffs read as 90+%), causing false positives like
# Saros (PS5) → StarOS (Steam). Names this short must clear a higher bar.
SHORT_NAME_LEN = 6
SHORT_NAME_THRESHOLD = 92


@dataclass
class MatchResult:
    backloggd_name: str
    steam_app_id: int | None
    steam_name: str | None
    score: int  # 0-100
    matched: bool
    override: bool = False   # True if match came from overrides.json
    skipped: bool = False    # True if overrides.json says null (not on Steam)
    ambiguous: bool = False  # True if multiple Steam games share this name
    candidates: list[int] = field(default_factory=list)  # All app IDs for ambiguous matches

    @property
    def store_url(self) -> str | None:
        if self.steam_app_id:
            return f"{STORE_URL}/app/{self.steam_app_id}"
        return None


# Suffixes/words to strip for better matching
_STRIP_PATTERNS = re.compile(
    r"\b(goty|game of the year|definitive edition|remastered|"
    r"deluxe edition|complete edition|enhanced edition|"
    r"directors cut|director's cut|ultimate edition)\b",
    re.IGNORECASE,
)
_NON_ALNUM = re.compile(r"[^\w\s]")
_MULTI_SPACE = re.compile(r"\s+")

# Pattern for "Base Game: DLC/Subtitle" or "Base Game - DLC/Subtitle"
_DLC_SPLIT = re.compile(r"\s*[:.–—-]\s+")

# Pattern to detect sequel/prequel indicators: trailing numbers (2-9) or roman numerals
# Matches "Game 2", "Game II", "Game: Part III", etc.
_SEQUEL_PATTERN = re.compile(
    r"\b(2|3|4|5|6|7|8|9|ii|iii|iv|v|vi|vii|viii|ix|x)\b\s*$",
    re.IGNORECASE,
)

# Roman numeral → Arabic canonical form. Lets "Final Fantasy VII" and
# "Final Fantasy 7" both produce "7" so the sequel guard treats them as equal.
_ROMAN_TO_ARABIC = {
    "ii": "2", "iii": "3", "iv": "4", "v": "5",
    "vi": "6", "vii": "7", "viii": "8", "ix": "9", "x": "10",
}

# Trailing Roman numeral (II-X) anchored at end of string. Used during
# normalization to canonicalize "final fantasy vii" → "final fantasy 7" so
# the underlying token_sort_ratio reflects the Roman/Arabic equivalence too.
_TRAILING_ROMAN = re.compile(
    r"\b(ii|iii|iv|v|vi|vii|viii|ix|x)\b\s*$",
    re.IGNORECASE,
)

# CamelCase / intra-word capital boundary: lowercase letter followed by uppercase.
# Splitting here turns "StarOS" → "Star OS", recovering signal that "Saros" lacks.
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z])(?=[A-Z])")

# Run of 3+ single ASCII letters separated by whitespace, e.g. "f e a r" → "fear".
# Recovers acronym titles flattened by punctuation stripping (F.E.A.R., S.T.A.L.K.E.R.).
_SINGLE_LETTER_RUN = re.compile(r"(?:\b[a-z]\s+){2,}[a-z]\b")

# Standalone ampersand (whitespace on both sides). Only this form is treated
# as the word "and" — spacing around & is meaningful for some titles
# (e.g. "Slice & Dice" vs "Slice&Dice" are deliberately distinct games).
_STANDALONE_AMP = re.compile(r"\s+&\s+")


def _extract_sequel_number(name: str) -> str | None:
    """Extract trailing sequel/prequel number from a game name.

    Returns the Arabic-numeral canonical form (e.g., '2', '3', '7') for both
    Arabic and Roman trailing indicators, so "Final Fantasy VII" and
    "Final Fantasy 7" compare equal. None if the name doesn't end with one.
    """
    match = _SEQUEL_PATTERN.search(name)
    if not match:
        return None
    token = match.group(1).lower()
    return _ROMAN_TO_ARABIC.get(token, token)


def _compact_single_letter_runs(text: str) -> str:
    """Collapse runs of 3+ single letters separated by spaces into one token.

    "f e a r" → "fear", "s t a l k e r" → "stalker". The 3-letter minimum
    avoids false positives on short stretches like "x o" in unrelated titles.
    """
    return _SINGLE_LETTER_RUN.sub(lambda m: m.group().replace(" ", ""), text)


def _normalize(name: str) -> str:
    """Normalize a game name for fuzzy matching."""
    # Decode HTML entities Steam sometimes ships verbatim (&amp;, &trade;, &reg;).
    name = html.unescape(name)
    name = name.lower()
    # Treat standalone " & " as the word "and" ("Ratchet & Clank" → "ratchet and clank").
    # Non-standalone "&" (no surrounding spaces) is left to _NON_ALNUM stripping
    # so titles like "Slice & Dice" and "Slice&Dice" stay distinguishable.
    name = _STANDALONE_AMP.sub(" and ", name)
    name = _STRIP_PATTERNS.sub("", name)
    name = _NON_ALNUM.sub(" ", name)
    name = _MULTI_SPACE.sub(" ", name).strip()
    name = _compact_single_letter_runs(name)
    # Canonicalize trailing Roman numeral to Arabic so the fuzzy match itself
    # treats "final fantasy vii" and "final fantasy 7" as identical.
    name = _TRAILING_ROMAN.sub(
        lambda m: _ROMAN_TO_ARABIC.get(m.group(1).lower(), m.group(0)),
        name,
    )
    return name


def _camel_split(name: str) -> str:
    """Insert spaces at lowercase→uppercase boundaries (StarOS → Star OS)."""
    return _CAMEL_BOUNDARY.sub(" ", name)


def _generate_variants(name: str) -> list[str]:
    """Generate normalized variants of a name for matching.

    Always includes the standard normalized form. Adds:
      - a combined form for "Base: Subtitle" patterns
      - a camel-split form when the raw name contains a lowercase→uppercase
        boundary (StarOS, BioShock), so it can match against an opposite-side
        flat-cased counterpart correctly.
    """
    normalized = _normalize(name)
    variants = [normalized]

    # Camel-split variant. Applied to the raw name BEFORE lowercasing, since
    # the boundary signal is destroyed by lowercase().
    if _CAMEL_BOUNDARY.search(name):
        camel = _normalize(_camel_split(name))
        if camel and camel != normalized:
            variants.append(camel)

    # For "Game: Subtitle" patterns, also try the full combined form without separator
    parts = _DLC_SPLIT.split(name)
    if len(parts) >= 2:
        combined = _normalize(" ".join(parts))
        if combined and combined != normalized:
            variants.append(combined)

    return variants


def match_games(
    backloggd_names: list[str],
    steam_apps: dict[str, list[int]],
    threshold: int = 85,
    overrides: dict[str, int | None] | None = None,
    progress=None,
    overall_task=None,
    progress_description: str | None = None,
) -> list[MatchResult]:
    """Match Backloggd game names to Steam app IDs using fuzzy matching.

    steam_apps maps original-case Steam names → list of app IDs. The matcher
    derives normalized search variants from each Steam name internally.

    progress: an active rich.progress.Progress instance (optional).
    overall_task: task ID for the shared overall bar (advanced alongside the sub-task).
    progress_description: label shown on the sub-task bar.
    """
    overrides = overrides or {}

    # Build the search index. Each Steam name contributes one or more
    # normalized variants; we keep a parallel list for fuzzy lookup and a
    # mapping back to the original Steam name for app-ID resolution.
    search_keys: list[str] = []
    key_to_steam: dict[str, str] = {}
    for steam_name in steam_apps.keys():
        for variant in _generate_variants(steam_name):
            if not variant:
                continue
            if variant not in key_to_steam:
                search_keys.append(variant)
                key_to_steam[variant] = steam_name

    # Reverse map for looking up names by app ID
    id_to_name: dict[int, str] = {}
    for name, app_ids in steam_apps.items():
        for app_id in app_ids:
            id_to_name[app_id] = name

    # Set up progress tracking
    _task = None
    if progress is not None and progress_description:
        _task = progress.add_task(progress_description, total=len(backloggd_names))

    results: list[MatchResult] = []
    for bg_name in backloggd_names:
        # Check overrides first (case-insensitive lookup)
        override_val = _lookup_override(bg_name, overrides)
        if override_val is not None:
            app_id, found = override_val
            if not found:
                results.append(MatchResult(
                    backloggd_name=bg_name,
                    steam_app_id=None,
                    steam_name=None,
                    score=0,
                    matched=False,
                    override=True,
                    skipped=True,
                ))
                continue
            else:
                results.append(MatchResult(
                    backloggd_name=bg_name,
                    steam_app_id=app_id,
                    steam_name=id_to_name.get(app_id, f"App {app_id}"),
                    score=100,
                    matched=True,
                    override=True,
                ))
                continue

        # Try fuzzy matching with name variants
        best_match = None  # (search_key, score)
        best_score = 0
        bg_sequel = _extract_sequel_number(bg_name)

        for variant in _generate_variants(bg_name):
            match = process.extractOne(
                variant,
                search_keys,
                scorer=fuzz.token_sort_ratio,
                score_cutoff=0,
            )
            if match and match[1] > best_score:
                steam_name = key_to_steam[match[0]]
                steam_sequel = _extract_sequel_number(steam_name)

                # If Backloggd game has a clear sequel/prequel indicator (e.g., "3"),
                # only accept matches where the Steam game has the same indicator.
                # Roman/Arabic equivalence is handled by _extract_sequel_number,
                # so "Final Fantasy VII" vs "Final Fantasy 7" both yield "7".
                if bg_sequel and bg_sequel != steam_sequel:
                    # Penalize mismatched sequels heavily to deprioritize them
                    best_score = max(best_score, match[1] - 20)
                    continue

                best_match = match
                best_score = match[1]

        # Short normalized names are noisy under token_sort_ratio: a single-char
        # diff between 5-char strings reads as ~91%. Require a higher bar.
        bg_normalized = _normalize(bg_name)
        effective_threshold = threshold
        if len(bg_normalized) <= SHORT_NAME_LEN:
            effective_threshold = max(threshold, SHORT_NAME_THRESHOLD)

        if best_match and best_score >= effective_threshold:
            steam_name = key_to_steam[best_match[0]]
            app_ids = steam_apps[steam_name]
            is_ambiguous = len(app_ids) > 1

            results.append(MatchResult(
                backloggd_name=bg_name,
                steam_app_id=app_ids[0],
                steam_name=steam_name,
                score=int(best_score),
                matched=True,
                ambiguous=is_ambiguous,
                candidates=app_ids if is_ambiguous else [],
            ))
        else:
            score = int(best_match[1]) if best_match else 0
            steam_name = key_to_steam[best_match[0]] if best_match else None
            results.append(MatchResult(
                backloggd_name=bg_name,
                steam_app_id=None,
                steam_name=steam_name,
                score=score,
                matched=False,
            ))

        if _task is not None:
            progress.advance(_task)
        if overall_task is not None:
            progress.advance(overall_task)

    return results


def _lookup_override(
    name: str, overrides: dict[str, int | None]
) -> tuple[int | None, bool] | None:
    """Look up a name in overrides (case-insensitive). Returns (app_id, found) or None."""
    lower = name.lower()
    for key, val in overrides.items():
        if key.lower() == lower:
            if val is None:
                return (None, False)
            return (val, True)
    return None
