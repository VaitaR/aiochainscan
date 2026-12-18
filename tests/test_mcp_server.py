"""MCP server revamp (P0.4): envelope, opaque cursors, curation, curated tools.

The agent-facing tool logic lives in :mod:`aiochainscan.mcp.tools` as plain
``client -> ToolResponse`` functions (no ``mcp`` dependency), so the whole
surface below runs offline against stub clients. FastMCP registration tests
are guarded with ``importorskip`` and only run under ``uv run --extra mcp``.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import orjson
import pytest

from aiochainscan.abi_pure import (
    canonical_signature,
    decode_arguments,
    encode_arguments,
    selector,
)
from aiochainscan.chain_registry import (
    BLOCKSCOUT_INSTANCE_HOSTS,
    BLOCKSCOUT_SCANNER_NETWORKS,
    DEFAULT_SCANNER_VERSIONS,
    resolve_scanner_target,
)
from aiochainscan.core.client import ChainscanClient
from aiochainscan.core.endpoint import EndpointSpec
from aiochainscan.domain.method import Method
from aiochainscan.exceptions import ChainscanClientApiError
from aiochainscan.mcp import tools as mcp_tools
from aiochainscan.mcp.cursors import (
    InvalidCursorError,
    decode_cursor,
    encode_cursor,
    unwrap_scanner_cursor,
)
from aiochainscan.mcp.envelope import (
    DEFAULT_PAGE_SIZE,
    STRING_TRUNCATION_LIMIT,
    build_tool_response,
    format_units,
    truncate_long_strings,
)
from aiochainscan.scanners import SCANNER_REGISTRY, Scanner, get_scanner_class, register_scanner
from tests.conftest import FakeNetwork

WALLET = '0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed'
WALLET_OTHER = '0xfB6916095ca1df60bB79Ce92cE3Ea74c37c5d359'
TOKEN = '0xdAC17F958D2ee523a2206206994597C13D831ec7'
TX_HASH = '0x' + 'ab' * 32
IMPLEMENTATION = '0x1f9840a85d5aF5bf1D1762F925BDADdC4201F984'
TRANSFER_ABI = [
    {
        'type': 'function',
        'name': 'transfer',
        'inputs': [
            {'name': 'to', 'type': 'address'},
            {'name': 'amount', 'type': 'uint256'},
        ],
        'outputs': [{'name': '', 'type': 'bool'}],
        'stateMutability': 'nonpayable',
    }
]
BALANCE_OF_ABI = [
    {
        'type': 'function',
        'name': 'balanceOf',
        'inputs': [{'name': 'owner', 'type': 'address'}],
        'outputs': [{'name': 'balance', 'type': 'uint256'}],
        'stateMutability': 'view',
    }
]


def eth_tx(block: int = 100, value: str = '1000000000000000000', **over: Any) -> dict[str, Any]:
    """Etherscan-shaped transaction item."""
    tx: dict[str, Any] = {
        'hash': '0x' + f'{block:064x}',
        'from': WALLET,
        'to': WALLET_OTHER,
        'value': value,
        'blockNumber': str(block),
        'timeStamp': '1700000000',
        'isError': '0',
        'input': '0x',
    }
    tx.update(over)
    return tx


class StubClient:
    """Offline stand-in exposing only the surface the MCP tools consume."""

    def __init__(self, *, currency: str = 'ETH') -> None:
        self.currency = currency
        self.scanner_name = 'blockscout'
        self.scanner_version = 'v1'
        self.network = 'ethereum'
        self.get_balance = _AsyncReturner('1500000000000000000')
        self.get_transactions = _AsyncReturner([])
        self.get_transaction = _AsyncReturner({})
        self.get_transaction_status = _AsyncReturner({})
        self.get_token_portfolio = _AsyncReturner([])
        self.get_nft_portfolio = _AsyncReturner([])
        self.get_token_info = _AsyncReturner({})
        self.get_token_holder_count = _AsyncReturner(0)
        self.get_contract_abi = _AsyncReturner('[]')
        # Raw Method call: only the proxy-metadata probe uses it.
        self.call = _AsyncReturner([{'Proxy': '0'}])
        self.eth_call = _AsyncReturner('0x')
        self.resolve_name = _AsyncReturner(None)
        self.lookup_address = _AsyncReturner(None)
        self.fetch_page = _AsyncReturner(([], None))
        self._supported: set[Method] = set()

    def supports_method(self, method: Method) -> bool:
        return method in self._supported

    def support(self, *methods: Method) -> StubClient:
        self._supported.update(methods)
        return self

    async def close(self) -> None:
        self.closed = True


class _AsyncReturner:
    """Callable returning a preset value; swap ``.value`` or set ``.error``."""

    def __init__(self, value: Any) -> None:
        self.value = value
        self.error: Exception | None = None
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        self.calls.append({'args': args, 'kwargs': kwargs})
        if self.error is not None:
            raise self.error
        return self.value


# ============================================================================
# Envelope
# ============================================================================


class TestEnvelope:
    def test_payload_excludes_content_text(self) -> None:
        response = build_tool_response(
            data={'x': 1},
            notes=['n'],
            instructions=['i'],
            content_text='summary',
        )
        payload = response.to_payload()
        assert set(payload) == {'data', 'notes', 'instructions', 'pagination'}
        assert payload['data'] == {'x': 1}
        assert payload['notes'] == ['n']
        assert payload['instructions'] == ['i']
        assert payload['pagination'] is None
        assert response.content_text == 'summary'

    def test_defaults_are_none(self) -> None:
        payload = build_tool_response(data=1).to_payload()
        assert payload['notes'] is None
        assert payload['instructions'] is None
        assert payload['pagination'] is None

    def test_pagination_payload_shape(self) -> None:
        from aiochainscan.mcp.envelope import NextCall, Pagination

        pagination = Pagination(
            has_more=True,
            items_shown=5,
            next_cursor='tok',
            next_call=NextCall(
                tool='get_transactions', params={'address': WALLET, 'cursor': 'tok'}
            ),
        )
        payload = build_tool_response(data=[], pagination=pagination).to_payload()
        assert payload['pagination'] == {
            'has_more': True,
            'items_shown': 5,
            'next_cursor': 'tok',
            'total': None,
            'next_call': {
                'tool': 'get_transactions',
                'params': {'address': WALLET, 'cursor': 'tok'},
            },
        }

    def test_pagination_auto_adds_instructions(self) -> None:
        from aiochainscan.mcp.envelope import NextCall, Pagination

        pagination = Pagination(
            has_more=True,
            items_shown=5,
            next_cursor='tok',
            next_call=NextCall(tool='t', params={}),
        )
        response = build_tool_response(data=[], pagination=pagination, instructions=['first'])
        assert response.instructions is not None
        assert response.instructions[0] == 'first'
        assert any('next_call' in item for item in response.instructions)

    def test_exhausted_pagination_adds_no_instructions(self) -> None:
        from aiochainscan.mcp.envelope import Pagination

        pagination = Pagination(has_more=False, items_shown=5, next_cursor=None, next_call=None)
        response = build_tool_response(data=[], pagination=pagination)
        assert response.instructions is None


class TestFormatUnits:
    def test_one_ether(self) -> None:
        assert format_units('1000000000000000000', 18) == '1'

    def test_fraction(self) -> None:
        assert format_units('1234500000000000000', 18) == '1.2345'

    def test_small(self) -> None:
        assert format_units('1', 18) == '0.000000000000000001'

    def test_zero(self) -> None:
        assert format_units('0', 18) == '0'

    def test_zero_int(self) -> None:
        assert format_units(0, 6) == '0'

    def test_six_decimals(self) -> None:
        assert format_units('1234567', 6) == '1.234567'

    def test_negative_truncates_toward_zero(self) -> None:
        """Regression: floor division produced '-2.5' for -1500 at 3 decimals."""
        assert format_units(-1500, 3) == '-1.5'
        assert format_units('-1500', 3) == '-1.5'

    def test_negative_exact_whole(self) -> None:
        assert format_units(-2000, 3) == '-2'
        assert format_units('-1000000000000000000', 18) == '-1'

    def test_negative_fraction(self) -> None:
        assert format_units('-1234500000000000000', 18) == '-1.2345'

    def test_invalid_falls_back_to_raw(self) -> None:
        assert format_units('not-a-number', 18) == 'not-a-number'

    def test_float_value_returned_unchanged(self) -> None:
        """The docstring promises non-int input returned unchanged — int(1.5)
        silently truncating to '1' is a confident wrong number."""
        assert format_units(1.5) == '1.5'
        assert format_units(2.0, 18) == '2.0'
        assert format_units(-0.25, 6) == '-0.25'

    def test_provider_decimals_beyond_bound_falls_back_to_raw(self) -> None:
        """Provider-controlled decimals must not synthesize megabyte strings
        (decimals=10**7 cost ~6s and ~10MB per call)."""
        assert format_units('1000000', 10**7) == '1000000'
        assert format_units('1000000', 79) == '1000000'

    def test_decimal_bound_is_exact_uint256_digit_count(self) -> None:
        """78 decimals — the digit count of uint256 — still renders exactly."""
        assert format_units('1', 78) == '0.' + '0' * 77 + '1'


class TestTruncation:
    def test_short_string_untouched(self) -> None:
        assert truncate_long_strings('short')[0] == 'short'

    def test_long_string_flagged(self) -> None:
        value = 'x' * (STRING_TRUNCATION_LIMIT + 10)
        processed, truncated = truncate_long_strings(value)
        assert truncated is True
        assert processed == {
            'value_sample': 'x' * STRING_TRUNCATION_LIMIT,
            'value_truncated': True,
        }

    def test_nested_structures(self) -> None:
        value = {'items': [{'data': 'y' * (STRING_TRUNCATION_LIMIT + 1)}], 'keep': 'ok'}
        processed, truncated = truncate_long_strings(value)
        assert truncated is True
        assert processed['keep'] == 'ok'
        assert isinstance(processed['items'][0]['data'], dict)

    def test_scalars_pass_through(self) -> None:
        assert truncate_long_strings([1, True, None])[0] == [1, True, None]


# ============================================================================
# Cursors
# ============================================================================


class TestCursors:
    def test_roundtrip(self) -> None:
        payload = {'page': 3, 'offset': 50, 'text': 'välue'}
        assert decode_cursor(encode_cursor(payload)) == {**payload, 'v': 1}

    def test_encoded_cursor_is_urlsafe(self) -> None:
        token = encode_cursor({'page': 2})
        assert '=' not in token and '+' not in token and '/' not in token

    def test_invalid_token_raises(self) -> None:
        with pytest.raises(InvalidCursorError):
            decode_cursor('%%%not-base64%%%')

    def test_valid_base64_invalid_json_raises(self) -> None:
        import base64

        token = base64.urlsafe_b64encode(b'not json').decode()
        with pytest.raises(InvalidCursorError):
            decode_cursor(token)

    def test_empty_token_raises(self) -> None:
        with pytest.raises(InvalidCursorError):
            decode_cursor('')

    def test_version_accepts_only_exact_int(self) -> None:
        """True == 1 and 1.0 == 1 in Python — the schema version must be an
        exact int, or a forged 'v': true token would pass as v1."""
        for bogus_version in (True, 1.0, '1', None):
            raw = orjson.dumps({'tool': 'get_transactions', 'cursor': {}, 'v': bogus_version})
            token = base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')
            with pytest.raises(InvalidCursorError):
                decode_cursor(token)


class TestUnwrapScannerCursor:
    """The exported helper must validate the payload like decode_tool_cursor
    does (minus tool binding, which it deliberately does not own) and never
    leak raw TypeError/ValueError from garbage tokens."""

    def test_valid_token_roundtrips(self) -> None:
        token = encode_cursor({'tool': 'get_transactions', 'cursor': {'page': 2, 'offset': 50}})
        assert unwrap_scanner_cursor(token) == {'page': 2, 'offset': 50}

    def test_cursorless_payload_yields_empty_dict(self) -> None:
        assert unwrap_scanner_cursor(encode_cursor({'tool': 'x'})) == {}
        assert unwrap_scanner_cursor(encode_cursor({'tool': 'x', 'cursor': None})) == {}

    def test_mutation_fuzz_never_escapes_raw_exceptions(self) -> None:
        token = encode_cursor({'tool': 'get_transactions', 'cursor': {'page': 2}})
        mutations: list[str] = [
            token[:i] + ('A' if i < len(token) else '') + token[i + 1 :]
            for i in range(0, len(token), max(1, len(token) // 8))
        ]
        mutations += ['', 'garbage', '!!!', token + 'x', token[:-2]]
        # Well-formed base64 but wrong-typed or foreign cursor payloads:
        for cursor in ('x', 7, [1, 2], True, {'deep': {'nested': 1}}):
            raw = orjson.dumps({'tool': 't', 'cursor': cursor})
            mutations.append(base64.urlsafe_b64encode(raw).decode('ascii').rstrip('='))
        for mutant in mutations:
            try:
                result = unwrap_scanner_cursor(mutant)
            except InvalidCursorError:
                continue
            # Only a well-formed dict cursor may pass through unchanged.
            assert isinstance(result, dict)

    def test_malformed_cursor_payload_raises_invalid_cursor(self) -> None:
        for cursor in ('x', 7, [1, 2], True):
            raw = orjson.dumps({'tool': 't', 'cursor': cursor})
            token = base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')
            with pytest.raises(InvalidCursorError, match='start over'):
                unwrap_scanner_cursor(token)


# ============================================================================
# ABI codec
# ============================================================================


class TestAbiCodecSelectors:
    def test_balance_of_selector(self) -> None:
        inputs = [{'name': 'owner', 'type': 'address'}]
        assert selector('balanceOf', inputs) == '0x70a08231'

    def test_transfer_selector(self) -> None:
        inputs = [{'name': 'to', 'type': 'address'}, {'name': 'amount', 'type': 'uint256'}]
        assert selector('transfer', inputs) == '0xa9059cbb'

    def test_canonical_signature(self) -> None:
        inputs = [{'name': 'a', 'type': 'uint'}, {'name': 'b', 'type': 'bytes32[]'}]
        assert canonical_signature('f', inputs) == 'f(uint256,bytes32[])'


class TestAbiCodecEncode:
    def test_static_types_golden(self) -> None:
        inputs = [
            {'name': 'a', 'type': 'uint256'},
            {'name': 'b', 'type': 'address'},
            {'name': 'c', 'type': 'bool'},
        ]
        encoded = encode_arguments(inputs, [1, '0x' + '11' * 20, True])
        assert encoded == (
            (1).to_bytes(32, 'big')
            + bytes(12)
            + bytes.fromhex('11' * 20)
            + (1).to_bytes(32, 'big')
        )

    def test_numeric_string_coerced(self) -> None:
        encoded = encode_arguments([{'type': 'uint128'}], ['42'])
        assert encoded == (42).to_bytes(32, 'big')

    def test_string_encoding(self) -> None:
        encoded = encode_arguments([{'type': 'string'}], ['hi'])
        assert encoded == (
            (32).to_bytes(32, 'big') + (2).to_bytes(32, 'big') + b'hi'.ljust(32, b'\x00')
        )

    def test_dynamic_array(self) -> None:
        encoded = encode_arguments([{'type': 'uint256[]'}], [[1, 2]])
        assert encoded == (
            (32).to_bytes(32, 'big')
            + (2).to_bytes(32, 'big')
            + (1).to_bytes(32, 'big')
            + (2).to_bytes(32, 'big')
        )

    def test_fixed_bytes_right_padded(self) -> None:
        encoded = encode_arguments([{'type': 'bytes4'}], ['0xdeadbeef'])
        assert encoded == bytes.fromhex('deadbeef') + bytes(28)

    def test_arity_mismatch_raises(self) -> None:
        with pytest.raises(ValueError, match='2 argument'):
            encode_arguments([{'type': 'address'}, {'type': 'uint256'}], [WALLET])


class TestAbiCodecDecode:
    def test_uint_roundtrip(self) -> None:
        outputs = [{'name': 'balance', 'type': 'uint256'}]
        data = encode_arguments(outputs, [123456789012345678901234567890])
        assert decode_arguments(outputs, data) == {'balance': '123456789012345678901234567890'}

    def test_named_tuple_decodes_to_dict(self) -> None:
        outputs = [
            {
                'name': 'point',
                'type': 'tuple',
                'components': [
                    {'name': 'x', 'type': 'uint256'},
                    {'name': 'y', 'type': 'uint256'},
                ],
            }
        ]
        data = encode_arguments(outputs, [{'x': 1, 'y': 2}])
        assert decode_arguments(outputs, data) == {'point': {'x': '1', 'y': '2'}}

    def test_unnamed_output_indexed(self) -> None:
        outputs = [{'name': '', 'type': 'address'}]
        data = encode_arguments(outputs, [WALLET])
        assert decode_arguments(outputs, data) == {'0': WALLET.lower()}

    def test_string_roundtrip(self) -> None:
        outputs = [{'name': 's', 'type': 'string'}]
        data = encode_arguments(outputs, ['héllo'])
        assert decode_arguments(outputs, data) == {'s': 'héllo'}

    def test_bytes_roundtrip(self) -> None:
        outputs = [{'name': 'b', 'type': 'bytes'}]
        data = encode_arguments(outputs, ['0xdeadbeef01'])
        assert decode_arguments(outputs, data) == {'b': '0xdeadbeef01'}

    def test_dynamic_array_roundtrip(self) -> None:
        outputs = [{'name': 'xs', 'type': 'uint256[]'}]
        data = encode_arguments(outputs, [[3, 4, 5]])
        assert decode_arguments(outputs, data) == {'xs': ['3', '4', '5']}

    def test_trailing_garbage_rejected(self) -> None:
        outputs = [{'name': 'a', 'type': 'uint256'}]
        with pytest.raises(ValueError):
            decode_arguments(outputs, bytes(64))


class TestAbiCodecAgainstEthAbi:
    """Cross-check the pure-Python codec against eth-abi (a dev-only oracle)."""

    def test_encode_matches_eth_abi(self) -> None:
        eth_abi = pytest.importorskip('eth_abi')
        cases: list[tuple[list[dict[str, Any]], list[Any], list[str]]] = [
            (
                [{'type': 'uint256'}, {'type': 'int8'}, {'type': 'bool'}],
                [2**200, -3, False],
                ['uint256', 'int8', 'bool'],
            ),
            (
                [{'type': 'string'}, {'type': 'bytes'}],
                ['hello', b'\x01\x02'],
                ['string', 'bytes'],
            ),
            (
                [{'type': 'uint256[]'}, {'type': 'address'}],
                [[1, 2, 3], WALLET],
                ['uint256[]', 'address'],
            ),
            (
                [{'type': 'bytes4'}, {'type': 'bytes32'}],
                [b'\xaa\xbb\xcc\xdd', b'\x11' * 32],
                ['bytes4', 'bytes32'],
            ),
            (
                [
                    {
                        'type': 'tuple',
                        'components': [{'type': 'uint256'}, {'type': 'string'}],
                    }
                ],
                [[7, 'seven']],
                ['(uint256,string)'],
            ),
            (
                [{'type': 'uint8[3]'}],
                [[1, 2, 3]],
                ['uint8[3]'],
            ),
        ]
        for inputs, values, types in cases:
            ours = encode_arguments(inputs, values)
            theirs = eth_abi.encode(types, values)
            assert ours == theirs, f'mismatch for {types}'

    def test_decode_matches_eth_abi(self) -> None:
        eth_abi = pytest.importorskip('eth_abi')
        types = ['uint256', 'string', 'uint256[]']
        values = [5, 'abc', [9, 8]]
        data = eth_abi.encode(types, values)
        outputs = [{'name': str(i), 'type': t} for i, t in enumerate(types)]
        decoded = decode_arguments(outputs, data)
        expected = eth_abi.decode(types, data)
        assert [decoded['0'], decoded['1'], decoded['2']] == [
            str(expected[0]),
            expected[1],
            [str(v) for v in expected[2]],
        ]


# ============================================================================
# Tools
# ============================================================================


class TestGetWalletBalance:
    async def test_happy(self) -> None:
        client = StubClient()
        response = await mcp_tools.get_wallet_balance(client, WALLET)
        assert response.data is not None
        assert response.data['balance_wei'] == '1500000000000000000'
        assert response.data['balance'] == '1.5'
        assert response.data['currency'] == 'ETH'
        assert '1.5' in (response.content_text or '')

    async def test_zero(self) -> None:
        client = StubClient()
        client.get_balance.value = '0'
        response = await mcp_tools.get_wallet_balance(client, WALLET)
        assert response.data is not None and response.data['balance'] == '0'
        assert 'no' in (response.content_text or '').lower()

    async def test_hex_quantity_balance_normalized(self) -> None:
        """A proxy/JSON-RPC dialect answering 0x-hex must not leak into the
        formatted value (get_transaction_info defends with _wei_field; this
        tool gets the same normalization, with a note when it changed)."""
        client = StubClient()
        client.get_balance.value = hex(1_500_000_000_000_000_000)
        response = await mcp_tools.get_wallet_balance(client, WALLET)
        assert response.data is not None
        assert response.data['balance_wei'] == '1500000000000000000'
        assert response.data['balance'] == '1.5'
        assert response.notes
        assert any('0x' in note for note in response.notes)

    async def test_decimal_balance_adds_no_normalization_note(self) -> None:
        client = StubClient()
        response = await mcp_tools.get_wallet_balance(client, WALLET)
        assert response.data is not None
        assert response.data['balance_wei'] == '1500000000000000000'
        assert response.notes is None


class TestGetAddressOverview:
    async def test_happy(self) -> None:
        client = StubClient()
        client.get_transactions.value = [eth_tx(), eth_tx(block=101)]
        client.get_token_portfolio.value = [
            {
                'contractAddress': TOKEN,
                'tokenSymbol': 'USDT',
                'tokenName': 'Tether',
                'tokenDecimals': '6',
                'tokenBalance': '1500000',
            }
        ]
        client.get_nft_portfolio.value = [{'collection': {'name': 'BAYC'}, 'value': '2'}]
        response = await mcp_tools.get_address_overview(client, WALLET)
        assert response.data is not None
        assert response.data['address'] == WALLET
        assert response.data['balance_wei'] == '1500000000000000000'
        assert len(response.data['transactions']) == 2
        assert response.data['tokens'][0]['symbol'] == 'USDT'
        assert response.data['tokens'][0]['balance'] == '1.5'
        assert len(response.data['nft_collections']) == 1
        assert response.content_text

    async def test_partial_failure_goes_to_notes(self) -> None:
        client = StubClient()
        client.get_transactions.value = [eth_tx()]
        client.get_token_portfolio.error = ChainscanClientApiError('boom', None)
        client.get_nft_portfolio.error = ChainscanClientApiError('boom', None)
        response = await mcp_tools.get_address_overview(client, WALLET)
        assert response.data is not None
        assert response.data['balance_wei'] == '1500000000000000000'
        assert response.data['tokens'] == []
        assert response.notes
        assert any('token' in note.lower() for note in response.notes)

    async def test_empty_everything(self) -> None:
        client = StubClient()
        response = await mcp_tools.get_address_overview(client, WALLET)
        assert response.data is not None
        assert response.data['transactions'] == []
        assert response.data['tokens'] == []


class TestCuratedPageResume:
    async def test_nodereal_terminal_suffix(self) -> None:
        details = [{'tokenSymbol': f'private-{i}', 'tokenBalance': str(i)} for i in range(21)]
        net = FakeNetwork(response={'totalCount': '0x15', 'details': details})
        client = ChainscanClient(provider='nodereal', chain='bsc', api_key='test-key', network=net)
        first = await mcp_tools.get_token_portfolio(
            client, WALLET, limit=20, chain='bsc', scanner='nodereal'
        )
        assert len(net.calls) == 1
        assert len(first.data['tokens']) == 20
        assert first.pagination is not None
        call = first.pagination.next_call
        assert 'private-' not in json.dumps(decode_cursor(call.params['cursor']))
        last = await mcp_tools.get_token_portfolio(client, **call.params)
        assert len(net.calls) == 2
        assert [c['json_data']['params'] for c in net.calls] == [[WALLET, '0x1', '0x64']] * 2
        assert [t['symbol'] for t in first.data['tokens'] + last.data['tokens']] == [
            d['tokenSymbol'] for d in details
        ]
        assert last.pagination is None

    @pytest.mark.parametrize(('limit', 'slices'), [(2, ['AB', 'C', 'D']), (1, list('ABCD'))])
    @pytest.mark.parametrize('advancing', [False, True])
    async def test_blockscout_advance_only_after_suffix(
        self, limit: int, slices: list[str], advancing: bool
    ) -> None:
        boundary = {'block_number': 12, 'index': 3}
        pages = []
        for n in range(len(slices) - 1):
            metadata = {'confirmations': 10 + n} if advancing else {}
            items = [{'hash': h, **metadata} for h in 'ABC']
            pages.append({'items': items, 'next_page_params': boundary})
        net = FakeNetwork([*pages, {'items': [{'hash': 'D'}]}])
        client = ChainscanClient(
            provider='blockscout_v2', chain='ethereum', api_key='', network=net
        )
        params = {'address': WALLET, 'limit': limit, 'scanner': 'blockscout_v2'}
        for n, expected in enumerate(slices, 1):
            response = await mcp_tools.get_transactions(client, **params)
            assert len(net.calls) == n
            assert [tx['hash'] for tx in response.data['transactions']] == list(expected)
            if n < len(slices):
                params = response.pagination.next_call.params
            else:
                assert response.pagination is None
        assert [c['params'] or {} for c in net.calls] == [{}] * (len(slices) - 1) + [boundary]
        assert all(c['url'].endswith(f'/addresses/{WALLET}/transactions') for c in net.calls)

    async def test_holders_exact_fit_then_oversize_then_empty(self) -> None:
        def page(start: int, count: int) -> dict[str, Any]:
            return {
                'items': [
                    {'address': {'hash': f'0x{i:040x}'}, 'value': str(i)}
                    for i in range(start, start + count)
                ],
                'next_page_params': {'items_count': start + count} if count else None,
            }

        pages = [page(1, 50), page(51, 51), page(51, 51), page(102, 0)]
        net = FakeNetwork([reply for p in pages for reply in ({'holders_count': 101}, p)])
        client = ChainscanClient(
            provider='blockscout_v2', chain='ethereum', api_key='', network=net
        )
        params = {'token_address': TOKEN, 'limit': 100, 'scanner': 'blockscout_v2'}
        seen = []
        for n, size in enumerate([50, 50, 1, 0], 1):
            response = await mcp_tools.get_token_holders(client, **params)
            assert len([c for c in net.calls if c['url'].endswith('/holders')]) == n
            assert len(response.data['holders']) == size
            seen.extend(h['balance_raw'] for h in response.data['holders'])
            if size:
                assert response.pagination.total == 101
                assert response.pagination.items_shown == size
                params = response.pagination.next_call.params
            else:
                assert response.pagination is None
        assert seen == [str(i) for i in range(1, 102)]
        assert [c['params'] or {} for c in net.calls[1::2]] == [
            {},
            {'items_count': 51},
            {'items_count': 51},
            {'items_count': 102},
        ]

    async def test_reject_tampering_and_changed_replay(self) -> None:
        page = {'items': [{'hash': h} for h in 'ABC']}
        net = FakeNetwork(
            [
                page,
                {'items': [{'hash': h} for h in 'ABD']},
                {'items': [{'hash': h} for h in 'ACB']},
                {'items': [{'hash': 'A'}, {'hash': 'B'}, {'hash': 'C', 'value': '1'}]},
                {'items': []},
                {**page, 'next_page_params': {'index': 3}},
            ]
        )
        client = ChainscanClient(
            provider='blockscout_v2', chain='ethereum', api_key='', network=net
        )
        first = await mcp_tools.get_transactions(client, WALLET, limit=1)
        assert first.pagination is not None
        params = first.pagination.next_call.params
        state = decode_cursor(params['cursor'])
        for malformed in (
            '!!!!' + params['cursor'],
            encode_cursor({k: v for k, v in state.items() if k != 'mac'}),
        ):
            with pytest.raises(InvalidCursorError, match='start over'):
                await mcp_tools.get_transactions(client, **{**params, 'cursor': malformed})
        for patch in (
            {'position': 2},
            {'position': True},
            {'cursor': {'index': 4}},
            {'cursor': {'address': WALLET_OTHER}},
        ):
            with pytest.raises(InvalidCursorError, match='start over'):
                await mcp_tools.get_transactions(
                    client, **{**params, 'cursor': encode_cursor({**state, **patch})}
                )
        for patch in ({'address': WALLET_OTHER}, {'limit': 2}, {'chain': 'base'}):
            with pytest.raises(InvalidCursorError, match='start over'):
                await mcp_tools.get_transactions(client, **{**params, **patch})
        with pytest.raises(InvalidCursorError, match='start over'):
            await mcp_tools.get_token_portfolio(client, **params)
        assert len(net.calls) == 1
        for n in (2, 3, 4, 5, 6):
            with pytest.raises(InvalidCursorError, match='start over'):
                await mcp_tools.get_transactions(client, **params)
            assert len(net.calls) == n


class TestGetTransactions:
    async def test_first_page_with_cursor(self) -> None:
        client = StubClient()
        client.support(Method.ACCOUNT_TRANSACTIONS)
        client.fetch_page.value = ([eth_tx(), eth_tx(block=101)], {'page': 2, 'offset': 2})
        response = await mcp_tools.get_transactions(client, WALLET, limit=2)
        assert response.data is not None
        assert len(response.data['transactions']) == 2
        assert response.data['total_shown'] == 2
        assert response.pagination is not None
        assert response.pagination.has_more is True
        assert response.pagination.next_call is not None
        next_params = response.pagination.next_call.params
        assert next_params['address'] == WALLET
        assert next_params['limit'] == 2
        # Cursor roundtrip: decoding the next_call cursor restores scanner state
        state = decode_cursor(next_params['cursor'])
        assert state['tool'] == 'get_transactions'
        assert state['cursor'] == {'page': 2, 'offset': 2}

    async def test_follow_up_page_uses_cursor(self) -> None:
        client = StubClient()
        client.support(Method.ACCOUNT_TRANSACTIONS)
        client.fetch_page.value = ([eth_tx()], None)
        token = encode_cursor({'tool': 'get_transactions', 'cursor': {'page': 3, 'offset': 1}})
        response = await mcp_tools.get_transactions(client, WALLET, cursor=token, limit=1)
        assert response.pagination is None
        sent = client.fetch_page.calls[0]['args'][1]
        assert sent['page'] == 3
        assert sent['offset'] == 1

    async def test_invalid_cursor_raises(self) -> None:
        client = StubClient()
        client.support(Method.ACCOUNT_TRANSACTIONS)
        with pytest.raises(ValueError, match='cursor'):
            await mcp_tools.get_transactions(client, WALLET, cursor='%%%')

    async def test_forged_cursor_cannot_override_address(self) -> None:
        """A cursor carrying a foreign address is rejected outright — the
        merged params may only ever advance pagination, never re-target the
        query."""
        client = StubClient()
        client.support(Method.ACCOUNT_TRANSACTIONS)
        token = encode_cursor(
            {
                'tool': 'get_transactions',
                'cursor': {'page': 2, 'offset': 1, 'address': '0x' + 'ee' * 20},
            }
        )
        with pytest.raises(ValueError, match='not allowed'):
            await mcp_tools.get_transactions(client, WALLET, cursor=token, limit=1)
        assert client.fetch_page.calls == []

    async def test_foreign_tool_cursor_rejected(self) -> None:
        """A cursor issued by tool A must not drive tool B."""
        client = StubClient()
        client.support(Method.ACCOUNT_TOKEN_PORTFOLIO)
        token = encode_cursor({'tool': 'get_transactions', 'cursor': {'page': 2}})
        with pytest.raises(ValueError, match='was not issued by'):
            await mcp_tools.get_token_portfolio(client, WALLET, cursor=token)
        assert client.fetch_page.calls == []

    async def test_cursor_without_tool_binding_rejected(self) -> None:
        """Pre-binding cursor tokens (no ``tool`` field) are stale/foreign."""
        client = StubClient()
        client.support(Method.ACCOUNT_TRANSACTIONS)
        token = encode_cursor({'cursor': {'page': 2, 'offset': 1}})
        with pytest.raises(ValueError, match='was not issued by'):
            await mcp_tools.get_transactions(client, WALLET, cursor=token)
        assert client.fetch_page.calls == []

    async def test_empty_page(self) -> None:
        client = StubClient()
        client.support(Method.ACCOUNT_TRANSACTIONS)
        client.fetch_page.value = ([], None)
        response = await mcp_tools.get_transactions(client, WALLET)
        assert response.data is not None and response.data['transactions'] == []
        assert response.pagination is None
        assert response.notes is not None

    async def test_unsupported_scanner_notes(self) -> None:
        client = StubClient()  # supports nothing
        response = await mcp_tools.get_transactions(client, WALLET)
        assert response.notes is not None
        assert any('scanner' in note.lower() for note in response.notes)

    async def test_curation_trims_fields(self) -> None:
        client = StubClient()
        client.support(Method.ACCOUNT_TRANSACTIONS)
        tx = eth_tx(input='0x' + 'ff' * 200)
        client.fetch_page.value = ([tx], None)
        response = await mcp_tools.get_transactions(client, WALLET)
        assert response.data is not None
        curated = response.data['transactions'][0]
        assert set(curated) <= {
            'hash',
            'from',
            'to',
            'value_wei',
            'value',
            'block_number',
            'timestamp',
            'is_error',
            'method_id',
        }
        assert curated['method_id'] == '0x' + 'ff' * 4

    async def test_limit_clamped(self) -> None:
        client = StubClient()
        client.support(Method.ACCOUNT_TRANSACTIONS)
        await mcp_tools.get_transactions(client, WALLET, limit=999)
        assert client.fetch_page.calls[0]['args'][1]['offset'] == DEFAULT_PAGE_SIZE


class TestGetTransactionInfo:
    async def test_decoded_with_abi(self) -> None:
        client = StubClient()
        client.support(Method.TX_BY_HASH, Method.CONTRACT_ABI)
        client.get_transaction.value = eth_tx(
            to=TOKEN,
            input='0xa9059cbb'
            + bytes(12).hex()
            + WALLET_OTHER[2:].lower()
            + (5).to_bytes(32, 'big').hex(),
        )
        client.get_contract_abi.value = json.dumps(TRANSFER_ABI)
        response = await mcp_tools.get_transaction_info(client, TX_HASH)
        assert response.data is not None
        assert response.data['decoded_input']['function'] == 'transfer'
        assert response.data['decoded_input']['args']['to'] == WALLET_OTHER.lower()
        assert 'raw_input' not in response.data

    async def test_without_abi_keeps_truncated_raw(self) -> None:
        client = StubClient()
        client.support(Method.TX_BY_HASH, Method.CONTRACT_ABI)
        long_input = '0xa9059cbb' + 'ab' * 400
        client.get_transaction.value = eth_tx(to=TOKEN, input=long_input)
        client.get_contract_abi.error = ChainscanClientApiError('NOTOK', None)
        response = await mcp_tools.get_transaction_info(client, TX_HASH)
        assert response.data is not None
        raw = response.data['raw_input']
        assert isinstance(raw, dict) and raw['value_truncated'] is True
        assert any('ABI' in note for note in response.notes or [])

    async def test_not_found(self) -> None:
        client = StubClient()
        client.support(Method.TX_BY_HASH)
        client.get_transaction.value = {}
        response = await mcp_tools.get_transaction_info(client, TX_HASH)
        assert response.data is None
        assert any('not found' in note.lower() for note in response.notes or [])

    async def test_unsupported_scanner_notes(self) -> None:
        client = StubClient()
        response = await mcp_tools.get_transaction_info(client, TX_HASH)
        assert response.notes is not None

    async def test_json_rpc_hex_values_normalized(self) -> None:
        client = StubClient()
        client.support(Method.TX_BY_HASH)
        client.get_transaction.value = eth_tx(value='0xde0b6b3a7640000', gasPrice='0x3b9aca00')
        response = await mcp_tools.get_transaction_info(client, TX_HASH)
        assert response.data is not None
        assert response.data['value_wei'] == '1000000000000000000'
        assert response.data['value'].startswith('1 ETH')
        assert response.data['gas_price_wei'] == '1000000000'


class TestTokenTools:
    async def test_token_info_happy(self) -> None:
        client = StubClient()
        client.support(Method.TOKEN_INFO, Method.TOKEN_HOLDER_COUNT)
        client.get_token_info.value = {
            'name': 'Tether USD',
            'symbol': 'USDT',
            'decimals': '6',
            'totalSupply': '1000000000000',
        }
        client.get_token_holder_count.value = 4210
        response = await mcp_tools.get_token_info(client, TOKEN)
        assert response.data is not None
        assert response.data['symbol'] == 'USDT'
        assert response.data['total_supply'] == '1000000000000'
        assert response.data['total_supply_formatted'] == '1000000'
        assert response.data['holder_count'] == 4210

    async def test_token_info_holder_count_unsupported(self) -> None:
        client = StubClient()
        client.support(Method.TOKEN_INFO)
        client.get_token_info.value = {'symbol': 'X', 'decimals': '18'}
        response = await mcp_tools.get_token_info(client, TOKEN)
        assert response.data is not None
        assert 'holder_count' not in response.data
        assert response.notes

    async def test_holders_with_pagination_and_total(self) -> None:
        client = StubClient()
        client.support(Method.TOKEN_HOLDERS, Method.TOKEN_HOLDER_COUNT, Method.TOKEN_INFO)
        client.get_token_info.value = {'decimals': '6', 'symbol': 'USDT'}
        client.get_token_holder_count.value = 4210
        client.fetch_page.value = (
            [
                {'address': WALLET, 'value': '1500000'},
                {'address': WALLET_OTHER, 'value': '500000'},
            ],
            {'address_hash': WALLET_OTHER, 'value': '500000'},
        )
        response = await mcp_tools.get_token_holders(client, TOKEN, limit=2)
        assert response.data is not None
        assert response.data['holders'][0]['balance'] == '1.5'
        assert response.data['holders'][0]['token_symbol'] == 'USDT'
        assert response.pagination is not None
        assert response.pagination.total == 4210
        assert response.pagination.next_call is not None
        assert response.pagination.next_call.tool == 'get_token_holders'

    async def test_holders_last_page(self) -> None:
        client = StubClient()
        client.support(Method.TOKEN_HOLDERS)
        client.fetch_page.value = ([{'address': WALLET, 'value': '1'}], None)
        response = await mcp_tools.get_token_holders(client, TOKEN)
        assert response.data is not None and response.data['holders']
        assert response.pagination is None

    async def test_holders_unsupported_notes(self) -> None:
        client = StubClient()
        response = await mcp_tools.get_token_holders(client, TOKEN)
        assert response.notes is not None
        assert any('scanner' in note.lower() for note in response.notes)

    async def test_top_holders_happy(self) -> None:
        client = StubClient()
        client.support(Method.TOKEN_TOP_HOLDERS)
        client.get_top_token_holders = _AsyncReturner([{'address': WALLET, 'value': '10'}])
        client.get_token_info.value = {'decimals': '0', 'symbol': 'X'}
        response = await mcp_tools.get_top_token_holders(client, TOKEN, limit=1)
        assert response.data is not None
        assert response.data['holders'][0]['address'] == WALLET
        assert client.get_top_token_holders.calls[0]['kwargs']['limit'] == 1

    async def test_top_holders_unsupported_notes(self) -> None:
        client = StubClient()
        response = await mcp_tools.get_top_token_holders(client, TOKEN)
        assert response.notes is not None

    async def test_token_portfolio_etherscan_shape(self) -> None:
        client = StubClient()
        client.support(Method.ACCOUNT_TOKEN_PORTFOLIO)
        client.fetch_page.value = (
            [
                {
                    'contractAddress': TOKEN,
                    'tokenSymbol': 'USDT',
                    'tokenName': 'Tether',
                    'tokenDecimals': '6',
                    'tokenBalance': '2500000',
                }
            ],
            None,
        )
        response = await mcp_tools.get_token_portfolio(client, WALLET)
        assert response.data is not None
        holding = response.data['tokens'][0]
        assert holding['contract_address'] == TOKEN
        assert holding['balance'] == '2.5'

    async def test_token_portfolio_blockscout_v2_shape(self) -> None:
        client = StubClient()
        client.support(Method.ACCOUNT_TOKEN_PORTFOLIO)
        client.fetch_page.value = (
            [
                {
                    'token': {
                        'address_hash': TOKEN,
                        'symbol': 'USDT',
                        'decimals': 6,
                        'name': 'Tether',
                    },
                    'value': '2500000',
                }
            ],
            None,
        )
        response = await mcp_tools.get_token_portfolio(client, WALLET)
        assert response.data is not None
        holding = response.data['tokens'][0]
        assert holding['symbol'] == 'USDT'
        assert holding['balance'] == '2.5'

    async def test_blockscout_portfolio_next_call_replays_wire_cursor(self) -> None:
        continuation = {'fiat_value': '1234.56', 'items_count': 50, 'token': TOKEN, 'value': 0}
        net = FakeNetwork(
            [
                {
                    'items': [{'token': {'symbol': 'AAA'}, 'value': '1'}],
                    'next_page_params': {
                        **continuation,
                        'address': WALLET_OTHER,
                        'type': 'ERC-721',
                        'id': 123,
                    },
                },
                {'items': [{'token': {'symbol': 'BBB'}, 'value': '2'}], 'next_page_params': None},
            ]
        )
        client = ChainscanClient(
            provider='blockscout_v2', chain='ethereum', api_key='', network=net
        )
        first = await mcp_tools.get_token_portfolio(client, WALLET, scanner='blockscout_v2')
        assert first.data['tokens'][0]['symbol'] == 'AAA'
        call = first.pagination.next_call
        assert call.tool == 'get_token_portfolio'
        second = await mcp_tools.get_token_portfolio(client, **call.params)
        assert net.calls[1]['url'].endswith(f'/api/v2/addresses/{WALLET}/tokens')
        assert net.calls[1]['params'] == {'type': 'ERC-20', **continuation}
        assert second.data['tokens'][0]['symbol'] == 'BBB'
        assert second.pagination is None

        forged = encode_cursor({'tool': call.tool, 'cursor': {'id': 123}})
        with pytest.raises(ValueError, match='not allowed'):
            await mcp_tools.get_token_portfolio(client, WALLET, cursor=forged)
        assert len(net.calls) == 2

    async def test_token_portfolio_integer_zero_balance_survives(self) -> None:
        """A JSON-number ``0`` is a balance, not a missing field."""
        client = StubClient()
        client.support(Method.ACCOUNT_TOKEN_PORTFOLIO)
        client.fetch_page.value = (
            [
                {
                    'token': {'address_hash': TOKEN, 'symbol': 'USDT', 'decimals': 6},
                    'balance': 0,
                    'value': '2500000',
                }
            ],
            None,
        )
        response = await mcp_tools.get_token_portfolio(client, WALLET)
        assert response.data is not None
        holding = response.data['tokens'][0]
        assert holding['balance_raw'] == '0'
        assert holding['balance'] == '0'

    async def test_nft_collection_integer_zero_amount_survives(self) -> None:
        client = StubClient()
        client.support(Method.ACCOUNT_BALANCE)
        client.support(Method.ACCOUNT_NFT_PORTFOLIO)
        client.get_nft_portfolio.value = [
            {'collection': {'address_hash': TOKEN, 'name': 'Punks'}, 'value': 0}
        ]
        response = await mcp_tools.get_address_overview(client, WALLET)
        assert response.data is not None
        assert response.data['nft_collections'][0]['amount'] == '0'


class TestGetContractAbi:
    async def test_signature_summary(self) -> None:
        client = StubClient()
        client.support(Method.CONTRACT_ABI)
        client.get_contract_abi.value = json.dumps(TRANSFER_ABI)
        response = await mcp_tools.get_contract_abi(client, TOKEN)
        assert response.data is not None
        assert response.data['function_count'] == 1
        assert response.data['functions'] == ['transfer(address,uint256)']

    async def test_unsupported_method_notes(self) -> None:
        client = StubClient()
        response = await mcp_tools.get_contract_abi(client, TOKEN)
        assert response.data is None
        assert response.notes is not None

    async def test_unverified_contract_notes(self) -> None:
        client = StubClient()
        client.support(Method.CONTRACT_ABI)
        client.get_contract_abi.error = ChainscanClientApiError('NOTOK', 'Contract not verified')
        response = await mcp_tools.get_contract_abi(client, TOKEN)
        assert response.data is None
        assert response.notes is not None

    async def test_proxy_reports_implementation_abi(self) -> None:
        """A proxy's own ABI describes none of its traffic — follow it and say so."""
        client = StubClient()
        client.support(Method.CONTRACT_ABI, Method.CONTRACT_SOURCE)
        client.call.value = [{'Proxy': '1', 'Implementation': IMPLEMENTATION}]
        client.get_contract_abi.value = json.dumps(TRANSFER_ABI)
        response = await mcp_tools.get_contract_abi(client, TOKEN)
        assert response.data is not None
        assert response.data['contract_address'] == TOKEN
        assert response.data['implementation_address'] == IMPLEMENTATION
        assert client.get_contract_abi.calls[0]['args'][0] == IMPLEMENTATION.lower()
        assert any('implementation' in note for note in response.notes or [])

    async def test_diamond_reports_every_facet(self) -> None:
        """One address, many facets: the merged ABI is the only one that decodes it."""
        facets = [
            '0x37cefd5b44c131fef27e9bc542e5b77a177a7253',
            '0x1666124221622eb6154306ea9ba87043e8be88b2',
        ]
        client = StubClient()
        client.support(Method.CONTRACT_ABI, Method.CONTRACT_SOURCE)

        async def call(method: Method, **params: Any) -> Any:
            if method is Method.CONTRACT_SOURCE:
                return [{'IsProxy': 'true', 'ImplementationAddresses': facets}]
            return json.dumps([{'type': 'function', 'name': params['address'][-4:], 'inputs': []}])

        client.call = call  # type: ignore[assignment]
        response = await mcp_tools.get_contract_abi(client, TOKEN)
        assert response.data is not None
        functions = response.data['functions']
        assert any('7253' in entry for entry in functions)
        assert any('88b2' in entry for entry in functions)
        assert any('Diamond' in note for note in response.notes or [])

    async def test_diamond_says_when_a_facet_has_no_verified_abi(self) -> None:
        facets = [
            '0x37cefd5b44c131fef27e9bc542e5b77a177a7253',
            '0x1666124221622eb6154306ea9ba87043e8be88b2',
        ]
        client = StubClient()
        client.support(Method.CONTRACT_ABI, Method.CONTRACT_SOURCE)

        async def call(method: Method, **params: Any) -> Any:
            if method is Method.CONTRACT_SOURCE:
                return [{'IsProxy': 'true', 'ImplementationAddresses': facets}]
            if params['address'] == facets[1]:
                raise ChainscanClientApiError('NOTOK', 'Contract not verified')
            return json.dumps(TRANSFER_ABI)

        client.call = call  # type: ignore[assignment]
        response = await mcp_tools.get_contract_abi(client, TOKEN)
        assert response.data is not None
        assert any('Incomplete' in note for note in response.notes or [])

    async def test_plain_contract_reports_no_implementation(self) -> None:
        client = StubClient()
        client.support(Method.CONTRACT_ABI, Method.CONTRACT_SOURCE)
        client.get_contract_abi.value = json.dumps(TRANSFER_ABI)
        response = await mcp_tools.get_contract_abi(client, TOKEN)
        assert response.data is not None
        assert 'implementation_address' not in response.data
        assert client.get_contract_abi.calls[0]['args'][0] == TOKEN
        assert not any('implementation' in note for note in response.notes or [])

    async def test_scanner_without_source_endpoint_still_answers(self) -> None:
        """The proxy probe is best effort: no source endpoint, no extra call, ABI as-is."""
        client = StubClient()
        client.support(Method.CONTRACT_ABI)
        client.get_contract_abi.value = json.dumps(TRANSFER_ABI)
        response = await mcp_tools.get_contract_abi(client, TOKEN)
        assert response.data is not None
        assert response.data['function_count'] == 1
        assert client.call.calls == []


class TestReadContract:
    async def test_happy_path(self) -> None:
        client = StubClient()
        client.support(Method.CONTRACT_ABI, Method.PROXY_ETH_CALL)
        client.get_contract_abi.value = json.dumps(BALANCE_OF_ABI)
        client.eth_call.value = '0x' + (1000).to_bytes(32, 'big').hex()
        response = await mcp_tools.read_contract(client, TOKEN, 'balanceOf', args=f'["{WALLET}"]')
        assert response.data is not None
        assert response.data['function'] == 'balanceOf'
        assert response.data['result'] == {'balance': '1000'}
        call_data = client.eth_call.calls[0]['kwargs']['data']
        assert call_data == '0x70a08231' + bytes(12).hex() + WALLET[2:].lower()
        assert client.eth_call.calls[0]['kwargs']['to'] == TOKEN

    async def test_invalid_args_json(self) -> None:
        client = StubClient()
        with pytest.raises(ValueError, match='args'):
            await mcp_tools.read_contract(client, TOKEN, 'balanceOf', args='not json')

    async def test_proxy_uses_implementation_abi_but_calls_proxy(self) -> None:
        """The ABI comes from the implementation; eth_call still targets the proxy."""
        client = StubClient()
        client.support(Method.CONTRACT_ABI, Method.CONTRACT_SOURCE, Method.PROXY_ETH_CALL)
        client.call.value = [{'Proxy': '1', 'Implementation': IMPLEMENTATION}]
        client.get_contract_abi.value = json.dumps(BALANCE_OF_ABI)
        client.eth_call.value = '0x' + (7).to_bytes(32, 'big').hex()
        response = await mcp_tools.read_contract(client, TOKEN, 'balanceOf', args=f'["{WALLET}"]')
        assert response.data is not None
        assert response.data['result'] == {'balance': '7'}
        assert client.get_contract_abi.calls[0]['args'][0] == IMPLEMENTATION.lower()
        assert client.eth_call.calls[0]['kwargs']['to'] == TOKEN
        assert any('proxy address' in note for note in response.notes or [])

    async def test_arity_mismatch(self) -> None:
        client = StubClient()
        client.support(Method.CONTRACT_ABI)
        client.get_contract_abi.value = json.dumps(BALANCE_OF_ABI)
        with pytest.raises(ValueError, match='1 argument'):
            await mcp_tools.read_contract(client, TOKEN, 'balanceOf', args='[]')

    async def test_unknown_function_notes_available(self) -> None:
        client = StubClient()
        client.support(Method.CONTRACT_ABI)
        client.get_contract_abi.value = json.dumps(TRANSFER_ABI)
        response = await mcp_tools.read_contract(client, TOKEN, 'balanceOf', args='[]')
        assert response.data is None
        assert any('transfer' in note for note in response.notes or [])

    async def test_no_abi_notes(self) -> None:
        client = StubClient()
        client.support(Method.CONTRACT_ABI)
        client.get_contract_abi.error = ChainscanClientApiError(
            'NOTOK', 'Contract source code not verified'
        )
        response = await mcp_tools.read_contract(client, TOKEN, 'balanceOf', args='[]')
        assert response.data is None
        assert any('verified' in note.lower() for note in response.notes or [])

    async def test_abi_unsupported_notes(self) -> None:
        client = StubClient()
        response = await mcp_tools.read_contract(client, TOKEN, 'balanceOf', args='[]')
        assert response.notes is not None

    async def test_empty_result_notes(self) -> None:
        client = StubClient()
        client.support(Method.CONTRACT_ABI, Method.PROXY_ETH_CALL)
        client.get_contract_abi.value = json.dumps(BALANCE_OF_ABI)
        client.eth_call.value = '0x'
        response = await mcp_tools.read_contract(client, TOKEN, 'balanceOf', args=f'["{WALLET}"]')
        assert response.data is not None
        assert response.data['result'] is None

    async def test_undecodable_outputs_are_not_reported_as_reverted(self) -> None:
        """A call that returned data must never be summarised as empty/reverted."""
        client = StubClient()
        client.support(Method.CONTRACT_ABI, Method.PROXY_ETH_CALL)
        client.get_contract_abi.value = json.dumps(BALANCE_OF_ABI)
        client.eth_call.value = '0xdeadbeef'  # too short for a uint256 output
        response = await mcp_tools.read_contract(client, TOKEN, 'balanceOf', args=f'["{WALLET}"]')
        assert response.data is not None
        assert response.data['result'] is None
        assert 'empty/reverted' not in response.content_text
        assert '0xdeadbeef' in response.content_text
        assert response.notes

    async def test_long_output_is_bounded_everywhere(self) -> None:
        """A contract returning a blob must not reach the agent verbatim."""
        name_abi = [
            {
                'type': 'function',
                'name': 'name',
                'inputs': [],
                'outputs': [{'name': 'value', 'type': 'string'}],
                'stateMutability': 'view',
            }
        ]
        blob = 'x' * 20_000
        encoded = blob.encode()
        padded = encoded + bytes(-len(encoded) % 32)
        client = StubClient()
        client.support(Method.CONTRACT_ABI, Method.PROXY_ETH_CALL)
        client.get_contract_abi.value = json.dumps(name_abi)
        client.eth_call.value = (
            '0x'
            + (32).to_bytes(32, 'big').hex()
            + len(encoded).to_bytes(32, 'big').hex()
            + padded.hex()
        )

        response = await mcp_tools.read_contract(client, TOKEN, 'name', args='[]')

        assert response.data is not None
        assert response.data['result'] == {
            'value': {'value_sample': 'x' * STRING_TRUNCATION_LIMIT, 'value_truncated': True}
        }
        assert len(response.content_text) < 2 * STRING_TRUNCATION_LIMIT
        assert all(len(note) < 2 * STRING_TRUNCATION_LIMIT for note in response.notes or [])

    async def test_long_undecodable_raw_result_is_bounded(self) -> None:
        client = StubClient()
        client.support(Method.CONTRACT_ABI, Method.PROXY_ETH_CALL)
        client.get_contract_abi.value = json.dumps(BALANCE_OF_ABI)
        client.eth_call.value = '0xdead' + 'ab' * 20_000  # not a whole number of words

        response = await mcp_tools.read_contract(client, TOKEN, 'balanceOf', args=f'["{WALLET}"]')

        assert response.data is not None
        assert response.data['result'] is None
        assert len(response.content_text) < 2 * STRING_TRUNCATION_LIMIT
        assert all(len(note) < 2 * STRING_TRUNCATION_LIMIT for note in response.notes or [])


class TestResolveEns:
    async def test_forward(self) -> None:
        client = StubClient()
        client.resolve_name.value = WALLET
        response = await mcp_tools.resolve_ens(client, 'vitalik.eth')
        assert response.data is not None
        assert response.data['address'] == WALLET
        assert 'vitalik.eth' in (response.content_text or '')

    async def test_reverse(self) -> None:
        client = StubClient()
        client.lookup_address.value = 'vitalik.eth'
        response = await mcp_tools.resolve_ens(client, WALLET)
        assert response.data is not None
        assert response.data['ens_name'] == 'vitalik.eth'

    async def test_no_name(self) -> None:
        client = StubClient()
        response = await mcp_tools.resolve_ens(client, WALLET)
        assert response.data is not None
        assert response.data['ens_name'] is None
        assert response.notes

    async def test_invalid_address(self) -> None:
        client = StubClient()
        with pytest.raises(ValueError):
            await mcp_tools.resolve_ens(client, '0x123')


class TestListChains:
    def test_includes_ethereum(self) -> None:
        response = mcp_tools.list_chains()
        assert response.data is not None
        entry = next(c for c in response.data['chains'] if c['chain_id'] == 1)
        assert entry['name'] == 'ethereum'
        assert 'eth' in entry['aliases']

    def test_query_filter(self) -> None:
        response = mcp_tools.list_chains(query='base')
        assert response.data is not None
        names = {c['name'] for c in response.data['chains']}
        assert 'base' in names
        assert 'ethereum' not in names

    def test_blockscout_availability_flag(self) -> None:
        response = mcp_tools.list_chains(query='gnosis')
        assert response.data is not None
        entry = response.data['chains'][0]
        assert entry['blockscout'] is not None

    def test_entry_schema_is_stable(self) -> None:
        response = mcp_tools.list_chains()
        assert response.data is not None
        for entry in response.data['chains']:
            assert set(entry) == {'chain_id', 'name', 'aliases', 'blockscout'}
            assert isinstance(entry['aliases'], list)

    def test_advertised_blockscout_hosts_are_scanner_served(self) -> None:
        """No host is published unless the BlockScout legs actually serve the
        chain (declared instance hosts), so a stale registry entry cannot
        advertise a host no scanner can construct for."""
        response = mcp_tools.list_chains()
        assert response.data is not None
        for entry in response.data['chains']:
            name = entry['name']
            if entry['blockscout'] is None:
                continue
            assert name in BLOCKSCOUT_SCANNER_NETWORKS, name
            assert entry['blockscout'] == BLOCKSCOUT_INSTANCE_HOSTS.get(name)

    def test_stale_instance_chains_are_not_advertised(self) -> None:
        """goerli/fantom/blast carry registry instance hosts no scanner can
        serve — they must read as unavailable here.

        'mode' used to belong here and no longer does: its BlockScout instance
        was live-probed on 2026-09-11 and is now a declared network.
        """
        response = mcp_tools.list_chains()
        assert response.data is not None
        by_name = {c['name']: c for c in response.data['chains']}
        for stale in ('goerli', 'fantom', 'blast'):
            if stale in by_name:
                assert by_name[stale]['blockscout'] is None, stale

    def test_coverage_matches_construction_oracle(self) -> None:
        """The derivation must agree with what a client construction allows:
        spot-checked ground truth from resolve_scanner_target + the scanner
        class's declared supported_networks."""
        coverage = mcp_tools.chain_scanner_coverage()
        assert 'ethereum' in coverage['etherscan']
        assert 'goerli' not in coverage['etherscan']  # retired 2026-09-11
        assert 'mantle' in coverage['etherscan']  # from the v2 chainlist
        assert 'moonbeam' not in coverage['etherscan']
        assert 'linea' in coverage['etherscan']  # etherscan routes it; blockscout has no instance
        assert 'linea' not in coverage['blockscout']
        assert 'ethereum' in coverage['blockscout']
        assert 'goerli' not in coverage['blockscout']
        assert 'mode' in coverage['blockscout']  # declared 2026-09-11, instance live-probed
        assert coverage['nodereal'] == frozenset({'bsc', 'bsc-testnet'})
        assert coverage['blockscout'] == coverage['blockscout_v2']
        # Every chain the tool lists as covered must actually construct.
        for scanner, chains in coverage.items():
            version = DEFAULT_SCANNER_VERSIONS.get(scanner, 'v1')
            cls_name, cls_version = (
                ('blockscout', 'v2') if scanner == 'blockscout_v2' else (scanner, version)
            )
            cls = get_scanner_class(cls_name, cls_version)
            for name in chains:
                target = resolve_scanner_target(scanner, name, api_key='')
                assert target.scanner_network in cls.supported_networks, (scanner, name)

    def test_no_blanket_etherscan_coverage_claim(self) -> None:
        response = mcp_tools.list_chains()
        text = ' '.join(response.instructions or [])
        assert 'covers every listed chain' not in text

    def test_instruction_lines_match_derived_coverage(self) -> None:
        coverage = mcp_tools.chain_scanner_coverage()
        response = mcp_tools.list_chains()
        text = ' '.join(response.instructions or [])
        for scanner, chains in coverage.items():
            if chains:
                assert f"'{scanner}'" in text, scanner
                assert str(len(chains)) in text, scanner
            else:
                assert f"'{scanner}'" not in text, scanner


class TestClientPool:
    async def test_reuses_client_per_target(self) -> None:
        created: list[StubClient] = []

        def factory(scanner: str, network: str) -> StubClient:
            client = StubClient()
            created.append(client)
            return client

        pool = mcp_tools.ClientPool(factory=factory)  # type: ignore[arg-type]
        first = pool.get('blockscout', 'ethereum')
        second = pool.get('blockscout', 'ethereum')
        other = pool.get('blockscout', 'gnosis')
        assert first is second
        assert first is not other
        assert len(created) == 2
        await pool.aclose_all()

    async def test_close_all_closes_clients(self) -> None:
        pool = mcp_tools.ClientPool(factory=lambda s, n: StubClient())  # type: ignore[arg-type]
        client = pool.get('blockscout', 'ethereum')
        await pool.aclose_all()
        assert getattr(client, 'closed', False) is True


class TestDefaultScanner:
    def test_default_scanner_env_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert mcp_tools.resolve_default_scanner() == 'blockscout'
        monkeypatch.setenv('AIOCHAINSCAN_MCP_SCANNER', 'etherscan')
        assert mcp_tools.resolve_default_scanner() == 'etherscan'

    def test_blank_env_value_counts_as_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A launcher substituting an unset optional setting exports ``''``.

        The MCPB bundle maps its optional ``default_scanner`` option into this
        variable, so a user who leaves the field empty must still get the
        keyless default rather than a scanner id of ``''``.
        """
        monkeypatch.setenv('AIOCHAINSCAN_MCP_SCANNER', '')
        assert mcp_tools.resolve_default_scanner() == 'blockscout'
        monkeypatch.setenv('AIOCHAINSCAN_MCP_SCANNER', '  ')
        assert mcp_tools.resolve_default_scanner() == 'blockscout'
        monkeypatch.setenv('AIOCHAINSCAN_MCP_SCANNER', ' etherscan ')
        assert mcp_tools.resolve_default_scanner() == 'etherscan'


class TestCursorKeyDerivation:
    """MCP cursor allow-lists DERIVE from scanner-declared vocabularies.

    Each Scanner declares the cursor keys it may emit per method
    (``Scanner.cursor_keys`` / ``Scanner.CURSOR_KEYS``);
    ``mcp_tools.scanner_cursor_keys`` unions those declarations over the
    registered scanners that serve the method — so a new scanner's keys are
    accepted without touching ``mcp/tools.py``.
    """

    @contextmanager
    def _registered(self, scanner_cls: type[Scanner]) -> Iterator[None]:
        saved = dict(SCANNER_REGISTRY)
        register_scanner(scanner_cls)
        try:
            yield
        finally:
            SCANNER_REGISTRY.clear()
            SCANNER_REGISTRY.update(saved)

    def test_derived_keys_cover_the_builtin_dialects(self) -> None:
        """Etherscan page/offset, BlockScout V2 next_page_params and NodeReal
        private window keys all arrive via declarations, not literals here."""
        assert {'page', 'offset', 'items_count', '__nr_window', '__nr_tip', 'pageKey'} <= (
            mcp_tools.scanner_cursor_keys(Method.ACCOUNT_TRANSACTIONS)
        )
        assert {'page_size', 'fiat_value', 'value'} <= mcp_tools.scanner_cursor_keys(
            Method.ACCOUNT_TOKEN_PORTFOLIO
        )
        assert {'address_hash', 'pageKey'} <= mcp_tools.scanner_cursor_keys(Method.TOKEN_HOLDERS)

    def test_resource_identity_keys_stay_foreign(self) -> None:
        """Derivation widens nothing: identity params remain rejected."""
        for method in (
            Method.ACCOUNT_TRANSACTIONS,
            Method.ACCOUNT_TOKEN_PORTFOLIO,
            Method.TOKEN_HOLDERS,
        ):
            keys = mcp_tools.scanner_cursor_keys(method)
            assert not keys & {'address', 'contract_address', 'module', 'action'}

    def test_scanner_without_vocabulary_contributes_nothing(self) -> None:
        """A scanner declaring no cursor keys widens no allow-list."""

        class SilentScanner(Scanner):
            name = 'silentscan'
            version = 'v1'
            supported_networks = {'silentnet'}
            SPECS = {
                Method.ACCOUNT_TRANSACTIONS: EndpointSpec(
                    http_method='GET', path='/api', param_map={'address': 'address'}
                )
            }
            # No cursor_keys / CURSOR_KEYS: base defaults (empty) apply.

        before = mcp_tools.scanner_cursor_keys(Method.ACCOUNT_TRANSACTIONS)
        with self._registered(SilentScanner):
            assert mcp_tools.scanner_cursor_keys(Method.ACCOUNT_TRANSACTIONS) == before

    async def test_new_scanner_key_accepted_end_to_end(self) -> None:
        """A freshly registered scanner's declared key passes validation and
        reaches fetch_page — no edit to mcp/tools.py involved."""

        class FreshScanner(Scanner):
            name = 'freshscan'
            version = 'v1'
            supported_networks = {'freshnet'}
            SPECS = {
                Method.ACCOUNT_TRANSACTIONS: EndpointSpec(
                    http_method='GET', path='/api', param_map={'address': 'address'}
                )
            }
            CURSOR_KEYS = {Method.ACCOUNT_TRANSACTIONS: frozenset({'__fresh_key'})}

        with self._registered(FreshScanner):
            assert '__fresh_key' in mcp_tools.scanner_cursor_keys(Method.ACCOUNT_TRANSACTIONS)
            client = StubClient()
            client.support(Method.ACCOUNT_TRANSACTIONS)
            client.fetch_page.value = ([eth_tx()], {'__fresh_key': 'next'})
            token = encode_cursor({'tool': 'get_transactions', 'cursor': {'__fresh_key': 'next'}})
            response = await mcp_tools.get_transactions(client, WALLET, cursor=token, limit=1)
            assert response.data is not None
            sent = client.fetch_page.calls[0]['args'][1]
            assert sent['__fresh_key'] == 'next'

    async def test_undeclared_key_from_new_scanner_still_rejected(self) -> None:
        """Registration alone buys nothing: keys the new scanner does not
        declare for the method stay foreign (advice unchanged)."""

        class QuietScanner(Scanner):
            name = 'quietscan'
            version = 'v1'
            supported_networks = {'quietnet'}
            SPECS = {
                Method.ACCOUNT_TRANSACTIONS: EndpointSpec(
                    http_method='GET', path='/api', param_map={'address': 'address'}
                )
            }

        with self._registered(QuietScanner):
            client = StubClient()
            client.support(Method.ACCOUNT_TRANSACTIONS)
            token = encode_cursor({'tool': 'get_transactions', 'cursor': {'__quiet_key': 1}})
            with pytest.raises(InvalidCursorError, match='start over'):
                await mcp_tools.get_transactions(client, WALLET, cursor=token, limit=1)
            assert client.fetch_page.calls == []


# ============================================================================
# FastMCP registration (requires the mcp extra: uv run --extra mcp pytest)
# ============================================================================


class TestFastMcpRegistration:
    def test_server_registers_all_tools(self) -> None:
        pytest.importorskip('mcp')
        from aiochainscan.mcp.server import TOOL_NAMES, create_mcp_server

        server = create_mcp_server(pool=_stub_pool())
        import asyncio

        listed = asyncio.run(server.list_tools())
        names = {tool.name for tool in listed}
        assert set(TOOL_NAMES) <= names
        assert 'read_contract' in names
        assert 'get_address_overview' in names
        assert 'list_chains' in names

    def test_call_tool_returns_envelope_content(self) -> None:
        pytest.importorskip('mcp')
        from mcp.types import CallToolResult, TextContent

        from aiochainscan.mcp.server import create_mcp_server

        server = create_mcp_server(pool=_stub_pool())
        import asyncio

        result = asyncio.run(
            server.call_tool('get_wallet_balance', {'address': WALLET, 'chain': 'ethereum'})
        )
        if isinstance(result, CallToolResult):
            assert any(
                isinstance(block, TextContent) and '1.5' in block.text for block in result.content
            )
            assert result.structuredContent is not None
            assert result.structuredContent['data']['balance'] == '1.5'
        else:  # pragma: no cover - FastMCP without CallToolResult passthrough
            pytest.fail('expected CallToolResult passthrough')


def _stub_pool() -> Any:
    def factory(scanner: str, network: str) -> StubClient:
        return StubClient()

    return mcp_tools.ClientPool(factory=factory)  # type: ignore[arg-type]


def test_lightweight_mcp_imports_need_no_extra() -> None:
    """``mcp.cursors`` / ``mcp.envelope`` must import with the ``mcp`` extra absent.

    External consumers (the ``onchain-research`` router) import the cursor codec
    alone. Run in a subprocess with the ``mcp`` package blocked, so the result does
    not depend on whether this environment happens to have the extra installed.
    """
    import subprocess
    import sys

    program = """
import sys
class _Block:
    def find_module(self, name, path=None):
        return self.find_spec(name, path)
    def find_spec(self, name, path=None, target=None):
        if name == 'mcp' or name.startswith('mcp.'):
            raise ImportError('blocked: aiochainscan.mcp.cursors must not need the mcp extra')
        return None
sys.meta_path.insert(0, _Block())
import aiochainscan.mcp.cursors as c
import aiochainscan.mcp.envelope as e
assert c.decode_cursor(c.encode_cursor({'page': 2}))['page'] == 2
assert e.ToolResponse is not None
assert 'mcp' not in sys.modules
"""
    proc = subprocess.run([sys.executable, '-c', program], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
