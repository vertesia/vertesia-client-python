"""Verify the signatures of webhook requests sent by Vertesia.

Every webhook Vertesia sends, event-subscription deliveries and workflow notifications
(``notify_endpoints``) alike, carries a public-key signature (``v1a``): ECDSA P-256 with SHA-256 by
the key of the region's token server (STS), whose public keys are published at
``https://sts.<region domain>/.well-known/jwks.json``. A receiver needs no secret to check it: use a
:class:`WebhookVerifier` with a :class:`WebhookJwksProvider`, which caches the key set and fetches it
again when a request names a key it does not know. The public-key scheme needs the ``cryptography``
package: ``pip install "vertesia-client[webhooks]"``.

Event subscriptions with signing enabled additionally carry an HMAC-SHA256 signature (``v1``), keyed by
the per-subscription signing secret: check it with :func:`verify_webhook_hmac_signature`.

Always pass the raw request body bytes, exactly as received: a body that was parsed and serialized
again does not verify.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import math
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from http.client import HTTPException
from types import MappingProxyType
from typing import Any

from vertesia_client._user_agent import USER_AGENT

__all__ = [
    "DEFAULT_TOLERANCE_SECONDS",
    "HEADER_ACCOUNT_ID",
    "HEADER_DELIVERY_ID",
    "HEADER_HMAC_SIGNATURE",
    "HEADER_HMAC_TIMESTAMP",
    "HEADER_KEY_ID",
    "HEADER_PROJECT_ID",
    "HEADER_SIGNATURE",
    "HEADER_TIMESTAMP",
    "HMAC_SIGNATURE_VERSION",
    "KEY_SIGNATURE_VERSION",
    "WebhookJwksError",
    "WebhookJwksProvider",
    "WebhookVerification",
    "WebhookVerifier",
    "webhook_signing_input",
    "verify_webhook_hmac_signature",
    "verify_webhook_key_signature",
]

HEADER_SIGNATURE = "X-Vertesia-Webhook-Signature"
"""``v1a=<base64url signature>``"""
HEADER_KEY_ID = "X-Vertesia-Webhook-Key-Id"
"""The ``kid`` of the STS key that signed, as listed in the STS JWKS."""
HEADER_TIMESTAMP = "X-Vertesia-Webhook-Timestamp"
"""Unix time in seconds when the request was signed."""
HEADER_DELIVERY_ID = "X-Vertesia-Delivery-Id"
"""Stable across the retries of one delivery: deduplicate on it."""
HEADER_ACCOUNT_ID = "X-Vertesia-Account-Id"
HEADER_PROJECT_ID = "X-Vertesia-Project-Id"

HEADER_HMAC_SIGNATURE = "X-Vertesia-Signature"
"""``v1=<hex HMAC-SHA256>``, on deliveries of signed event subscriptions."""
HEADER_HMAC_TIMESTAMP = "X-Vertesia-Timestamp"
"""Unix time in seconds when the delivery started."""

KEY_SIGNATURE_VERSION = "v1a"
HMAC_SIGNATURE_VERSION = "v1"
DEFAULT_TOLERANCE_SECONDS = 900
"""Accepted difference between a signature timestamp and the receiver clock."""

DEFAULT_JWKS_CACHE_TTL_SECONDS = 3600.0
DEFAULT_JWKS_MIN_REFRESH_INTERVAL_SECONDS = 30.0
"""The least time between two fetch attempts, failed or not."""
DEFAULT_JWKS_MAX_STALE_SECONDS = 86400.0
"""How long after its last successful fetch a key set is still used while new fetches fail."""
_MAX_JWKS_BYTES = 1 << 20

_TIMESTAMP = re.compile(r"[0-9]{1,12}")
_HEX = re.compile(r"(?:[0-9a-fA-F]{2})+")
_NO_KEYS: Mapping[str, Any] = MappingProxyType({"keys": ()})

HeadersInput = Mapping[str, Any] | Iterable[tuple[str, Any]]
"""Anything with ``items()`` (a dict, the request headers of Flask, Django, Starlette or ``http.client``), or an
iterable of ``(name, value)`` pairs. A value may be a list: its first item is read."""


@dataclass(frozen=True)
class WebhookVerification:
    """The outcome of a verification.

    When ``valid`` is false, only ``reason`` is set: ``missing_header``, ``unsupported_version``,
    ``invalid_timestamp``, ``timestamp_out_of_tolerance``, ``unknown_key``, ``project_mismatch``,
    ``account_mismatch`` or ``invalid_signature``. An HMAC verification sets ``delivery_id`` and
    ``timestamp`` only, since the HMAC scheme signs no account or project.
    """

    valid: bool
    reason: str | None = None
    delivery_id: str | None = None
    account_id: str | None = None
    project_id: str | None = None
    key_id: str | None = None
    timestamp: int | None = None
    """The signed Unix time in seconds."""


def _invalid(reason: str) -> WebhookVerification:
    return WebhookVerification(valid=False, reason=reason)


class WebhookJwksError(Exception):
    """The STS key set could not be fetched or parsed. Answer with a 5xx status so that Vertesia retries."""


def webhook_signing_input(timestamp: int, delivery_id: str, account_id: str, project_id: str, body: bytes) -> bytes:
    """The exact bytes the public-key scheme signs.

    ``v1a.<timestamp>.<delivery id>.<account id>.<project id>.<lower-case hex SHA-256 of the body>``
    """
    digest = hashlib.sha256(body).hexdigest()
    return ".".join([KEY_SIGNATURE_VERSION, str(timestamp), delivery_id, account_id, project_id, digest]).encode()


def verify_webhook_key_signature(
    body: bytes | str,
    headers: HeadersInput,
    jwks: Mapping[str, Any],
    *,
    expected_project_id: str | None = None,
    expected_account_id: str | None = None,
    now: float | None = None,
    tolerance_seconds: int = DEFAULT_TOLERANCE_SECONDS,
) -> WebhookVerification:
    """Verify the public-key signature of a webhook request against a key set (the parsed STS JWKS).

    ``expected_project_id`` rejects a request signed for another project; set it, since every Vertesia
    project's webhooks are signed by the same regional key. A :class:`WebhookVerifier` also refetches
    the key set when the request names an unknown key.
    """
    values = _read_headers(
        headers,
        HEADER_SIGNATURE,
        HEADER_KEY_ID,
        HEADER_TIMESTAMP,
        HEADER_DELIVERY_ID,
        HEADER_ACCOUNT_ID,
        HEADER_PROJECT_ID,
    )
    signature_header, key_id, timestamp_header, delivery_id, account_id, project_id = values
    if not all(values):
        return _invalid("missing_header")

    signature = _split_signature(signature_header, KEY_SIGNATURE_VERSION)
    if signature is None:
        return _invalid("unsupported_version")
    timestamp, reason = _check_timestamp(timestamp_header, now, tolerance_seconds)
    if reason is not None:
        return _invalid(reason)
    if expected_project_id is not None and expected_project_id != project_id:
        return _invalid("project_mismatch")
    if expected_account_id is not None and expected_account_id != account_id:
        return _invalid("account_mismatch")

    jwk = _find_key(jwks, key_id)
    if jwk is None:
        return _invalid("unknown_key")
    data = webhook_signing_input(timestamp, delivery_id, account_id, project_id, _body_bytes(body))
    if not _verify_es256(jwk, signature, data):
        return _invalid("invalid_signature")
    return WebhookVerification(
        valid=True,
        delivery_id=delivery_id,
        account_id=account_id,
        project_id=project_id,
        key_id=key_id,
        timestamp=timestamp,
    )


def verify_webhook_hmac_signature(
    secret: str | bytes,
    body: bytes | str,
    headers: HeadersInput,
    *,
    now: float | None = None,
    tolerance_seconds: int = DEFAULT_TOLERANCE_SECONDS,
) -> WebhookVerification:
    """Verify the HMAC signature of a delivery of a signed event subscription.

    ``X-Vertesia-Signature`` is ``v1=`` and the hex HMAC-SHA256 of
    ``<X-Vertesia-Timestamp>.<X-Vertesia-Delivery-Id>.<raw body>``, keyed by the subscription signing
    secret exactly as Vertesia showed it (``whsec_`` prefix included). Raises :class:`ValueError` when
    the secret is empty.
    """
    if not isinstance(secret, str | bytes | bytearray):
        raise TypeError("The webhook signing secret must be str or bytes")
    key = secret.encode() if isinstance(secret, str) else bytes(secret)
    if not key:
        raise ValueError("The webhook signing secret is empty")
    values = _read_headers(headers, HEADER_HMAC_SIGNATURE, HEADER_HMAC_TIMESTAMP, HEADER_DELIVERY_ID)
    signature_header, timestamp_header, delivery_id = values
    if not all(values):
        return _invalid("missing_header")
    signature = _split_signature(signature_header, HMAC_SIGNATURE_VERSION)
    if signature is None:
        return _invalid("unsupported_version")
    timestamp, reason = _check_timestamp(timestamp_header, now, tolerance_seconds)
    if reason is not None:
        return _invalid(reason)
    # A delivery id never holds a dot, and one would make the boundary between it and the body ambiguous.
    if not _HEX.fullmatch(signature) or "." in delivery_id:
        return _invalid("invalid_signature")
    mac = hmac.new(key, f"{timestamp_header}.{delivery_id}.".encode(), hashlib.sha256)
    mac.update(_body_bytes(body))
    if not hmac.compare_digest(bytes.fromhex(signature), mac.digest()):
        return _invalid("invalid_signature")
    return WebhookVerification(valid=True, delivery_id=delivery_id, timestamp=timestamp)


JwksFetcher = Callable[[], bytes | str | Mapping[str, Any]]
"""Returns a key set, as JSON or already parsed."""


class WebhookJwksProvider:
    """Fetches the STS key set and caches it.

    It fetches the key set again when the cache expires, and on :meth:`refresh`, called when a request
    names an unknown key (the STS rotates its keys), at most once per ``min_refresh_interval_seconds``,
    failed attempts included. When a scheduled fetch fails, it keeps serving the key set it has for up to
    ``max_stale_seconds`` after its last successful fetch. Reading a cached key set never waits for a
    fetch in progress. The built-in fetch reads the key set over HTTPS only, or plain HTTP to a loopback
    address. It is thread-safe, and the key sets it returns are read-only.
    """

    def __init__(
        self,
        jwks_url: str | None = None,
        *,
        fetch: JwksFetcher | None = None,
        cache_ttl_seconds: float = DEFAULT_JWKS_CACHE_TTL_SECONDS,
        min_refresh_interval_seconds: float = DEFAULT_JWKS_MIN_REFRESH_INTERVAL_SECONDS,
        max_stale_seconds: float = DEFAULT_JWKS_MAX_STALE_SECONDS,
        timeout_seconds: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if fetch is None:
            if not jwks_url:
                raise ValueError("jwks_url or fetch is required")
            if not _trusted_url(jwks_url, allow_loopback_http=True):
                raise ValueError("The JWKS URL must use HTTPS")
            fetch = _http_fetcher(jwks_url, timeout_seconds)
        self._fetch = fetch
        self._ttl = cache_ttl_seconds
        self._min_refresh_interval = min_refresh_interval_seconds
        self._max_stale = max(max_stale_seconds, cache_ttl_seconds)
        self._clock = clock
        self._lock = threading.Lock()
        """Guards the state below; never held during a fetch."""
        self._fetch_lock = threading.Lock()
        """Serializes fetches."""
        self._jwks: Mapping[str, Any] | None = None
        self._fetched_at = 0.0
        self._attempted_at: float | None = None
        self._fetch_error: str | None = None
        """The message of the last failed attempt; each caller gets a fresh exception, so that none keeps
        another caller's traceback alive."""

    @classmethod
    def for_sts(cls, sts_url: str, **kwargs: Any) -> WebhookJwksProvider:
        """A provider of the key set of an STS, such as ``https://sts.us1.vertesia.io``."""
        return cls(sts_url.rstrip("/") + "/.well-known/jwks.json", **kwargs)

    def keys(self) -> Mapping[str, Any]:
        """The cached key set, fetched when there is none or it expired."""
        return self._get(refresh=False)

    def refresh(self) -> Mapping[str, Any]:
        """Fetch the key set again, unless the last attempt is more recent than the minimum refresh interval.

        Raises :class:`WebhookJwksError` when that attempt failed.
        """
        return self._get(refresh=True)

    def _get(self, *, refresh: bool) -> Mapping[str, Any]:
        cached = self._cached(refresh)
        if cached is not None:
            return cached
        if not self._fetch_lock.acquire(blocking=False):
            if not refresh:
                # While another caller fetches, serve the expired key set rather than wait.
                with self._lock:
                    if self._is_usable():
                        return self._jwks  # type: ignore[return-value]
            self._fetch_lock.acquire()
        try:
            # Another caller may have fetched while this one waited.
            cached = self._cached(refresh)
            if cached is not None:
                return cached
            with self._lock:
                now = self._clock()
                if self._attempted_at is not None and now - self._attempted_at < self._min_refresh_interval:
                    # No new attempt yet. A refresh reports the error of the last one, so that the receiver
                    # answers with a 5xx and Vertesia retries.
                    if refresh and self._fetch_error is not None:
                        raise WebhookJwksError(self._fetch_error)
                    return self._usable()
                self._attempted_at = now
            try:
                jwks = self._load()
            except WebhookJwksError as error:
                with self._lock:
                    self._fetch_error = str(error)
                    if refresh or not self._is_usable():
                        raise
                    return self._jwks  # type: ignore[return-value]
            with self._lock:
                self._jwks = jwks
                self._fetched_at = self._clock()
                self._fetch_error = None
            return jwks
        finally:
            self._fetch_lock.release()

    def _cached(self, refresh: bool) -> Mapping[str, Any] | None:
        """The key set when it can be used without fetching: younger than the cache TTL, or, for a refresh,
        fetched successfully less than the minimum refresh interval ago (and younger than the maximum
        staleness)."""
        with self._lock:
            if self._jwks is None:
                return None
            age = self._clock() - self._fetched_at
            if refresh:
                fresh = self._fetch_error is None and age < self._min_refresh_interval and age < self._max_stale
            else:
                fresh = age < self._ttl
            return self._jwks if fresh else None

    def _is_usable(self) -> bool:
        return self._jwks is not None and self._clock() - self._fetched_at < self._max_stale

    def _usable(self) -> Mapping[str, Any]:
        """The key set while it is younger than the maximum staleness, else the error of the last fetch."""
        if self._is_usable():
            return self._jwks  # type: ignore[return-value]
        raise WebhookJwksError(self._fetch_error or "No JWKS available")

    def _load(self) -> Mapping[str, Any]:
        try:
            fetched = self._fetch()
        except WebhookJwksError:
            raise
        except Exception as error:
            raise WebhookJwksError(f"Could not fetch the JWKS: {error}") from error
        return _parse_jwks(fetched)


class WebhookVerifier:
    """Verifies the public-key signature of webhook requests.

    ``keys`` is a :class:`WebhookJwksProvider`, or a fixed key set (the parsed JWKS) for tests.
    """

    def __init__(
        self,
        keys: WebhookJwksProvider | Mapping[str, Any],
        *,
        expected_project_id: str | None = None,
        expected_account_id: str | None = None,
        tolerance_seconds: int = DEFAULT_TOLERANCE_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._keys = keys
        self._expected_project_id = expected_project_id
        self._expected_account_id = expected_account_id
        self._tolerance_seconds = tolerance_seconds
        self._clock = clock or _whole_seconds

    def verify(self, body: bytes | str, headers: HeadersInput) -> WebhookVerification:
        """Verify a request with its raw body.

        When the request names a key the key set does not have, the key set is refreshed once and the
        request verified again. Raises :class:`WebhookJwksError` when the key set cannot be obtained.
        """
        if not hasattr(headers, "items"):
            headers = list(headers)
        now = self._clock()  # one time for the whole request, also across a key fetch
        provider = self._keys if isinstance(self._keys, WebhookJwksProvider) else None
        if provider is None:
            return self._verify(body, headers, self._keys, now)
        # Reject what fails without a key first, so that such requests never make the provider fetch: the
        # headers, timestamp and tenant, then the shape of the signature, which verify_webhook_key_signature
        # decodes only once it has the key (the reasons follow the TypeScript order).
        result = self._verify(body, headers, _NO_KEYS, now)
        if result.reason != "unknown_key":
            return result
        (signature_header,) = _read_headers(headers, HEADER_SIGNATURE)
        if not _well_formed_signature(_split_signature(signature_header or "", KEY_SIGNATURE_VERSION) or ""):
            return _invalid("invalid_signature")
        result = self._verify(body, headers, provider.keys(), now)
        if result.reason != "unknown_key":
            return result
        return self._verify(body, headers, provider.refresh(), now)

    def _verify(
        self, body: bytes | str, headers: HeadersInput, jwks: Mapping[str, Any], now: float
    ) -> WebhookVerification:
        return verify_webhook_key_signature(
            body,
            headers,
            jwks,
            expected_project_id=self._expected_project_id,
            expected_account_id=self._expected_account_id,
            now=now,
            tolerance_seconds=self._tolerance_seconds,
        )


def _trusted_url(url: str, *, allow_loopback_http: bool) -> bool:
    """Whether a key set may be read from ``url``: over HTTPS, or, when the configured URL itself is plain HTTP
    to a loopback address (local tests), over plain HTTP to a loopback address."""
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme == "https":
        return True
    if parsed.scheme != "http" or not parsed.hostname or not allow_loopback_http:
        return False
    if parsed.hostname == "localhost":
        return True
    try:
        return ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        return False


class _TrustedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuses a redirect that would read the key set over an unauthenticated connection."""

    def __init__(self, allow_loopback_http: bool) -> None:
        super().__init__()
        self._allow_loopback_http = allow_loopback_http

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        if not _trusted_url(newurl, allow_loopback_http=self._allow_loopback_http):
            raise WebhookJwksError("The JWKS was redirected to a URL that does not use HTTPS")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _http_fetcher(jwks_url: str, timeout_seconds: float) -> JwksFetcher:
    allow_loopback_http = urllib.parse.urlsplit(jwks_url).scheme == "http"
    opener = urllib.request.build_opener(_TrustedRedirectHandler(allow_loopback_http))
    headers = {
        "Accept": "application/json",
        # A refresh is for a key the last key set did not have: never a cached copy.
        "Cache-Control": "no-cache",
        "User-Agent": USER_AGENT,
    }

    def fetch() -> bytes:
        # The socket timeout bounds each read; the deadline bounds the whole fetch, so that a response
        # that trickles in cannot hold the fetch lock.
        deadline = time.monotonic() + timeout_seconds
        request = urllib.request.Request(jwks_url, headers=headers)
        try:
            with opener.open(request, timeout=timeout_seconds) as response:
                if response.status != 200:
                    raise WebhookJwksError(f"Could not fetch the JWKS: HTTP {response.status}")
                data = bytearray()
                while chunk := response.read1(65536):
                    data += chunk
                    if len(data) > _MAX_JWKS_BYTES:
                        raise WebhookJwksError("The JWKS is too large")
                    if time.monotonic() > deadline:
                        raise WebhookJwksError("Could not fetch the JWKS: timed out")
                return bytes(data)
        except urllib.error.HTTPError as error:
            error.close()
            raise WebhookJwksError(f"Could not fetch the JWKS: HTTP {error.code}") from error
        except (urllib.error.URLError, HTTPException, OSError) as error:
            raise WebhookJwksError(f"Could not fetch the JWKS: {error}") from error

    return fetch


def _parse_jwks(value: bytes | str | Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(value, bytes | str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError) as error:
            raise WebhookJwksError("The JWKS is not valid JSON") from error
    if not isinstance(value, Mapping) or not isinstance(value.get("keys"), list):
        raise WebhookJwksError("The JWKS has no keys list")
    # A read-only copy: neither the fetcher nor a caller can change the key set the provider trusts.
    keys = tuple(MappingProxyType(dict(key)) for key in value["keys"] if isinstance(key, Mapping))
    return MappingProxyType({"keys": keys})


def _read_headers(headers: HeadersInput, *names: str) -> list[str | None]:
    """Read headers case-insensitively; the first value of a name wins. An empty value counts as missing."""
    wanted = {name.lower(): index for index, name in enumerate(names)}
    found: list[str | None] = [None] * len(names)
    seen = [False] * len(names)
    items = headers.items() if hasattr(headers, "items") else headers
    for name, value in items:
        index = wanted.get(str(name).lower())
        if index is None or seen[index]:
            continue
        seen[index] = True
        if isinstance(value, list | tuple):
            value = value[0] if value else None
        if isinstance(value, bytes):
            value = value.decode("latin-1")
        found[index] = value or None
    return found


def _split_signature(value: str, version: str) -> str | None:
    tag, separator, signature = value.partition("=")
    signature = signature.strip()
    if not separator or tag.strip() != version or not signature:
        return None
    return signature


def _check_timestamp(value: str, now: float | None, tolerance_seconds: int) -> tuple[int, str | None]:
    if not _TIMESTAMP.fullmatch(value):
        return 0, "invalid_timestamp"
    timestamp = int(value)
    current = _whole_seconds() if now is None else now
    # A NaN clock or tolerance would make every comparison false: fail closed instead.
    if (
        not (math.isfinite(current) and math.isfinite(tolerance_seconds))
        or abs(current - timestamp) > tolerance_seconds
    ):
        return 0, "timestamp_out_of_tolerance"
    return timestamp, None


def _whole_seconds() -> int:
    return int(time.time())


def _body_bytes(body: bytes | str) -> bytes:
    return body.encode() if isinstance(body, str) else bytes(body)


def _find_key(jwks: Mapping[str, Any], key_id: str) -> Mapping[str, Any] | None:
    for key in jwks.get("keys") or []:
        if (
            isinstance(key, Mapping)
            and key.get("kid") == key_id
            and key.get("kty") == "EC"
            and key.get("crv") == "P-256"
        ):
            return key
    return None


def _base64url(value: str) -> bytes:
    value = value.rstrip("=")
    return base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)


def _well_formed_signature(signature: str) -> bool:
    """Whether ``signature`` is the base64url of 64 bytes, the ``r || s`` form of ES256."""
    try:
        return len(_base64url(signature)) == 64
    except (binascii.Error, ValueError):
        return False


def _verify_es256(jwk: Mapping[str, Any], signature: str, data: bytes) -> bool:
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    except ImportError as error:  # pragma: no cover - depends on the installed extras
        raise ImportError(
            "Verifying Vertesia webhook signatures needs the cryptography package: "
            'pip install "vertesia-client[webhooks]"'
        ) from error

    try:
        x = _base64url(str(jwk.get("x", "")))
        y = _base64url(str(jwk.get("y", "")))
        raw = _base64url(signature)
    except (binascii.Error, ValueError):
        return False
    # ES256 signatures are the 64-byte r || s form of JWS, never ASN.1 DER.
    if len(x) > 32 or len(y) > 32 or len(raw) != 64:
        return False
    try:
        public_key = ec.EllipticCurvePublicNumbers(
            int.from_bytes(x, "big"), int.from_bytes(y, "big"), ec.SECP256R1()
        ).public_key()
    except ValueError:
        return False
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    try:
        public_key.verify(der, data, ec.ECDSA(hashes.SHA256()))
    except (InvalidSignature, ValueError):
        return False
    return True
