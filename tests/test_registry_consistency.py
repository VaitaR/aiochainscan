"""Registry consistency sweep — the mechanical cross-product guard.

Every bug this suite pins was found by hand in the 2026-09-05 audit round 2,
and each one is a case of two registry views disagreeing:

- **H2**: ``etherscan`` declared 13 network aliases, but the six short ones
  ('eth', 'bnb', 'binance', 'matic', 'arb', 'op') resolved in the registry and
  then died in ``Scanner.__init__`` — ``url_network`` was canonicalized while
  ``scanner_network`` carried the raw spelling the scanner's
  ``supported_networks`` rejects.
- **M4**: two of 32 ``moralis_hex`` values did not round-trip to their chain
  id (arbitrum-sepolia carried a corrupted copy of sepolia's hex; mode was off
  by one).
- **M6**: ``blockscout_v2`` reported currency 'ETH' for every non-Ethereum
  network because its record pinned the ``blockscout_eth`` kind, while v1
  derived the kind per network.
- **M7**: four ``STANDARD_CHAINS`` entries advertised ``blockscout_instance``
  hosts no scanner could construct against (goerli, fantom, blast, mode).

M4 and M7 have since been single-sourced: ``moralis_hex`` is ``hex(chain_id)``
and a chain's ``blockscout_instance`` is its row in the instance-host table,
both derived at registry build — the disagreements they guarded are
unrepresentable, so their cross-view guards became the derivation pins in
``TestMoralisHexIsDerived`` / ``TestBlockscoutInstanceDerivation``. The sweep
below keeps the facts that remain genuinely independent (scanner dialects,
class supported sets, currencies, config rows, the UrlBuilder chain-id
cross-check).

The sweep derives each scanner's declared surface from the registry tables
themselves (scanner records, class ``supported_networks``,
``BLOCKSCOUT_SCANNER_NETWORKS``, ``config_ids_by_network``, instance hosts,
``URL_BUILDER_CHAIN_IDS``, ``STANDARD_CHAINS`` names and aliases) and asserts
the views agree — construction included, since resolution alone does not reach
``Scanner.__init__``, which is where H2 fired.

Everything here is offline: constructions pass dummy API keys explicitly (so
no credential lookup varies with the machine), and no request is ever sent —
``ChainscanClient`` construction wires its collaborators lazily.
"""

from collections.abc import Iterator
from typing import Any

import pytest

from aiochainscan import ChainscanClient
from aiochainscan.chain_registry import (
    BLOCKSCOUT_INSTANCE_HOSTS,
    BLOCKSCOUT_SCANNER_NETWORKS,
    DEFAULT_SCANNER_VERSIONS,
    SCANNER_CONFIG_DEFINITIONS,
    SCANNER_RECORDS,
    STANDARD_CHAINS,
    URL_BUILDER_CHAIN_IDS,
    resolve_chain_id,
    resolve_scanner_target,
)
from aiochainscan.config import ConfigurationManager
from aiochainscan.core.url_builder import UrlBuilder
from aiochainscan.registry import data, resolve
from aiochainscan.scanners import get_scanner_class

KEY_ENV_VARS = (
    'ETHERSCAN_KEY',
    'ETH_KEY',
    'ETH_API_KEY',
    'SCANNER_ETH_KEY',
    'API_KEY_ETH',
    'NODEREAL_KEY',
    'NODEREAL_API_KEY',
)

#: Key-requiring scanners get an explicit dummy key so construction never
#: depends on the machine's credential state.
DUMMY_KEYS: dict[str, str] = {
    'etherscan': 'k' * 34,
    'nodereal': 'nr' * 25,
}


@pytest.fixture(autouse=True)
def _offline_hermetic_env(monkeypatch: pytest.MonkeyPatch, tmp_path: object) -> Iterator[None]:
    """No machine credentials, no home config, fresh config-manager singleton."""
    ConfigurationManager.reset_instance()
    monkeypatch.chdir(tmp_path)  # type: ignore[arg-type]
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    for var in KEY_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    yield
    ConfigurationManager.reset_instance()


def _scanner_class(scanner: str) -> type:
    """The scanner class a registry-declared name resolves to."""
    record = SCANNER_RECORDS[scanner]
    version = DEFAULT_SCANNER_VERSIONS.get(scanner, 'v1')
    name = scanner if scanner == record.kind else record.kind
    return get_scanner_class(name, version)


def _chain_spellings(chain_id: int) -> set[str]:
    """Every registry spelling of one chain: its canonical name plus aliases."""
    info = STANDARD_CHAINS[chain_id]
    return {str(info['name']), *map(str, info['aliases'])}


def _declared_spellings(scanner: str) -> set[str]:
    """Network spellings the scanner declares anywhere in the registry.

    Union of: the scanner record's alias keys AND values, the record's config
    networks, the BlockScout host tables (blockscout family only), the shared
    BlockScout scanner networks, and the scanner class's own
    ``supported_networks``. (The UrlBuilder chain-id table is a separate
    dimension: its names are per-kind UrlBuilder dialect, not scanner-declared
    networks — it is cross-checked in ``TestUrlBuilderChainIdCrossCheck``.)
    """
    record = SCANNER_RECORDS[scanner]
    declared: set[str] = set(record.network_aliases) | set(record.network_aliases.values())
    declared |= set(record.supported_networks or ())
    declared |= set(record.config_ids_by_network)
    declared |= set(record.instance_hosts)
    if record.kind == 'blockscout':
        declared |= set(BLOCKSCOUT_SCANNER_NETWORKS)
    declared |= {str(net) for net in _scanner_class(scanner).supported_networks}
    return declared


def _declared_chains(scanner: str) -> dict[int, set[str]]:
    """chain id → resolvable declared spellings, for one scanner.

    Every spelling that reaches construction must be a registry chain; the one
    intentional non-chain alias in the tables ('zksync', declared dropped) is
    tolerated here and must never surface in a scanner's class set.
    """
    chains: dict[int, set[str]] = {}
    for spelling in _declared_spellings(scanner):
        try:
            chain_id = resolve_chain_id(spelling)
        except ValueError:
            assert spelling == 'zksync', (
                f'{scanner}: declared network {spelling!r} is neither a registry '
                f'chain nor a declared-dropped BlockScout alias'
            )
            continue
        chains.setdefault(chain_id, set()).add(spelling)
    return chains


def _construct(scanner: str, network: str | int) -> ChainscanClient:
    """Build a client offline: dummy key, no request, registry resolution only."""
    kwargs: dict[str, Any] = {}
    key = DUMMY_KEYS.get(scanner)
    if key is not None:
        kwargs['api_key'] = key
    return ChainscanClient.from_config(scanner, network, **kwargs)


def _resolve_target(scanner: str, network: str | int) -> Any:
    kwargs: dict[str, Any] = {}
    key = DUMMY_KEYS.get(scanner)
    if key is not None:
        kwargs['api_key'] = key
    return resolve_scanner_target(scanner, network, **kwargs)


def _is_resolvable(network: str) -> bool:
    try:
        resolve_chain_id(network)
    except ValueError:
        return False
    return True


def _url_builder_expected_chain_id(kind: str, network: str) -> int | None:
    """The registry chain id a UrlBuilder (kind, network) row must carry, or
    ``None`` where the row's name is purely per-kind dialect.

    Two row families have a global reading: ``('K', 'main')`` is the mainnet
    of the chain K is named after, and the ``('eth', …)`` rows name ethereum's
    own networks ('main'/'goerli'/'sepolia'/'holesky'). Everything else —
    'goerli' under 'base', 'nova', 'mumbai', 'chiado', V1-era 'test' — is
    dialect with no global chain spelling.
    """
    if network == 'main' and _is_resolvable(kind):
        return resolve_chain_id(kind)
    if kind == 'eth' and _is_resolvable(network):
        return resolve_chain_id(network)
    return None


class TestDeclaredSpellingsResolve:
    """Every network any registry view declares for a scanner must be a chain
    the registry can resolve. A declared-but-unresolvable name is the round-1
    'zksync' bug shape: resolvable in one table, dead in the next."""

    def test_declared_chains_are_non_empty_per_scanner(self) -> None:
        for scanner in SCANNER_RECORDS:
            chains = _declared_chains(scanner)
            assert chains, f'{scanner} declares no resolvable network anywhere'

    def test_class_supported_networks_all_resolve(self) -> None:
        for scanner in SCANNER_RECORDS:
            for network in _scanner_class(scanner).supported_networks:
                assert _is_resolvable(
                    str(network)
                ), f'{scanner}: supported network {network!r} does not resolve'

    def test_all_scanners_are_swept(self) -> None:
        # Public-surface pin: a newly registered scanner must join the sweep
        # (and its declared surface with it), not slip past the guard.
        assert set(SCANNER_RECORDS) == {
            'etherscan',
            'blockscout',
            'blockscout_v2',
            'nodereal',
            'routescan',
        }


class TestConstructionSweep:
    """THE H2 guard: every scanner x every spelling of every chain it declares
    must construct — string AND int form. Resolution alone cannot catch this
    class of bug (H2 resolved fine and died in ``Scanner.__init__``)."""

    @pytest.mark.parametrize('scanner', sorted(SCANNER_RECORDS))
    async def test_every_declared_spelling_constructs(self, scanner: str) -> None:
        for chain_id, spellings in sorted(_declared_chains(scanner).items()):
            for spelling in sorted(spellings):
                client = _construct(scanner, spelling)
                try:
                    assert (
                        client.chain_id == chain_id
                    ), f'{scanner}/{spelling}: chain_id {client.chain_id} != {chain_id}'
                    # The scanner accepted its dialect name — the check H2 failed.
                    assert client._scanner.network in client._scanner.supported_networks
                finally:
                    await client.close()

    @pytest.mark.parametrize('scanner', sorted(SCANNER_RECORDS))
    async def test_every_declared_chain_constructs_in_int_form(self, scanner: str) -> None:
        for chain_id in sorted(_declared_chains(scanner)):
            client = _construct(scanner, chain_id)
            try:
                assert client.chain_id == chain_id
            finally:
                await client.close()

    async def test_sweep_exercises_the_h2_repro_set(self) -> None:
        # Guard the guard: the aliases that failed before the fix must stay in
        # the swept surface, not silently shrink out of the tables.
        etherscan_chains = _declared_chains('etherscan')
        for alias in ('eth', 'bnb', 'binance', 'matic', 'arb', 'op'):
            chain_id = resolve_chain_id(alias)
            assert alias in etherscan_chains[chain_id], f'{alias} left the etherscan surface'


class TestSpellingIndependence:
    """One chain resolves to ONE construction target per scanner however it is
    spelled — the canonicalization contract that makes the construction sweep
    sound. (The client-facing ``network`` property deliberately keeps the
    caller's spelling; everything the scanner stack consumes must not.)"""

    @pytest.mark.parametrize('scanner', sorted(SCANNER_RECORDS))
    def test_resolver_fields_are_spelling_invariant(self, scanner: str) -> None:
        for chain_id, spellings in sorted(_declared_chains(scanner).items()):
            targets = [_resolve_target(scanner, spelling) for spelling in sorted(spellings)]
            for field in ('api_kind', 'url_network', 'scanner_network', 'chain_id'):
                values = {getattr(target, field) for target in targets}
                assert len(values) == 1, (
                    f'{scanner}: chain {chain_id} resolves field {field!r} to {values} '
                    f'depending on spelling'
                )


class TestMoralisHexIsDerived:
    """M4's round-trip guard policed hand-written hex; ``moralis_hex`` is now
    ``hex(chain_id)``, derived at registry build exactly like
    :func:`register_etherscan_chain` writes it, so a corrupted copy is
    unrepresentable. One pin keeps the derivation contract visible."""

    def test_every_entry_carries_hex_of_its_chain_id(self) -> None:
        for chain_id, info in STANDARD_CHAINS.items():
            assert info['moralis_hex'] == hex(chain_id), f'chain {chain_id} ({info["name"]})'


class TestBlockscoutInstanceDerivation:
    """M7 policed two hand-written copies of the same host; a chain entry's
    ``blockscout_instance`` is now derived from the instance-host table at
    registry build, so cross-table drift is unrepresentable (and the old
    advertised-vs-registry-host guard would be tautological). These pins keep
    the derivation contract and the one deliberate skip visible."""

    def test_advertised_instance_is_the_host_table_row(self) -> None:
        from aiochainscan.registry.data import _INSTANCE_HOST_UNADVERTISED_CHAINS

        for chain_id, info in sorted(STANDARD_CHAINS.items()):
            expected = None
            host = BLOCKSCOUT_INSTANCE_HOSTS.get(info['name'])
            if host is not None and info['name'] not in _INSTANCE_HOST_UNADVERTISED_CHAINS:
                expected = host
            assert info.get('blockscout_instance') == expected, (
                f'chain {chain_id} ({info["name"]}): advertisement does not match '
                f'the instance-host derivation'
            )

    def test_get_blockscout_instance_is_honest_for_unadvertised_chains(self) -> None:
        from aiochainscan.chain_registry import get_blockscout_instance

        for chain_id, info in STANDARD_CHAINS.items():
            if 'blockscout_instance' in info:
                assert get_blockscout_instance(chain_id) == info['blockscout_instance']
                continue
            with pytest.raises(ValueError, match='BlockScout not available'):
                get_blockscout_instance(chain_id)


class TestConfigDefinitionsAreRegistryRows:
    """C18 guard: one scanner id is one row. The registry's config
    definitions and the configuration manager's builtins must declare the
    same id set and the same facts — a half-present id used to yield either a
    chain with no config entry or a KeyError at construction."""

    def test_id_sets_are_equal(self) -> None:
        manager = ConfigurationManager()
        builtins = manager._get_builtin_scanner_definitions()
        assert set(builtins) == set(SCANNER_CONFIG_DEFINITIONS)

    def test_every_scanner_record_resolves_to_a_config_row(self) -> None:
        """A public scanner name whose credential lookup needs a config id
        must find one — the failure mode C18 removed was a registry row with
        no config entry, which raised a KeyError only at construction."""
        missing: list[str] = []
        for name, record in SCANNER_RECORDS.items():
            candidates = set(record.config_ids_by_network.values())
            if record.config_id is not None:
                candidates.add(record.config_id)
            missing.extend(
                f'{name} -> {cid}' for cid in candidates if cid not in SCANNER_CONFIG_DEFINITIONS
            )
        assert not missing, missing

    def test_every_config_row_declares_networks_and_currency(self) -> None:
        for scanner_id, row in SCANNER_CONFIG_DEFINITIONS.items():
            assert row.supported_networks, scanner_id
            assert row.currency, scanner_id
            assert row.base_domain and row.name, scanner_id


class TestBlockscoutCurrencyParity:
    """M6 guard: for every chain both BlockScout legs serve, the v2 currency
    must equal the v1 currency (v1 derives its UrlBuilder kind per network;
    v2 used to pin the Ethereum kind and answer 'ETH' everywhere). Requests
    are unaffected — v2 builds URLs from its own base table — so the
    profile's currency is the only observable."""

    async def test_v2_currency_equals_v1_currency_per_chain(self) -> None:
        v2_chains = _declared_chains('blockscout_v2')
        checked = 0
        for chain_id in sorted(_declared_chains('blockscout')):
            if chain_id not in v2_chains:
                continue
            client_v1 = _construct('blockscout', chain_id)
            client_v2 = _construct('blockscout_v2', chain_id)
            try:
                assert client_v1.currency == client_v2.currency, (
                    f'chain {chain_id}: v1 currency {client_v1.currency!r} != '
                    f'v2 currency {client_v2.currency!r}'
                )
                checked += 1
            finally:
                await client_v1.close()
                await client_v2.close()
        # Guard the guard: the sweep must cover every chain both legs serve,
        # so shrinking the host table cannot silently empty it.
        assert checked == len(set(_declared_chains('blockscout')) & set(v2_chains))
        assert checked >= 5

    async def test_formerly_wrong_currencies_pin_their_symbols(self) -> None:
        # ('bsc', 'BNB') belonged here until BSC left the BlockScout surface
        # entirely (no instance host) — see the host table's note.
        for network, symbol in (('polygon', 'MATIC'), ('gnosis', 'xDAI')):
            client_v1 = _construct('blockscout', network)
            client_v2 = _construct('blockscout_v2', network)
            try:
                assert (
                    client_v2.currency == symbol
                ), f'{network}: v2 currency {client_v2.currency!r} != {symbol!r}'
                assert client_v1.currency == client_v2.currency
            finally:
                await client_v1.close()
                await client_v2.close()


class TestUrlBuilderChainIdCrossCheck:
    """The UrlBuilder chain-id table must agree with the chain registry where
    both speak unambiguously. UrlBuilder network names are per-kind dialect:
    'main' means *that kind's* mainnet and 'goerli' under the 'base' kind is
    base-goerli, not ethereum's — so only two row families have a global
    chain-spelling reading and only those are cross-checked here."""

    def test_signing_follows_canonical_id(self, monkeypatch: pytest.MonkeyPatch) -> None:
        chains = STANDARD_CHAINS.copy()
        chains[999991] = chains.pop(84531)
        monkeypatch.setattr(data, 'STANDARD_CHAINS', chains)
        rebuilt = data._build_url_builder_chain_ids(data._URL_BUILDER_NETWORKS)
        monkeypatch.setattr(resolve, 'URL_BUILDER_CHAIN_IDS', rebuilt)
        params, _ = UrlBuilder('', 'base', 'goerli').filter_and_sign({}, {})
        assert params['chainid'] == '999991'

    def test_conflicting_dialect_is_rejected(self) -> None:
        with pytest.raises(ValueError, match='base.*goerli'):
            data._build_url_builder_chain_ids(
                (('base', 'goerli', 'base-goerli'), ('base', 'goerli', 'goerli'))
            )

    @pytest.mark.parametrize('network', ['', ' Goerli '])
    def test_invalid_network_is_rejected(self, network: str) -> None:
        with pytest.raises(ValueError, match='Invalid UrlBuilder network'):
            data._build_url_builder_chain_ids((('base', network, 'base-goerli'),))

    def test_standard_id_cannot_be_repeated_as_url_only(self) -> None:
        with pytest.raises(ValueError, match='Invalid URL-only chain ID'):
            data._build_url_builder_chain_ids((('base', 'goerli', 84531),))

    def test_unknown_chain_is_rejected(self) -> None:
        with pytest.raises(ValueError, match='missing-chain'):
            data._build_url_builder_chain_ids((('base', 'goerli', 'missing-chain'),))

    @pytest.mark.parametrize(
        ('kind', 'network'),
        sorted(
            (kind, net)
            for (kind, net) in URL_BUILDER_CHAIN_IDS
            if _url_builder_expected_chain_id(kind, net) is not None
        ),
    )
    def test_chain_id_matches_registry(self, kind: str, network: str) -> None:
        expected = _url_builder_expected_chain_id(kind, network)
        assert expected is not None  # for the type checker
        assert int(URL_BUILDER_CHAIN_IDS[(kind, network)]) == expected

    def test_cross_check_is_not_vacuous(self) -> None:
        # Guard the guard: the two unambiguous row families must exist.
        mains = [kind for (kind, net) in URL_BUILDER_CHAIN_IDS if net == 'main']
        eth_rows = [net for (kind, net) in URL_BUILDER_CHAIN_IDS if kind == 'eth']
        assert len(mains) >= 10
        assert {'main', 'goerli', 'sepolia', 'holesky'} <= set(eth_rows)

    async def test_etherscan_serves_its_url_builder_chains(self) -> None:
        etherscan_rows = {net for (kind, net) in URL_BUILDER_CHAIN_IDS if kind == 'eth'}
        # goerli and holesky keep their UrlBuilder rows (chain ids stay
        # resolvable) but the v2 endpoint no longer routes them — measured
        # 2026-09-11 and corroborated by their absence from `GET /v2/chainlist`.
        retired = {'goerli', 'holesky'}
        assert retired <= etherscan_rows
        for network in sorted(etherscan_rows - retired):
            if not _is_resolvable(network):
                continue  # config-dialect name of the v1 family, not a chain
            client = _construct('etherscan', network)
            try:
                assert client.chain_id == resolve_chain_id(network)
            finally:
                await client.close()
