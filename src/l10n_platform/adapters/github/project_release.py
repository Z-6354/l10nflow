"""Reconcile a complete, project-scoped release in the shared public build repository."""

import re
from urllib.parse import quote, urlencode

from l10n_platform.domain.errors import DomainError
from l10n_platform.settings import Settings


class ProjectRelease:
    def __init__(self, client, repository, token, slug, *, settings: Settings | None = None):
        self.settings = settings if settings is not None else Settings()
        self.client, self.token = client, token
        self.slug = slug
        self.path = f"/repos/{repository}"
        self.managed = re.compile(rf"{re.escape(slug)}/v-l10nflow-\d{{12}}-[0-9a-f-]{{36}}")

    def _json(self, method, endpoint, **kwargs):
        return self.client.json(method, self.path + endpoint, self.token, **kwargs)

    def _delete(self, endpoint):
        response = self.client.network.request(
            "DELETE", self.client.base_url + self.path + endpoint, token=self.token
        )
        if response.status_code != 404:
            self.client.check(response, settings=self.settings)

    def _releases(self):
        return self.client.pages(self.path + "/releases", self.token)

    def _assets(self, release_id):
        return {
            row["name"]: row
            for row in self.client.pages(f"{self.path}/releases/{release_id}/assets", self.token)
        }

    @staticmethod
    def _asset_matches(row, size, sha256):
        return (
            row.get("state") == "uploaded"
            and row.get("size") == size
            and row.get("digest") == f"sha256:{sha256}"
        )

    def _verify_release(self, release_id, tag, assets, *, draft):
        release = self._json("GET", f"/releases/{release_id}")
        if (
            not isinstance(release, dict)
            or release.get("id") != release_id
            or release.get("tag_name") != tag
            or release.get("draft") is not draft
        ):
            raise DomainError("SOURCE_CONFLICT", 409, "GitHub Release 状态不一致")
        uploaded = self._assets(release_id)
        for name, (_, size, sha256) in assets.items():
            if not self._asset_matches(uploaded.get(name, {}), size, sha256):
                raise DomainError("ARTIFACT_MISMATCH", 409, "GitHub Release 制品不齐或不一致")

    def _verify_tag(self, tag, commit, *, create=False):
        endpoint = f"/git/ref/tags/{quote(tag, safe='/')}"
        ref = self._json("GET", endpoint, missing_ok=True)
        if ref is None and create:
            # GitHub drafts do not necessarily materialize the tag. Pin it to
            # the candidate before publishing, then verify what GitHub stored.
            self._json("POST", "/git/refs", body={"ref": f"refs/tags/{tag}", "sha": commit})
            ref = self._json("GET", endpoint, missing_ok=True)
        target = ref.get("object") if isinstance(ref, dict) else None
        if (
            not isinstance(target, dict)
            or ref.get("ref") != f"refs/tags/{tag}"
            or target.get("type") != "commit"
            or target.get("sha") != commit
        ):
            raise DomainError("SOURCE_CONFLICT", 409, "GitHub Release Tag 未指向候选提交")

    def reconcile(self, tag, commit, assets):
        """Publish all verified assets together, then remove older managed releases and tags."""
        if not self.managed.fullmatch(tag) or not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise ValueError("Invalid managed project release tag")
        releases = self._releases()
        current = next((row for row in releases if row["tag_name"] == tag), None)
        newer = any(
            self.managed.fullmatch(row["tag_name"]) and row["tag_name"] > tag and not row["draft"]
            for row in releases
        )
        if newer:
            return
        if current is None:
            current = self._json(
                "POST",
                "/releases",
                body={
                    "tag_name": tag,
                    "name": tag,
                    "target_commitish": commit,
                    "draft": True,
                    "make_latest": "false",
                },
            )
        release_id = current["id"]
        if current["draft"]:
            uploaded = self._assets(release_id)
            for name, (stream, size, sha256) in assets.items():
                previous = uploaded.get(name)
                if previous:
                    if self._asset_matches(previous, size, sha256):
                        continue
                    self._delete(f"/releases/assets/{previous['id']}")
                response = self.client.network.request(
                    "POST",
                    f"{self.settings.github_uploads_base_url}{self.path}/releases/{release_id}/assets?"
                    + urlencode({"name": name}),
                    token=self.token,
                    purpose="github_release_upload",
                    headers={
                        "Content-Type": "application/octet-stream",
                        "Content-Length": str(size),
                    },
                    content=iter(
                        lambda stream=stream: stream.read(
                            self.settings.github_release_upload_chunk_bytes
                        ),
                        b"",
                    ),
                    timeout=self.settings.github_release_upload_timeout_seconds,
                )
                self.client.check(response, settings=self.settings)
                if (response.json() or {}).get("digest") != f"sha256:{sha256}":
                    raise DomainError("ARTIFACT_MISMATCH", 409, "GitHub Release 制品摘要不一致")
            self._verify_release(release_id, tag, assets, draft=True)
            self._verify_tag(tag, commit, create=True)
            self._json(
                "PATCH", f"/releases/{release_id}", body={"draft": False, "make_latest": "false"}
            )

        self._verify_tag(tag, commit)
        self._verify_release(release_id, tag, assets, draft=False)
        refs = self._json("GET", f"/git/matching-refs/tags/{self.slug}/", missing_ok=True) or []
        for row in releases:
            old = row["tag_name"]
            if self.managed.fullmatch(old) and old < tag:
                self._delete(f"/releases/{row['id']}")
        for row in refs:
            ref = row["ref"]
            old = ref.removeprefix("refs/tags/")
            if ref.startswith("refs/tags/") and self.managed.fullmatch(old) and old < tag:
                self._delete(f"/git/refs/tags/{quote(old, safe='/')}")
