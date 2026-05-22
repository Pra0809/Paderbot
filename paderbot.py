"""
paderbot.py — Core Q&A module.

Public interface:
    from paderbot import PaderBot
    bot = PaderBot()
    result = bot.query("How do I apply as an international student?")
    # result = {"answer": str, "sources": [...], "contexts": [...]}

The pipeline:
    question
      ↓ (optionally rewrite if vague)
    refined_query
      ↓ (hybrid: dense e5 + BM25, fused with RRF)
    top-k chunks
      ↓ (refuse if best chunk too distant)
    grounded prompt to LLM
      ↓
    cited answer + source URLs

Design decisions worth knowing:
  - Hybrid retrieval over dense-only: BM25 catches exact-match terms (BAföG,
    PAUL, program names) that dense embeddings sometimes smooth over.
  - Gated query rewriting: blindly rewriting hurts on simple factual lookups. We only rewrite when the query looks vague.
  - Strict refusal on low retrieval confidence: avoid hallucinating answers when the corpus doesn't have the info.
"""

import os
import re
from dataclasses import dataclass
from typing import Optional

import chromadb
import numpy as np
from groq import Groq
from rank_bm25 import BM25Okapi
from sentence_transformers import SentenceTransformer

# ============================================================
# Config
# ============================================================
CHROMA_PATH = "./chroma_db"
COLLECTION_NAME = "paderbot"
EMBED_MODEL_NAME = "intfloat/multilingual-e5-base"

GROQ_MODEL_GENERATE = "llama-3.3-70b-versatile"   # quality model for answers
GROQ_MODEL_REWRITE = "llama-3.1-8b-instant"       # cheap model for query rewriting

# Retrieval knobs
K_DENSE = 10            # top-k from dense before fusion
K_BM25 = 10             # top-k from BM25 before fusion
K_FINAL = 5             # final chunks sent to LLM
RRF_K = 60              # RRF constant (60 is the de-facto default)
MAX_DISTANCE = 0.40     # refuse if best chunk's distance > this
                        # e5 normalized cosine: 0.10-0.20 is great, 0.30+ is iffy

# Query-rewriting threshold (only rewrite if query is "vague")
MIN_WORDS_FOR_NO_REWRITE = 4      # short queries skip rewrite
VAGUE_KEYWORDS = {"tell me", "what about", "i wonder", "anything", "stuff"}


# ============================================================
# Data classes for clear return types
# ============================================================
@dataclass
class RetrievedChunk:
    text: str
    url: str
    title: str
    language: str
    chunk_index: int
    rank: int                 # rank in final result, 1-indexed
    distance_dense: Optional[float] = None
    score_bm25: Optional[float] = None
    score_rrf: float = 0.0


# ============================================================
# Helpers
# ============================================================
def tokenize_for_bm25(text: str) -> list[str]:
    """Lowercase word tokenization, accent-aware (German umlauts, etc.)."""
    return re.findall(r"\w+", text.lower(), flags=re.UNICODE)


def looks_vague(query: str) -> bool:
    """Heuristic: does the query look like it would benefit from rewriting?"""
    q = query.lower().strip()
    if len(q.split()) < MIN_WORDS_FOR_NO_REWRITE:
        return False           # short queries are usually direct lookups — DON'T rewrite
    if any(kw in q for kw in VAGUE_KEYWORDS):
        return True
    if q.endswith("?") and len(q.split()) > 8:
        return True            # long question-form queries often benefit
    return False


# ============================================================
# Main class
# ============================================================
class PaderBot:
    def __init__(self):
        self.embedder = SentenceTransformer(EMBED_MODEL_NAME)
        chroma = chromadb.PersistentClient(path=CHROMA_PATH)
        self.coll = chroma.get_collection(COLLECTION_NAME)

        # Load ALL documents once for BM25. Memory cost is small (~1MB for 586 chunks).
        all_data = self.coll.get(include=["documents", "metadatas"])
        self.bm25_docs = all_data["documents"]
        self.bm25_metas = all_data["metadatas"]
        self.bm25_ids = all_data["ids"]
        self.bm25 = BM25Okapi([tokenize_for_bm25(d) for d in self.bm25_docs])

        groq_key = os.environ.get("GROQ_API_KEY")
        if not groq_key:
            raise RuntimeError("GROQ_API_KEY not set in environment.")
        self.groq = Groq(api_key=groq_key)

        print(f"PaderBot ready: {len(self.bm25_docs)} chunks indexed")

    # --------------------------------------------------------
    # Step 1 — Optional query rewriting (gated)
    # --------------------------------------------------------
    def maybe_rewrite_query(self, question: str) -> str:
        if not looks_vague(question):
            return question
        prompt = (
            "Rewrite the question into ONE concise search query (max 12 words) "
            "optimized for semantic search over a Paderborn University knowledge base. "
            "Output ONLY a single line, no commentary, no quotes, no multiple alternatives.\n\n"
             f"QUESTION: {question}"
        )
        try:
            resp = self.groq.chat.completions.create(
                model=GROQ_MODEL_REWRITE,
                messages=[{"role": "user", "content": prompt}],
                temperature=0,
                max_tokens=80,
            )
            return resp.choices[0].message.content.strip().strip('"').strip("'")
        except Exception:
            # If rewriting fails for any reason, fall back to the original
            return question

    # --------------------------------------------------------
    # Step 2 — Hybrid retrieval (dense + BM25 + RRF)
    # --------------------------------------------------------
    def retrieve(self, query: str, k: int = K_FINAL, language: Optional[str] = None) -> list[RetrievedChunk]:
        # 2a) Dense retrieval (with required e5 prefix)
        q_emb = self.embedder.encode(f"query: {query}", normalize_embeddings=True).tolist()
        where = {"language": language} if language else None
        dense_res = self.coll.query(query_embeddings=[q_emb], n_results=K_DENSE, where=where)
        dense_ids = dense_res["ids"][0]
        dense_dists = dense_res["distances"][0]

        # 2b) BM25 retrieval (over the whole corpus, then optionally filter by language)
        bm25_scores = self.bm25.get_scores(tokenize_for_bm25(query))
        # Build (id, score, meta) tuples, then sort
        bm25_ranked = sorted(
            zip(self.bm25_ids, bm25_scores, self.bm25_metas),
            key=lambda x: -x[1],
        )
        # Apply language filter manually for BM25 (rank_bm25 doesn't support it)
        if language:
            bm25_ranked = [r for r in bm25_ranked if r[2]["language"] == language]
        bm25_ranked = bm25_ranked[:K_BM25]
        bm25_ids = [r[0] for r in bm25_ranked]

        # 2c) Reciprocal Rank Fusion
        rrf: dict[str, float] = {}
        rrf_meta: dict[str, dict] = {}
        for rank, cid in enumerate(dense_ids):
            rrf[cid] = rrf.get(cid, 0.0) + 1 / (RRF_K + rank)
        for rank, cid in enumerate(bm25_ids):
            rrf[cid] = rrf.get(cid, 0.0) + 1 / (RRF_K + rank)

        # Sort by fused score, take top k
        top = sorted(rrf.items(), key=lambda x: -x[1])[:k]

        # 2d) Fetch the full chunk data for the top-k
        top_ids = [cid for cid, _ in top]
        if not top_ids:
            return []
        chunks_data = self.coll.get(ids=top_ids, include=["documents", "metadatas"])
        # ChromaDB returns in arbitrary order — reorder to match top_ids
        id_to_data = {
            cid: (doc, meta)
            for cid, doc, meta in zip(chunks_data["ids"], chunks_data["documents"], chunks_data["metadatas"])
        }

        # Build dense-distance and bm25-score lookups
        dense_dist_by_id = dict(zip(dense_ids, dense_dists))

        results = []
        for rank, (cid, rrf_score) in enumerate(top, start=1):
            doc, meta = id_to_data[cid]
            results.append(RetrievedChunk(
                text=doc,
                url=meta["url"],
                title=meta["title"],
                language=meta["language"],
                chunk_index=meta["chunk_index"],
                rank=rank,
                distance_dense=dense_dist_by_id.get(cid),
                score_rrf=rrf_score,
            ))
        return results

    # --------------------------------------------------------
    # Step 3 — Refusal check
    # --------------------------------------------------------
    def should_refuse(self, chunks: list[RetrievedChunk]) -> bool:
        """Refuse if no chunks, or if best chunk's dense distance is too high.
        Note: chunks retrieved ONLY via BM25 won't have a dense distance — we trust those."""
        if not chunks:
            return True
        # If at least one of the top chunks has a good dense distance, we trust the result
        best_dense = min(
            (c.distance_dense for c in chunks if c.distance_dense is not None),
            default=None,
        )
        if best_dense is None:
            return False   # all came from BM25; trust keyword match
        return best_dense > MAX_DISTANCE

    # --------------------------------------------------------
    # Step 4 — Grounded generation
    # --------------------------------------------------------
    def generate_answer(self, question: str, chunks: list[RetrievedChunk]) -> str:
        # Format the context as a numbered list for the LLM to cite
        context_blocks = []
        for c in chunks:
            context_blocks.append(
                f"[{c.rank}] (source: {c.url})\n{c.text}"
            )
        context = "\n\n".join(context_blocks)

        system_msg = (
            "You are PaderBot, a helpful assistant for prospective international students at "
            "Paderborn University. Answer ONLY based on the provided context. "
            "Cite supporting context items with bracketed numbers like [1] or [2][3]. "
            "If the context doesn't contain the answer, respond with exactly: "
            "\"I don't have enough information to answer that based on the available sources.\" "
            "If the user writes in German, answer in German. If they write in English, answer in English."
        )
        user_msg = (
            f"CONTEXT:\n{context}\n\n"
            f"QUESTION: {question}"
        )
        resp = self.groq.chat.completions.create(
            model=GROQ_MODEL_GENERATE,
            messages=[
                {"role": "system", "content": system_msg},
                {"role": "user", "content": user_msg},
            ],
            temperature=0.2,
        )
        return resp.choices[0].message.content

    # --------------------------------------------------------
    # Public API
    # --------------------------------------------------------
    def query(self, question: str, language: Optional[str] = None) -> dict:
        """
        Full Q&A pipeline.
        Returns: {answer, sources, contexts, retrieval_query, refused}
        """
        # Step 1
        retrieval_query = self.maybe_rewrite_query(question)

        # Step 2
        chunks = self.retrieve(retrieval_query, k=K_FINAL, language=language)

        # Step 3
        if self.should_refuse(chunks):
            # Decide the refusal language: explicit override > detect from question > default English
            if force_answer_language == "de":
                refusal_lang = "de"
            elif force_answer_language == "en":
                refusal_lang = "en"
            else:
                # Auto-detect from question — simple heuristic: presence of common German function words
                q_lower = question.lower()
                german_markers = [" ist ", " ich ", " sind ", " was ", " wie ", " wo ", " wer ", " welche ", "?"]
                de_hits = sum(1 for m in german_markers if m in f" {q_lower} ")
                refusal_lang = "de" if de_hits >= 2 else "en"

            if refusal_lang == "de":
                refusal = "Ich habe nicht genug Informationen, um diese Frage anhand der verfügbaren Quellen zu beantworten."
            else:
                refusal = "I don't have enough information to answer that based on the available sources."
            return {
                "answer": refusal,
                "sources": [],
                "contexts": [c.__dict__ for c in chunks],
                "retrieval_query": retrieval_query,
                "refused": True,
            }


        # Step 4
        answer = self.generate_answer(question, chunks, force_language=force_answer_language)

        # Even if upstream confidence check passed, the LLM may have refused.
        # Detect refusal-shaped output and update the flag.
        refusal_markers = [
                            "don't have enough information",
                            "do not have enough information",
                            "nicht genug informationen",
                            "habe keine informationen",
                            "i don't know based on",
        ]
        answer_low = answer.lower()
        refused_in_answer = any(m in answer_low for m in refusal_markers)

        # On refusal, suppress sources — they weren't actually used to answer.
        sources = []
        if not refused_in_answer:
            sources = [
                {"rank": c.rank, "url": c.url, "title": c.title, "language": c.language}
                for c in chunks
            ]

        return {
            "answer": answer,
            "sources": sources,
            "contexts": [c.__dict__ for c in chunks],
            "retrieval_query": retrieval_query,
            "refused": refused_in_answer,
        }
