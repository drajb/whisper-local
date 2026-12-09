# proxy_env.py
# Rewrites wildcard entries in this process's NO_PROXY / no_proxy so the HTTP
# client behind model downloads accepts them (issue #46). `*.example.com` becomes
# `.example.com`, which means the same thing (subdomains of example.com) to curl,
# httpx, requests and urllib. Child processes (pip in GPU onboarding) inherit it.
import logging
import os

logger = logging.getLogger(__name__)

# Both spellings: tools disagree on which one they read. On Windows os.environ
# is case-insensitive, so the second lookup simply sees the rewritten value.
_VARIABLES = ('NO_PROXY', 'no_proxy')


# `*.domain` -> `.domain`; every other entry is returned exactly as written.
#
# Why: huggingface_hub's httpx-family client turns each entry into a host
# pattern, and the standalone build's client (httpx2) rejects the '*' in
# `*.domain` with an idna error before any request is made, so the model
# download fails. httpx 0.28 accepts it but never matches it, so the proxy is
# silently used for those hosts anyway. `.domain` works in both.
#
# A bare `*` (bypass the proxy for every host) is left alone: httpx checks for
# it before building host patterns and drops all proxies, which is what it
# means. Other wildcard shapes (`10.*`, `*example.com`) are not curl syntax and
# are not guessed at.
def normalize_no_proxy(value: str) -> str:
    entries = value.split(',')
    rewritten = []
    for entry in entries:
        host = entry.strip()
        if host.startswith('*.') and len(host) > 2:
            rewritten.append(host[1:])
        else:
            rewritten.append(entry)
    return ','.join(rewritten)


# Normalise both variables in os.environ. Returns one note per rewrite, also
# logged at INFO, so a caller whose logging isn't set up yet can log them later.
def apply() -> list:
    notes = []
    for name in _VARIABLES:
        value = os.environ.get(name)
        if not value:
            continue
        normalized = normalize_no_proxy(value)
        if normalized != value:
            os.environ[name] = normalized
            # A count, never the values: proxy bypass lists name internal
            # hosts, and app.log goes into bug-report bundles.
            changed = sum(1 for old, new in zip(value.split(','), normalized.split(',')) if old != new)
            note = f"Rewrote {changed} wildcard proxy bypass entr{'y' if changed == 1 else 'ies'} in {name} (*.host -> .host)"
            logger.info(note)
            notes.append(note)
    return notes
