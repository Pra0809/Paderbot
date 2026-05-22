"""
Index pages. jsonl into a ChromaDB collection with multilingual e5 embeddings.

Pipeline:
  pages. jsonl  →  paragraph chunks (target 800 chars, max 1500)
                →  e5 embeddings (with required "passage: " prefix)
                →  ChromaDB persistent collection with metadata

Run once. Re-runs wipe and rebuild the collection (use --keep to skip if exists).

Usage:
    python index.py                # full rebuild
    python index.py --keep         # skip if collection already populated
    python index.py --dry-run      # chunk and report, don't embed
"""

import argparse
import json
import re
import sys
from pathlib import Path

import chromadb
from sentence_transformers import SentenceTransformer

# ============================================================
# Config
# ============================================================
PAGES_PATH = Path("data/pages.jsonl")
CHROMA_PATH = "./chroma_db"
COLLECTION_NAME = "paderbot"
EMBED_MODEL_NAME = "intfloat/multilingual-e5-base"

CHUNK_TARGET = 800       # try to land near this size
CHUNK_MAX = 1500         # never exceed this
BATCH_SIZE = 64          # embed in batches for speed


# ============================================================
# Chunking — paragraph-aware
# ============================================================
def chunk_text(text, target=CHUNK_TARGET, max_size=CHUNK_MAX):
    """
    Split into paragraphs, then merge consecutive paragraphs until each chunk
    is near the `target`. Never exceed `max_size`. Long single paragraphs that
    exceed max_size get split on sentences, then on newlines, then on words
    as a last resort.
    """
    paras = [p.strip() for p in re.split(r"\n{2,}", text) if p.strip()]
    chunks = []
    buf = ""
    for p in paras:
        # Case A: single paragraph alone exceeds max_size — split it down
        if len(p) > max_size:
            if buf:
                chunks.append(buf)
                buf = ""
            for sub in _split_long_paragraph(p, max_size):
                chunks.append(sub)
            continue

        # Case B: appending p to buf would exceed max_size — flush buf, start new
        if buf and (len(buf) + len(p) + 2 > max_size):
            chunks.append(buf)
            buf = p
            continue

        # Case C: appending p keeps us under max_size — append if room AND under target
        if not buf:
            buf = p
        elif len(buf) < target:
            buf = buf + "\n\n" + p
        else:
            # buf is already at/above target, keep appending only if it still fits
            buf = buf + "\n\n" + p

    if buf:
        chunks.append(buf)
    return chunks


def _split_long_paragraph(p, max_size):
    """
    Split a paragraph that exceeds max_size.
    Strategy: try sentence boundaries → newlines → words. Always returns
    chunks ≤ max_size.
    """
    # First try: sentence-end punctuation followed by whitespace
    units = re.split(r"(?<=[.!?])\s+", p)
    # If that didn't help (very long "sentences"), also split on newlines
    if any(len(u) > max_size for u in units):
        units = re.split(r"\n+|(?<=[.!?;:])\s+", p)
    # Last resort: word-level split on any oversized unit
    final_units = []
    for u in units:
        if len(u) <= max_size:
            final_units.append(u)
        else:
            final_units.extend(_word_split(u, max_size))

    # Now greedily pack units into chunks
    chunks, buf = [], ""
    for u in final_units:
        if not buf:
            buf = u
        elif len(buf) + len(u) + 1 <= max_size:
            buf = buf + " " + u
        else:
            chunks.append(buf)
            buf = u
    if buf:
        chunks.append(buf)
    return chunks


def _word_split(s, max_size):
    """Crude word-level fallback. Guarantees output ≤ max_size."""
    words = s.split()
    chunks, buf = [], ""
    for w in words:
        if not buf:
            buf = w
        elif len(buf) + len(w) + 1 <= max_size:
            buf = buf + " " + w
        else:
            chunks.append(buf)
            buf = w
    if buf:
        chunks.append(buf)
    return chunks
    
def guess_section(chunk):
    """ Heuristic: if a chunk starts with a short title-like line, treat as section header."""
    first_line = chunk.split("\n", 1)[0].strip()
    if 3 < len(first_line) < 80 and not first_line.endswith((".", "?", "!", ":", ",")):
        return first_line
    return None
    

# ============================================================
# Main
# ============================================================
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--keep", action="store_true", help="Skip if collection already populated")
    parser.add_argument("--dry-run", action="store_true", help="Chunk & report only; don't embed")
    args = parser.parse_args()

    # Sanity check input
    if not PAGES_PATH.exists():
        sys.exit(f"ERROR: {PAGES_PATH} not found. Did you run scrape.py first?")

    pages = [json.loads(line) for line in PAGES_PATH.open()]
    print(f"Loaded {len(pages)} pages from {PAGES_PATH}")
    en_count = sum(1 for p in pages if p["language"] == "en")
    de_count = sum(1 for p in pages if p["language"] == "de")
    print(f"  Languages: en={en_count}, de={de_count}")

    # Chunk every page
    print(f"\nChunking (target {CHUNK_TARGET} chars, max {CHUNK_MAX})...")
    all_chunks = []
    for p in pages:
        page_chunks = chunk_text(p["text"])
        for i, c in enumerate(page_chunks):
            section = guess_section(c)
            all_chunks.append({
                "text": c,
                "metadata": {
                    "url": p["url"],
                    "title": p["title"],
                    "language": p["language"],
                    "chunk_index": i,
                    "n_chunks_in_page": len(page_chunks),
                    "section": section or "",     # ChromaDB metadata can't be None
                    "char_count": len(c),
                },
            })

    print(f"  → {len(all_chunks)} chunks total")
    chunk_lens = [c["metadata"]["char_count"] for c in all_chunks]
    print(f"  Chunk lengths: min={min(chunk_lens)}, max={max(chunk_lens)}, mean={sum(chunk_lens)//len(chunk_lens)}")
    en_chunks = sum(1 for c in all_chunks if c["metadata"]["language"] == "en")
    de_chunks = sum(1 for c in all_chunks if c["metadata"]["language"] == "de")
    print(f"  Chunks by language: en={en_chunks}, de={de_chunks}")

    if args.dry_run:
        print("\n[dry-run] Stopping before embedding.")
        return

    # Set up ChromaDB
    chroma = chromadb.PersistentClient(path=CHROMA_PATH)
    if args.keep:
        try:
            existing = chroma.get_collection(COLLECTION_NAME)
            if existing.count() > 0:
                print(f"\nCollection '{COLLECTION_NAME}' already has {existing.count()} items. Skipping (--keep).")
                return
        except Exception:
            pass

    print(f"\nRebuilding collection '{COLLECTION_NAME}'...")
    try:
        chroma.delete_collection(COLLECTION_NAME)
    except Exception:
        pass
    coll = chroma.create_collection(
        name=COLLECTION_NAME,
        metadata={"hnsw:space": "cosine"},
    )

    # Load embedding model
    print(f"\nLoading {EMBED_MODEL_NAME}...")
    embedder = SentenceTransformer(EMBED_MODEL_NAME)
    print(f"  Embedding dim: {embedder.get_sentence_embedding_dimension()}")

    # Embed in batches.
    # CRITICAL: e5 requires "passage: " prefix for indexed documents.
    print(f"\nEmbedding {len(all_chunks)} chunks in batches of {BATCH_SIZE}...")
    for start in range(0, len(all_chunks), BATCH_SIZE):
        batch = all_chunks[start : start + BATCH_SIZE]
        texts = [f"passage: {c['text']}" for c in batch]
        embs = embedder.encode(texts, normalize_embeddings=True, show_progress_bar=False).tolist()
        coll.add(
            ids=[f"c_{start + i}" for i in range(len(batch))],
            documents=[c["text"] for c in batch],
            embeddings=embs,
            metadatas=[c["metadata"] for c in batch],
        )
        print(f"  embedded {min(start + BATCH_SIZE, len(all_chunks))}/{len(all_chunks)}")

    print(f"\n✓ Indexed {coll.count()} chunks into '{COLLECTION_NAME}'")
    print(f"  Storage: {CHROMA_PATH}")


if __name__ == "__main__":
    main()
