import asyncio
import logging
import re
from typing import Dict, Any, List, Optional
from urllib.parse import urlparse
import httpx

try:
    from ddgs import DDGS
except ImportError:
    try:
        from duckduckgo_search import DDGS
    except ImportError:
        DDGS = None

from app.core.config import settings

logger = logging.getLogger("verinews.evidence_retriever")

SATIRE_DOMAINS = [
    "theonion.com",
    "thefauxy.com",
    "fakingnews.com",
    "fakingnews.firstpost.com",
    "babylonbee.com",
    "newsthump.com",
    "satirewire.com",
    "clickhole.com",
    "reductress.com",
    "duffelblog.com",
    "waterfordwhispersnews.com",
    "thebeaverton.com",
]


class EvidenceRetriever:
    @classmethod
    async def retrieve_evidence(
        cls,
        queries: List[str],
        submitted_url: Optional[str] = None,
        attributed_source: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Retrieves real-time evidence using parallel multi-query Tavily search with automatic
        DDGS fallback, and evaluates satire domain signals across submitted and retrieved URLs.
        """
        is_satire_domain = False
        evidence_items: List[Dict[str, str]] = []
        tavily_answers: List[str] = []

        # 1. Check submitted URL and query strings against satire domain registry
        if submitted_url:
            domain = urlparse(submitted_url).netloc.lower()
            if any(s in domain for s in SATIRE_DOMAINS):
                is_satire_domain = True

        for query in queries:
            if any(s in query.lower() for s in SATIRE_DOMAINS):
                is_satire_domain = True

        # Normalize query list and ensure attribution context query if helpful
        clean_queries = [q.strip() for q in (queries or []) if q and q.strip()]
        if attributed_source and len(clean_queries) == 1:
            clean_queries.append(f"{attributed_source} news OR satire")

        # 2. Query Tavily Search API across top 2 complementary queries concurrently
        if settings.TAVILY_API_KEY and clean_queries:
            tasks = [cls._query_tavily(clean_queries[0], max_results=4)]
            if len(clean_queries) > 1:
                tasks.append(cls._query_tavily(clean_queries[1], max_results=3))

            responses = await asyncio.gather(*tasks, return_exceptions=True)
            seen_urls = set()
            for res in responses:
                if isinstance(res, dict):
                    ans = (res.get("answer") or "").strip()
                    if ans and ans not in tavily_answers:
                        tavily_answers.append(ans)
                    for item in res.get("results", []):
                        u = item.get("url", "")
                        if u and u not in seen_urls:
                            seen_urls.add(u)
                            evidence_items.append(item)

        # 3. Fallback or augment with DuckDuckGo Search (DDGS) if results are sparse
        if len(evidence_items) < 2 and clean_queries:
            ddg_results = cls._query_ddgs(clean_queries[0], max_results=4)
            existing_urls = {item["url"] for item in evidence_items}
            for item in ddg_results:
                if item["url"] not in existing_urls:
                    evidence_items.append(item)
                    existing_urls.add(item["url"])

        # 4. Inspect retrieved evidence URLs for direct satire domain matches
        for item in evidence_items:
            ev_domain = urlparse(item.get("url", "")).netloc.lower()
            if any(s in ev_domain for s in SATIRE_DOMAINS):
                is_satire_domain = True
                break

        combined_tavily = " | ".join(tavily_answers)
        return {
            "evidence": evidence_items[:6],
            "tavily_answer": combined_tavily,
            "is_satire": is_satire_domain,
        }

    @classmethod
    async def _query_tavily(cls, query: str, max_results: int = 4) -> Dict[str, Any]:
        """Queries Tavily Search API for AI-curated search results and summary answer."""
        url = "https://api.tavily.com/search"
        payload = {
            "api_key": settings.TAVILY_API_KEY,
            "query": query,
            "search_depth": "basic",
            "include_answer": True,
            "max_results": max_results,
        }
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                res = await client.post(url, json=payload)
                if res.status_code == 200:
                    data = res.json()
                    answer = data.get("answer", "")
                    results = []
                    for r in data.get("results", []):
                        domain = urlparse(r.get("url", "")).netloc.replace("www.", "")
                        results.append(
                            {
                                "title": r.get("title", "News Wire Report"),
                                "url": r.get("url", ""),
                                "content": r.get("content", "")[:500],
                                "publisher": domain or "Verified News Outlet",
                            }
                        )
                    return {"results": results, "answer": answer}
        except Exception as e:
            logger.warning(f"Tavily search query failed: {e}")

        return {"results": [], "answer": ""}

    @classmethod
    def _query_ddgs(cls, query: str, max_results: int = 3) -> List[Dict[str, str]]:
        """Queries DuckDuckGo search as a reliable, zero-cost fallback."""
        if DDGS is None:
            logger.warning("DDGS/duckduckgo_search library is not available, skipping web fallback")
            return []
        results = []
        try:
            with DDGS() as ddgs:
                ddg_res = list(ddgs.text(query, max_results=max_results))
                for r in ddg_res:
                    domain = urlparse(r.get("href", "")).netloc.replace("www.", "")
                    results.append(
                        {
                            "title": r.get("title", ""),
                            "url": r.get("href", ""),
                            "content": r.get("body", "")[:500],
                            "publisher": domain or "Web Source",
                        }
                    )
        except Exception as e:
            logger.error(f"DDGS search query failed: {e}")

        return results
