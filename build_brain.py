"""Build the optional FAISS textbook index for JARVIS/photo RAG.

Operator tool, not part of the deployed API: the RAG packages are
deliberately not in requirements.txt. Install them in a separate
environment, put PDFs under knowledge_base/, run this, then deploy
the produced faiss_index/ directory and set FAISS_INDEX_PATH.

Exit codes are honest: 2 = optional deps missing, 1 = nothing to
index / build failed, 0 = index written.
"""

import os
import sys

KNOWLEDGE_BASE_DIR = "knowledge_base"
FAISS_INDEX_PATH = "faiss_index"
EMBEDDING_MODEL = "all-MiniLM-L6-v2"


def build_brain() -> int:
    try:
        from langchain_community.document_loaders import PyPDFLoader
        from langchain_community.vectorstores import FAISS
        from langchain_huggingface import HuggingFaceEmbeddings
        try:
            from langchain_text_splitters import (
                RecursiveCharacterTextSplitter,
            )
        except ImportError:  # older langchain layout
            from langchain.text_splitter import (
                RecursiveCharacterTextSplitter,
            )
    except ImportError as exc:
        print(
            "Optional RAG dependencies are not installed "
            f"({exc.name}). Install langchain-community, "
            "langchain-huggingface, langchain-text-splitters, "
            "faiss-cpu and pypdf in a separate environment; they "
            "are intentionally not API runtime dependencies."
        )
        return 2

    pdf_files = sorted(
        os.path.join(root, name)
        for root, _dirs, files in os.walk(KNOWLEDGE_BASE_DIR)
        for name in files
        if name.lower().endswith(".pdf")
    )
    if not pdf_files:
        print(
            "No PDFs found. Put NCERT/HC Verma PDFs inside "
            f"'{KNOWLEDGE_BASE_DIR}/' first."
        )
        return 1

    documents = []
    for pdf_path in pdf_files:
        print(f"Reading {os.path.basename(pdf_path)}...")
        try:
            documents.extend(PyPDFLoader(pdf_path).load())
        except Exception as exc:
            print(
                f"Error reading {os.path.basename(pdf_path)}: "
                f"{type(exc).__name__}"
            )
    print(f"Loaded {len(documents)} pages in total.")
    if not documents:
        print("No readable pages in those PDFs; index not built.")
        return 1

    splitter = RecursiveCharacterTextSplitter(
        chunk_size=1000, chunk_overlap=200
    )
    chunks = splitter.split_documents(documents)
    print(f"Created {len(chunks)} chunks.")
    if not chunks:
        print("No text chunks produced; index not built.")
        return 1

    revision = os.getenv("EMBEDDING_MODEL_REVISION", "").strip() or None
    embeddings = HuggingFaceEmbeddings(
        model_name=EMBEDDING_MODEL,
        model_kwargs={"revision": revision} if revision else {},
    )
    if os.path.exists(FAISS_INDEX_PATH):
        print(f"Overwriting existing '{FAISS_INDEX_PATH}/' index.")
    FAISS.from_documents(chunks, embeddings).save_local(FAISS_INDEX_PATH)
    print(
        f"Done. Deploy '{FAISS_INDEX_PATH}/' and set "
        "FAISS_INDEX_PATH to enable textbook context."
    )
    return 0


if __name__ == "__main__":
    sys.exit(build_brain())
