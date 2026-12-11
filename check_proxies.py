#!/usr/bin/env python3
"""
Proxy Validator v13.3

Robust, bounded-concurrency validator for large HTTP, HTTPS-to-proxy,
SOCKS4, SOCKS5 and SOCKS5h proxy lists.

Highlights:
- Strict proxy and test endpoint validation.
- Explicit-scheme proxies are tested only with that scheme.
- Bounded in-flight futures and graceful interruption.
- Per-candidate requests.Session prevents unbounded ProxyManager growth.
- Deterministic failures such as HTTP 407 do not waste retries.
- Failed checks retain protocol/endpoint/latency metadata for better diagnostics.
- User-specified in-flight limits are honored exactly.
- Non-finite timeout values are rejected.
- Credential redaction also covers exception text.
- Fair protocol scheduling under a shared HTTP attempt cap.
- Streamed, explicitly budgeted redirects and bounded retry delays.
- Memory or SQLite-backed input deduplication.
- Atomic, optionally durable output replacement.
- Optional TSV diagnostics with credential redaction.
- More defensive proxy parsing, IPv6 handling and error classification.
- Streaming response reads with a bounded body size.
- Per-attempt latency budget is also applied to connect/read timeouts.
- Retry backoff is interruptible.
- Useful exit codes and final status accounting.
- Cancellation-aware source iteration and response reading.
- Conservative redaction of ambiguous authenticated entries.
- Shared TCP connection budget across resolved addresses.

Supported input forms:
    host:port
    host:port:user:password
    [IPv6]:port
    [IPv6]:port:user:password
    user:password@host:port
    user:password@[IPv6]:port
    http://host:port
    https://user:password@host:port
    socks4://host:port
    socks5://user:password@host:port
    socks5h://user:password@host:port

SOCKS support requires:
    python -m pip install "requests[socks]"
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import math
import os
import random
import re
import signal
import socket
import sqlite3
import sys
import tempfile
import time
from collections import Counter
from functools import lru_cache
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Iterable, Iterator, Sequence, TextIO
from urllib.parse import quote, unquote, urljoin, urlsplit

import requests
import urllib3
from requests.adapters import HTTPAdapter


VERSION = "13.3"

DEFAULT_TEST_URLS = (
    "https://api.ipify.org?format=json",
    "https://icanhazip.com/",
    "https://ifconfig.me/ip",
)

SUPPORTED_PROTOCOLS = ("http", "https", "socks5", "socks5h", "socks4")
SOCKS_PROTOCOLS = frozenset({"socks4", "socks5", "socks5h"})

MAX_RESPONSE_BYTES = 64 * 1024
MAX_REDIRECTS = 30
MAX_RETRY_BACKOFF = 60.0
DEFAULT_DEDUP_MEMORY_THRESHOLD_MB = 128
DETAILS_HEADER = (
    "proxy\tstatus\tprotocol\tlatency_ms\tttfb_ms\t"
    "exit_ip\tendpoint\tcanonical_url\tattempts\terror\n"
)

STOP_EVENT = Event()

SCHEME_PREFIX_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
BRACKETED_AUTH_RE = re.compile(
    r"^\[(?P<host>[^\]]+)\]:(?P<port>\d+):(?P<user>[^:]*):(?P<password>.*)$"
)


@dataclass(frozen=True, slots=True)
class ProxyCandidate:
    original: str
    host: str
    port: int
    username: str | None
    password: str | None
    protocols: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CheckResult:
    proxy: str
    status: str
    protocol: str | None = None
    latency: float | None = None
    ttfb: float | None = None
    exit_ip: str | None = None
    endpoint: str | None = None
    canonical_url: str | None = None
    error: str | None = None
    attempts: int = 0


@dataclass(slots=True)
class RunState:
    checked: int = 0
    valid: int = 0
    submitted: int = 0
    source_exhausted: bool = False
    interrupted: bool = False


def install_signal_handlers() -> None:
    signal_count = 0

    def handle_stop(signum: int, _frame: object) -> None:
        nonlocal signal_count
        signal_count += 1

        if signal_count == 1:
            print(
                f"\nReceived signal {signum}; stopping new submissions...",
                file=sys.stderr,
                flush=True,
            )
            STOP_EVENT.set()
            return

        # A second interrupt is an explicit request to stop immediately.
        # ThreadPoolExecutor workers cannot be killed safely, so os._exit() is
        # the only reliable way to avoid waiting for in-flight socket timeouts.
        print(
            f"\nReceived signal {signum} again; forcing immediate exit.",
            file=sys.stderr,
            flush=True,
        )
        os._exit(128 + signum)

    signal.signal(signal.SIGINT, handle_stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, handle_stop)


def normalize_host(host: str) -> str:
    host = host.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    return host


def validate_host(host: str) -> str:
    host = normalize_host(host)
    if not host:
        raise ValueError("empty host")
    if any(char.isspace() for char in host):
        raise ValueError("host contains whitespace")
    if any(ord(char) < 32 or ord(char) == 127 for char in host):
        raise ValueError("host contains control characters")
    if any(char in host for char in "/?#@\\[]"):
        raise ValueError("host contains invalid URL characters")
    if "%" in host and ":" not in host:
        raise ValueError("host contains invalid URL characters")

    # Colons are only valid in IPv6 literals, never ordinary DNS hostnames.
    # Reject malformed IPv6 here instead of silently treating it as a hostname.
    if ":" in host:
        try:
            return str(ipaddress.IPv6Address(host))
        except ValueError as exc:
            raise ValueError("invalid IPv6 address") from exc

    # Keep DNS names flexible for IDNA and private naming conventions.
    try:
        return str(ipaddress.IPv4Address(host))
    except ValueError:
        return host


def validate_port(port_text: str | int) -> int:
    try:
        if isinstance(port_text, str) and not re.fullmatch(r"[0-9]+", port_text.strip()):
            raise ValueError("port is not decimal")
        port = int(port_text)
    except (TypeError, ValueError) as exc:
        raise ValueError("port is not an integer") from exc
    if not 1 <= port <= 65535:
        raise ValueError("port outside 1..65535")
    return port


def format_host_for_url(host: str) -> str:
    try:
        parsed = ipaddress.ip_address(host)
    except ValueError:
        return host
    return f"[{host}]" if parsed.version == 6 else host


def parse_host_port(value: str) -> tuple[str, int]:
    value = value.strip()
    if not value:
        raise ValueError("empty address")

    if value.startswith("["):
        end = value.find("]")
        if end < 0:
            raise ValueError("missing closing bracket in IPv6 address")
        if value[end + 1 : end + 2] != ":":
            raise ValueError("missing port after bracketed IPv6 address")
        host = value[1:end]
        if ":" not in host:
            raise ValueError("brackets are only valid around IPv6 addresses")
        port_text = value[end + 2 :]
        if ":" in port_text:
            raise ValueError("unexpected extra fields after port")
    else:
        # Unbracketed IPv6 is intentionally rejected because host:port is
        # ambiguous. Brackets make the input unambiguous and URL-safe.
        if value.count(":") > 1:
            raise ValueError("IPv6 addresses must be enclosed in brackets")
        host, separator, port_text = value.rpartition(":")
        if not separator or not host or not port_text:
            raise ValueError("missing host or port")

    return validate_host(host), validate_port(port_text)


def parse_proxy_line(line: str, default_protocols: Sequence[str]) -> ProxyCandidate:
    raw = line.strip()
    if not raw:
        raise ValueError("empty line")
    if any(ord(char) < 32 or ord(char) == 127 for char in raw):
        raise ValueError("proxy contains control characters")

    if SCHEME_PREFIX_RE.match(raw):
        try:
            parsed = urlsplit(raw)
        except Exception as exc:
            raise ValueError(f"invalid proxy URL: {exc}") from exc

        scheme = parsed.scheme.lower()
        if scheme not in SUPPORTED_PROTOCOLS:
            raise ValueError(f"unsupported scheme: {scheme}")

        try:
            hostname = parsed.hostname
            port = parsed.port
        except ValueError as exc:
            raise ValueError(f"invalid proxy URL: {exc}") from exc

        if hostname is None or port is None:
            raise ValueError("missing host or port")
        authority = parsed.netloc.rsplit("@", 1)[-1]
        if authority.startswith("[") and (
            ":" not in hostname or not re.fullmatch(r"\[[^\]]+\]:[0-9]+", authority)
        ):
            raise ValueError("invalid bracketed proxy authority")
        if any(char.isspace() for char in hostname):
            raise ValueError("host contains whitespace")
        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            raise ValueError("proxy URL must not contain path, query or fragment")

        host = validate_host(hostname)
        port = validate_port(port)
        username = unquote(parsed.username) if parsed.username is not None else None
        password = unquote(parsed.password) if parsed.password is not None else None

        if password is not None and username is None:
            raise ValueError("password supplied without username")

        return ProxyCandidate(raw, host, port, username, password, (scheme,))

    auth_error: ValueError | None = None
    if "@" in raw:
        auth, address = raw.rsplit("@", 1)
        try:
            if ":" not in auth:
                raise ValueError("authentication must be user:password")
            username, password = auth.split(":", 1)
            host, port = parse_host_port(address)
        except ValueError as exc:
            # An @ can also be part of a password in host:port:user:password.
            auth_error = exc
        else:
            return ProxyCandidate(raw, host, port, username, password, tuple(default_protocols))

    bracketed = BRACKETED_AUTH_RE.match(raw)
    if bracketed:
        if ":" not in bracketed.group("host"):
            raise ValueError("brackets are only valid around IPv6 addresses")
        return ProxyCandidate(
            raw,
            validate_host(bracketed.group("host")),
            validate_port(bracketed.group("port")),
            bracketed.group("user"),
            bracketed.group("password"),
            tuple(default_protocols),
        )

    # Do not interpret a full, unbracketed IPv6 literal as
    # host:port:user:password just because its second hextet is numeric.
    if ":" in raw and not raw.startswith("["):
        try:
            ipaddress.IPv6Address(raw)
        except ValueError:
            pass
        else:
            raise ValueError("IPv6 addresses must be enclosed in brackets")

    # Common host:port:user:password form. Password may contain colons.
    parts = raw.split(":")
    if len(parts) >= 4 and not raw.startswith("["):
        host = parts[0].strip()
        port_text = parts[1].strip()
        if host and port_text.isdigit():
            return ProxyCandidate(
                raw,
                validate_host(host),
                validate_port(port_text),
                parts[2],
                ":".join(parts[3:]),
                tuple(default_protocols),
            )

    if auth_error is not None:
        raise auth_error
    host, port = parse_host_port(raw)
    return ProxyCandidate(raw, host, port, None, None, tuple(default_protocols))


def canonical_proxy_url(candidate: ProxyCandidate, protocol: str) -> str:
    auth = ""
    if candidate.username is not None:
        user = quote(candidate.username, safe="")
        password = quote(candidate.password or "", safe="")
        auth = f"{user}:{password}@"

    return (
        f"{protocol}://{auth}"
        f"{format_host_for_url(candidate.host)}:{candidate.port}"
    )


def output_proxy_value(result: CheckResult, mode: str) -> str:
    if mode == "original" or not result.canonical_url:
        return result.proxy
    return result.canonical_url


def ambiguous_auth(value: str) -> bool:
    """Detect entries that could be interpreted using either legacy auth syntax."""
    if "@" not in value or SCHEME_PREFIX_RE.match(value):
        return False
    auth, address = value.rsplit("@", 1)
    if ":" not in auth:
        return False
    try:
        parse_host_port(address)
        bracketed = BRACKETED_AUTH_RE.fullmatch(value)
        if bracketed:
            validate_host(bracketed.group("host"))
            validate_port(bracketed.group("port"))
            return True
        parts = value.split(":", 3)
        if len(parts) == 4 and not value.startswith("["):
            validate_host(parts[0])
            validate_port(parts[1])
            return True
    except ValueError:
        pass
    return False


def redact_proxy_value(value: str) -> str:
    """Mask userinfo, including ambiguous or malformed authenticated entries."""
    if ambiguous_auth(value):
        return "[ambiguous proxy redacted]"
    try:
        candidate = parse_proxy_line(value, ("http",))
    except (ValueError, TypeError):
        # Invalid input may contain credentials we cannot safely distinguish.
        return "[invalid proxy redacted]"
    if candidate.username is None:
        return value
    host = format_host_for_url(candidate.host)
    if SCHEME_PREFIX_RE.match(value):
        return f"{candidate.protocols[0]}://***:***@{host}:{candidate.port}"
    return f"***:***@{host}:{candidate.port}"


def redact_error_text(result: CheckResult) -> str | None:
    if result.error is None:
        return None
    # An exception can contain decoded, encoded, truncated or standalone
    # credentials (including those in an invalid input). In redacted reports,
    # do not retain arbitrary exception text. The status and attempt metadata
    # still identify the failure without leaking secrets.
    if result.status in {"tcp_fail", "cancelled"}:
        if result.error in {"tcp_timeout", "dns:gaierror", "tcp:ConnectionRefusedError",
                            "tcp:OSError", "tcp:TimeoutError"}:
            return result.error
    if result.status == "proxy_auth_required":
        return "proxy authentication required"
    if result.status == "unsupported_proxy_scheme":
        return "proxy protocol unavailable or unsupported"
    return f"{result.status}; diagnostic text withheld in redacted report"


class StreamingSession(requests.Session):
    def resolve_redirects(self, *args: object, **kwargs: object) -> Iterator:
        # Even allow_redirects=False normally makes requests consume the body
        # of a redirect to prepare Response.next. Follow redirects explicitly
        # instead, without downloading arbitrary intermediate response bodies.
        return iter(())


def create_session(user_agent: str) -> requests.Session:
    """
    Create one session per proxy candidate.

    requests/urllib3 caches a ProxyManager per proxy URL in an HTTPAdapter.
    A session shared across a huge proxy list therefore grows with the number
    of proxies seen. Per-candidate sessions bound that cache while preserving
    connection reuse across retries/endpoints for the same candidate.
    """
    session = StreamingSession()
    session.trust_env = False
    session.headers.update(
        {
            "User-Agent": user_agent,
            "Accept": "application/json,text/plain;q=0.9,*/*;q=0.8",
            "Connection": "keep-alive",
            "Accept-Encoding": "identity",
        }
    )

    adapter = HTTPAdapter(
        pool_connections=4,
        pool_maxsize=4,
        max_retries=0,
        pool_block=False,
    )
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def tcp_check(host: str, port: int, timeout: float) -> tuple[bool, str | None]:
    deadline = time.monotonic() + timeout
    try:
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        return False, f"dns:{exc.__class__.__name__}"
    except OSError as exc:
        return False, f"tcp:{exc.__class__.__name__}"

    last_error = "tcp:OSError"
    for family, socktype, proto, _, address in addresses:
        if STOP_EVENT.is_set():
            return False, "cancelled"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, "tcp_timeout"
        try:
            with socket.socket(family, socktype, proto) as sock:
                sock.settimeout(remaining)
                sock.connect(address)
                return True, None
        except TimeoutError:
            last_error = "tcp_timeout"
        except OSError as exc:
            last_error = f"tcp:{exc.__class__.__name__}"
    return False, last_error


def read_limited_response(
    response: requests.Response,
    limit: int,
    *,
    deadline: float | None = None,
) -> tuple[bytes, bool]:
    body = bytearray()

    def expired() -> bool:
        return STOP_EVENT.is_set() or (
            deadline is not None and time.perf_counter() >= deadline
        )

    if expired():
        return b"", True
    if limit <= 0:
        return b"", False

    # urllib3 2.x supports short reads. Use them for identity responses so
    # a slow trickle cannot keep a full-size read pending indefinitely.
    # Keep requests' streaming decoder for compressed bodies and older urllib3.
    raw = response.raw
    encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
    if isinstance(raw, urllib3.response.HTTPResponse) and callable(
        getattr(raw, "read1", None)
    ) and encoding in ("", "identity"):
        while len(body) < limit and not expired():
            try:
                chunk = raw.read1(min(4096, limit - len(body)), decode_content=False)
            except urllib3.exceptions.ReadTimeoutError as exc:
                raise requests.exceptions.ReadTimeout(exc) from exc
            except urllib3.exceptions.SSLError as exc:
                raise requests.exceptions.SSLError(exc) from exc
            except urllib3.exceptions.HTTPError as exc:
                raise requests.exceptions.ConnectionError(exc) from exc
            if not chunk:
                break
            body.extend(chunk)
    else:
        chunks = iter(response.iter_content(chunk_size=min(4096, limit)))
        while len(body) < limit and not expired():
            try:
                chunk = next(chunks)
            except StopIteration:
                break
            body.extend(chunk[:limit - len(body)])

    return bytes(body), expired()


def extract_ip(payload_bytes: bytes) -> str | None:
    text = payload_bytes.decode("utf-8", errors="replace").strip()
    payload: object | None = None

    try:
        payload = json.loads(text)
    except (ValueError, RecursionError):
        pass

    candidates: list[str] = []

    if isinstance(payload, dict):
        for key in ("ip", "origin", "query"):
            value = payload.get(key)
            if isinstance(value, str):
                candidates.extend(part.strip() for part in value.split(","))
    elif isinstance(payload, str):
        candidates.append(payload.strip())

    # Covers common plain-text endpoints and "a.b.c.d, e.f.g.h" origin forms.
    candidates.extend(
        part.strip()
        for part in text.replace("\r", "\n").replace("\n", ",").split(",")
    )

    for candidate in candidates:
        candidate = candidate.strip().strip('"').strip("'")
        if not candidate:
            continue

        # Some services can return a label followed by an IP.
        if " " in candidate:
            candidate = candidate.rsplit(" ", 1)[-1]

        # Be tolerant of a trailing punctuation mark in text responses.
        candidate = candidate.strip("[](){}<>;")

        try:
            return str(ipaddress.ip_address(candidate))
        except ValueError:
            continue

    return None


def classify_request_error(
    exc: requests.RequestException,
) -> tuple[str, bool]:
    """Return (status, deterministic_for_current_protocol)."""
    message = " ".join(str(exc).lower().split())

    # CONNECT authentication failures are commonly raised as ProxyError rather
    # than returned as a Response with status_code == 407.
    if re.search(r"\b407\b", message) and (
        "tunnel connection failed: 407" in message
        or "407 proxy authentication" in message
        or "407 authentication required" in message
    ):
        return "proxy_auth_required", True

    if isinstance(exc, requests.exceptions.InvalidProxyURL):
        return "invalid_proxy_url", True
    if isinstance(exc, requests.exceptions.InvalidSchema):
        return "unsupported_proxy_scheme", True
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return "connect_timeout", False
    if isinstance(exc, requests.exceptions.ReadTimeout):
        return "read_timeout", False
    if isinstance(exc, requests.exceptions.ProxyError):
        return "proxy_error", False
    if isinstance(exc, requests.exceptions.SSLError):
        return "ssl_error", False
    if isinstance(exc, requests.exceptions.ConnectionError):
        # requests wraps urllib3's streaming-body read timeouts as ConnectionError.
        if any(isinstance(arg, urllib3.exceptions.ReadTimeoutError) for arg in exc.args):
            return "read_timeout", False
        return "connection_error", False
    if isinstance(exc, requests.exceptions.TooManyRedirects):
        return "too_many_redirects", False
    if isinstance(exc, requests.exceptions.InvalidURL):
        return "invalid_url", True
    return exc.__class__.__name__.lower(), False


def compact_error(exc: BaseException, limit: int = 300) -> str:
    text = " ".join(str(exc).split())
    if len(text) > limit:
        text = text[: limit - 3] + "..."
    return text


def bounded_request_timeout(
    *,
    connect_timeout: float,
    read_timeout: float,
    max_latency: float,
) -> urllib3.util.Timeout:
    # requests accepts urllib3's Timeout object directly. A total budget makes
    # the first response read account for time already spent connecting, while
    # connect/read caps still retain the user's explicit phase limits.
    return urllib3.util.Timeout(
        total=max_latency,
        connect=min(connect_timeout, max_latency),
        read=min(read_timeout, max_latency),
    )


def check_proxy(
    raw_proxy: str,
    *,
    protocols: Sequence[str],
    test_urls: Sequence[str],
    connect_timeout: float,
    read_timeout: float,
    tcp_timeout: float,
    retries: int,
    retry_backoff: float,
    max_latency: float,
    max_attempts: int,
    use_tcp_check: bool,
    verify_tls: bool,
    require_ip: bool,
    user_agent: str,
) -> CheckResult:
    if STOP_EVENT.is_set():
        return CheckResult(raw_proxy, "cancelled")

    try:
        candidate = parse_proxy_line(raw_proxy, protocols)
    except (ValueError, TypeError) as exc:
        return CheckResult(raw_proxy, "invalid", error=compact_error(exc))

    # A list may contain explicit SOCKS URLs even when --protocols contains
    # only HTTP. Report this deterministically rather than retrying them.
    available_protocols = candidate.protocols
    if any(protocol in SOCKS_PROTOCOLS for protocol in available_protocols):
        if not socks_dependency_available():
            available_protocols = tuple(p for p in available_protocols if p not in SOCKS_PROTOCOLS)
            if not available_protocols:
                return CheckResult(
                    raw_proxy,
                    "unsupported_proxy_scheme",
                    protocol=candidate.protocols[0] if len(candidate.protocols) == 1 else None,
                    error='PySocks is unavailable; install "requests[socks]"',
                )

    if STOP_EVENT.is_set():
        return CheckResult(raw_proxy, "cancelled")

    if use_tcp_check:
        tcp_ok, tcp_error = tcp_check(candidate.host, candidate.port, tcp_timeout)
        if STOP_EVENT.is_set():
            return CheckResult(raw_proxy, "cancelled")
        if not tcp_ok:
            return CheckResult(raw_proxy, "tcp_fail", error=tcp_error)

    proxy_urls = {p: canonical_proxy_url(candidate, p) for p in available_protocols}
    try:
        session = create_session(user_agent)
    except Exception as exc:
        return CheckResult(
            raw_proxy,
            "session_error",
            error=f"{exc.__class__.__name__}: {compact_error(exc)}",
        )

    last_status = "dead"
    last_error: str | None = None
    last_protocol: str | None = None
    last_endpoint: str | None = None
    last_proxy_url: str | None = None
    last_latency: float | None = None
    last_ttfb: float | None = None
    attempts = 0

    rng = random.Random()
    skipped_protocols: set[str] = set()

    def failure_result(status: str | None = None, error: str | None = None) -> CheckResult:
        return CheckResult(
            proxy=raw_proxy,
            status=status or last_status,
            protocol=last_protocol,
            latency=last_latency,
            ttfb=last_ttfb,
            endpoint=last_endpoint,
            canonical_url=last_proxy_url,
            error=error if error is not None else last_error,
            attempts=attempts,
        )

    def cap_result() -> CheckResult:
        cap_error = "maximum attempts reached"
        if last_error:
            cap_error = f"{last_error}; {cap_error}"
        return failure_result(error=cap_error)

    try:
        # Try each protocol once before consuming the budget on other endpoints
        # or retries. Previously the default six attempts could all go to HTTP.
        delay = min(retry_backoff, MAX_RETRY_BACKOFF)
        for retry_index in range(retries + 1):
            endpoints = list(test_urls)
            if len(endpoints) > 1:
                rng.shuffle(endpoints)
            for endpoint in endpoints:
                for protocol in available_protocols:
                    if protocol in skipped_protocols:
                        continue
                    if STOP_EVENT.is_set():
                        return failure_result("cancelled")
                    if max_attempts and attempts >= max_attempts:
                        return cap_result()

                    proxy_url = proxy_urls[protocol]
                    if protocol in {"http", "https"} and candidate.username is not None:
                        try:
                            candidate.username.encode("latin-1")
                            (candidate.password or "").encode("latin-1")
                        except UnicodeEncodeError:
                            last_protocol = protocol
                            last_proxy_url = proxy_url
                            last_endpoint = endpoint
                            last_latency = last_ttfb = None
                            last_status = "invalid_proxy_auth"
                            last_error = "HTTP Basic proxy credentials must be Latin-1 encodable"
                            skipped_protocols.add(protocol)
                            continue
                    proxy_mapping = {"http": proxy_url, "https": proxy_url}
                    last_protocol = protocol
                    last_proxy_url = proxy_url
                    last_endpoint = endpoint
                    last_latency = None
                    last_ttfb = None
                    last_error = None
                    started = time.perf_counter()
                    deadline = started + max_latency
                    current_url = endpoint
                    redirects = 0
                    # Test attempts must be independent, including cookies.
                    session.cookies.clear()

                    try:
                        while True:
                            if STOP_EVENT.is_set():
                                return failure_result("cancelled")
                            remaining = deadline - time.perf_counter()
                            if remaining <= 0:
                                last_latency = time.perf_counter() - started
                                last_status = "too_slow"
                                last_error = "attempt latency budget exceeded"
                                break
                            if max_attempts and attempts >= max_attempts:
                                return cap_result()
                            attempts += 1
                            timeout = bounded_request_timeout(
                                connect_timeout=connect_timeout,
                                read_timeout=read_timeout,
                                max_latency=remaining,
                            )
                            with session.get(
                                current_url,
                                proxies=proxy_mapping,
                                timeout=timeout,
                                verify=verify_tls,
                                allow_redirects=False,
                                stream=True,
                            ) as response:
                                last_ttfb = time.perf_counter() - started
                                last_latency = last_ttfb

                                if STOP_EVENT.is_set():
                                    return failure_result("cancelled")
                                if response.status_code == 407:
                                    last_status = "proxy_auth_required"
                                    last_error = "proxy returned HTTP 407"
                                    skipped_protocols.add(protocol)
                                    break

                                if last_ttfb > max_latency:
                                    last_status = "too_slow"
                                    last_error = f"TTFB {last_ttfb:.3f}s > {max_latency:.3f}s"
                                    break

                                if response.is_redirect:
                                    last_status = f"http_{response.status_code}"
                                    last_error = "redirect not completed"
                                    if redirects >= MAX_REDIRECTS:
                                        last_status = "too_many_redirects"
                                        last_error = "redirect limit reached"
                                        break
                                    try:
                                        target = urljoin(current_url, response.headers["Location"])
                                        validate_http_url(target, allow_fragment=True)
                                    except ValueError:
                                        last_status = "invalid_redirect"
                                        last_error = "invalid redirect target"
                                        break
                                    redirects += 1
                                    current_url = target
                                    continue

                                if response.status_code != 200:
                                    last_status = f"http_{response.status_code}"
                                    last_error = f"endpoint returned HTTP {response.status_code}"
                                    break

                                exit_ip = None
                                if require_ip:
                                    body, deadline_exceeded = read_limited_response(
                                        response,
                                        MAX_RESPONSE_BYTES,
                                        deadline=deadline,
                                    )
                                    last_latency = time.perf_counter() - started
                                    if STOP_EVENT.is_set():
                                        return failure_result("cancelled")
                                    if deadline_exceeded or last_latency > max_latency:
                                        last_status = "too_slow"
                                        last_error = f"total {last_latency:.3f}s > {max_latency:.3f}s"
                                        break
                                    exit_ip = extract_ip(body)
                                    if exit_ip is None:
                                        last_status = "invalid_response"
                                        last_error = (
                                            "HTTP 200 received but no valid IP was found "
                                            f"in the first {MAX_RESPONSE_BYTES} bytes"
                                        )
                                        break
                                return CheckResult(
                                    proxy=raw_proxy,
                                    status="ok",
                                    protocol=protocol,
                                    latency=last_latency,
                                    ttfb=last_ttfb,
                                    exit_ip=exit_ip,
                                    endpoint=endpoint,
                                    canonical_url=proxy_url,
                                    attempts=attempts,
                                )
                    except requests.RequestException as exc:
                        last_latency = time.perf_counter() - started
                        if STOP_EVENT.is_set():
                            return failure_result("cancelled")
                        last_status, deterministic = classify_request_error(exc)
                        last_error = compact_error(exc)
                        if deterministic:
                            skipped_protocols.add(protocol)
                    except Exception as exc:
                        last_latency = time.perf_counter() - started
                        if STOP_EVENT.is_set():
                            return failure_result("cancelled")
                        last_status = "unexpected_error"
                        last_error = f"{exc.__class__.__name__}: {compact_error(exc)}"

                if len(skipped_protocols) == len(available_protocols):
                    return failure_result()
            if retry_index < retries:
                if max_attempts and attempts >= max_attempts:
                    return cap_result()
                jittered = min(MAX_RETRY_BACKOFF, delay + rng.uniform(0.0, delay * 0.25))
                if STOP_EVENT.wait(jittered):
                    return failure_result("cancelled")
                delay = min(MAX_RETRY_BACKOFF, delay * 2)
    finally:
        session.close()

    return failure_result()


def iter_input_lines(path: Path) -> Iterator[str]:
    with path.open("r", encoding="utf-8-sig", errors="replace") as handle:
        for line in handle:
            if STOP_EVENT.is_set():
                return
            value = line.strip()
            if value and not value.startswith("#"):
                yield value


def create_temp_path(directory: Path, prefix: str, suffix: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=directory)
    os.close(fd)
    return Path(name)


def deduplicate_memory(
    input_path: Path,
    source_path: Path,
) -> tuple[int, int]:
    seen: set[str] = set()
    duplicates = 0

    with source_path.open("w", encoding="utf-8", newline="\n") as output:
        for index, value in enumerate(iter_input_lines(input_path)):
            if index % 4096 == 0 and STOP_EVENT.is_set():
                raise InterruptedError("input deduplication interrupted")
            if value in seen:
                duplicates += 1
                continue
            seen.add(value)
            output.write(value + "\n")

    return len(seen), duplicates


def deduplicate_sqlite(
    input_path: Path,
    source_path: Path,
    temp_dir: Path,
) -> tuple[int, int]:
    """
    Deduplicate without retaining the full unique set in Python memory.

    SQLite preserves uniqueness with a primary key while the source file keeps
    first-seen order. This is slower than a set but much safer for huge lists.
    """
    db_path = create_temp_path(temp_dir, ".proxy-dedup.", ".sqlite3")
    total = 0
    duplicates = 0

    try:
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("PRAGMA journal_mode=OFF")
            conn.execute("PRAGMA synchronous=OFF")
            conn.execute("PRAGMA temp_store=MEMORY")
            conn.execute("CREATE TABLE seen (value TEXT PRIMARY KEY) WITHOUT ROWID")

            with source_path.open("w", encoding="utf-8", newline="\n") as output:
                conn.execute("BEGIN")
                pending = 0

                cursor = conn.cursor()
                for index, value in enumerate(iter_input_lines(input_path)):
                    if index % 4096 == 0 and STOP_EVENT.is_set():
                        raise InterruptedError("input deduplication interrupted")
                    cursor.execute(
                        "INSERT OR IGNORE INTO seen(value) VALUES (?)",
                        (value,),
                    )

                    if cursor.rowcount == 1:
                        total += 1
                        output.write(value + "\n")
                    else:
                        duplicates += 1

                    pending += 1
                    if pending >= 10_000:
                        conn.commit()
                        conn.execute("BEGIN")
                        pending = 0

                conn.commit()
        finally:
            conn.close()
    finally:
        db_path.unlink(missing_ok=True)

    return total, duplicates


def prepare_unique_source(
    input_path: Path,
    temp_dir: Path,
    *,
    mode: str,
    memory_threshold_mb: int,
) -> tuple[Path, int, int, str]:
    source_path = create_temp_path(temp_dir, ".proxy-source.", ".txt")

    try:
        if mode == "auto":
            threshold_bytes = memory_threshold_mb * 1024 * 1024
            effective_mode = (
                "sqlite"
                if input_path.stat().st_size >= threshold_bytes
                else "memory"
            )
        else:
            effective_mode = mode

        if effective_mode == "sqlite":
            total, duplicates = deduplicate_sqlite(
                input_path,
                source_path,
                temp_dir,
            )
        else:
            total, duplicates = deduplicate_memory(input_path, source_path)

        if STOP_EVENT.is_set():
            raise InterruptedError("input deduplication interrupted")
        return source_path, total, duplicates, effective_mode
    except BaseException:
        source_path.unlink(missing_ok=True)
        raise


def parse_protocols(value: str) -> tuple[str, ...]:
    protocols: list[str] = []

    for item in value.split(","):
        protocol = item.strip().lower()
        if not protocol:
            continue
        if protocol not in SUPPORTED_PROTOCOLS:
            raise argparse.ArgumentTypeError(
                f"unsupported protocol {protocol!r}; choose from "
                f"{', '.join(SUPPORTED_PROTOCOLS)}"
            )
        if protocol not in protocols:
            protocols.append(protocol)

    if not protocols:
        raise argparse.ArgumentTypeError("at least one protocol is required")

    return tuple(protocols)


def positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def non_negative_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if number < 0:
        raise argparse.ArgumentTypeError("must be non-negative")
    return number


def positive_float(value: str) -> float:
    try:
        number = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number") from exc
    if not math.isfinite(number):
        raise argparse.ArgumentTypeError("must be finite")
    if number <= 0:
        raise argparse.ArgumentTypeError("must be greater than 0")
    return number


def non_negative_float(value: str) -> float:
    try:
        number = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number") from exc
    if not math.isfinite(number):
        raise argparse.ArgumentTypeError("must be finite")
    if number < 0:
        raise argparse.ArgumentTypeError("must be non-negative")
    return number


def validate_http_url(url: str, *, allow_fragment: bool = False) -> None:
    if not url or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url):
        raise ValueError("URL contains whitespace/control characters or is empty")
    parsed = urlsplit(url)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("HTTP or HTTPS URL with a hostname required")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URL must not contain credentials")
    if parsed.netloc.endswith(":"):
        raise ValueError("URL contains an empty port")
    if parsed.port is not None:
        validate_port(parsed.port)
    if parsed.netloc.startswith("[") and (
        ":" not in parsed.hostname or not re.fullmatch(r"\[[^\]]+\](?::[0-9]+)?", parsed.netloc)
    ):
        raise ValueError("invalid bracketed URL authority")
    validate_host(parsed.hostname)
    if parsed.fragment and not allow_fragment:
        raise ValueError("URL must not contain a fragment")


def validate_test_urls(
    parser: argparse.ArgumentParser,
    urls: Sequence[str],
) -> tuple[str, ...]:
    validated: list[str] = []
    for url in urls:
        try:
            validate_http_url(url)
        except ValueError:
            parser.error("invalid --test-url; expected HTTP(S) URL without credentials or fragment")
        if url not in validated:
            validated.append(url)
    if not validated:
        parser.error("at least one test URL is required")
    return tuple(validated)


@lru_cache(maxsize=1)
def socks_dependency_available() -> bool:
    try:
        import socks  # type: ignore[import-not-found]  # noqa: F401
    except ImportError:
        return False
    return True


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Validate large HTTP/SOCKS proxy lists.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )

    parser.add_argument("input", type=Path, help="input proxy list")
    parser.add_argument("output", type=Path, help="output file with valid proxies")
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")

    parser.add_argument("--workers", type=positive_int, default=200)
    parser.add_argument(
        "--inflight",
        type=non_negative_int,
        default=0,
        help="maximum scheduled futures; 0 means workers * 3",
    )
    parser.add_argument(
        "--protocols",
        type=parse_protocols,
        default=parse_protocols("http,socks5,socks4"),
        help="protocol order for entries without an explicit scheme",
    )
    parser.add_argument(
        "--test-url",
        action="append",
        dest="test_urls",
        help="test endpoint; repeat to add multiple endpoints",
    )

    parser.add_argument("--connect-timeout", type=positive_float, default=2.5)
    parser.add_argument("--read-timeout", type=positive_float, default=5.0)
    parser.add_argument("--tcp-timeout", type=positive_float, default=1.5)
    parser.add_argument("--retries", type=non_negative_int, default=1)
    parser.add_argument(
        "--max-attempts",
        type=non_negative_int,
        default=6,
        help=(
            "maximum HTTP requests per proxy across protocols/endpoints/retries/redirects; "
            "0 means unlimited"
        ),
    )
    parser.add_argument("--retry-backoff", type=non_negative_float, default=0.15,
                        help="initial retry delay in seconds; capped at 60 seconds")
    parser.add_argument("--max-latency", type=positive_float, default=8.0)

    parser.add_argument("--no-tcp-check", action="store_true")
    parser.add_argument(
        "--insecure",
        action="store_true",
        help="disable TLS verification for test endpoints",
    )
    parser.add_argument(
        "--no-require-ip",
        action="store_true",
        help="accept HTTP 200 even if no valid IP can be extracted",
    )

    parser.add_argument(
        "--shuffle",
        action="store_true",
        help="shuffle unique input in memory before validation",
    )
    parser.add_argument(
        "--dedup-mode",
        choices=("auto", "memory", "sqlite"),
        default="auto",
        help="deduplication backend",
    )
    parser.add_argument(
        "--dedup-memory-threshold-mb",
        type=positive_int,
        default=DEFAULT_DEDUP_MEMORY_THRESHOLD_MB,
        help="in auto mode, use SQLite when input file is at least this large",
    )

    parser.add_argument(
        "--details",
        type=Path,
        help="TSV report for every completed proxy, including failures",
    )
    parser.add_argument(
        "--redact-details",
        action="store_true",
        help="mask proxy credentials and suppress potentially sensitive error text in TSV",
    )

    parser.add_argument("--progress-every", type=positive_int, default=250)
    parser.add_argument(
        "--flush-every",
        type=positive_int,
        default=25,
        help="flush output after this many completed checks",
    )
    parser.add_argument(
        "--sort",
        action="store_true",
        help="sort valid output by latency; stores valid results in memory",
    )
    parser.add_argument(
        "--output-format",
        choices=("original", "url"),
        default="original",
        help="write original input or successful canonical proxy URL",
    )
    parser.add_argument(
        "--durable-output",
        action="store_true",
        help="fsync temporary output files and destination directories",
    )
    parser.add_argument(
        "--user-agent",
        default=f"ProxyValidator/{VERSION}",
    )

    return parser


def fsync_file(handle: TextIO) -> None:
    handle.flush()
    os.fsync(handle.fileno())


def fsync_directory(directory: Path) -> None:
    if os.name == "nt":
        return

    flags = getattr(os, "O_DIRECTORY", 0) | os.O_RDONLY
    fd = os.open(directory, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_replace(
    temp_path: Path,
    destination: Path,
    *,
    durable: bool,
) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    os.replace(temp_path, destination)

    if durable:
        fsync_directory(destination.parent)


def atomic_write_text(
    destination: Path,
    text: str,
    *,
    durable: bool,
) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp_path = create_temp_path(
        destination.parent,
        f".{destination.name}.",
        ".tmp",
    )
    try:
        with temp_path.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            if durable:
                fsync_file(handle)
            else:
                handle.flush()
        atomic_replace(temp_path, destination, durable=durable)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


def tsv_cell(value: object | None) -> str:
    if value is None:
        return ""
    return (
        str(value)
        .replace("\t", " ")
        .replace("\r", " ")
        .replace("\n", " ")
    )


def write_detail(
    handle: TextIO,
    result: CheckResult,
    *,
    redact_credentials: bool,
) -> None:
    latency_ms = (
        ""
        if result.latency is None
        else f"{result.latency * 1000:.1f}"
    )
    ttfb_ms = (
        ""
        if result.ttfb is None
        else f"{result.ttfb * 1000:.1f}"
    )

    proxy_value = (
        redact_proxy_value(result.proxy)
        if redact_credentials
        else result.proxy
    )

    canonical_url = result.canonical_url
    if redact_credentials and canonical_url:
        canonical_url = (
            "[ambiguous proxy redacted]"
            if ambiguous_auth(result.proxy)
            else redact_proxy_value(canonical_url)
        )

    error = (
        redact_error_text(result)
        if redact_credentials
        else result.error
    )

    fields = (
        proxy_value,
        result.status,
        result.protocol,
        latency_ms,
        ttfb_ms,
        result.exit_ip,
        result.endpoint,
        canonical_url,
        result.attempts,
        error,
    )
    handle.write("\t".join(tsv_cell(item) for item in fields) + "\n")


def print_progress(
    state: RunState,
    total: int,
    active: int,
    started: float,
) -> None:
    elapsed = max(time.perf_counter() - started, 0.001)
    speed = state.checked / elapsed
    remaining = max(total - state.checked, 0)
    eta = remaining / speed if speed > 0 else 0.0

    print(
        f"[{state.checked}/{total}] "
        f"valid={state.valid} "
        f"active={active} "
        f"speed={speed:.1f}/s "
        f"eta={eta:.0f}s",
        flush=True,
    )


def process_result(
    result: CheckResult,
    *,
    args: argparse.Namespace,
    output: TextIO,
    details: TextIO | None,
    valid_results: list[CheckResult],
    stats: Counter[str],
    state: RunState,
) -> None:
    state.checked += 1
    stats[result.status] += 1

    if details is not None:
        write_detail(
            details,
            result,
            redact_credentials=args.redact_details,
        )

    if result.status != "ok":
        return

    state.valid += 1

    if args.sort:
        valid_results.append(result)
        return

    output.write(output_proxy_value(result, args.output_format) + "\n")


def run_checks(
    source: Iterable[str],
    *,
    args: argparse.Namespace,
    total: int,
    output: TextIO,
    details: TextIO | None,
    started: float,
) -> tuple[RunState, Counter[str], list[CheckResult]]:
    state = RunState()
    stats: Counter[str] = Counter()
    valid_results: list[CheckResult] = []

    # Honor an explicit --inflight value even when it is lower than --workers.
    # This intentionally allows users to cap scheduled work below thread count.
    inflight_limit = args.inflight or args.workers * 3

    futures: dict[Future[CheckResult], str] = {}
    source_iter = iter(source)
    completed_since_flush = 0
    next_progress = args.progress_every

    check_kwargs = dict(
        protocols=args.protocols,
        test_urls=args.test_urls,
        connect_timeout=args.connect_timeout,
        read_timeout=args.read_timeout,
        tcp_timeout=args.tcp_timeout,
        retries=args.retries,
        retry_backoff=args.retry_backoff,
        max_latency=args.max_latency,
        max_attempts=args.max_attempts,
        use_tcp_check=not args.no_tcp_check,
        verify_tls=not args.insecure,
        require_ip=not args.no_require_ip,
        user_agent=args.user_agent,
    )

    executor = ThreadPoolExecutor(
        max_workers=args.workers,
        thread_name_prefix="proxy-check",
    )

    try:
        while True:
            while (
                not state.source_exhausted
                and not STOP_EVENT.is_set()
                and len(futures) < inflight_limit
            ):
                try:
                    proxy = next(source_iter)
                except StopIteration:
                    state.source_exhausted = True
                    break

                if STOP_EVENT.is_set():
                    break
                future = executor.submit(
                    check_proxy,
                    proxy,
                    **check_kwargs,
                )
                futures[future] = proxy
                state.submitted += 1

            if STOP_EVENT.is_set() and not state.interrupted:
                state.interrupted = True
                for future in futures:
                    future.cancel()

            if not futures:
                break

            # Cancelled futures may not be marked CANCELLED_AND_NOTIFIED until
            # a worker drains its queue. Account for them without waiting.
            done = {future for future in futures if future.done()}
            if not done:
                done, _ = wait(
                    futures,
                    timeout=0.25,
                    return_when=FIRST_COMPLETED,
                )
            if not done:
                continue

            for future in done:
                proxy = futures.pop(future)

                if future.cancelled():
                    result = CheckResult(proxy, "cancelled")
                else:
                    try:
                        result = future.result()
                    except Exception as exc:
                        result = CheckResult(
                            proxy,
                            "worker_error",
                            error=(
                                f"{exc.__class__.__name__}: "
                                f"{compact_error(exc)}"
                            ),
                        )

                process_result(
                    result,
                    args=args,
                    output=output,
                    details=details,
                    valid_results=valid_results,
                    stats=stats,
                    state=state,
                )
                completed_since_flush += 1

            if completed_since_flush >= args.flush_every:
                output.flush()
                if details is not None:
                    details.flush()
                completed_since_flush = 0

            if state.checked >= next_progress or state.checked == total:
                print_progress(
                    state,
                    total,
                    len(futures),
                    started,
                )
                while next_progress <= state.checked:
                    next_progress += args.progress_every

            if state.interrupted and not futures:
                break
    except BaseException:
        STOP_EVENT.set()
        raise
    finally:
        # Running requests cannot be forcefully killed by ThreadPoolExecutor.
        # Socket timeouts limit inactivity, not DNS or total wall-clock time.
        try:
            executor.shutdown(wait=True, cancel_futures=True)
        finally:
            # Release the source file before main tries to unlink it (Windows).
            close_source = getattr(source_iter, "close", None)
            if callable(close_source):
                close_source()

    return state, stats, valid_results


def paths_conflict(
    input_path: Path,
    output_path: Path,
    details_path: Path | None,
) -> str | None:
    def same_path(first: Path, second: Path) -> bool:
        if first.resolve() == second.resolve():
            return True
        try:
            return first.samefile(second)
        except FileNotFoundError:
            return False

    destinations = [output_path] + ([details_path] if details_path is not None else [])
    for destination in destinations:
        if destination.exists() and not destination.is_file():
            return f"destination is not a regular file: {destination}"
        for parent in destination.parents:
            if parent.exists() and not parent.is_dir():
                return f"destination parent is not a directory: {parent}"
    if details_path is not None:
        output_resolved = output_path.resolve()
        details_resolved = details_path.resolve()
        if output_resolved in details_resolved.parents or details_resolved in output_resolved.parents:
            return "output and --details must not be nested within each other"

    if same_path(input_path, output_path):
        return "input and output paths must be different"
    if details_path is not None and (
        same_path(details_path, input_path) or same_path(details_path, output_path)
    ):
        return "--details must differ from input and output"
    return None


def main() -> int:
    STOP_EVENT.clear()

    parser = build_parser()
    args = parser.parse_args()

    input_path: Path = args.input
    output_path: Path = args.output

    if not input_path.is_file():
        parser.error(f"input file does not exist: {input_path}")

    conflict = paths_conflict(input_path, output_path, args.details)
    if conflict:
        parser.error(conflict)

    args.test_urls = validate_test_urls(
        parser,
        args.test_urls or DEFAULT_TEST_URLS,
    )

    if any(protocol in SOCKS_PROTOCOLS for protocol in args.protocols):
        if not socks_dependency_available():
            message = ('SOCKS protocols requested, but PySocks is unavailable; '
                       'install with: python -m pip install "requests[socks]"')
            print(f"Warning: {message}. Continuing with available protocols.", file=sys.stderr)

    if args.insecure:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    install_signal_handlers()

    output_path.parent.mkdir(parents=True, exist_ok=True)

    print("Preparing unique proxy list...", flush=True)
    try:
        source_path, total, duplicates, dedup_mode = prepare_unique_source(
            input_path,
            output_path.parent,
            mode=args.dedup_mode,
            memory_threshold_mb=args.dedup_memory_threshold_mb,
        )
    except InterruptedError:
        print("Input preparation interrupted; no output was replaced.", file=sys.stderr)
        return 130

    if STOP_EVENT.is_set():
        source_path.unlink(missing_ok=True)
        print("Input preparation interrupted; no output was replaced.", file=sys.stderr)
        return 130

    print(
        f"Unique: {total}; duplicates skipped: {duplicates}; "
        f"dedup={dedup_mode}",
        flush=True,
    )

    temp_output: Path | None = None
    temp_details: Path | None = None
    started = time.perf_counter()
    state = RunState()
    stats: Counter[str] = Counter()
    valid_results: list[CheckResult] = []

    output_committed = False
    details_committed = False

    try:
        if args.shuffle:
            source_list = list(iter_input_lines(source_path))
            random.shuffle(source_list)
            source: Iterable[str] = source_list
        else:
            source = iter_input_lines(source_path)

        temp_output = create_temp_path(
            output_path.parent,
            f".{output_path.name}.",
            ".tmp",
        )

        if args.details:
            args.details.parent.mkdir(parents=True, exist_ok=True)
            temp_details = create_temp_path(
                args.details.parent,
                f".{args.details.name}.",
                ".tmp",
            )

        with temp_output.open(
            "w",
            encoding="utf-8",
            buffering=1024 * 1024,
            newline="\n",
        ) as output:
            details_handle = (
                temp_details.open(
                    "w",
                    encoding="utf-8",
                    buffering=1024 * 1024,
                    newline="\n",
                )
                if temp_details is not None
                else None
            )

            try:
                if details_handle is not None:
                    details_handle.write(DETAILS_HEADER)

                state, stats, valid_results = run_checks(
                    source,
                    args=args,
                    total=total,
                    output=output,
                    details=details_handle,
                    started=started,
                )

                if args.sort and valid_results:
                    valid_results.sort(
                        key=lambda item: (
                            item.latency
                            if item.latency is not None
                            else float("inf"),
                            output_proxy_value(item, args.output_format),
                        )
                    )
                    for result in valid_results:
                        output.write(
                            output_proxy_value(
                                result,
                                args.output_format,
                            )
                            + "\n"
                        )

                if args.durable_output:
                    fsync_file(output)
                    if details_handle is not None:
                        fsync_file(details_handle)
                else:
                    output.flush()
                    if details_handle is not None:
                        details_handle.flush()

            finally:
                if details_handle is not None:
                    details_handle.close()

        if STOP_EVENT.is_set() and state.submitted == 0:
            temp_output.unlink(missing_ok=True)
            if temp_details is not None:
                temp_details.unlink(missing_ok=True)
            print("Interrupted before validation; no output was replaced.", file=sys.stderr)
            return 130

        atomic_replace(temp_output, output_path, durable=False)
        output_committed = True
        if args.durable_output:
            fsync_directory(output_path.parent)

        if temp_details is not None and args.details is not None:
            atomic_replace(temp_details, args.details, durable=False)
            details_committed = True
            if args.durable_output:
                fsync_directory(args.details.parent)

    except BaseException:
        if temp_output is not None and temp_output.exists():
            print(
                f"Partial valid results remain in: {temp_output}",
                file=sys.stderr,
            )
        elif output_committed:
            print(
                f"Output was already committed before the failure: {output_path}",
                file=sys.stderr,
            )

        if temp_details is not None:
            if temp_details.exists():
                print(
                    f"Partial details remain in: {temp_details}",
                    file=sys.stderr,
                )
            elif details_committed and args.details is not None:
                print(
                    f"Details were already committed before the failure: {args.details}",
                    file=sys.stderr,
                )
        raise
    finally:
        source_path.unlink(missing_ok=True)

    elapsed = max(time.perf_counter() - started, 0.001)

    if total == 0 and not STOP_EVENT.is_set():
        print("Input contains no proxies.")
        return 0

    print()
    print(f"Finished in {elapsed:.2f}s")
    print(f"Checked: {state.checked}/{total}")
    print(f"Submitted: {state.submitted}/{total}")
    print(f"Valid:   {state.valid}")
    print(f"Speed:   {state.checked / elapsed:.1f} proxies/s")
    print(f"Output:  {output_path}")

    if args.details:
        print(f"Details: {args.details}")

    print("Statuses:")
    for status, count in stats.most_common():
        print(f"  {status:<22} {count}")

    return 130 if state.interrupted or STOP_EVENT.is_set() else 0


if __name__ == "__main__":
    raise SystemExit(main())
