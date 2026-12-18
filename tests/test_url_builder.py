"""Focused URL-builder contract tests."""

import pytest

from aiochainscan.chain_registry import URL_BUILDER_CHAIN_IDS
from aiochainscan.core.url_builder import UrlBuilder


def test_etherscan_v2_api_key_is_query_auth_only() -> None:
    builder = UrlBuilder('secret-key', 'eth', 'main')

    params, headers = builder.filter_and_sign({'module': 'account'}, {})

    assert params['apikey'] == 'secret-key'
    assert params['chainid'] == '1'
    assert 'X-API-Key' not in headers


# Independent compatibility snapshot: local network names are not global aliases.
_EXPECTED_CHAIN_IDS = {
    ('eth', 'main'): '1',
    ('eth', 'goerli'): '5',
    ('eth', 'sepolia'): '11155111',
    ('eth', 'holesky'): '17000',
    ('eth', 'test'): '5',
    ('eth', 'ropsten'): '3',
    ('eth', 'rinkeby'): '4',
    ('eth', 'kovan'): '42',
    ('optimism', 'main'): '10',
    ('optimism', 'goerli'): '420',
    ('optimism', 'test'): '420',
    ('bsc', 'main'): '56',
    ('bsc', 'test'): '97',
    ('bsc', 'testnet'): '97',
    ('polygon', 'main'): '137',
    ('polygon', 'mumbai'): '80001',
    ('polygon', 'test'): '80001',
    ('polygon', 'testnet'): '80001',
    ('arbitrum', 'main'): '42161',
    ('arbitrum', 'nova'): '42170',
    ('arbitrum', 'goerli'): '421613',
    ('arbitrum', 'test'): '421613',
    ('base', 'main'): '8453',
    ('base', 'goerli'): '84531',
    ('base', 'sepolia'): '84532',
    ('linea', 'main'): '59144',
    ('linea', 'test'): '59140',
    ('gnosis', 'main'): '100',
    ('gnosis', 'chiado'): '10200',
    ('fantom', 'main'): '250',
    ('fantom', 'test'): '4002',
    ('fantom', 'testnet'): '4002',
    ('mode', 'main'): '34443',
    ('blast', 'main'): '81457',
    ('blast', 'sepolia'): '168587773',
}


def test_url_builder_chain_ids() -> None:
    assert URL_BUILDER_CHAIN_IDS == _EXPECTED_CHAIN_IDS
    for (kind, network), expected in _EXPECTED_CHAIN_IDS.items():
        params, _ = UrlBuilder('', kind, network).filter_and_sign({}, {})
        assert params['chainid'] == expected, (kind, network)


def test_chain_id_is_only_a_default() -> None:
    builder = UrlBuilder('', ' BSC ', ' TESTNET ')
    params, _ = builder.filter_and_sign({'chainid': '123'}, {})
    assert params['chainid'] == '123'
    params, _ = UrlBuilder('', 'base', 'test').filter_and_sign({}, {})
    assert 'chainid' not in params
    with pytest.raises(ValueError, match='Incorrect api_kind'):
        UrlBuilder('', 'unknown', 'main')
