"""Opaque pagination cursors for MCP tools.

The MCP cursor wraps the scanner-level cursor contract from
:mod:`aiochainscan.services.pagination` (``fetch_page`` → ``next_cursor``
merged into the next request) in a Base64URL token the agent never needs to
interpret: responses carry a ready-to-use ``next_call`` with the token already
substituted, so the LLM does not have to understand any pagination schema.

Scanner-only cursors remain unsigned for compatibility. Two checks apply
before merging any scanner state:

1. **Tool binding** — every token records the tool that issued it; a token
   presented to a different tool is rejected.
2. **Key whitelist** — only known scanner-cursor keys (page/offset and
   cursor-ish state) may be merged into request params. Resource-identity
   params (address/module/action/contract) can never be overridden by a
   cursor, so a forged token cannot re-target a query.

Only an authenticated replay may skip items within a scanner page. Its MAC
binds the position and page fingerprint to the original request in this stdio
process. Restarting the process invalidates replays, not scanner-only cursors.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import secrets
from collections.abc import Iterable
from typing import Any

import orjson

__all__ = [
    'CURSOR_VERSION',
    'InvalidCursorError',
    'decode_cursor',
    'decode_tool_cursor',
    'encode_cursor',
    'unwrap_scanner_cursor',
]

CURSOR_VERSION = 1
"""Schema version embedded in every cursor token."""


class InvalidCursorError(ValueError):
    """Raised when a pagination cursor is malformed, foreign or corrupted."""


def encode_cursor(payload: dict[str, Any]) -> str:
    """Serialize a cursor payload into an unpadded Base64URL token."""
    token = base64.urlsafe_b64encode(orjson.dumps({**payload, 'v': CURSOR_VERSION})).decode(
        'ascii'
    )
    return token.rstrip('=')


def decode_cursor(token: str) -> dict[str, Any]:
    """Decode a cursor token produced by :func:`encode_cursor`.

    Raises:
        InvalidCursorError: Empty, non-Base64, non-JSON, or wrong-version
            tokens — with an actionable message ("start over without the
            cursor") for the agent.
    """
    if not token:
        raise InvalidCursorError('Cursor cannot be empty. Omit the cursor to start over.')
    try:
        padded = token + '=' * (-len(token) % 4)
        payload = orjson.loads(base64.b64decode(padded, altchars=b'-_', validate=True))
    except (
        ValueError,
        TypeError,
        binascii.Error,
        orjson.JSONDecodeError,
        UnicodeDecodeError,
    ) as exc:
        raise InvalidCursorError(
            'Invalid or expired cursor. Make a new request without the cursor to start over.'
        ) from exc
    if not isinstance(payload, dict):
        raise InvalidCursorError(
            'Cursor schema not recognized. Make a new request without the cursor to start over.'
        )
    version = payload.get('v')
    # Exact int only: True == 1 and 1.0 == 1 in Python, so `!=` alone would
    # let a forged 'v': true / 'v': 1.0 token pass as v1. isinstance + the
    # bool exclusion is the same gate spelled E721-clean.
    if not isinstance(version, int) or isinstance(version, bool) or version != CURSOR_VERSION:
        raise InvalidCursorError(
            'Cursor schema not recognized. Make a new request without the cursor to start over.'
        )
    return payload


def decode_tool_cursor(
    token: str,
    tool: str,
    allowed_keys: Iterable[str],
) -> dict[str, Any]:
    """Decode and validate a tool-bound cursor before merging it into params.

    Validates the two security invariants described in the module docstring:

    - the token must have been issued by ``tool`` (``'tool'`` payload field);
      a cursor from tool A presented to tool B is rejected;
    - the embedded scanner cursor may only contain pagination keys from
      ``allowed_keys``. Unknown keys — in particular resource-identity
      overrides such as ``address``/``module``/``action`` — are rejected
      instead of silently merged over the tool's computed parameters.

    Returns:
        The validated scanner cursor dict (whitelisted keys only; ``{}`` for
        a cursor-less payload).

    Raises:
        InvalidCursorError: On malformed tokens, tool mismatch or
            non-whitelisted cursor keys.
    """
    return _validate_tool_cursor(decode_cursor(token), tool, allowed_keys)


def _validate_tool_cursor(
    payload: dict[str, Any], tool: str, allowed_keys: Iterable[str]
) -> dict[str, Any]:
    if payload.get('tool') != tool:
        raise InvalidCursorError(
            f'Cursor was not issued by {tool!r}. Make a new request without the cursor '
            'to start over.'
        )
    cursor = payload.get('cursor')
    if cursor is None:
        return {}
    if not isinstance(cursor, dict):
        raise InvalidCursorError(
            'Cursor payload is malformed. Make a new request without the cursor to start over.'
        )
    allowed = set(allowed_keys)
    unknown = sorted(set(cursor) - allowed)
    if unknown:
        raise InvalidCursorError(
            f'Cursor contains keys not allowed for {tool!r}: {", ".join(unknown)}. '
            'Make a new request without the cursor to start over.'
        )
    return dict(cursor)


_REPLAY_KEY = secrets.token_bytes(32)
_RESTART = 'Invalid or expired replay cursor. Make a new request without the cursor to start over.'


def _digest(value: Any) -> str:
    data = orjson.dumps(value, option=orjson.OPT_SORT_KEYS)
    return hmac.digest(_REPLAY_KEY, data, 'sha256').hex()


def page_fingerprint(items: list[dict[str, Any]], following: dict[str, Any] | None) -> str:
    return _digest([items, following])


def encode_replay(
    tool: str,
    target: dict[str, Any],
    cursor: dict[str, Any],
    position: int,
    fingerprint: str,
) -> str:
    state = {'tool': tool, 'cursor': cursor, 'position': position, 'fingerprint': fingerprint}
    return encode_cursor({**state, 'mac': _digest([target, state])})


def decode_page_cursor(
    token: str, tool: str, allowed_keys: Iterable[str], target: dict[str, Any]
) -> tuple[dict[str, Any], int, str | None]:
    payload = decode_cursor(token)
    cursor = _validate_tool_cursor(payload, tool, allowed_keys)
    if set(payload) == {'v', 'tool', 'cursor'} and cursor:
        return cursor, 0, None
    if set(payload) != {'v', 'tool', 'cursor', 'position', 'fingerprint', 'mac'}:
        raise InvalidCursorError(_RESTART)
    mac = payload.pop('mac')
    del payload['v']
    position = payload['position']
    fingerprint = payload['fingerprint']
    if (
        not isinstance(position, int)
        or isinstance(position, bool)
        or position <= 0
        or not isinstance(fingerprint, str)
        or not isinstance(mac, str)
        or not mac.isascii()
        or not hmac.compare_digest(mac, _digest([target, payload]))
    ):
        raise InvalidCursorError(_RESTART)
    return cursor, position, fingerprint


def unwrap_scanner_cursor(token: str) -> dict[str, Any]:
    """Extract the scanner cursor dict from an MCP cursor token.

    The scanner cursor is merged on top of the tool's base request params
    (the ``{**params, **cursor}`` contract of ``Scanner.fetch_page``).

    Unlike :func:`decode_tool_cursor` this applies no tool binding and no key
    whitelist — the caller owns those when it merges the cursor. It still
    validates everything tool-independent: the token must decode, carry the
    current schema version, and hold a well-formed ``cursor`` payload. Any
    malformed input raises :class:`InvalidCursorError` (with the module's
    "start over" advice) — a raw ``TypeError``/``ValueError`` never escapes.
    """
    cursor = decode_cursor(token).get('cursor')
    if cursor is None:
        return {}
    if not isinstance(cursor, dict):
        raise InvalidCursorError(
            'Cursor payload is malformed. Make a new request without the cursor to start over.'
        )
    return dict(cursor)
