"""Validated, versioned calls to the v5 line classifier service, with write-once score caching.

This module scores one JD. It does not select lines or run a parsing pipeline.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from urllib.parse import urlsplit

from google.api_core.exceptions import NotFound, PreconditionFailed
import requests

from .storage import ObjectStore

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "schemas"), str(ROOT / "src/jd-parser")]
from v6_pipeline import validate_scored  # noqa: E402 - component module paths

VERSION_PATTERN = re.compile(r".+-sha256-[0-9a-f]{64}")


class EndpointError(RuntimeError):
    """An endpoint failed; an explicitly configured backup may be attempted."""


class ClassifierUnavailable(RuntimeError):
    def __init__(self, failures: list[dict]):
        self.failures = failures
        super().__init__("All classifier endpoints failed: " + json.dumps(failures))


@dataclass(frozen=True)
class ClassificationResult:
    source_sha256: str
    model: str
    predictions: dict
    cache_key: str
    cache_hit: bool
    endpoint_url: str
    http_attempts: dict
    failures: list[dict]


class ClassifierClient:
    def __init__(self, store: ObjectStore, url: str, *, backup_url: str | None = None,
                 timeout: float = 30, max_attempts: int = 3, backoff: float = 1,
                 session: requests.Session | None = None, sleep=time.sleep):
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Classifier timeout must be positive and finite")
        if type(max_attempts) is not int or not 1 <= max_attempts <= 5:
            raise ValueError("Classifier max_attempts must be between 1 and 5")
        if not math.isfinite(backoff) or backoff < 0:
            raise ValueError("Classifier backoff must be nonnegative and finite")
        self.urls = [self._url(value) for value in [url, backup_url] if value is not None]
        if not self.urls:
            raise ValueError("A primary classifier URL is required")
        self.store, self.timeout, self.max_attempts = store, timeout, max_attempts
        self.backoff, self.session, self.sleep = backoff, session or requests.Session(), sleep
        self._tokens: dict[str, tuple[float, str]] = {}

    def _headers(self, url: str) -> dict:
        """A private Cloud Run service needs an ID token for its URL; other URLs get none."""
        if not urlsplit(url).netloc.endswith(".run.app"):
            return {}
        # GitHub Actions signs in through Workload Identity Federation, whose credentials cannot
        # mint ID tokens locally; the workflow gets one for the service URL and passes it here.
        given = os.environ.get("CAREERGRAPH_CLASSIFIER_TOKEN")
        if given:
            return {"Authorization": f"Bearer {given}"}
        expires, token = self._tokens.get(url, (0.0, ""))
        if time.time() >= expires:
            import google.auth.transport.requests
            from google.oauth2 import id_token

            token = id_token.fetch_id_token(google.auth.transport.requests.Request(), url)
            self._tokens[url] = (time.time() + 45 * 60, token)
        return {"Authorization": f"Bearer {token}"}

    @staticmethod
    def _url(value: str) -> str:
        parsed = urlsplit(value)
        if (parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username
                or parsed.password or parsed.query or parsed.fragment):
            raise ValueError("Classifier URL must be an HTTP(S) base URL without credentials or query")
        return value.rstrip("/")

    @classmethod
    def from_env(cls, store: ObjectStore) -> ClassifierClient:
        url = os.environ.get("CAREERGRAPH_CLASSIFIER_URL")
        if not url:
            raise ValueError("Set CAREERGRAPH_CLASSIFIER_URL to the classifier base URL")
        return cls(store, url, backup_url=os.environ.get("CAREERGRAPH_CLASSIFIER_BACKUP_URL") or None,
                   timeout=float(os.environ.get("CAREERGRAPH_CLASSIFIER_TIMEOUT_SECONDS", "30")),
                   max_attempts=int(os.environ.get("CAREERGRAPH_CLASSIFIER_MAX_ATTEMPTS", "3")))

    def _request(self, url: str, path: str, attempts: dict, description: str | None = None) -> dict:
        method = "GET" if description is None else "POST"
        for attempt in range(self.max_attempts):
            attempts[path] += 1
            try:
                with self.session.request(method, url + path, timeout=(min(5, self.timeout), self.timeout),
                                          headers=self._headers(url),
                                          json=None if description is None else {"description_text": description},
                                          allow_redirects=False) as response:
                    status = response.status_code
                    if status == 429 or 500 <= status < 600:
                        error = f"{path}: HTTP {status}"
                    elif status != 200:
                        raise EndpointError(f"{path}: HTTP {status}")
                    else:
                        try:
                            body = response.json()
                        except ValueError as exc:
                            raise EndpointError(f"{path}: invalid JSON") from exc
                        if not isinstance(body, dict):
                            raise EndpointError(f"{path}: expected a JSON object")
                        return body
            except (requests.Timeout, requests.ConnectionError) as exc:
                error = f"{path}: {type(exc).__name__}"
            except requests.RequestException as exc:
                raise EndpointError(f"{path}: {type(exc).__name__}") from exc
            if attempt + 1 < self.max_attempts:
                self.sleep(self.backoff * 2 ** attempt)
        raise EndpointError(f"{error}; exhausted {self.max_attempts} attempts")

    @staticmethod
    def _validate(description: str, predictions: dict, model: str) -> None:
        if not isinstance(predictions, dict) or predictions.get("model") != model:
            raise ValueError("Prediction model does not match endpoint metadata")
        validate_scored(description, predictions)

    def _cached(self, key: str, description: str, source_hash: str, model: str) -> dict | None:
        try:
            record = self.store.read_json(key)
        except (FileNotFoundError, NotFound):
            return None
        if (not isinstance(record, dict) or record.get("schema_version") != 1
                or record.get("source_sha256") != source_hash or record.get("model") != model):
            raise ValueError("Classifier cache identity is invalid: " + key)
        self._validate(description, record.get("predictions"), model)
        return record["predictions"]

    def model_versions(self) -> dict[str, str]:
        """Resolve endpoint versions without making any prediction requests."""
        versions, failures = {}, []
        for url in self.urls:
            try:
                model = self._request(url, "/metadata", {"/metadata": 0, "/predict": 0}).get("model")
                if not isinstance(model, str) or not VERSION_PATTERN.fullmatch(model):
                    raise EndpointError("Invalid classifier model version")
                versions[url] = model
            except EndpointError as exc:
                failures.append({"endpoint_url": url, "error": str(exc)})
        if not versions:
            raise ClassifierUnavailable(failures)
        return versions

    def classify(self, description: str, *, expected_models: dict[str, str] | None = None) -> ClassificationResult:
        if not isinstance(description, str) or not description.strip() or len(description) > 100_000:
            raise ValueError("JD description must contain 1 to 100000 characters")
        source_hash = hashlib.sha256(description.encode("utf-8")).hexdigest()
        failures, attempts = [], {"/metadata": 0, "/predict": 0}
        for url in self.urls:
            try:
                metadata = self._request(url, "/metadata", attempts)
                model = metadata.get("model")
                if not isinstance(model, str) or not VERSION_PATTERN.fullmatch(model):
                    raise EndpointError("/metadata: expected a content-derived sha256 model version")
                if expected_models is not None and expected_models.get(url) != model:
                    raise EndpointError("/metadata: model changed from the pinned parsing run")
            except EndpointError as exc:
                failures.append({"endpoint_url": url, "error": str(exc)})
                continue
            cache_hash = hashlib.sha256(json.dumps([source_hash, model]).encode("utf-8")).hexdigest()
            key = f"derived/classifier_scores/v5/{cache_hash}.json"
            cached = self._cached(key, description, source_hash, model)
            if cached is not None:
                return ClassificationResult(source_hash, model, cached, key, True, url, attempts, failures)
            try:
                predictions = self._request(url, "/predict", attempts, description)
                try:
                    self._validate(description, predictions, model)
                except ValueError as exc:
                    raise EndpointError("/predict: " + str(exc)) from exc
            except EndpointError as exc:
                failures.append({"endpoint_url": url, "error": str(exc)})
                continue
            record = {"schema_version": 1, "source_sha256": source_hash, "model": model,
                      "predictions": predictions}
            try:
                self.store.write_json(key, record)
            except (FileExistsError, PreconditionFailed):
                # A concurrent worker won the create-only write; validate and reuse its result.
                predictions = self._cached(key, description, source_hash, model)
                if predictions is None:
                    raise RuntimeError("Classifier cache disappeared after concurrent creation")
            return ClassificationResult(source_hash, model, predictions, key, False, url, attempts, failures)
        raise ClassifierUnavailable(failures)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True, help="Job JSON or snapshot JSON array")
    parser.add_argument("--job-id", help="Select one job when input is an array")
    parser.add_argument("--cache-root", default=os.environ.get("CAREERGRAPH_CLASSIFIER_CACHE_ROOT"),
                        help="GCS gs://bucket/prefix or local directory")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not args.cache_root:
        parser.error("Provide --cache-root or CAREERGRAPH_CLASSIFIER_CACHE_ROOT")
    if args.output.exists():
        parser.error("Output already exists")
    payload = json.loads(args.input.read_text(encoding="utf-8"))
    jobs = payload if isinstance(payload, list) else [payload]
    jobs = [job for job in jobs if args.job_id is None or job["job_id"] == args.job_id]
    if len(jobs) != 1:
        parser.error("Select exactly one JD using --job-id")
    result = ClassifierClient.from_env(ObjectStore(args.cache_root)).classify(jobs[0]["description_text"])
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump({"job_id": jobs[0]["job_id"], **asdict(result)}, stream, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
