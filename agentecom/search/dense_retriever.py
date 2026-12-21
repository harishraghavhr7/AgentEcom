"""
Dense Vector Retriever for AgentEcom.
Provides semantic and natural-language similarity search using float32 normalized
dense vector embeddings, O(N) argpartition top-k selection, incremental upsert/remove,
non-blocking async search via threadpool offloading, and optional ANN backend (FAISS/hnswlib).
"""

import asyncio
import logging
from typing import List, Dict, Any, Tuple, Optional
import numpy as np
from agentecom.config import settings

logger = logging.getLogger("agentecom.search.dense")


class DenseRetriever:
    def __init__(self, model_name: Optional[str] = None, ann_threshold: Optional[int] = None):
        self.model_name = model_name or settings.EMBEDDING_MODEL_NAME
        self.ann_threshold = ann_threshold if ann_threshold is not None else getattr(settings, "ANN_INDEX_THRESHOLD", 1000)
        self._model = None
        self.corpus_docs: List[Dict[str, Any]] = []
        self._sku_to_idx: Dict[str, int] = {}
        self.doc_embeddings: Optional[np.ndarray] = None  # shape (N, D), dtype float32
        self._ann_backend: Optional[str] = None
        self._ann_index: Any = None

    def _get_model(self):
        if self._model is None:
            from sentence_transformers import SentenceTransformer
            self._model = SentenceTransformer(self.model_name)
        return self._model

    @staticmethod
    def _normalize_vec(vec: np.ndarray) -> np.ndarray:
        arr = np.asarray(vec, dtype=np.float32)
        if arr.ndim == 1:
            norm = float(np.linalg.norm(arr))
            return arr / norm if norm > 0.0 else arr
        norms = np.linalg.norm(arr, axis=1, keepdims=True)
        norms[norms == 0.0] = 1.0
        return arr / norms

    def _rebuild_sku_map(self) -> None:
        self._sku_to_idx = {
            doc["sku"]: i for i, doc in enumerate(self.corpus_docs) if doc.get("sku")
        }

    def _maybe_build_ann_index(self) -> None:
        """Build an approximate nearest-neighbor index (FAISS or hnswlib) when available and large enough."""
        self._ann_index = None
        self._ann_backend = None
        if self.doc_embeddings is None or len(self.corpus_docs) < self.ann_threshold:
            return

        dim = self.doc_embeddings.shape[1]
        # 1. Try FAISS (IndexFlatIP / IndexHNSWFlat)
        try:
            import faiss  # type: ignore
            if len(self.corpus_docs) >= 5000:
                idx = faiss.IndexHNSWFlat(dim, 32, faiss.METRIC_INNER_PRODUCT)
            else:
                idx = faiss.IndexFlatIP(dim)
            idx.add(np.ascontiguousarray(self.doc_embeddings, dtype=np.float32))
            self._ann_index = idx
            self._ann_backend = "faiss"
            logger.info(f"Built FAISS ANN index for {len(self.corpus_docs)} products.")
            return
        except ImportError:
            pass
        except Exception as e:
            logger.warning(f"Failed to build FAISS index, falling back to numpy: {e}")

        # 2. Try hnswlib
        try:
            import hnswlib  # type: ignore
            idx = hnswlib.Index(space="ip", dim=dim)
            idx.init_index(max_elements=max(len(self.corpus_docs), 1024), ef_construction=200, M=16)
            idx.add_items(self.doc_embeddings, list(range(len(self.corpus_docs))))
            idx.set_ef(64)
            self._ann_index = idx
            self._ann_backend = "hnswlib"
            logger.info(f"Built hnswlib ANN index for {len(self.corpus_docs)} products.")
        except ImportError:
            pass
        except Exception as e:
            logger.warning(f"Failed to build hnswlib index, falling back to numpy: {e}")

    def encode_text(self, text: str) -> np.ndarray:
        """Encode a single query or text synchronously (normalized float32)."""
        model = self._get_model()
        vec = model.encode(text, convert_to_numpy=True, normalize_embeddings=True)
        return np.asarray(vec, dtype=np.float32)

    async def encode_text_async(self, text: str) -> np.ndarray:
        """Encode a single query off the async event loop."""
        return await asyncio.to_thread(self.encode_text, text)

    def encode_batch(self, texts: List[str]) -> np.ndarray:
        """Batch encode list of texts synchronously (normalized float32)."""
        model = self._get_model()
        vecs = model.encode(texts, convert_to_numpy=True, normalize_embeddings=True)
        return np.asarray(vecs, dtype=np.float32)

    async def encode_batch_async(self, texts: List[str]) -> np.ndarray:
        """Batch encode list of texts off the async event loop."""
        return await asyncio.to_thread(self.encode_batch, texts)

    def build_index(self, products: List[Dict[str, Any]], precomputed_embeddings: Optional[List[List[float]]] = None) -> None:
        """
        Build float32 normalized dense vector index from catalog documents and precomputed embeddings.
        """
        self.corpus_docs = list(products)
        self._rebuild_sku_map()
        if not self.corpus_docs:
            self.doc_embeddings = None
            self._ann_index = None
            self._ann_backend = None
            return

        if precomputed_embeddings and len(precomputed_embeddings) == len(self.corpus_docs):
            self.doc_embeddings = self._normalize_vec(np.array(precomputed_embeddings, dtype=np.float32))
        else:
            texts = [
                f"{p.get('name', '')}. Category: {p.get('category', '')}. Description: {p.get('description', '')}. Attributes: {p.get('attributes_json', '')}"
                for p in self.corpus_docs
            ]
            self.doc_embeddings = self._normalize_vec(self.encode_batch(texts))

        self._maybe_build_ann_index()

    def upsert_document(self, product: Dict[str, Any], embedding: Optional[np.ndarray | List[float]] = None) -> None:
        """Incrementally insert or update a single product embedding without rebuilding the full matrix."""
        sku = product.get("sku")
        if not sku:
            return
        if embedding is not None:
            vec = self._normalize_vec(np.asarray(embedding, dtype=np.float32)).reshape(1, -1)
        else:
            text = f"{product.get('name', '')}. Category: {product.get('category', '')}. Description: {product.get('description', '')}. Attributes: {product.get('attributes_json', '')}"
            vec = self.encode_text(text).reshape(1, -1)

        existing_idx = self._sku_to_idx.get(sku)
        if existing_idx is not None and self.doc_embeddings is not None and existing_idx < len(self.corpus_docs):
            self.corpus_docs[existing_idx] = product
            self.doc_embeddings[existing_idx] = vec[0]
        else:
            self.corpus_docs.append(product)
            self._sku_to_idx[sku] = len(self.corpus_docs) - 1
            if self.doc_embeddings is None:
                self.doc_embeddings = vec
            else:
                self.doc_embeddings = np.vstack([self.doc_embeddings, vec]).astype(np.float32, copy=False)

        # Refresh ANN index only if one is active (keeps small/medium incremental writes O(1)/O(N) cheap)
        if self._ann_backend is not None or len(self.corpus_docs) >= self.ann_threshold:
            self._maybe_build_ann_index()

    def remove_document(self, sku: str) -> bool:
        """Incrementally remove a single product by SKU."""
        idx = self._sku_to_idx.get(sku)
        if idx is None:
            return False
        self.corpus_docs.pop(idx)
        if self.doc_embeddings is not None:
            if len(self.corpus_docs) == 0:
                self.doc_embeddings = None
            else:
                self.doc_embeddings = np.delete(self.doc_embeddings, idx, axis=0)
        self._rebuild_sku_map()
        if self._ann_backend is not None:
            self._maybe_build_ann_index()
        return True

    def _search_by_vector(self, query_vec: np.ndarray, top_k: int) -> List[Tuple[Dict[str, Any], float]]:
        n_docs = len(self.corpus_docs)
        if self.doc_embeddings is None or n_docs == 0 or top_k <= 0:
            return []

        k = min(top_k, n_docs)
        q_vec = self._normalize_vec(query_vec)

        # Use ANN backend if active
        if self._ann_index is not None and self._ann_backend == "faiss":
            scores_arr, indices_arr = self._ann_index.search(q_vec.reshape(1, -1), k)
            return [
                (self.corpus_docs[int(idx)], float(score))
                for idx, score in zip(indices_arr[0], scores_arr[0])
                if 0 <= int(idx) < n_docs
            ]
        if self._ann_index is not None and self._ann_backend == "hnswlib":
            indices_arr, distances_arr = self._ann_index.knn_query(q_vec, k=k)
            return [
                (self.corpus_docs[int(idx)], float(1.0 - dist))
                for idx, dist in zip(indices_arr[0], distances_arr[0])
                if 0 <= int(idx) < n_docs
            ]

        # Fast float32 dot product + O(N) argpartition top-k (avoids full O(N log N) argsort)
        scores = np.dot(self.doc_embeddings, q_vec)
        if k == n_docs:
            top_indices = np.argsort(scores)[::-1]
        else:
            part_indices = np.argpartition(scores, -k)[-k:]
            top_indices = part_indices[np.argsort(scores[part_indices])[::-1]]

        return [(self.corpus_docs[int(idx)], float(scores[int(idx)])) for idx in top_indices]

    def search(self, query: str, top_k: int = 10) -> List[Tuple[Dict[str, Any], float]]:
        """Dense cosine similarity search (synchronous)."""
        if self.doc_embeddings is None or not self.corpus_docs:
            return []

        try:
            top_k = int(top_k) if top_k is not None else 10
        except (ValueError, TypeError):
            top_k = 10

        if top_k <= 0:
            return []

        query_vec = self.encode_text(query)
        return self._search_by_vector(query_vec, top_k)

    async def search_async(self, query: str, top_k: int = 10) -> List[Tuple[Dict[str, Any], float]]:
        """Non-blocking dense cosine similarity search (offloads CPU encoding/matvec to threadpool)."""
        if self.doc_embeddings is None or not self.corpus_docs:
            return []
        return await asyncio.to_thread(self.search, query, top_k)
