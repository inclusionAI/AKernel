"""Allowlisted Distribution manifest operations for AKernel publications."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

ABANDONED_BATCH_SIZE = 256
MAX_REPOSITORY_LENGTH = 255
_COMPONENT = r"[a-z0-9]+(?:(?:__?|-+)[a-z0-9]+)*"
DIGEST = r"sha256:[0-9a-f]{64}"
ACCEPT = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)
LIMIT = 16 * 1024 * 1024


def publication_repository(prefix: str) -> re.Pattern:
    """Match the private single-image collection under a configured prefix."""
    max_prefix_length = MAX_REPOSITORY_LENGTH - 32 - len("//service-0")
    if (
        not isinstance(prefix, str)
        or len(prefix) > max_prefix_length
        or not re.fullmatch(_COMPONENT + rf"(?:/{_COMPONENT})*", prefix)
    ):
        raise ValueError("Invalid Registry repository_prefix")
    return re.compile(re.escape(prefix) + r"/[0-9a-f]{32}/service-0")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def trusted_url(value: str, *, origin: bool) -> str:
    url = urlsplit(value)
    if (
        url.scheme not in {"http", "https"}
        or not url.hostname
        or url.username is not None
        or url.password is not None
        or url.query
        or url.fragment
        or (origin and url.path not in {"", "/"})
    ):
        raise ValueError("Expected an explicit HTTP(S) service URL")
    return value.rstrip("/")


def request(url: str, headers: dict[str, str], *, method: str = "GET"):
    opener = build_opener(ProxyHandler({}), NoRedirect())
    try:
        with opener.open(Request(url, headers=headers, method=method), timeout=15) as r:
            data = r.read(LIMIT + 1)
            if len(data) > LIMIT:
                raise ValueError("Service response exceeds the metadata limit")
            return r.status, r.headers, data
    except HTTPError as exc:
        with exc:
            data = exc.read(LIMIT + 1)
            if len(data) > LIMIT:
                raise ValueError("Service error exceeds the metadata limit") from exc
            return exc.code, exc.headers, data


class Registry:
    def __init__(self, config: dict):
        self.origin = trusted_url(config["origin"], origin=True)
        self.authority = urlsplit(self.origin).netloc
        self.profile = config["profile"]
        if not isinstance(self.profile, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,62}", self.profile):
            raise ValueError("Expected a dedicated managed runtime profile")
        self.repository_prefix = config.get("repository_prefix")
        self._publication_repository = publication_repository(self.repository_prefix)
        realm = config.get("token_realm")
        self.realm = trusted_url(realm, origin=False) if realm else None
        self.service = config.get("token_service")
        self.credentials_file = config.get("credentials_file")
        if bool(self.realm) != bool(self.service) or bool(self.realm) != bool(
            self.credentials_file
        ):
            raise ValueError("Registry token realm, service and credentials are paired")

    def matches_authority(self, authority: str) -> bool:
        origin = urlsplit(self.origin)
        candidate = urlsplit(origin.scheme + "://" + authority)
        if not candidate.hostname or candidate.username is not None or candidate.password is not None:
            raise ValueError("Invalid image Registry authority")
        default = 443 if origin.scheme == "https" else 80
        return (candidate.hostname.rstrip("."), candidate.port or default) == (
            origin.hostname.rstrip("."), origin.port or default
        )

    def repository(self, value: str) -> str:
        authority, _, repository = value.partition("/")
        if authority != self.authority or not self._publication_repository.fullmatch(repository):
            raise ValueError("Image is outside this Registry's temporary build scope")
        return repository

    def call(self, qualified: str, suffix: str, *, method: str = "GET"):
        repository = self.repository(qualified)
        headers = {"Accept": ACCEPT}
        if self.realm:
            credentials = json.loads(Path(self.credentials_file).read_text())
            basic = base64.b64encode(
                (credentials["username"] + ":" + credentials["password"]).encode()
            ).decode("ascii")
            actions = "pull,delete" if method == "DELETE" else "pull"
            query = urlencode(
                {"service": self.service, "scope": f"repository:{repository}:{actions}"}
            )
            status, _, data = request(f"{self.realm}?{query}", {"Authorization": f"Basic {basic}"})
            if status != 200:
                raise ValueError(f"Registry token exchange returned HTTP {status}")
            payload = json.loads(data)
            token = payload.get("token") or payload.get("access_token")
            if not isinstance(token, str) or not token or re.search(r"\s", token):
                raise ValueError("Registry issued an invalid token")
            headers["Authorization"] = "Bearer " + token
        return request(f"{self.origin}/v2/{repository}/{suffix}", headers, method=method)

    def _metadata(self, repository: str, kind: str, target: str, size: int | None = None):
        if not re.fullmatch(DIGEST, target) and not (
            kind == "manifests" and re.fullmatch(r"build-[0-9a-f]{32}", target)
        ):
            raise ValueError("Invalid Registry metadata target")
        if size is not None and (type(size) is not int or not 0 <= size <= LIMIT):
            raise ValueError("Invalid Registry metadata size")
        status, headers, data = self.call(repository, kind + "/" + target)
        if status == 404:
            return None
        if status != 200:
            raise ValueError(f"Registry metadata read returned HTTP {status}")
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        if headers.get("Docker-Content-Digest", digest) != digest or (
            target.startswith("sha256:") and target != digest
        ):
            raise ValueError("Registry metadata digest mismatch")
        if size is not None and size != len(data):
            raise ValueError("Registry metadata descriptor size mismatch")
        value = json.loads(data)
        if not isinstance(value, dict):
            raise ValueError("Registry metadata object required")
        return digest, value

    def manifest(self, repository: str, target: str):
        result = self._metadata(repository, "manifests", target)
        if result is not None and result[1].get("schemaVersion") != 2:
            raise ValueError("Unsupported Registry manifest")
        return result

    def image_process(self, reference: str) -> dict:
        """Read only verified manifests/config from a planned single-image repository."""
        repository, selected = reference.split("@")
        if not re.fullmatch(DIGEST, selected):
            raise ValueError("Immutable publication reference required")
        result = self.manifest(repository, selected)
        if result is None:
            raise ValueError("Publication manifest is unavailable")
        _, manifest = result

        def child(kind, descriptor):
            identity, size = descriptor["digest"], descriptor["size"]
            if not isinstance(identity, str) or not re.fullmatch(DIGEST, identity) or type(size) is not int:
                raise ValueError("Invalid publication descriptor")
            result = self._metadata(repository, kind, identity, size)
            if result is None:
                raise ValueError("Publication metadata is unavailable")
            return result[1]

        for _ in range(4):
            if "manifests" not in manifest:
                break
            matches = [
                d for d in manifest["manifests"]
                if d.get("platform", {}).get("os") == "linux"
                and d.get("platform", {}).get("architecture") == "amd64"
            ]
            if len(matches) != 1:
                raise ValueError("Expected one linux/amd64 publication manifest")
            manifest = child("manifests", matches[0])
            if manifest.get("schemaVersion") != 2:
                raise ValueError("Unsupported Registry manifest")
        if "manifests" in manifest or not any(
            layer.get("mediaType") == "application/vnd.oci.image.layer.nydus.blob.v1"
            or layer.get("annotations", {}).get("containerd.io/snapshot/nydus-bootstrap") == "true"
            for layer in manifest.get("layers", [])
        ):
            raise ValueError("Expected a Nydus publication manifest")
        config = child("blobs", manifest["config"])
        if config.get("os") != "linux" or config.get("architecture") != "amd64":
            raise ValueError("Publication config platform mismatch")
        process = config.get("config", {})
        if process is None:
            process = {}
        if not isinstance(process, dict):
            raise ValueError("Invalid OCI process configuration")
        defaults = {}
        for key in ("Env", "Entrypoint", "Cmd", "WorkingDir", "User"):
            value = process.get(key)
            if value is None:
                continue
            if key in ("WorkingDir", "User"):
                valid = isinstance(value, str)
            else:
                valid = isinstance(value, list) and all(isinstance(v, str) for v in value)
            if not valid:
                raise ValueError("Invalid OCI process field")
            defaults[key] = value
        return defaults

    def resolve(self, tagged: str) -> str | None:
        repository, tag = tagged.rsplit(":", 1)
        manifest = self.manifest(repository, tag)
        return None if manifest is None else repository + "@" + manifest[0]

    def worklist(self, tagged: str, reference: str) -> list[str]:
        repository, tag = tagged.rsplit(":", 1)
        if self.resolve(tagged) != reference:
            raise ValueError("Publication tag changed or is missing")
        status, headers, data = self.call(repository, "tags/list?n=2")
        if status != 200 or headers.get("Link") or json.loads(data).get("tags") != [tag]:
            raise ValueError("Publication has unexpected Registry tags")
        pending = [reference.rsplit("@", 1)[1]]
        seen: dict[str, None] = {}
        while pending:
            digest = pending.pop()
            if digest in seen:
                continue
            if len(seen) >= 4096:
                raise ValueError("Publication manifest graph exceeds the limit")
            result = self.manifest(repository, digest)
            if result is None:
                raise ValueError("Publication manifest graph is incomplete")
            seen[digest] = None
            pending.extend(child["digest"] for child in result[1].get("manifests", []))
        return list(seen)

    def delete(self, repository: str, digest: str) -> None:
        if not re.fullmatch(DIGEST, digest):
            raise ValueError("Invalid Registry manifest digest")
        status, _, _ = self.call(repository, "manifests/" + digest, method="DELETE")
        if status not in {202, 404} or self.manifest(repository, digest) is not None:
            raise ValueError(f"Registry manifest deletion did not complete (HTTP {status})")
