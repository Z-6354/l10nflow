"""Reconcile a complete, project-scoped release in the shared public build repository."""

import re
from urllib.parse import quote, urlencode

from l10n_platform.domain.errors import DomainError


class ProjectRelease:
    def __init__(self, client, repository, token, slug):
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
            self.client.check(response)

    def _releases(self):
        return self.client.pages(self.path + "/releases", self.token)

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
        if current["draft"]:
            release_id = current["id"]
            uploaded = {
                row["name"]: row
                for row in self.client.pages(
                    f"{self.path}/releases/{release_id}/assets", self.token
                )
            }
            for name, (stream, size, sha256) in assets.items():
                previous = uploaded.get(name)
                if previous:
                    if previous.get("digest") == f"sha256:{sha256}" and previous["size"] == size:
                        continue
                    self._delete(f"/releases/assets/{previous['id']}")
                response = self.client.network.request(
                    "POST",
                    f"https://uploads.github.com{self.path}/releases/{release_id}/assets?"
                    + urlencode({"name": name}),
                    token=self.token,
                    purpose="github_release_upload",
                    headers={
                        "Content-Type": "application/octet-stream",
                        "Content-Length": str(size),
                    },
                    content=iter(lambda stream=stream: stream.read(1024 * 1024), b""),
                    timeout=600,
                )
                self.client.check(response)
                if (response.json() or {}).get("digest") != f"sha256:{sha256}":
                    raise DomainError("ARTIFACT_MISMATCH", 409, "GitHub Release 制品摘要不一致")
            self._json(
                "PATCH", f"/releases/{release_id}", body={"draft": False, "make_latest": "false"}
            )

        for row in releases:
            old = row["tag_name"]
            if self.managed.fullmatch(old) and old < tag:
                self._delete(f"/releases/{row['id']}")
        refs = self._json("GET", f"/git/matching-refs/tags/{self.slug}/", missing_ok=True) or []
        for row in refs:
            ref = row["ref"]
            old = ref.removeprefix("refs/tags/")
            if ref.startswith("refs/tags/") and self.managed.fullmatch(old) and old < tag:
                self._delete(f"/git/refs/tags/{quote(old, safe='/')}")
