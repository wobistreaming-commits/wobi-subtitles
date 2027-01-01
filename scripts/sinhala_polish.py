"""
Spoken Sinhala (Kathana Bhashawa) post-processor and mobile subtitle wrapper.

Designed specifically for movie & TV dialogue subtitles:
- Preserves Unicode Zero-Width Joiner (ZWJ, U+200D) required by Sinhala conjuncts (rakaransaya, yansaya).
- Uses safe whitespace/punctuation boundary patterns so partial words are never corrupted.
- Converts common stiff formal/literary (likhita) verb endings and pronouns into natural spoken Sinhala.
- Wraps lines cleanly into balanced <= 2 lines for mobile players.
"""

from __future__ import annotations

import re
import unicodedata
from typing import List, Tuple

ZWJ = "\u200d"
ZWNJ = "\u200c"

# Exact word-boundary helper for Sinhala script + ASCII punctuation.
# Python's \b breaks around Sinhala combining vowel signs (pili), so we anchor
# explicitly on start/end of string or whitespace / common punctuation.
_L = r"(?:^|(?<=[\s\"'“”‘’(\[{—–\uE001-]))"
_R = r"(?=$|[\s\"'“”‘’)\]}.,!?;:…—–\uE000-])"

# Ordered rules: specific multi-word phrases first, then exact words/endings.
_SPOKEN_RULES: List[Tuple[re.Pattern[str], str]] = [
    # Common stiff movie-dialogue phrases -> natural spoken Sinhala
    (re.compile(_L + r"ඔබට කුමක්ද අවශ්‍ය" + _R), "ඔයාට මොකක්ද ඕනේ"),
    (re.compile(_L + r"කුමක්ද සිදු ?වන්නේ" + _R), "මොකක්ද වෙන්නේ"),
    (re.compile(_L + r"කුමක්ද සිදු ?වූයේ" + _R), "මොකක්ද වුණේ"),
    (re.compile(_L + r"කුමක් සිදු ?වූයේද" + _R), "මොකක්ද වුණේ"),
    (re.compile(_L + r"එසේ නොවේද" + _R), "එහෙම නේද"),
    (re.compile(_L + r"එය එසේය" + _R), "ඔව්, එහෙමයි"),
    (re.compile(_L + r"එය කළ නොහැකිය" + _R), "ඒක කරන්න බෑ"),
    (re.compile(_L + r"මට කළ නොහැකිය" + _R), "මට කරන්න බෑ"),
    (re.compile(_L + r"මට නොහැකිය" + _R), "මට බෑ"),
    (re.compile(_L + r"ඔබට කළ හැකිද" + _R), "ඔයාට පුළුවන්ද"),
    (re.compile(_L + r"මට සමාවන්න" + _R), "සමාවෙන්න"),
    (re.compile(_L + r"ස්තූතිවන්ත වෙමි" + _R), "බොහොම ස්තූතියි"),
    (re.compile(_L + r"කරුණාකර මට කියන්න" + _R), "කරුණාකරලා මට කියන්න"),
    (re.compile(_L + r"කිසිදු ගැටලුවක් නැත" + _R), "කිසි ප්‍රශ්නයක් නෑ"),
    (re.compile(_L + r"ගැටලුවක් නැත" + _R), "ප්‍රශ්නයක් නෑ"),
    (re.compile(_L + r"කිසිවක් නැත" + _R), "මුකුත් නෑ"),
    (re.compile(_L + r"කිසිවක් නොමැත" + _R), "මුකුත් නෑ"),
    (re.compile(_L + r"කවුරුත් නැත" + _R), "කවුරුත් නෑ"),
    (re.compile(_L + r"එහි නැත" + _R), "එතන නෑ"),
    (re.compile(_L + r"මෙහි එන්න" + _R), "මෙහෙ එන්න"),
    (re.compile(_L + r"මෙහි සිටින්න" + _R), "මෙතන ඉන්න"),
    (re.compile(_L + r"එහි යන්න" + _R), "එතනට යන්න"),
    (re.compile(_L + r"සිදු ?විය" + _R), "වුණා"),
    (re.compile(_L + r"සිදු ?වේ" + _R), "වෙනවා"),
    (re.compile(_L + r"සිදු ?වන්නේය" + _R), "වෙනවා"),
    (re.compile(_L + r"සිදු ?වනු ඇත" + _R), "වෙයි"),
    # Safe pronoun softening (strict word boundaries only!)
    (re.compile(_L + r"ඔබගේ" + _R), "ඔයාගේ"),
    (re.compile(_L + r"ඔබේ" + _R), "ඔයාගේ"),
    (re.compile(_L + r"ඔබට" + _R), "ඔයාට"),
    (re.compile(_L + r"ඔබව" + _R), "ඔයාව"),
    (re.compile(_L + r"ඔබෙන්" + _R), "ඔයාගෙන්"),
    (re.compile(_L + r"ඔබ" + _R), "ඔයා"),
    (re.compile(_L + r"මාගේ" + _R), "මගේ"),
    (re.compile(_L + r"ඔහුගේ" + _R), "එයාගේ"),
    (re.compile(_L + r"ඇයගේ" + _R), "එයාගේ"),
    (re.compile(_L + r"ඔවුන්ගේ" + _R), "එයාලගේ"),
    (re.compile(_L + r"ඔවුන්ට" + _R), "එයාලට"),
    # Stiff question & connector words -> spoken equivalents
    (re.compile(_L + r"කුමක්ද" + _R), "මොකක්ද"),
    (re.compile(_L + r"කුමක්" + _R), "මොකක්ද"),
    (re.compile(_L + r"කුමන" + _R), "මොන"),
    (re.compile(_L + r"කෙසේද" + _R), "කොහොමද"),
    (re.compile(_L + r"කොහිද" + _R), "කොහෙද"),
    (re.compile(_L + r"කවදාද" + _R), "කවදද"),
    (re.compile(_L + r"මන්ද" + _R), "ඇයි"),
    (re.compile(_L + r"එබැවින්" + _R), "ඒ නිසා"),
    (re.compile(_L + r"එහෙයින්" + _R), "ඒ නිසා"),
    (re.compile(_L + r"නමුත්" + _R), "හැබැයි"),
    (re.compile(_L + r"එසේ" + _R), "එහෙම"),
    (re.compile(_L + r"මෙසේ" + _R), "මෙහෙම"),
    (re.compile(_L + r"සමඟ" + _R), "එක්ක"),
    (re.compile(_L + r"සමග" + _R), "එක්ක"),
    (re.compile(_L + r"සඳහා" + _R), "වෙනුවෙන්"),
    (re.compile(_L + r"පිළිබඳව" + _R), "ගැන"),
    (re.compile(_L + r"පිළිබඳ" + _R), "ගැන"),
    (re.compile(_L + r"පසුව" + _R), "පස්සේ"),
    (re.compile(_L + r"පෙර" + _R), "කලින්"),
    (re.compile(_L + r"වහාම" + _R), "දැන්ම"),
    (re.compile(_L + r"අනිවාර්යයෙන්ම" + _R), "අනිවාර්යෙන්ම"),
    (re.compile(_L + r"සැබවින්ම" + _R), "ඇත්තටම"),
    (re.compile(_L + r"ඇත්තෙන්ම" + _R), "ඇත්තටම"),
    (re.compile(_L + r"කිසිසේත්" + _R), "කොහෙත්ම"),
    # Stiff formal negations & copulas
    (re.compile(_L + r"නොවේ" + _R), "නෙමෙයි"),
    (re.compile(_L + r"නොමැත" + _R), "නෑ"),
    (re.compile(_L + r"නැත" + _R), "නෑ"),
    (re.compile(_L + r"අවශ්‍යයි" + _R), "ඕනේ"),
    (re.compile(_L + r"අවශ්‍ය" + _R), "ඕනේ"),
    (re.compile(_L + r"හැකියි" + _R), "පුළුවන්"),
    (re.compile(_L + r"නොහැකිය" + _R), "බෑ"),
    (re.compile(_L + r"නොහැක" + _R), "බෑ"),
    (re.compile(_L + r"විය" + _R), "වුණා"),
    (re.compile(_L + r"ඇත" + _R), "තියෙනවා"),
    # High-frequency literary verb endings -> spoken Sinhala
    (re.compile(_L + r"කරන්නේය" + _R), "කරනවා"),
    (re.compile(_L + r"කරයි" + _R), "කරනවා"),
    (re.compile(_L + r"කළේය" + _R), "කළා"),
    (re.compile(_L + r"ගියේය" + _R), "ගියා"),
    (re.compile(_L + r"පැමිණියේය" + _R), "ආවා"),
    (re.compile(_L + r"පැමිණ" + _R), "ඇවිත්"),
    (re.compile(_L + r"සිටියේය" + _R), "හිටියා"),
    (re.compile(_L + r"සිටී" + _R), "ඉන්නවා"),
    (re.compile(_L + r"සිටිනවා" + _R), "ඉන්නවා"),
    (re.compile(_L + r"පවසයි" + _R), "කියනවා"),
    (re.compile(_L + r"පැවසුවේය" + _R), "කිව්වා"),
    (re.compile(_L + r"පැවසීය" + _R), "කිව්වා"),
    (re.compile(_L + r"කීවේය" + _R), "කිව්වා"),
    (re.compile(_L + r"බැලුවේය" + _R), "බැලුවා"),
    (re.compile(_L + r"දැක්කේය" + _R), "දැක්කා"),
    (re.compile(_L + r"දුටුවේය" + _R), "දැක්කා"),
    (re.compile(_L + r"ලැබුණේය" + _R), "ලැබුණා"),
    (re.compile(_L + r"සිතුවේය" + _R), "හිතුවා"),
    (re.compile(_L + r"සිතයි" + _R), "හිතනවා"),
    (re.compile(_L + r"සිතමි" + _R), "හිතනවා"),
    (re.compile(_L + r"දනිමි" + _R), "දන්නවා"),
    (re.compile(_L + r"නොදනිමි" + _R), "දන්නේ නෑ"),
    (re.compile(_L + r"යන්නෙමි" + _R), "යනවා"),
    (re.compile(_L + r"එන්නෙමි" + _R), "එනවා"),
    (re.compile(_L + r"කරන්නෙමි" + _R), "කරනවා"),
    (re.compile(_L + r"ගෙනෙනු" + _R), "ගේන්න"),
    (re.compile(_L + r"යමු" + _R), "යං"),
    # Fix repeated question/stop punctuation artifacts produced by NMT
    (re.compile(r"\s+([,.!?;:])"), r"\1"),
    (re.compile(r"([?!]){2,}"), r"\1"),
    (re.compile(r"\.{4,}"), "…"),
]

# Soft suffix cleanup for literary 3rd-person past/present endings ending with න්නේය / ේය / ීය
_SUFFIX_RULES: List[Tuple[re.Pattern[str], str]] = [
    (re.compile(r"([\u0D80-\u0DFF]+?)න්නේය(?=$|[\s\"'“”‘’)\]}.,!?;:…—–\uE000-])"), r"\1නවා"),
    (re.compile(r"([\u0D80-\u0DFF]+?)න්නේයැයි(?=$|[\s\"'“”‘’)\]}.,!?;:…—–\uE000-])"), r"\1නවා කියලා"),
    (re.compile(r"([\u0D80-\u0DFF]+?)වුවේය(?=$|[\s\"'“”‘’)\]}.,!?;:…—–\uE000-])"), r"\1වුවා"),
    (re.compile(r"([\u0D80-\u0DFF]+?)ුණේය(?=$|[\s\"'“”‘’)\]}.,!?;:…—–\uE000-])"), r"\1ුණා"),
    (re.compile(r"([\u0D80-\u0DFF]+?)ළේය(?=$|[\s\"'“”‘’)\]}.,!?;:…—–\uE000-])"), r"\1ළා"),
]

_HTML_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>")
_MULTISPACE_RE = re.compile(r"[ \t]{2,}")


def normalize_sinhala_unicode(text: str) -> str:
    """Normalize Sinhala text safely without stripping ZWJ (U+200D)."""
    if not text:
        return ""
    # NFC keeps Sinhala base chars and pili intact while leaving ZWJ/ZWNJ untouched.
    normalized = unicodedata.normalize("NFC", text)
    # Remove stray replacement characters or null bytes only.
    normalized = normalized.replace("\ufffd", "").replace("\x00", "")
    # Collapse duplicate ZWJ sequences that some tokenizers emit.
    normalized = re.sub(r"\u200d{2,}", ZWJ, normalized)
    return normalized


def polish_spoken_sinhala(text: str, enable_rules: bool = True) -> str:
    """
    Convert stiff literal Sinhala phrasing into natural movie-dialogue Sinhala.
    Preserves formatting tags (e.g. <i>...</i>) and leading dialogue dashes (- ).
    """
    cleaned = normalize_sinhala_unicode(text).strip()
    if not cleaned:
        return ""

    if not enable_rules:
        return cleaned

    lines_out: List[str] = []
    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        # Protect HTML tags while applying regex rules
        tags: List[str] = []

        def _stash_tag(match: re.Match[str]) -> str:
            idx = len(tags)
            tags.append(match.group(0))
            return f"\uE000{idx}\uE001"

        working = _HTML_TAG_RE.sub(_stash_tag, line)
        for pattern, replacement in _SPOKEN_RULES:
            working = pattern.sub(replacement, working)
        for pattern, replacement in _SUFFIX_RULES:
            working = pattern.sub(replacement, working)
        working = _MULTISPACE_RE.sub(" ", working).strip()

        for idx, tag in enumerate(tags):
            working = working.replace(f"\uE000{idx}\uE001", tag)

        lines_out.append(working)

    return "\n".join(lines_out)


def _visible_length(line: str) -> int:
    """Approximate visual character count ignoring HTML tags and ZWJ/ZWNJ."""
    no_tags = _HTML_TAG_RE.sub("", line)
    return sum(
        1
        for ch in no_tags
        if ch not in (ZWJ, ZWNJ) and unicodedata.category(ch) != "Mn"
    )


def wrap_subtitle_lines(text: str, max_line_chars: int = 42, max_lines: int = 2) -> str:
    """
    Balance subtitle text into at most 2 readable lines for mobile portrait/landscape screens.
    Preserves explicit multi-speaker lines starting with '- '.
    """
    cleaned = text.strip()
    if not cleaned:
        return ""

    existing_lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if len(existing_lines) >= 2 and any(ln.startswith("-") for ln in existing_lines):
        # Preserve multi-speaker dash layout
        return "\n".join(existing_lines[:3])

    flat = " ".join(existing_lines)
    if _visible_length(flat) <= max_line_chars or max_lines <= 1:
        return flat

    words = flat.split(" ")
    if len(words) < 2:
        return flat

    # Find the split point giving the most balanced two lines
    total_len = _visible_length(flat)
    target = total_len / 2.0
    best_idx = 1
    best_score = float("inf")
    running = 0
    for i in range(1, len(words)):
        running += _visible_length(words[i - 1]) + (1 if i > 1 else 0)
        left_len = running
        right_len = max(1, total_len - left_len - 1)
        overflow_penalty = 0
        if left_len > max_line_chars:
            overflow_penalty += (left_len - max_line_chars) * 3
        if right_len > max_line_chars:
            overflow_penalty += (right_len - max_line_chars) * 3
        # Slight bonus for splitting right after punctuation
        punct_bonus = -3 if words[i - 1].endswith((",", ";", ":", "—", "–", "-", ".", "?", "!")) else 0
        score = abs(left_len - target) + overflow_penalty + punct_bonus
        if score < best_score:
            best_score = score
            best_idx = i

    left = " ".join(words[:best_idx]).strip()
    right = " ".join(words[best_idx:]).strip()
    if not left or not right:
        return flat
    return f"{left}\n{right}"
