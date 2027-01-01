"""
Wobi Advanced English -> Natural Sinhala Subtitle Translator for GitHub Actions.

Dual-Engine Zero-Failover Pipeline:
1. Fast Parallel LLM Waterfall (when GEMINI_API_KEYS / OPENROUTER_API_KEY secrets are set):
   - Pass 1: Extracts character/relationship/tone glossary for consistent dialogue.
   - Pass 2: Translates 80-cue chunks in parallel with 5-cue read-only overlap context.
   - Strict JSON structured output (thinking disabled for minimum latency) + missing-ID retry.
   - Multi-key rotation + exponential backoff with jitter + automatic failover:
     gemini-2.5-flash-lite -> gemini-2.5-flash -> OpenRouter -> offline NLLB-200 CT2.
2. Offline Zero-API Open-Source Engine (Meta NLLB-200-distilled-600M via CTranslate2 int8):
   - 100% free, zero API keys, zero rate limits, zero 429/503 server-busy errors.
   - Smart mid-sentence cue joining + proportional timestamp-safe re-splitting.
   - Atomic placeholder protection for HTML tags (<i>, <b>) and speaker dashes (- ).
3. Spoken Sinhala (Kathana Bhashawa) Post-Processor:
   - Word-boundary-safe regex rules converting stiff literary (likhita) endings to spoken Sinhala.
   - Preserves Unicode ZWJ (U+200D) and wraps lines cleanly for mobile screens.
4. Chunk Checkpoint Cache + Exact Wobi si/manifest.json Generation.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

try:
    import requests
except ImportError:
    requests = None  # Allows offline unit tests without network deps

from sinhala_polish import polish_spoken_sinhala, wrap_subtitle_lines
from vtt_utils import (
    TranslationGroup,
    VttCue,
    build_translation_groups,
    build_vtt,
    parse_vtt,
    split_translation_proportionally,
    validate_vtt_sync,
    write_si_manifest,
)

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = Path(os.environ.get("GITHUB_WORKSPACE") or SCRIPT_DIR.parent).resolve()

_HTML_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>")
_MULTI_KEY_SPLIT_RE = re.compile(r"[\s,;]+")

SYSTEM_PROMPT_SPOKEN_SI = """You are an expert Sri Lankan movie & TV subtitle translator.
Translate English subtitle cues into natural, concise, SPOKEN Sinhala (කථන සිංහල) that sounds like real dialogue in a modern Sri Lankan film.

STRICT RULES:
1. Use natural spoken Sinhala ONLY (e.g. "ඔයාට මොකක්ද ඕනේ?", "ඒක කරන්න බෑ", "ඇත්තටම", "වුණා", "කිව්වා", "හිටියා", "නෙමෙයි").
2. NEVER use stiff textbook/literary (likhita) endings like -න්නේය, -විය, -කළේය, -ගියේය, -නොවේ, -කුමක්ද, -නැත.
3. Preserve emotional tone, slang, sarcasm, and respectful pronouns (sir/boss/elders) naturally using the provided glossary and previous context lines.
4. Keep English proper nouns, brand names, places, and well-known tech terms natural rather than awkwardly translating them.
5. Preserve inline HTML tags (like <i>...</i>) and leading dialogue dashes (- ) when present.
6. Keep translations concise and readable for mobile screens.
7. Output ONLY valid JSON matching the exact input IDs: [{"id": 1, "text": "..."}]. Do NOT drop, merge, or renumber any ID."""


def _log(msg: str) -> None:
    print(f"[wobi-si] {msg}", flush=True)


def _parse_api_keys(*env_names: str) -> List[str]:
    seen = set()
    keys: List[str] = []
    for name in env_names:
        raw = os.environ.get(name, "").strip()
        if not raw:
            continue
        for token in _MULTI_KEY_SPLIT_RE.split(raw):
            clean = token.strip().strip('"').strip("'")
            if len(clean) >= 12 and clean not in seen:
                seen.add(clean)
                keys.append(clean)
    return keys


def _extract_json_array(raw_text: str) -> Optional[List[Dict[str, Any]]]:
    """Robustly parse a JSON array even if a fallback model adds markdown fences."""
    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            return [x for x in parsed if isinstance(x, dict)]
        if isinstance(parsed, dict):
            for key in ("items", "translations", "cues", "data", "result"):
                val = parsed.get(key)
                if isinstance(val, list):
                    return [x for x in val if isinstance(x, dict)]
    except json.JSONDecodeError:
        pass
    match = re.search(r"\[[\s\S]*\]", text)
    if match:
        try:
            parsed = json.loads(match.group(0))
            if isinstance(parsed, list):
                return [x for x in parsed if isinstance(x, dict)]
        except json.JSONDecodeError:
            return None
    return None


def _protect_tags(text: str) -> Tuple[str, List[str]]:
    """Replace HTML tags with numeric placeholders safe for NMT tokenizers."""
    tags: List[str] = []

    def _stash(match: re.Match[str]) -> str:
        idx = len(tags)
        tags.append(match.group(0))
        return f" __T{idx}__ "

    protected = _HTML_TAG_RE.sub(_stash, text)
    return re.sub(r"\s{2,}", " ", protected).strip(), tags


def _restore_tags(text: str, tags: List[str]) -> str:
    out = text
    for idx, tag in enumerate(tags):
        # Allow NMT tokenizers that insert spaces inside placeholders
        out = re.sub(rf"\s*__\s*T\s*{idx}\s*__\s*", tag if tag.startswith("</") else f"{tag}", out, flags=re.IGNORECASE)
    return out.strip()


class CheckpointStore:
    """Persists completed translated chunks so interrupted runs resume instantly."""

    def __init__(self, checkpoint_dir: Path, source_hash: str) -> None:
        self.path = checkpoint_dir / f"{source_hash}.json"
        self.lock = threading.Lock()
        self.data: Dict[str, str] = {}
        checkpoint_dir.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data = {str(k): str(v) for k, v in loaded.items()}
            except (OSError, json.JSONDecodeError):
                self.data = {}

    def get_many(self, ids: Sequence[int]) -> Tuple[Dict[int, str], List[int]]:
        found: Dict[int, str] = {}
        missing: List[int] = []
        with self.lock:
            for cid in ids:
                key = str(cid)
                if key in self.data:
                    found[cid] = self.data[key]
                else:
                    missing.append(cid)
        return found, missing

    def put_many(self, updates: Dict[int, str]) -> None:
        if not updates:
            return
        with self.lock:
            for cid, val in updates.items():
                self.data[str(cid)] = val
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)

    def clear(self) -> None:
        with self.lock:
            if self.path.exists():
                self.path.unlink(missing_ok=True)


class OfflineNllbTranslator:
    """
    100% open-source, zero-API-key, zero-rate-limit translator powered by
    Meta NLLB-200-distilled-600M quantized to int8 via CTranslate2.
    """

    MODEL_HF_ID = "facebook/nllb-200-distilled-600M"
    SRC_LANG = "eng_Latn"
    TGT_LANG = "sin_Sinh"

    def __init__(self, cache_dir: Path, batch_size: int = 32, beam_size: int = 2) -> None:
        self.cache_dir = cache_dir
        self.ct2_dir = cache_dir / "nllb-200-distilled-600m-ct2-int8"
        self.batch_size = max(1, batch_size)
        self.beam_size = max(1, beam_size)
        self._lock = threading.Lock()
        self._translator = None
        self._tokenizer = None

    def _ensure_loaded(self) -> None:
        if self._translator is not None and self._tokenizer is not None:
            return
        with self._lock:
            if self._translator is not None and self._tokenizer is not None:
                return
            import ctranslate2
            from transformers import AutoTokenizer

            self.cache_dir.mkdir(parents=True, exist_ok=True)
            model_bin = self.ct2_dir / "model.bin"
            if not model_bin.exists():
                _log(f"Converting {self.MODEL_HF_ID} to CTranslate2 int8 (one-time cached step)...")
                self.ct2_dir.mkdir(parents=True, exist_ok=True)
                subprocess.run(
                    [
                        "ct2-transformers-converter",
                        "--model",
                        self.MODEL_HF_ID,
                        "--quantization",
                        "int8",
                        "--output_dir",
                        str(self.ct2_dir),
                        "--force",
                    ],
                    check=True,
                )
                # Ensure tokenizer files live beside the converted model for fast reload.
                tok = AutoTokenizer.from_pretrained(self.MODEL_HF_ID, src_lang=self.SRC_LANG)
                tok.save_pretrained(str(self.ct2_dir))
                _log("NLLB-200 CT2 int8 model ready and cached.")

            cpu_count = os.cpu_count() or 2
            _log(f"Loading offline NLLB-200 CT2 int8 (cpus={cpu_count}, batch={self.batch_size}, beam={self.beam_size})...")
            self._tokenizer = AutoTokenizer.from_pretrained(str(self.ct2_dir), src_lang=self.SRC_LANG)
            self._translator = ctranslate2.Translator(
                str(self.ct2_dir),
                device="cpu",
                compute_type="int8",
                inter_threads=max(1, min(2, cpu_count // 2)),
                intra_threads=max(1, cpu_count),
            )

    def _translate_segment(self, text: str) -> str:
        results = self.translate_texts([text])
        return results[0] if results else text

    def translate_texts(self, texts: List[str]) -> List[str]:
        if not texts:
            return []
        self._ensure_loaded()
        assert self._translator is not None and self._tokenizer is not None

        # Preserve speaker dash prefixes line-by-line while keeping each line aligned.
        flat_items: List[Tuple[int, int, str, str, List[str]]] = []
        per_text_lines: List[List[str]] = []

        for t_idx, raw in enumerate(texts):
            lines = raw.splitlines() or [raw]
            per_text_lines.append([""] * len(lines))
            for l_idx, line in enumerate(lines):
                stripped = line.strip()
                prefix = ""
                if stripped.startswith(("- ", "– ", "— ")):
                    prefix = "- "
                    stripped = stripped[2:].strip()
                elif stripped.startswith("-") and len(stripped) > 1 and stripped[1].isalpha():
                    prefix = "- "
                    stripped = stripped[1:].strip()
                protected, tags = _protect_tags(stripped)
                flat_items.append((t_idx, l_idx, prefix, protected, tags))

        # Tokenize and translate in CPU-friendly batches
        non_empty = [item for item in flat_items if item[3]]
        translated_map: Dict[Tuple[int, int], str] = {}
        self._tokenizer.src_lang = self.SRC_LANG

        for start in range(0, len(non_empty), self.batch_size):
            batch = non_empty[start : start + self.batch_size]
            batch_tokens = [
                self._tokenizer.convert_ids_to_tokens(self._tokenizer.encode(item[3], truncation=True, max_length=256))
                for item in batch
            ]
            target_prefix = [[self.TGT_LANG]] * len(batch)
            with self._lock:
                outputs = self._translator.translate_batch(
                    batch_tokens,
                    target_prefix=target_prefix,
                    beam_size=self.beam_size,
                    max_decoding_length=256,
                    repetition_penalty=1.1,
                    no_repeat_ngram_size=3,
                )
            for item, out in zip(batch, outputs):
                hyp = out.hypotheses[0]
                if hyp and hyp[0] == self.TGT_LANG:
                    hyp = hyp[1:]
                decoded = self._tokenizer.decode(
                    self._tokenizer.convert_tokens_to_ids(hyp),
                    skip_special_tokens=True,
                )
                restored = _restore_tags(decoded, item[4])
                translated_map[(item[0], item[1])] = f"{item[2]}{restored}".strip()

        for t_idx, l_idx, prefix, protected, _ in flat_items:
            per_text_lines[t_idx][l_idx] = translated_map.get((t_idx, l_idx), prefix.strip())

        return ["\n".join(ln for ln in lines if ln).strip() for lines in per_text_lines]


class LlmWaterfallTranslator:
    """
    Fast parallel LLM translator with:
    - Multi-key rotation
    - Exponential backoff with jitter on 429/503
    - Model waterfall: gemini-2.5-flash-lite -> gemini-2.5-flash -> OpenRouter
    - Optional Pass-1 character/tone glossary extraction
    - 5-cue overlapping read-only context window
    """

    def __init__(
        self,
        gemini_keys: List[str],
        gemini_models: List[str],
        openrouter_key: str,
        openrouter_model: str,
        workers: int = 3,
        chunk_size: int = 80,
        overlap_context: int = 5,
    ) -> None:
        self.gemini_keys = gemini_keys
        self.gemini_models = [m for m in gemini_models if m]
        self.openrouter_key = openrouter_key
        self.openrouter_model = openrouter_model
        self.workers = max(1, workers)
        self.chunk_size = max(10, chunk_size)
        self.overlap_context = max(0, overlap_context)
        self._key_cursor = 0
        self._cursor_lock = threading.Lock()
        self._session = requests.Session() if requests is not None else None

    @property
    def is_available(self) -> bool:
        return self._session is not None and (bool(self.gemini_keys) or bool(self.openrouter_key))

    def _next_gemini_key(self) -> Optional[str]:
        if not self.gemini_keys:
            return None
        with self._cursor_lock:
            key = self.gemini_keys[self._key_cursor % len(self.gemini_keys)]
            self._key_cursor += 1
            return key

    def _call_gemini(self, model: str, api_key: str, user_prompt: str, json_mode: bool = True) -> Tuple[Optional[str], int]:
        assert self._session is not None
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        gen_config: Dict[str, Any] = {
            "temperature": 0.2,
            "topP": 0.9,
        }
        if json_mode:
            gen_config["responseMimeType"] = "application/json"
        # Disable thinking tokens on 2.5 Flash/Lite models for dramatically lower latency
        if "2.5-flash" in model:
            gen_config["thinkingConfig"] = {"thinkingBudget": 0}

        payload = {
            "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT_SPOKEN_SI}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": gen_config,
        }
        try:
            resp = self._session.post(
                url,
                params={"key": api_key},
                json=payload,
                timeout=(10, 90),
            )
            if resp.status_code != 200:
                return None, resp.status_code
            data = resp.json()
            candidates = data.get("candidates") or []
            if not candidates:
                return None, 502
            parts = candidates[0].get("content", {}).get("parts") or []
            text = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict)).strip()
            return (text or None), 200
        except Exception:
            return None, 0

    def _call_openrouter(self, user_prompt: str) -> Tuple[Optional[str], int]:
        assert self._session is not None
        if not self.openrouter_key:
            return None, 401
        url = "https://openrouter.ai/api/v1/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.openrouter_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/wobistreaming-commits/wobi-subtitles",
            "X-Title": "Wobi Subtitles Auto-Translator",
        }
        payload = {
            "model": self.openrouter_model,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT_SPOKEN_SI},
                {"role": "user", "content": user_prompt},
            ],
        }
        try:
            resp = self._session.post(url, headers=headers, json=payload, timeout=(10, 90))
            if resp.status_code != 200:
                return None, resp.status_code
            data = resp.json()
            choices = data.get("choices") or []
            if not choices:
                return None, 502
            text = str(choices[0].get("message", {}).get("content", "")).strip()
            return (text or None), 200
        except Exception:
            return None, 0

    def _call_waterfall(self, user_prompt: str, json_mode: bool = True) -> Optional[str]:
        # 1. Try Gemini models with key rotation + exponential backoff on 429/503
        if self.gemini_keys:
            for model in self.gemini_models:
                attempts = min(4, max(2, len(self.gemini_keys) + 1))
                for attempt in range(attempts):
                    key = self._next_gemini_key()
                    if not key:
                        break
                    text, status = self._call_gemini(model, key, user_prompt, json_mode=json_mode)
                    if text:
                        return text
                    if status in (429, 503, 500, 504, 0):
                        wait = min(12.0, (1.8 ** attempt)) + random.uniform(0.2, 0.8)
                        _log(f"Gemini {model} returned HTTP {status}; backing off {wait:.1f}s (attempt {attempt + 1}/{attempts})")
                        time.sleep(wait)
                        continue
                    # Non-retryable client error for this model -> move to next model
                    _log(f"Gemini {model} returned HTTP {status}; trying next fallback.")
                    break

        # 2. Try OpenRouter backup endpoint
        if self.openrouter_key:
            for attempt in range(3):
                text, status = self._call_openrouter(user_prompt)
                if text:
                    return text
                if status in (429, 503, 502, 504, 0):
                    wait = min(10.0, 2.0 * (attempt + 1)) + random.uniform(0.2, 0.7)
                    _log(f"OpenRouter returned HTTP {status}; retrying in {wait:.1f}s...")
                    time.sleep(wait)
                    continue
                break

        return None

    def extract_glossary(self, cues: List[VttCue]) -> str:
        """Pass 1: Extract compact character names, relationships & tone notes."""
        if not self.is_available or len(cues) < 20:
            return ""
        sample_step = max(1, len(cues) // 70)
        sample_lines = [c.text.replace("\n", " ").strip() for c in cues[::sample_step][:70]]
        prompt = (
            "Briefly analyze these movie subtitle lines and return a compact glossary (max 10 bullet lines, plain text) "
            "listing main character names to keep in English/transliterated, relationships/honorifics (e.g. boss/dad/friend), "
            "and overall tone (casual/action/comedy/formal) for consistent Sinhala subtitle translation.\n\n"
            + "\n".join(sample_lines)
        )
        # Do not force JSON for the compact glossary note
        glossary = self._call_waterfall(prompt, json_mode=False)
        if not glossary:
            return ""
        return glossary.strip()[:1200]

    def translate_batch(
        self,
        items: List[Tuple[int, str]],
        context_before: List[str],
        glossary: str,
    ) -> Dict[int, str]:
        """Translate a single batch of (cue_id, text) pairs with strict ID validation."""
        payload_json = json.dumps([{"id": cid, "text": txt} for cid, txt in items], ensure_ascii=False)
        parts: List[str] = []
        if glossary:
            parts.append(f"GLOSSARY / TONE NOTES:\n{glossary}")
        if context_before:
            parts.append("PREVIOUS LINES (READ-ONLY CONTEXT — DO NOT INCLUDE IN OUTPUT):\n" + "\n".join(context_before))
        parts.append(
            f"TRANSLATE THESE {len(items)} SUBTITLE CUES TO NATURAL SPOKEN SINHALA. "
            "Return ONLY a JSON array of objects with matching `id` and translated `text`:\n"
            + payload_json
        )
        raw = self._call_waterfall("\n\n".join(parts), json_mode=True)
        if not raw:
            return {}

        parsed = _extract_json_array(raw)
        if not parsed:
            return {}

        expected_ids = {cid for cid, _ in items}
        mapped: Dict[int, str] = {}
        for entry in parsed:
            raw_id = entry.get("id")
            raw_txt = entry.get("text")
            if raw_id is None or raw_txt is None:
                continue
            try:
                cid = int(raw_id)
            except (TypeError, ValueError):
                continue
            if cid in expected_ids and str(raw_txt).strip():
                mapped[cid] = str(raw_txt).strip()
        return mapped


def _translate_cues_with_nllb(
    cues: List[VttCue],
    translator: OfflineNllbTranslator,
    checkpoint: CheckpointStore,
    enable_polish: bool,
) -> List[str]:
    groups = build_translation_groups(cues)
    results = [""] * len(cues)

    # Check checkpoint cache for already-translated cues
    all_ids = [c.index for c in cues]
    cached, missing_ids = checkpoint.get_many(all_ids)
    if cached and not missing_ids:
        return [cached[c.index] for c in cues]

    pending_groups: List[TranslationGroup] = []
    for g in groups:
        if g.is_sound_only:
            for idx in g.cue_indices:
                results[idx] = cues[idx].text
            continue
        if all(cues[idx].index in cached for idx in g.cue_indices):
            for idx in g.cue_indices:
                results[idx] = cached[cues[idx].index]
            continue
        pending_groups.append(g)

    if pending_groups:
        _log(f"Offline NLLB-200 CT2: translating {len(pending_groups)} sentence groups ({len(cues)} cues)...")
        translated_groups = translator.translate_texts([g.merged_text for g in pending_groups])
        updates: Dict[int, str] = {}
        for g, tr_text in zip(pending_groups, translated_groups):
            originals = [cues[idx].text for idx in g.cue_indices]
            polished = polish_spoken_sinhala(tr_text, enable_rules=enable_polish)
            pieces = split_translation_proportionally(polished, originals)
            for idx, piece in zip(g.cue_indices, pieces):
                final_text = wrap_subtitle_lines(piece) if piece else cues[idx].text
                results[idx] = final_text
                updates[cues[idx].index] = final_text
        checkpoint.put_many(updates)

    # Fill any untouched sound-only cues into final output
    for idx, cue in enumerate(cues):
        if not results[idx]:
            results[idx] = cue.text
    return results


def _translate_cues_with_llm(
    cues: List[VttCue],
    llm: LlmWaterfallTranslator,
    nllb_fallback: Optional[OfflineNllbTranslator],
    checkpoint: CheckpointStore,
    enable_polish: bool,
) -> List[str]:
    all_ids = [c.index for c in cues]
    cached, missing_ids = checkpoint.get_many(all_ids)
    results_map: Dict[int, str] = dict(cached)

    if not missing_ids:
        return [results_map.get(c.index, c.text) for c in cues]

    # Pass 1: Compact glossary for consistent character names & spoken tone
    glossary = llm.extract_glossary(cues)
    if glossary:
        _log("Pass 1 glossary extracted for tone consistency.")

    # Build chunks of missing cues with 5-cue read-only overlap context
    missing_set = set(missing_ids)
    chunks: List[Tuple[List[Tuple[int, str]], List[str]]] = []
    batch_items: List[Tuple[int, str]] = []
    first_pos_in_batch: Optional[int] = None

    for pos, cue in enumerate(cues):
        if cue.index not in missing_set:
            continue
        if first_pos_in_batch is None:
            first_pos_in_batch = pos
        batch_items.append((cue.index, cue.text))
        if len(batch_items) >= llm.chunk_size:
            ctx_start = max(0, first_pos_in_batch - llm.overlap_context)
            ctx = [cues[k].text.replace("\n", " ").strip() for k in range(ctx_start, first_pos_in_batch)]
            chunks.append((batch_items, ctx))
            batch_items = []
            first_pos_in_batch = None

    if batch_items and first_pos_in_batch is not None:
        ctx_start = max(0, first_pos_in_batch - llm.overlap_context)
        ctx = [cues[k].text.replace("\n", " ").strip() for k in range(ctx_start, first_pos_in_batch)]
        chunks.append((batch_items, ctx))

    _log(f"LLM Waterfall: translating {len(missing_ids)} cues across {len(chunks)} parallel chunks (workers={llm.workers})...")

    def _run_chunk(chunk_args: Tuple[List[Tuple[int, str]], List[str]]) -> Dict[int, str]:
        items, ctx = chunk_args
        mapped = llm.translate_batch(items, ctx, glossary)
        # Retry missing IDs once inside a smaller focused request
        still_missing = [(cid, txt) for cid, txt in items if cid not in mapped]
        if still_missing and len(still_missing) <= len(items):
            retry_mapped = llm.translate_batch(still_missing, ctx[-2:], glossary)
            mapped.update(retry_mapped)
        return mapped

    with concurrent.futures.ThreadPoolExecutor(max_workers=llm.workers) as pool:
        for chunk_result in pool.map(_run_chunk, chunks):
            if not chunk_result:
                continue
            cleaned_updates: Dict[int, str] = {}
            for cid, tr_text in chunk_result.items():
                polished = polish_spoken_sinhala(tr_text, enable_rules=enable_polish)
                wrapped = wrap_subtitle_lines(polished)
                cleaned_updates[cid] = wrapped
                results_map[cid] = wrapped
            checkpoint.put_many(cleaned_updates)

    # Zero-failure guarantee: any cue still missing (e.g. every API returned 429/503)
    # falls back seamlessly to offline NLLB-200 CT2 if enabled.
    leftover = [c for c in cues if c.index not in results_map]
    if leftover:
        if nllb_fallback is not None:
            _log(f"{len(leftover)} cues missed LLM waterfall; filling via offline NLLB-200 CT2 fallback.")
            tr_list = nllb_fallback.translate_texts([c.text for c in leftover])
            fb_updates: Dict[int, str] = {}
            for cue, tr_text in zip(leftover, tr_list):
                polished = polish_spoken_sinhala(tr_text, enable_rules=enable_polish)
                wrapped = wrap_subtitle_lines(polished)
                fb_updates[cue.index] = wrapped
                results_map[cue.index] = wrapped
            checkpoint.put_many(fb_updates)
        else:
            for cue in leftover:
                results_map[cue.index] = cue.text

    return [results_map.get(c.index, c.text) for c in cues]


def _pick_changed_en_vtts() -> List[Path]:
    before = os.environ.get("WOBI_BEFORE_SHA", "").strip()
    after = os.environ.get("WOBI_AFTER_SHA", "HEAD").strip()
    if not before or set(before) == {"0"}:
        cmd = ["git", "diff-tree", "--no-commit-id", "--name-only", "-r", after]
    else:
        cmd = ["git", "diff", "--name-only", f"{before}..{after}"]
    try:
        out = subprocess.check_output(cmd, cwd=str(REPO_ROOT), text=True)
    except Exception:
        return []
    paths: List[Path] = []
    seen = set()
    for line in out.splitlines():
        rel = line.strip()
        if "/en/" not in rel:
            continue
        p = REPO_ROOT / rel
        if rel.endswith("/manifest.json") and p.exists():
            # Manifest is committed last; include all VTTs in this en/ directory so scorer picks #1
            for vtt in sorted(p.parent.glob("*.vtt")):
                if vtt not in seen:
                    seen.add(vtt)
                    paths.append(vtt)
        elif rel.endswith(".vtt") and p.exists() and p not in seen:
            seen.add(p)
            paths.append(p)
    return paths


def _filter_best_candidates(en_vtts: List[Path], only_best: bool) -> List[Path]:
    if not only_best:
        return sorted(en_vtts)

    grouped: Dict[Path, List[Path]] = {}
    for p in en_vtts:
        grouped.setdefault(p.parent, []).append(p)

    selected: List[Path] = []
    for en_dir, files in sorted(grouped.items()):
        manifest_path = en_dir / "manifest.json"
        best_file: Optional[Path] = None
        if manifest_path.exists():
            try:
                data = json.loads(manifest_path.read_text(encoding="utf-8"))
                cands = [c for c in data.get("candidates", []) if isinstance(c, dict) and c.get("file")]
                cands.sort(key=lambda c: int(c.get("score", 0)), reverse=True)
                for c in cands:
                    cand_path = en_dir / str(c["file"])
                    if cand_path.exists():
                        best_file = cand_path
                        break
            except (OSError, json.JSONDecodeError):
                pass
        if best_file is None:
            best_file = sorted(files)[0]
        selected.append(best_file)
    return selected


def discover_target_vtts() -> List[Path]:
    event_name = os.environ.get("WOBI_EVENT_NAME", "workflow_dispatch").strip()
    target_path_str = os.environ.get("WOBI_TARGET_PATH", "").strip()
    force = os.environ.get("WOBI_FORCE", "false").lower() == "true"
    only_best = os.environ.get("WOBI_ONLY_BEST", "true").lower() == "true"
    max_files = max(1, int(os.environ.get("WOBI_MAX_FILES", "10") or "10"))

    candidates: List[Path] = []
    if target_path_str:
        target = (REPO_ROOT / target_path_str.strip("/")).resolve()
        if target.is_file() and target.suffix == ".vtt" and "/en/" in target.as_posix():
            candidates = [target]
        elif target.is_dir():
            candidates = sorted(p for p in target.rglob("*.vtt") if "/en/" in p.as_posix())
    elif event_name == "push":
        changed = _pick_changed_en_vtts()
        if changed:
            candidates = changed
        else:
            for root_name in ("movies", "tv"):
                root = REPO_ROOT / root_name
                if root.exists():
                    candidates.extend(sorted(p for p in root.rglob("*.vtt") if "/en/" in p.as_posix()))
    else:
        for root_name in ("movies", "tv"):
            root = REPO_ROOT / root_name
            if root.exists():
                candidates.extend(sorted(p for p in root.rglob("*.vtt") if "/en/" in p.as_posix()))

    candidates = _filter_best_candidates(candidates, only_best=only_best)

    todo: List[Path] = []
    for en_file in candidates:
        si_dir = en_file.parent.parent / "si"
        si_file = si_dir / en_file.name
        if not force:
            if si_file.exists():
                continue
            # Folder-level guard: when translating only #1 best candidate, never translate a 2nd copy
            if only_best and si_dir.exists() and any(si_dir.glob("*.vtt")):
                continue
        todo.append(en_file)
        if len(todo) >= max_files:
            break
    return todo


def translate_file(
    en_file: Path,
    engine: str,
    llm: Optional[LlmWaterfallTranslator],
    nllb: Optional[OfflineNllbTranslator],
    checkpoint_dir: Path,
    enable_polish: bool,
    repo: str,
    branch: str,
) -> bool:
    t0 = time.monotonic()
    raw_content = en_file.read_text(encoding="utf-8", errors="replace")
    header, cues = parse_vtt(raw_content)
    if not cues:
        _log(f"Skipping empty VTT: {en_file}")
        return False

    source_hash = hashlib.sha256(raw_content.encode("utf-8")).hexdigest()[:20]
    checkpoint = CheckpointStore(checkpoint_dir, f"{engine}_{source_hash}")

    use_llm = (engine in ("auto", "gemini", "openrouter")) and llm is not None and llm.is_available
    if use_llm:
        assert llm is not None
        translated = _translate_cues_with_llm(cues, llm, nllb, checkpoint, enable_polish=enable_polish)
    else:
        if nllb is None:
            raise RuntimeError("No translation engine available (missing API keys and NLLB fallback disabled).")
        translated = _translate_cues_with_nllb(cues, nllb, checkpoint, enable_polish=enable_polish)

    output_vtt = build_vtt(header, cues, translated)
    ok, reason = validate_vtt_sync(cues, output_vtt)
    if not ok:
        raise RuntimeError(f"Sync validation failed for {en_file.name}: {reason}")

    si_dir = en_file.parent.parent / "si"
    si_dir.mkdir(parents=True, exist_ok=True)
    si_file = si_dir / en_file.name
    si_file.write_text(output_vtt, encoding="utf-8")

    en_manifest = en_file.parent / "manifest.json"
    write_si_manifest(
        si_dir=si_dir,
        en_manifest_path=en_manifest if en_manifest.exists() else None,
        translated_files={en_file.name: len(cues)},
        repo=repo,
        branch=branch,
        repo_root=REPO_ROOT,
    )

    checkpoint.clear()
    elapsed = time.monotonic() - t0
    _log(f"Done: {si_file.relative_to(REPO_ROOT)} ({len(cues)} cues in {elapsed:.1f}s)")
    return True


def main() -> int:
    engine = os.environ.get("WOBI_ENGINE", "auto").strip().lower()
    repo = os.environ.get("WOBI_REPO", "wobistreaming-commits/wobi-subtitles").strip()
    branch = os.environ.get("WOBI_BRANCH", "main").strip() or "main"
    enable_polish = os.environ.get("WOBI_ENABLE_SPOKEN_POLISH", "true").lower() == "true"

    model_cache_dir = (REPO_ROOT / os.environ.get("WOBI_MODEL_CACHE_DIR", ".cache/wobi-models")).resolve()
    checkpoint_dir = (REPO_ROOT / os.environ.get("WOBI_CHECKPOINT_DIR", ".cache/wobi-checkpoints")).resolve()

    targets = discover_target_vtts()
    if not targets:
        _log("No missing English VTT subtitles found to translate.")
        return 0

    _log(f"Found {len(targets)} subtitle file(s) to translate (engine={engine}).")

    gemini_keys = _parse_api_keys("GEMINI_API_KEYS", "GEMINI_API_KEY")
    openrouter_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    gemini_models = [
        os.environ.get("GEMINI_PRIMARY_MODEL", "gemini-2.5-flash-lite").strip(),
        os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-2.5-flash").strip(),
    ]
    openrouter_model = os.environ.get("OPENROUTER_MODEL", "google/gemini-2.5-flash-lite").strip()

    llm: Optional[LlmWaterfallTranslator] = None
    if engine in ("auto", "gemini", "openrouter"):
        active_gemini = gemini_keys if engine in ("auto", "gemini") else []
        active_or = openrouter_key if engine in ("auto", "openrouter") else ""
        if active_gemini or active_or:
            llm = LlmWaterfallTranslator(
                gemini_keys=active_gemini,
                gemini_models=gemini_models,
                openrouter_key=active_or,
                openrouter_model=openrouter_model,
                workers=int(os.environ.get("WOBI_LLM_WORKERS", "3") or "3"),
            )

    nllb: Optional[OfflineNllbTranslator] = None
    if engine in ("auto", "nllb_ct2"):
        nllb = OfflineNllbTranslator(
            cache_dir=model_cache_dir,
            batch_size=int(os.environ.get("WOBI_NLLB_BATCH_SIZE", "32") or "32"),
            beam_size=int(os.environ.get("WOBI_NLLB_BEAM_SIZE", "2") or "2"),
        )

    translated_count = 0
    for en_file in targets:
        if translate_file(
            en_file=en_file,
            engine=engine,
            llm=llm,
            nllb=nllb,
            checkpoint_dir=checkpoint_dir,
            enable_polish=enable_polish,
            repo=repo,
            branch=branch,
        ):
            translated_count += 1

    _log(f"Finished: translated {translated_count}/{len(targets)} subtitle file(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
