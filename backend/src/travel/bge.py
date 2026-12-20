"""Local ONNX inference. Load only explicit, pre-downloaded model directories."""

from functools import lru_cache
from pathlib import Path

import numpy as np


class _Session:
    def __init__(self, path: Path):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self.tokenizer = Tokenizer.from_file(str(path / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=512)
        self.tokenizer.enable_padding(
            pad_id=self.tokenizer.token_to_id("<pad>"), pad_token="<pad>"
        )
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(
            str(path / "model_quantized.onnx"),
            sess_options=options,
            providers=["CPUExecutionProvider"],
        )

    def predict(self, batch):
        encoded = self.tokenizer.encode_batch(batch)
        fields = {
            "input_ids": "ids",
            "attention_mask": "attention_mask",
            "token_type_ids": "type_ids",
        }
        feeds = {
            x.name: np.asarray(
                [getattr(item, fields[x.name]) for item in encoded], dtype=np.int64
            )
            for x in self.session.get_inputs()
        }
        return self.session.run(None, feeds)[0]


class BGE:
    def __init__(self, root: Path):
        self.encoder = _Session(root / "encoder")
        self.ranker = _Session(root / "reranker")
        # Cache static clause embeddings only, not user questions.
        self._document = lru_cache(maxsize=2048)(self._vector)

    def _vector(self, text: str):
        output = self.encoder.predict([text])
        vec = output[0, 0] if output.ndim == 3 else output[0]
        return vec / np.linalg.norm(vec)

    def dense(self, query: str, texts: list[str]) -> list[float]:
        q = self._vector(query)
        return [float(q @ self._document(t)) for t in texts]

    def rerank(self, query: str, texts: list[str]) -> list[float]:
        return self.ranker.predict([(query, t) for t in texts]).reshape(-1).tolist()
