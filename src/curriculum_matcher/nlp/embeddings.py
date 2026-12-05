"""
src/curriculum_matcher/nlp/embeddings.py

The ONE place that owns the sentence-transformer model. Both
scripts/build_skill_database.py (storing industry skills) and
matching/gap_analysis.py (embedding a student's / college's skills) call
embed_texts(), so they are guaranteed to use the same model and the same
normalisation. Vectors are L2-normalised, so a dot product IS cosine similarity.

The model is downloaded from Hugging Face on first use (~90 MB), then cached.
"""

from __future__ import annotations

import numpy as np

DEFAULT_MODEL = "all-MiniLM-L6-v2"

_models: dict = {}


def get_model(model_name: str = DEFAULT_MODEL):
    """Loads a model once per process and reuses it."""
    if model_name not in _models:
        from sentence_transformers import SentenceTransformer  # slow import, so do it lazily

        _models[model_name] = SentenceTransformer(model_name)
    return _models[model_name]


def normalize_rows(matrix) -> np.ndarray:
    """Scales every row to length 1 (all-zero rows are left as zeros)."""
    matrix = np.asarray(matrix, dtype=float)
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return matrix / norms


def embed_texts(
    texts,
    model_name: str = DEFAULT_MODEL,
    normalize: bool = True,
    batch_size: int = 64,
) -> np.ndarray:
    """Returns a (len(texts) x dim) array of embeddings."""
    texts = list(texts)
    if not texts:
        return np.zeros((0, 0))
    vectors = get_model(model_name).encode(texts, batch_size=batch_size, show_progress_bar=False)
    vectors = np.asarray(vectors, dtype=float)
    return normalize_rows(vectors) if normalize else vectors
