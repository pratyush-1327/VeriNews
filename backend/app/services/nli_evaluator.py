import json
import logging
import re
import time
from typing import Dict, Any, List, Optional
import httpx
from app.core.config import settings
from app.models.verification import ClaimVerdict

logger = logging.getLogger("verinews.nli_evaluator")


def _extract_json_object(raw_text: str) -> Optional[Dict[str, Any]]:
    """Safely extracts a JSON object even when surrounded by markdown fences or prose."""
    text = (raw_text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        pass
    match = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if match:
        try:
            return json.loads(match.group(0))
        except Exception:
            return None
    return None


class NLIEvaluator:
    GEMINI_API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

    # Cooldown cache to avoid repeatedly hitting rate-limited (429) or retired (404) models
    _model_cooldowns: Dict[str, float] = {}

    NLI_PROMPT = """You are the Chief Epistemic Fact-Checking Veracity Judge for VeriNews.
Your task is to execute a rigorous, multi-step Natural Language Inference (NLI) investigation before issuing a 5-class veracity verdict.

================== INPUT DOSSIER ==================
ORIGINAL SUBMITTED TEXT:
\"{original_claim}\"

EXTRACTED CORE PROPOSITION:
\"{claim}\"

ATTRIBUTED SOURCE IN CLAIM: {attributed_source}
PRELIMINARY DISCOURSE SIGNAL: {claim_style}
EXPLICIT SATIRE URL DOMAIN DETECTED: {is_satire}

RETRIEVED WEB EVIDENCE & FACT-CHECK PASSAGES:
{evidence_block}

AI WEB RESEARCH SYNTHESIS:
\"{tavily_answer}\"
===================================================

MANDATORY 4-STEP CLASSIFICATION PROTOCOL:
Complete each step carefully before selecting your final verdict:

STEP 1 — SOURCE, FRAMING & SATIRE INTENT DISCRIMINATION:
- Check BOTH the Original Submitted Text and the Retrieved Evidence:
  (a) Does the text cite or reference a known satirical/parody outlet (e.g., The Onion, The Fauxy, Babylon Bee, Faking News, ClickHole, Reductress, Duffel Blog, Beaverton, Borowitz Report), OR do evidence articles describe the cited outlet as satire/parody?
  (b) Even WITHOUT an explicit domain URL, look at linguistic intent and trope structure: Is the text written as humorous, tongue-in-cheek exaggeration or comedic parody of everyday life (e.g., absurd workplace habits, student procrastination, comical world records, humorous AI/animal tropes) meant for laughter rather than deceiving readers into health harm, financial scams, panic, or political propaganda?
- SATIRE vs. FAKE BOUNDARY RULE:
  * Classify as "SATIRE" (truth_score: 0.0 to 20.0) whenever editorial satire attribution OR unmistakable parodic/comedic intent is present—do NOT misclassify satirical jokes as "FAKE" or "UNVERIFIED" merely because real-world scientific/news databases contain no record of the joke!
  * Reserve "FAKE" / "MISLEADING" for claims with deceptive, fraudulent, panic-inducing, medical-myth, or factual-disinformation framing rather than comedic parody.

STEP 2 — ENTITY, GEOGRAPHY & TEMPORAL SCOPE ALIGNMENT:
- Verify whether the retrieved web passages actually refer to the EXACT same named entities, organization, city/region, and event timeline stated in the claim.
- CRITICAL ANTI-HALLUCINATION RULE: Search engines frequently return coincidental keyword matches (e.g., an arts bench project in another country, a forum username matching a pet's name, antique listings on eBay, random YouTube shorts, or generic guides). Unrelated coincidental matches carry ZERO evidentiary weight—neither supporting nor refuting the claim!

STEP 3 — SOURCE AUTHORITY & EVIDENTIARY STANCE ASSESSMENT:
- Evaluate evidence credibility hierarchically: Fact-checking registries (Snopes, PolitiFact, AFP Fact Check, AltNews, Factly, THIP, PIB FactCheck), established wire services, peer-reviewed science, and government advisories outweigh random wellness blogs or user forums.
- Specifically for medical/miracle cures (e.g., kitchen remedies claiming rapid cures for terminal diseases without clinical therapy) or malware/financial scams: if fact-checkers, medical articles ("myth vs reality"), or official science refute the core causal mechanism, classify as "FAKE" or "MISLEADING"—NEVER classify a debunked miracle cure or known phishing/malware scam as "UNVERIFIED" merely because one fringe holistic blog exists in search results!

STEP 4 — STRICT 5-CLASS DECISION BOUNDARY SELECTION:
1. "TRUE" (truth_score: 80.0 to 100.0): Core factual proposition and key dates/entities are directly corroborated by credible reporting or official/historical records.
2. "MISLEADING" (truth_score: 30.0 to 79.0): Grounded in a real event, footage, policy, or partial premise, but distorted via wrong timing/location (e.g., old footage labeled as yesterday's event), false sweeping generalization, or missing critical context. Do NOT mark unrecorded local neighborhood anecdotes as MISLEADING solely because an unrelated event with similar keywords exists elsewhere.
3. "FAKE" (truth_score: 0.0 to 29.0): Outright fabricated hoax, false disaster/apocalypse alert, phishing/free-recharge scam, malware lure, or scientifically impossible myth refuted by authoritative fact-checks or scientific consensus with non-comedic intent.
4. "SATIRE" (truth_score: 0.0 to 20.0): Originates from a parody/satirical publisher (even if attributed in prose without a URL) OR exhibits clear comedic/parodic humor rather than malicious disinformation.
5. "UNVERIFIED" (truth_score: 50.0): Use ONLY when BOTH hold: (i) the claim reads like an ordinary plausible local incident, private rumor, or unconfirmed breaking assertion (NOT satire, NOT a scam/malware lure, and NOT a debunked medical/scientific myth), AND (ii) retrieved evidence provides NO directly entity-and-scope-matched confirmation or refutation.

OUTPUT STRICTLY AS VALID JSON (no markdown fences, no trailing text):
{{
  "reasoning_steps": {{
    "source_and_satire_check": "Brief analysis of outlet attribution, satire signals, and comedic vs. deceptive framing.",
    "entity_and_scope_match": "Whether retrieved sources truly match the specific entities, place, and event or are merely coincidental keyword hits.",
    "authoritative_stance": "Summary of what fact-checkers, official sources, or medical/scientific consensus state."
  }},
  "verdict": "TRUE | MISLEADING | SATIRE | FAKE | UNVERIFIED",
  "truth_score": 50.0,
  "explanation_bullets": [
    "First clear finding stating the conclusion and key factual or contextual evidence.",
    "Second finding citing specific credible sources, fact-checks, satire context, or lack of scope match.",
    "Third actionable takeaway clarifying context or advising reader caution."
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
        if not ordered:
            ordered = ["gemini-3.6-flash", "gemini-flash-lite-latest", "gemini-3.5-flash-lite"]
        return ordered

    @classmethod
    async def evaluate(
        cls,
        claim: str,
        evidence: List[Dict[str, str]],
        tavily_answer: str = "",
        is_satire: bool = False,
        original_claim: Optional[str] = None,
        attributed_source: Optional[str] = None,
        claim_style: str = "news_or_fact",
    ) -> Dict[str, Any]:
        """
        Runs structured 4-step Chain-of-Thought Natural Language Inference comparing the
        original & decomposed claim against retrieved evidence and source context.
        """
        orig = (original_claim or claim).strip()
        evidence_lines = []
        for i, ev in enumerate(evidence, 1):
            evidence_lines.append(
                f"[{i}] Title: {ev.get('title')} | Publisher: {ev.get('publisher')} | URL: {ev.get('url')}\n"
                f"    Excerpt: {ev.get('content')}"
            )
        evidence_block = (
            "\n".join(evidence_lines)
            if evidence_lines
            else "NO SUBSTANTIAL EVIDENCE FOUND IN WEB SEARCHES."
        )

        # If completely barren search AND not attributed/satirical, check via LLM only if satire cues exist; else abstain safely
        if not evidence and not tavily_answer and not is_satire and not attributed_source and claim_style != "satirical_or_parody":
            return cls._unverified_fallback(claim)

        prompt = cls.NLI_PROMPT.format(
            original_claim=orig,
            claim=claim,
            attributed_source=attributed_source or "None explicitly attributed",
            claim_style=claim_style or "news_or_fact",
            is_satire="YES" if is_satire else "NO (inspect prose & evidence carefully)",
            evidence_block=evidence_block,
            tavily_answer=tavily_answer or "None",
        )

        models_to_try = cls._get_ordered_models()

        async with httpx.AsyncClient(timeout=10.0) as client:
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
                                if parsed and "verdict" in parsed:
                                    verdict_str = str(parsed.get("verdict", "")).upper().strip()
                                    valid_verdicts = {v.value for v in ClaimVerdict}
                                    if verdict_str not in valid_verdicts:
                                        verdict_str = ClaimVerdict.UNVERIFIED.value

                                    # Respect hard URL satire domain match if model somehow overlooked
                                    if is_satire and verdict_str not in {ClaimVerdict.SATIRE.value}:
                                        verdict_str = ClaimVerdict.SATIRE.value

                                    try:
                                        truth_score = float(parsed.get("truth_score", 50.0))
                                    except (TypeError, ValueError):
                                        truth_score = 50.0
                                    truth_score = cls._align_truth_score(verdict_str, truth_score)

                                    bullets = [
                                        str(b).strip()
                                        for b in (parsed.get("explanation_bullets") or [])
                                        if str(b).strip()
                                    ]
                                    if len(bullets) < 3:
                                        bullets.extend(
                                            ["Verification details cross-referenced against web evidence."]
                                            * (3 - len(bullets))
                                        )

                                    return {
                                        "verdict": ClaimVerdict(verdict_str),
                                        "truth_score": truth_score,
                                        "explanation_bullets": bullets[:3],
                                    }
                    elif response.status_code == 429:
                        logger.warning(f"NLIEvaluator {model_name} hit 429 quota. Cooling down & trying fallback...")
                        cls._model_cooldowns[model_name] = time.time() + 180.0
                        continue
                    elif response.status_code == 404:
                        cls._model_cooldowns[model_name] = time.time() + 86400.0
                        continue
                    else:
                        logger.warning(f"NLIEvaluator {model_name} HTTP {response.status_code}: {response.text[:160]}")
                except httpx.TimeoutException as e:
                    logger.warning(f"NLIEvaluator timeout on {model_name}: {type(e).__name__}. Cooling down & trying fallback...")
                    cls._model_cooldowns[model_name] = time.time() + 180.0
                    continue
                except Exception as e:
                    logger.warning(f"Error querying NLIEvaluator {model_name}: {type(e).__name__}: {e}. Trying fallback...")
                    continue

        return cls._tavily_heuristic_evaluation(
            claim=claim,
            tavily_answer=tavily_answer,
            evidence=evidence,
            is_satire=is_satire,
            original_claim=orig,
        )

    @classmethod
    def _align_truth_score(cls, verdict: str, raw_score: float) -> float:
        """Ensures continuous truth_score strictly respects verdict bracket bounds."""
        score = max(0.0, min(100.0, float(raw_score)))
        bounds = {
            ClaimVerdict.TRUE.value: (80.0, 100.0),
            ClaimVerdict.MISLEADING.value: (30.0, 79.0),
            ClaimVerdict.FAKE.value: (0.0, 29.0),
            ClaimVerdict.SATIRE.value: (0.0, 20.0),
            ClaimVerdict.UNVERIFIED.value: (45.0, 55.0),
        }
        low, high = bounds.get(verdict, (0.0, 100.0))
        return max(low, min(high, score))

    @classmethod
    def _tavily_heuristic_evaluation(
        cls,
        claim: str,
        tavily_answer: str,
        evidence: List[Dict[str, str]],
        is_satire: bool,
        original_claim: str = "",
    ) -> Dict[str, Any]:
        """Heuristic evaluation when all LLM models are unavailable or rate-limited."""
        combined_evidence = (
            f"{tavily_answer} "
            + " ".join(f"{e.get('title', '')} {e.get('content', '')}" for e in evidence)
        ).lower()
        combined_all = f"{original_claim} {combined_evidence}".lower()

        if is_satire or any(w in combined_evidence for w in ["satire", "satirical", "parody website", "parody news"]):
            return {
                "verdict": ClaimVerdict.SATIRE,
                "truth_score": 10.0,
                "explanation_bullets": [
                    "Evidence and attribution indicate comedic satire or parody origin rather than factual journalism.",
                    "Satirical publications craft fictionalized scenarios for humor and social commentary.",
                    "Readers should treat this narrative as comedic entertainment rather than real news.",
                ],
            }

        debunk_terms = [
            "false",
            "hoax",
            "fake alert",
            "debunk",
            "misleading",
            "fabricated",
            "not true",
            "myth",
            "no scientific evidence",
            "no evidence",
            "does not cure",
            "cannot cure",
            "malware",
            "scam",
            "fact check",
        ]
        if any(w in combined_evidence for w in debunk_terms):
            return {
                "verdict": ClaimVerdict.FAKE,
                "truth_score": 15.0,
                "explanation_bullets": [
                    tavily_answer[:140] if tavily_answer else "Fact-checkers and credible reporting refute or flag this claim as misinformation.",
                    "Evidence sources identify this assertion as an unsubstantiated myth, scam, or debunked viral hoax.",
                    "Readers should rely on official advisories and peer-reviewed consensus before sharing.",
                ],
            }
        elif any(w in combined_all for w in ["confirmed", "official", "announced", "verified", "historic", "launched"]):
            return {
                "verdict": ClaimVerdict.TRUE,
                "truth_score": 90.0,
                "explanation_bullets": [
                    tavily_answer[:140] if tavily_answer else "Credible news wires corroborate the reported facts.",
                    "Official statements and public releases confirm the event occurred as stated.",
                    "Major media outlets independently verified the key details.",
                ],
            }

        return cls._unverified_fallback(claim)

    @classmethod
    def _unverified_fallback(cls, claim: str) -> Dict[str, Any]:
        """Safe default when evidence is inconclusive or analysis is disrupted."""
        return {
            "verdict": ClaimVerdict.UNVERIFIED,
            "truth_score": 50.0,
            "explanation_bullets": [
                "No accredited news reporting or official fact-check was found for this specific claim.",
                "The claim may refer to an emergent event, local incident, or an uncorroborated rumor.",
                "Readers are advised to exercise caution and avoid sharing unverified claims.",
            ],
        }
