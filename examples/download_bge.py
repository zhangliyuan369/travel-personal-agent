"""Fetch the pinned, quantized ONNX models for the optional local policy retriever."""

import argparse
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

MODELS = [
    (
        "encoder",
        "Xenova/bge-m3",
        "4de13258303883538bd53b696b452bf8099f0858",
        [
            (
                "tokenizer.json",
                17082821,
                "6710678b12670bc442b99edc952c4d996ae309a7020c1fa0096dd245c2faf790",
            ),
            (
                "onnx/model_quantized.onnx",
                569694530,
                "0826f8c1ab9edf1801db86c61919d4d108e8bfc0b809ec823ad366882ff0b77d",
            ),
        ],
    ),
    (
        "reranker",
        "onnx-community/bge-reranker-v2-m3-ONNX",
        "6f5ff65298512715a1e669753bc754d2bc8f367b",
        [
            (
                "tokenizer.json",
                17082900,
                "8bf8afbfd11306bd872018c53bfdf2e160a56f8edbcf49933324404791c148d3",
            ),
            (
                "onnx/model_quantized.onnx",
                570727094,
                "912fc1215c2dbff6499700534bd8d31253af01573861abbfc43afd1fab6cce5d",
            ),
        ],
    ),
]


def verified(path: Path, size: int, digest: str) -> bool:
    if not path.is_file() or path.stat().st_size != size:
        return False
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest() == digest


def fetch(client: httpx.Client, url: str, dest: Path, size: int, digest: str):
    if verified(dest, size, digest):
        print("Verified", dest)
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    block = 16 * 1024**2
    with TemporaryDirectory(dir=dest.parent) as folder:
        temp = Path(folder) / dest.name
        with temp.open("wb") as out:
            for start in range(0, size, block):
                end = min(start + block, size) - 1
                with client.stream("GET", url, headers={"Range": f"bytes={start}-{end}"}) as r:
                    r.raise_for_status()
                    if r.status_code == 206:
                        if r.headers.get("Content-Range") != f"bytes {start}-{end}/{size}":
                            raise ValueError(f"Unexpected range for {dest}")
                    elif start or r.status_code != 200:
                        raise ValueError(f"Missing range for {dest}")
                    for chunk in r.iter_bytes():
                        out.write(chunk)
                    if r.status_code == 200:
                        break
        if not verified(temp, size, digest):
            raise ValueError(f"Model size or SHA-256 mismatch for {dest}")
        temp.replace(dest)
        print("Downloaded and verified", dest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, nargs="?", default=Path("models"))
    args = parser.parse_args()
    with httpx.Client(follow_redirects=True, timeout=120) as client:
        for folder, repo, rev, files in MODELS:
            for name, size, digest in files:
                url = f"https://huggingface.co/{repo}/resolve/{rev}/{name}"
                fetch(client, url, args.root / folder / Path(name).name, size, digest)
