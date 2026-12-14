"""Bounded storage retries and immutable artifact writes for parsing only."""
import json
import os
from pathlib import Path
import tempfile
import time

from google.api_core.exceptions import (DeadlineExceeded, GatewayTimeout, InternalServerError,
                                         NotFound, PreconditionFailed, ServiceUnavailable, TooManyRequests)

from .storage import ObjectStore


class ParseStore(ObjectStore):
    def __init__(self, root):
        super().__init__(root)
        if self.local is not None and os.name == "nt" and not str(self.local).startswith("\\\\?\\"):
            self.local = Path("\\\\?\\" + str(self.local))

    @staticmethod
    def _retry(function):
        for attempt in range(3):
            try:
                return function()
            except (DeadlineExceeded, GatewayTimeout, InternalServerError, ServiceUnavailable, TooManyRequests):
                if attempt == 2:
                    raise
                time.sleep(2 ** attempt)

    def read_bytes(self, key):
        if self.local is not None:
            return super().read_bytes(key)
        return self._retry(lambda: self.bucket.blob(self._name(key)).download_as_bytes(timeout=15, retry=None))

    def write_bytes(self, key, data, *, create_only=True):
        if self.local is not None:
            path = self.local / self._name(key)
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".tmp-", delete=False) as stream:
                stream.write(data)
                temporary = Path(stream.name)
            try:
                if create_only:
                    os.link(temporary, path)
                else:
                    os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
            return
        kwargs = {"if_generation_match": 0} if create_only else {}
        return self._retry(lambda: self.bucket.blob(self._name(key)).upload_from_string(
            data, timeout=15, retry=None, **kwargs))

    def list_keys(self, prefix):
        if self.local is not None:
            return super().list_keys(prefix)
        name = self._name(prefix).rstrip("/") + "/"
        trim = len(self.prefix) + 1 if self.prefix else 0
        return self._retry(lambda: sorted(blob.name[trim:] for blob in self.client.list_blobs(
            self.bucket, prefix=name, timeout=15, retry=None)))


def optional_json(store, key):
    try:
        return store.read_json(key)
    except (FileNotFoundError, NotFound):
        return None


def put_once(store, key, value):
    try:
        store.write_json(key, value)
        return value
    except (FileExistsError, PreconditionFailed):
        existing = store.read_json(key)
        if existing != value:
            raise ValueError("Immutable parsing artifact differs: " + key)
        return existing


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
