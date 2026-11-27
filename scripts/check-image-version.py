#!/usr/bin/env python3
"""Permit image promotion only after authenticated proof the version is absent."""

import base64
import json
import os
import re
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener


class RegistryError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Never forward registry credentials to another location.


def require_absent(repository, version, actor, credential, *, open_url=None):
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*/[a-z0-9][a-z0-9._-]*", repository):
        raise RegistryError("Invalid image repository")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise RegistryError("Invalid stable version")
    if not actor or not credential:
        raise RegistryError("Authenticated registry credentials are required")
    open_url = open_url or build_opener(NoRedirect()).open
    authorization = base64.b64encode(f"{actor}:{credential}".encode()).decode()
    query = urlencode({"service": "ghcr.io", "scope": f"repository:{repository}:pull"})
    try:
        request = Request(
            "https://ghcr.io/token?" + query,
            headers={"Authorization": "Basic " + authorization},
        )
        with open_url(request, timeout=30) as response:
            token = json.loads(response.read(65536))["token"]
        if not isinstance(token, str) or not token:
            raise RegistryError("Registry returned no scoped token")
        request = Request(
            f"https://ghcr.io/v2/{repository}/manifests/{version}",
            headers={
                "Authorization": "Bearer " + token,
                "Accept": "application/vnd.oci.image.index.v1+json, "
                "application/vnd.docker.distribution.manifest.list.v2+json, "
                "application/vnd.oci.image.manifest.v1+json, "
                "application/vnd.docker.distribution.manifest.v2+json",
            },
        )
        try:
            with open_url(request, timeout=30):
                raise RegistryError("Version already exists; recover using retained artifacts")
        except HTTPError as error:
            with error:
                if error.code != 404:
                    raise RegistryError("Registry did not confirm version absence") from None
                errors = json.loads(error.read(65536)).get("errors")
            if (
                not isinstance(errors, list)
                or not errors
                or any(
                    not isinstance(item, dict) or item.get("code") != "MANIFEST_UNKNOWN"
                    for item in errors
                )
            ):
                raise RegistryError("Registry did not confirm manifest absence")
    except (HTTPError, URLError, OSError, ValueError, KeyError, TypeError, AttributeError):
        raise RegistryError("Registry lookup failed; version absence is unconfirmed") from None


def main():
    try:
        require_absent(
            sys.argv[1], sys.argv[2], os.environ.get("GITHUB_ACTOR"), os.environ.get("GH_TOKEN")
        )
    except (RegistryError, IndexError) as error:
        print(str(error) if isinstance(error, RegistryError) else "Repository/version required")
        return 1
    print("Authenticated registry lookup confirmed the version is absent")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
