"""Optional FAISS textbook index, loaded once, only when configured.

P3 re-audit finding: mentor.py and rag_features.py each tried to load
a FAISS index from the relative path ``faiss_index`` at import time
with ``allow_dangerous_deserialization=True`` (pickle). Whatever
directory the process happened to start in decided what got
unpickled, and the load was attempted even though no index ships in
the repo.

Now: the index loads only when the operator explicitly sets
``FAISS_INDEX_PATH`` to an index they built themselves (build_brain.py)
and trust. Pickle deserialization of that directory is then a
deliberate operator decision, logged as such. Without the env var,
RAG is off and the API says so in its logs -- no import-time surprise,
no cwd-dependent code execution surface.
"""

from __future__ import annotations

import logging
import os
import threading

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_brain = None
_load_attempted = False


def get_rag_brain():
    """Return the FAISS index or None (RAG disabled/unavailable)."""
    global _brain, _load_attempted
    if _load_attempted:
        return _brain
    with _lock:
        if _load_attempted:
            return _brain
        _load_attempted = True
        index_path = os.getenv("FAISS_INDEX_PATH", "").strip()
        if not index_path:
            logger.info(
                "FAISS_INDEX_PATH not set; RAG textbook search is off"
            )
            return None
        try:
            from langchain_community.vectorstores import FAISS
            from langchain_huggingface import HuggingFaceEmbeddings

            logger.warning(
                "Loading FAISS index from FAISS_INDEX_PATH with pickle "
                "deserialization; only point this at an index you "
                "built and trust"
            )
            # Pin the embedding model revision when the operator
            # sets EMBEDDING_MODEL_REVISION (supply-chain hygiene);
            # the index must have been built with the same model.
            revision = os.getenv("EMBEDDING_MODEL_REVISION", "").strip()
            embeddings = HuggingFaceEmbeddings(
                model_name="all-MiniLM-L6-v2",
                **({"model_kwargs": {"revision": revision}}
                   if revision else {}),
            )
            _brain = FAISS.load_local(
                index_path,
                embeddings,
                allow_dangerous_deserialization=True,
            )
            logger.info("RAG textbook index loaded")
        except Exception:
            logger.exception(
                "FAISS index failed to load; continuing without RAG"
            )
            _brain = None
        return _brain


def rag_context(query: str, k: int, max_chars: int = 6000) -> str:
    """Top-k textbook chunks for ``query``, length-capped, or ''."""
    brain = get_rag_brain()
    if brain is None or not query:
        return ""
    try:
        docs = brain.similarity_search(query[:2000], k=k)
    except Exception:
        logger.exception("RAG similarity search failed")
        return ""
    text = "\n\n---\n\n".join(
        str(getattr(doc, "page_content", "")) for doc in docs
    )
    # Textbook chunks are operator-supplied, but cap them anyway so a
    # bad index cannot blow up prompt cost.
    return text[:max_chars]
