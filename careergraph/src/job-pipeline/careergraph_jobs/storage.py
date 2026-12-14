"""Small object store interface shared by local tests and GCS execution."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path, PurePosixPath


def jsonl(rows: list[dict]) -> bytes:
    return ("".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows)).encode()


def read_jsonl(data: bytes) -> list[dict]:
    return [json.loads(line) for line in data.decode("utf-8").split("\n") if line.strip()]


class ObjectStore:
    def __init__(self, root: str):
        self.root = root.rstrip("/")
        if root.startswith("gs://"):
            from google.cloud import storage

            bucket_name, _, prefix = root[5:].partition("/")
            if not bucket_name:
                raise ValueError("GCS root needs a bucket name")
            self.client = storage.Client()
            self.bucket = self.client.bucket(bucket_name)
            self.prefix = prefix.strip("/")
            self.local = None
        else:
            self.local = Path(root).resolve()
            self.client = self.bucket = None
            self.prefix = ""

    def _name(self, key: str) -> str:
        if not key or key.startswith("/") or "\\" in key or ":" in key or ".." in PurePosixPath(key).parts:
            raise ValueError(f"Unsafe object key: {key!r}")
        key = key.strip("/")
        return f"{self.prefix}/{key}" if self.prefix else key

    def read_bytes(self, key: str) -> bytes:
        name = self._name(key)
        if self.local is not None:
            return (self.local / name).read_bytes()
        return self.bucket.blob(name).download_as_bytes()

    def write_bytes(self, key: str, data: bytes, *, create_only: bool = True) -> None:
        name = self._name(key)
        if self.local is not None:
            path = self.local / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if create_only:
                with path.open("xb") as stream:
                    stream.write(data)
            else:
                with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
                    stream.write(data)
                    temporary = Path(stream.name)
                os.replace(temporary, path)
            return
        blob = self.bucket.blob(name)
        kwargs = {"if_generation_match": 0} if create_only else {}
        blob.upload_from_string(data, **kwargs)

    def exists(self, key: str) -> bool:
        name = self._name(key)
        return (self.local / name).exists() if self.local is not None else self.bucket.blob(name).exists()

    def read_json(self, key: str):
        return json.loads(self.read_bytes(key))

    def write_json(self, key: str, value, *, create_only: bool = True) -> None:
        self.write_bytes(key, (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode(),
                         create_only=create_only)

    def list_keys(self, prefix: str) -> list[str]:
        name = self._name(prefix)
        if self.local is not None:
            base = self.local / name
            if not base.exists():
                return []
            return sorted(str(path.relative_to(self.local)).replace("\\", "/") for path in base.rglob("*") if path.is_file())
        full_prefix = name.rstrip("/") + "/"
        trim = len(self.prefix) + 1 if self.prefix else 0
        return sorted(blob.name[trim:] for blob in self.client.list_blobs(self.bucket, prefix=full_prefix))

    def compare_and_swap_json(self, key: str, value, expected_generation: int | None) -> None:
        """Move the current-release pointer without losing concurrent updates."""
        data = (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()
        if self.local is not None:
            self.write_bytes(key, data, create_only=False)
            return
        blob = self.bucket.blob(self._name(key))
        blob.upload_from_string(data, if_generation_match=expected_generation or 0)

    def generation(self, key: str) -> int | None:
        if self.local is not None:
            return None
        blob = self.bucket.get_blob(self._name(key))
        return int(blob.generation) if blob else None
