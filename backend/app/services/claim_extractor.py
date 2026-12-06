import json
import logging
import re
import time
from typing import Dict, Any, List, Optional
import httpx
from app.core.config import settings

logger = logging.getLogger("verinews.claim_extractor")


def _extract_json_object(raw_text: str) -> Optional[Dict[str, Any]]:
    """Safely parses JSON even if wrapped in markdown fences or extra prose."""
    text = (raw_text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        pass
    # Strip optional markdown code block
    fence_match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if fence_match:
        try:
            return json.loads(fence_match.group(0))
        except Exception:
            return None
    return None


class ClaimExtractor:
    GEMINI_API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

    # Cooldown map so 404/429 models are skipped cleanly during burst runs
    _model_cooldowns: Dict[str, float] = {}

    EXTRACTION_PROMPT = """You are an expert misinformation intelligence analyst preparing structured inputs for web evidence retrieval and Natural Language Inference (NLI).

Analyze the following submitted text (which may be a WhatsApp forward, news headline, parody post, or URL summary):

INPUT TEXT:
\"\"\"{text}\"\"\"

TASKS:
1. Extract "core_claim": a clear, grammatical, declarative statement capturing the exact factual proposition being asserted.
   - CRITICAL: Remove sensational forward prefixes ("Breaking:", "Forwarded as received", emojis), BUT DO NOT strip explicit editorial or publisher attribution (e.g., if it says "The Onion reports...", "BBC states...", "Faking News reveals...", keep that attribution or record it faithfully!).
2. Extract "attributed_source": the specific publisher, organization, news outlet, satire publication, or person explicitly named as the source/reporter in the text (or null if none).
3. Classify preliminary "claim_style": one of ["news_or_fact", "viral_scam_or_hoax", "health_or_miracle_claim", "satirical_or_parody", "local_personal_anecdote"].
4. Generate 2 to 3 complementary "search_queries":
   - Query 1: Crisp, neutral keywords of the core entities & event paired with "fact check" or verification terms.
   - Query 2: Direct event/entity search (or publisher + satire check if attributed_source is present).
   - Query 3: Official / scientific / authoritative agency query when relevant.

OUTPUT STRICTLY AS VALID JSON (no markdown fences):
{{
  "core_claim": "Concise declarative statement preserving critical context.",
  "attributed_source": "Named outlet or null",
  "claim_style": "news_or_fact | viral_scam_or_hoax | health_or_miracle_claim | satirical_or_parody | local_personal_anecdote",
  "search_queries": [
    "targeted query 1",
    "targeted query 2"
  ]
}}"""

    @classmethod
    def _get_ordered_models(cls) -> List[str]:
        now = time.time()
        candidates = [
            settings.GEMINI_MODEL,
            "gemini-3.6-flash",
            "gemini-3.5-flash",
            "gemini-3-flash-preview",
            "gemini-flash-latest",
            "gemini-flash-lite-latest",
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
        ]
        ordered: List[str] = []
        seen = set()
        for m in candidates:
            if m and m not in seen:
                seen.add(m)
                if cls._model_cooldowns.get(m, 0.0) <= now:
                    ordered.append(m)
        # If everything is on cooldown, still allow lite models as last attempt
        if not ordered:
            ordered = ["gemini-flash-lite-latest", "gemini-3.5-flash-lite"]
        return ordered

    @classmethod
    async def extract_claim(cls, text: str) -> Dict[str, Any]:
        """
        Decomposes input into an atomic claim proposition, preserved attribution,
        discourse style signal, and 2-3 complementary search queries.
        """
        cleaned_input = " ".join((text or "").strip().split())
        if not settings.GEMINI_API_KEY or len(cleaned_input) < 10:
            return cls._fallback_extraction(cleaned_input)

        prompt = cls.EXTRACTION_PROMPT.format(text=cleaned_input[:2500])
        models_to_try = cls._get_ordered_models()

        async with httpx.AsyncClient(timeout=7.0) as client:
            for model_name in models_to_try:
                url = f"{cls.GEMINI_API_URL.format(model=model_name)}?key={settings.GEMINI_API_KEY}"
                payload = {
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {
                        "temperature": 0.1,
                        "responseMimeType": "application/json",
                    },
                }

                try:
                    response = await client.post(url, json=payload)
                    if response.status_code == 200:
                        data = response.json()
                        candidates = data.get("candidates", [])
                        if candidates:
                            parts = candidates[0].get("content", {}).get("parts", [])
                            if parts:
                                raw_json = parts[0].get("text", "").strip()
                                parsed = _extract_json_object(raw_json)
                                if parsed and "core_claim" in parsed and "search_queries" in parsed:
                                    queries = [
                                        str(q).strip()
                                        for q in (parsed.get("search_queries") or [])
                                        if str(q).strip()
                                    ]
                                    return {
                                        "core_claim": str(parsed["core_claim"]).strip(),
                                        "attributed_source": parsed.get("attributed_source"),
                                        "claim_style": parsed.get("claim_style", "news_or_fact"),
                                        "search_queries": queries[:3] or [f"{cleaned_input[:80]} fact check"],
                                    }
                    elif response.status_code == 429:
                        logger.info(f"ClaimExtractor model {model_name} hit 429 cooldown.")
                        cls._model_cooldowns[model_name] = time.time() + 180.0
                        continue
                    elif response.status_code == 404:
                        cls._model_cooldowns[model_name] = time.time() + 86400.0
                        continue
                except httpx.TimeoutException as e:
                    logger.warning(f"Gemini claim extraction timeout on {model_name}: {type(e).__name__}. Cooling down.")
                    cls._model_cooldowns[model_name] = time.time() + 180.0
                    continue
                except Exception as e:
                    logger.warning(f"Gemini claim extraction error on {model_name}: {type(e).__name__}: {e}")
                    continue

        return cls._fallback_extraction(cleaned_input)

    @classmethod
    def _fallback_extraction(cls, text: str) -> Dict[str, Any]:
        """Rule-based fallback when LLM is unavailable, preserving outlet attribution."""
        clean = re.sub(
            r"^(forwarded as received|breaking news|viral message|attention|urgent|fake alert)[:\s\-]*",
            "",
            text,
            flags=re.IGNORECASE,
        ).strip()
        first_sentence = clean.split("\n")[0].strip()
        if not first_sentence:
            first_sentence = clean[:160]

        attributed_source: Optional[str] = None
        attr_match = re.match(
            r"^(?:the\s+)?([A-Z][A-Za-z0-9\s]{2,30}?)\s+(?:reports|reveals|claims|says|announces|posts)\b",
            first_sentence,
        )
        if attr_match:
            attributed_source = attr_match.group(1).strip()

        queries = [
            f"{first_sentence[:90]} fact check",
            f"{first_sentence[:90]}",
        ]
        if attributed_source:
            queries.append(f"{attributed_source} satire OR news")

        return {
            "core_claim": first_sentence,
            "attributed_source": attributed_source,
            "claim_style": "news_or_fact",
            "search_queries": queries[:3],
        }
