"""Registry errors must never authorize an immutable image promotion."""

import importlib.util
import io
import json
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest

spec = importlib.util.spec_from_file_location(
    "image_guard", Path(__file__).resolve().parents[1] / "scripts/check-image-version.py"
)
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)


def response(value):
    return io.BytesIO(json.dumps(value).encode())


def lookup(outcome):
    calls = []

    def open_url(request, *, timeout):
        calls.append(request)
        assert timeout == 30
        assert request.full_url.startswith("https://ghcr.io/")
        if len(calls) == 1:
            assert request.get_header("Authorization").startswith("Basic ")
            return response({"token": "synthetic-scoped-value"})
        assert request.get_header("Authorization") == "Bearer synthetic-scoped-value"
        if isinstance(outcome, Exception):
            raise outcome
        return response(outcome)

    return open_url, calls


def error(status, body):
    return HTTPError(
        "https://ghcr.io/v2/example/image/manifests/0.1.0", status, "", {}, response(body)
    )


def test_only_authenticated_manifest_unknown_confirms_absence():
    open_url, calls = lookup(error(404, {"errors": [{"code": "MANIFEST_UNKNOWN"}]}))
    guard.require_absent("example/image", "0.1.0", "example-actor", "fixture", open_url=open_url)
    assert len(calls) == 2
    assert "scope=repository%3Aexample%2Fimage%3Apull" in calls[0].full_url


@pytest.mark.parametrize(
    "outcome",
    [
        {},  # A successful manifest lookup means the version already exists.
        *[error(status, {}) for status in (301, 401, 403, 429, 500, 503)],
        error(404, {"errors": [{"code": "NAME_UNKNOWN"}]}),
        error(404, {"errors": []}),
        error(404, {"errors": [{"code": "MANIFEST_UNKNOWN"}, {"code": "DENIED"}]}),
        error(404, []),
        URLError("synthetic transport failure"),
        TimeoutError(),
    ],
)
def test_existing_version_and_uncertain_results_refuse_promotion(outcome):
    open_url, calls = lookup(outcome)
    with pytest.raises(guard.RegistryError):
        guard.require_absent(
            "example/image", "0.1.0", "example-actor", "fixture", open_url=open_url
        )
    assert len(calls) == 2


@pytest.mark.parametrize("status", [401, 404, 503])
def test_authentication_failure_is_closed(status):
    def rejected(*args, **kwargs):
        raise error(status, {})

    with pytest.raises(guard.RegistryError, match="unconfirmed"):
        guard.require_absent(
            "example/image", "0.1.0", "example-actor", "fixture", open_url=rejected
        )


def test_redirects_never_forward_credentials():
    assert (
        guard.NoRedirect().redirect_request(None, None, 302, "", {}, "https://example.com/") is None
    )
