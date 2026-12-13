"""Unit tests for :mod:`pds4indextools.schema_types` (Phase 6).

Covers the schema download cache (:class:`~pds4indextools.schema_types.SchemaCache`)
and the per-run XSD type resolver
(:class:`~pds4indextools.schema_types.SchemaTypeResolver`), exercising
spec section 11 (R-SCH-010..R-SCH-070), R-FS-005, R-AUTO-001, and the
22-query resolution chain of Appendix G.

Real network is OFF in every test here: HTTP GETs are mocked with the
``responses`` library and non-network resolution reads from a per-test
cache seeded with the hand-curated XSD snippets in
``tests/data/xsd_cache_seed/`` (Appendix A.11). A handful of rows inspect
``SchemaCache._session`` directly; that is the sanctioned exception to
the public-names boundary noted in plan section 6.2 (the internally
constructed session has no public accessor).
"""

import hashlib
import os
from pathlib import Path
from unittest import mock

import pytest
import requests
import responses
from lxml import etree

from pds4indextools.errors import (
    SchemaCacheError,
    SchemaNetworkError,
    SchemaResolutionError,
    SchemaVersionError,
)
from pds4indextools.schema_types import (
    AUTO_COLUMN_DESCRIPTIONS,
    AUTO_COLUMN_TYPES,
    SchemaCache,
    SchemaTypeResolver,
)

NS_PDS = 'http://pds.nasa.gov/pds4/pds/v1'
NS_GEOM = 'http://pds.nasa.gov/pds4/geom/v1'
NS_XSI = 'http://www.w3.org/2001/XMLSchema-instance'

PDS_URL = 'https://pds.nasa.gov/pds4/pds/v1/PDS4_PDS_1L00.xsd'
PDS_URL_ALT = 'https://pds.nasa.gov/pds4/pds/v1/PDS4_PDS_1K00.xsd'
GEOM_URL = 'https://pds.nasa.gov/pds4/geom/v1/PDS4_GEOM_1L00_2000.xsd'

SEED_DIR = Path(__file__).resolve().parents[1] / 'data' / 'xsd_cache_seed'


def _seed_bytes(name: str) -> bytes:
    """Return the raw bytes of a seed XSD under ``tests/data/xsd_cache_seed/``."""
    return (SEED_DIR / name).read_bytes()


def _seed_cache(cache_dir: Path, url: str, seed_name: str) -> Path:
    """Write ``seed_name`` into ``cache_dir`` at the sha256 cache-hit key for ``url``."""
    digest = hashlib.sha256(url.encode('utf-8')).hexdigest()
    path = cache_dir / f'{digest}.xsd'
    path.write_bytes(_seed_bytes(seed_name))
    return path


def _label_root(schema_location: str | None) -> etree._Element:
    """Build a minimal label root element carrying ``xsi:schemaLocation``.

    Parameters:
        schema_location: The value for the ``xsi:schemaLocation`` attribute,
            or ``None`` to omit the attribute entirely.

    Returns:
        The parsed root :class:`lxml.etree._Element`.
    """
    attr = '' if schema_location is None else f' xsi:schemaLocation="{schema_location}"'
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<Product_Observational xmlns="{NS_PDS}" xmlns:xsi="{NS_XSI}"{attr}>'
        '<Identification_Area/>'
        '</Product_Observational>'
    )
    return etree.fromstring(xml.encode('utf-8'))


class _StubAdapter(requests.adapters.BaseAdapter):
    """Minimal requests adapter returning a fixed body for any URL scheme.

    Used to prove R-FS-005: a scheme with no builtin adapter (e.g.
    ``ftp://``) works iff the caller registered an adapter on the session.
    """

    def __init__(self, body: bytes) -> None:
        super().__init__()
        self._body = body

    def send(
        self, request: requests.PreparedRequest, *args: object, **kwargs: object
    ) -> requests.Response:
        response = requests.Response()
        response.status_code = 200
        response._content = self._body
        response.url = request.url or ''
        return response

    def close(self) -> None:
        return None


# --------------------------------------------------------------------------
# SchemaCache — download, cache, and session defaults
# --------------------------------------------------------------------------


@responses.activate
def test_schemacache_cache_miss_downloads_and_caches(isolated_xsd_cache: Path) -> None:
    """T-SCH-001, T-SCH-002, R-SCH-010, R-SCH-020: miss downloads; hit is offline."""
    responses.add(responses.GET, PDS_URL, body=_seed_bytes('pds_v1_basic.xsd'), status=200)
    cache = SchemaCache(isolated_xsd_cache)

    first = cache.fetch(PDS_URL)
    assert first == _seed_bytes('pds_v1_basic.xsd')

    digest = hashlib.sha256(PDS_URL.encode('utf-8')).hexdigest()
    assert (isolated_xsd_cache / f'{digest}.xsd').is_file()

    second = cache.fetch(PDS_URL)
    assert second == first
    assert len(responses.calls) == 1


def test_schemacache_uses_platformdirs_when_dir_none(
    guard_user_platform_cache: Path,
) -> None:
    """R-SCH-020: a ``None`` cache dir resolves through ``platformdirs``."""
    cache = SchemaCache()
    assert cache.cache_dir == guard_user_platform_cache / 'pds4indextools'


@responses.activate
def test_schemacache_network_failure_raises_schemanetworkerror(
    isolated_xsd_cache: Path,
) -> None:
    """T-SCH-040, R-SCH-060: HTTP 500 raises a non-fail-slow network error."""
    responses.add(responses.GET, PDS_URL, status=500)
    cache = SchemaCache(isolated_xsd_cache)

    with pytest.raises(SchemaNetworkError) as exc_info:
        cache.fetch(PDS_URL)
    assert 'PDS4_PDS_1L00.xsd' in str(exc_info.value)
    assert type(exc_info.value).FAIL_SLOW_ELIGIBLE is False


@responses.activate
def test_schemacache_connection_refused_raises_schemanetworkerror(
    isolated_xsd_cache: Path,
) -> None:
    """R-SCH-060: a transport-level connection error surfaces as a network error."""
    responses.add(responses.GET, PDS_URL, body=requests.exceptions.ConnectionError('refused'))
    cache = SchemaCache(isolated_xsd_cache)

    with pytest.raises(SchemaNetworkError) as exc_info:
        cache.fetch(PDS_URL)
    assert 'PDS4_PDS_1L00.xsd' in str(exc_info.value)


def test_schemacache_fetch_uses_30s_timeout(isolated_xsd_cache: Path) -> None:
    """R-SCH-010: the download passes the 30-second timeout to the session."""
    response = mock.Mock()
    response.content = _seed_bytes('pds_v1_basic.xsd')
    response.raise_for_status = mock.Mock()
    mock_session = mock.Mock()
    mock_session.get.return_value = response

    cache = SchemaCache(isolated_xsd_cache, session=mock_session)
    cache.fetch(PDS_URL)

    mock_session.get.assert_called_once_with(PDS_URL, timeout=30.0)


def test_schemacache_corrupt_cache_raises_schemacacheerror(
    isolated_xsd_cache: Path,
) -> None:
    """T-SCH-050, R-SCH-070: an unparseable cache file raises a cache error."""
    digest = hashlib.sha256(PDS_URL.encode('utf-8')).hexdigest()
    (isolated_xsd_cache / f'{digest}.xsd').write_bytes(b'<not-well-formed')
    cache = SchemaCache(isolated_xsd_cache)

    with pytest.raises(SchemaCacheError) as exc_info:
        cache.parse_xsd(PDS_URL)
    assert 'PDS4_PDS_1L00.xsd' in str(exc_info.value)


def test_schemacache_file_url_uses_filemount(isolated_xsd_cache: Path, tmp_path: Path) -> None:
    """R-FS-005: ``file://`` URLs are read via the requests-file adapter, no HTTP."""
    xsd_file = tmp_path / 'local.xsd'
    xsd_file.write_bytes(_seed_bytes('pds_v1_basic.xsd'))
    cache = SchemaCache(isolated_xsd_cache)

    body = cache.fetch(xsd_file.as_uri())
    assert body == _seed_bytes('pds_v1_basic.xsd')


@responses.activate
def test_schemacache_url_to_path_uses_sha256(isolated_xsd_cache: Path) -> None:
    """R-SCH-020: the cache filename is ``sha256(url).hexdigest() + '.xsd'``."""
    responses.add(responses.GET, PDS_URL, body=_seed_bytes('pds_v1_basic.xsd'))
    cache = SchemaCache(isolated_xsd_cache)
    cache.fetch(PDS_URL)

    expected = hashlib.sha256(PDS_URL.encode('utf-8')).hexdigest() + '.xsd'
    assert (isolated_xsd_cache / expected).is_file()


def test_schemacache_url_with_userinfo_refuses_to_cache(
    isolated_xsd_cache: Path,
) -> None:
    """codebase-analysis section 7: a URL carrying userinfo is refused."""
    cache = SchemaCache(isolated_xsd_cache)

    with pytest.raises(SchemaCacheError) as exc_info:
        cache.fetch('https://user:pw@example.com/schema.xsd')
    assert 'userinfo' in str(exc_info.value)


@responses.activate
def test_schemacache_atomic_write_no_partial_file_on_kill(
    isolated_xsd_cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """critique skill section 6: an interrupted write leaves no final or temp file."""
    responses.add(responses.GET, PDS_URL, body=_seed_bytes('pds_v1_basic.xsd'))
    cache = SchemaCache(isolated_xsd_cache)
    digest = hashlib.sha256(PDS_URL.encode('utf-8')).hexdigest()
    final = isolated_xsd_cache / f'{digest}.xsd'

    def boom(src: object, dst: object) -> None:
        raise OSError('interrupted before rename completes')

    monkeypatch.setattr(os, 'replace', boom)
    with pytest.raises(SchemaCacheError, match='interrupted'):
        cache.fetch(PDS_URL)
    assert not final.exists()
    assert list(isolated_xsd_cache.glob('*.tmp.*')) == []

    monkeypatch.undo()
    body = cache.fetch(PDS_URL)
    assert body == _seed_bytes('pds_v1_basic.xsd')
    assert final.is_file()
    assert list(isolated_xsd_cache.glob('*.tmp.*')) == []


@responses.activate
def test_schemacache_dir_is_a_file_raises_schemacacheerror(tmp_path: Path) -> None:
    """A cache directory that cannot be created raises SchemaCacheError, not OSError."""
    responses.add(responses.GET, PDS_URL, body=_seed_bytes('pds_v1_basic.xsd'))
    not_a_dir = tmp_path / 'cache_file'
    not_a_dir.write_text('', encoding='utf-8')
    cache = SchemaCache(not_a_dir)
    with pytest.raises(SchemaCacheError, match='cannot write to XSD cache directory'):
        cache.fetch(PDS_URL)


def test_schemacache_session_user_agent_set(isolated_xsd_cache: Path) -> None:
    """codebase-analysis section 7: the default session sends a package User-Agent."""
    cache = SchemaCache(isolated_xsd_cache)
    assert 'rms-pds4indextools/' in cache._session.headers['User-Agent']


def test_schemacache_session_ssl_verify_on(isolated_xsd_cache: Path) -> None:
    """codebase-analysis section 7: SSL verification is on by default."""
    cache = SchemaCache(isolated_xsd_cache)
    assert cache._session.verify is True


def test_schemacache_session_max_redirects(isolated_xsd_cache: Path) -> None:
    """codebase-analysis section 7: the default session caps redirects at 5."""
    cache = SchemaCache(isolated_xsd_cache)
    assert cache._session.max_redirects == 5


@responses.activate
def test_url_to_cache_filename_deterministic(isolated_xsd_cache: Path) -> None:
    """R-IDX-001, R-IDX-002: the cache filename is identical across instances."""
    responses.add(responses.GET, PDS_URL, body=_seed_bytes('pds_v1_basic.xsd'))
    first_cache = SchemaCache(isolated_xsd_cache)
    first_cache.fetch(PDS_URL)

    second_cache = SchemaCache(isolated_xsd_cache)
    body = second_cache.fetch(PDS_URL)
    assert body == _seed_bytes('pds_v1_basic.xsd')
    assert len(responses.calls) == 1


# --------------------------------------------------------------------------
# SchemaTypeResolver — registration, resolution, auto-columns
# --------------------------------------------------------------------------


def test_typeresolver_basic_resolution_logical_identifier(
    isolated_xsd_cache: Path,
) -> None:
    """T-SCH-010, R-SCH-030: ``logical_identifier`` resolves to ``pds:ASCII_LID``."""
    _seed_cache(isolated_xsd_cache, PDS_URL, 'pds_v1_basic.xsd')
    resolver = SchemaTypeResolver(SchemaCache(isolated_xsd_cache))
    resolver.register_label(Path('label.xml'), _label_root(f'{NS_PDS} {PDS_URL}'))

    assert resolver.resolve('logical_identifier') == 'pds:ASCII_LID'


def test_typeresolver_unit_aware_wo_units_follows_restriction_base(
    isolated_xsd_cache: Path,
) -> None:
    """R-SCH-030: a ``_WO_Units`` wrapper is followed to its restriction base.

    ``Wavelength_Range`` is a named complexType whose ``xs:simpleContent`` wraps an
    ``xs:extension base="pds:Wavelength_Range_WO_Units"``. Appendix G query #1
    (``.//xs:complexType[@name='{tag}']//xs:extension/@base``) matches that wrapper
    first. Because the name ends in ``_WO_Units``, the resolver re-runs the chain on
    it; query #4 then finds the named simpleType's ``xs:restriction
    base="pds:ASCII_Real"``, which is the recorded type.
    """
    _seed_cache(isolated_xsd_cache, PDS_URL, 'pds_v1_units.xsd')
    resolver = SchemaTypeResolver(SchemaCache(isolated_xsd_cache))
    resolver.register_label(Path('label.xml'), _label_root(f'{NS_PDS} {PDS_URL}'))

    assert resolver.resolve('pds:Wavelength_Range') == 'pds:ASCII_Real'


def test_typeresolver_wo_units_cross_namespace_resolves_to_pds_base(
    isolated_xsd_cache: Path, tmp_path: Path
) -> None:
    """R-SCH-030: a discipline ``_WO_Units`` wrapper resolves to its ``pds:`` base.

    Mirrors the real rings schema: ``rings:minimum_projected_sun_diameter`` extends
    ``rings:minimum_projected_sun_diameter_WO_Units``, which restricts
    ``pds:ASCII_Real``. The label's ``data_type`` must be ``ASCII_Real``, not the
    wrapper name.
    """
    ns_rings = 'http://pds.nasa.gov/pds4/rings/v1'
    xsd_path = tmp_path / 'rings_units.xsd'
    xsd_path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"\n'
        f'           xmlns:pds="{NS_PDS}" xmlns:rings="{ns_rings}"\n'
        f'           targetNamespace="{ns_rings}" elementFormDefault="qualified">\n'
        '  <xs:simpleType name="minimum_projected_sun_diameter_WO_Units">\n'
        '    <xs:restriction base="pds:ASCII_Real">\n'
        '      <xs:minInclusive value="-1.7976931348623157e308"/>\n'
        '      <xs:maxInclusive value="1.7976931348623157e308"/>\n'
        '    </xs:restriction>\n'
        '  </xs:simpleType>\n'
        '  <xs:complexType name="minimum_projected_sun_diameter">\n'
        '    <xs:simpleContent>\n'
        '      <xs:extension base="rings:minimum_projected_sun_diameter_WO_Units">\n'
        '        <xs:attribute name="unit" type="pds:Units_of_Length" use="required"/>\n'
        '      </xs:extension>\n'
        '    </xs:simpleContent>\n'
        '  </xs:complexType>\n'
        '</xs:schema>\n',
        encoding='utf-8',
    )
    resolver = SchemaTypeResolver(SchemaCache(isolated_xsd_cache))
    resolver.register_label(Path('label.xml'), _label_root(f'{ns_rings} {xsd_path.as_uri()}'))

    assert resolver.resolve('rings:minimum_projected_sun_diameter') == 'pds:ASCII_Real'


def test_typeresolver_wo_units_unfollowable_wrapper_returned_unchanged(
    isolated_xsd_cache: Path, tmp_path: Path
) -> None:
    """R-SCH-030: a ``_WO_Units`` wrapper with no registered definition is kept."""
    xsd_path = tmp_path / 'dangling_units.xsd'
    xsd_path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"\n'
        f'           xmlns:pds="{NS_PDS}"\n'
        f'           targetNamespace="{NS_PDS}" elementFormDefault="qualified">\n'
        '  <xs:complexType name="dangling">\n'
        '    <xs:simpleContent>\n'
        '      <xs:extension base="pds:dangling_WO_Units"/>\n'
        '    </xs:simpleContent>\n'
        '  </xs:complexType>\n'
        '</xs:schema>\n',
        encoding='utf-8',
    )
    resolver = SchemaTypeResolver(SchemaCache(isolated_xsd_cache))
    resolver.register_label(Path('label.xml'), _label_root(f'{NS_PDS} {xsd_path.as_uri()}'))

    assert resolver.resolve('pds:dangling') == 'pds:dangling_WO_Units'


def _write_xsd(path: Path, target_ns: str, prefix: str, body: str) -> str:
    """Write a minimal XSD for ``target_ns`` and return its ``file://`` URL.

    Parameters:
        path: Where to write the schema.
        target_ns: The schema's ``targetNamespace``.
        prefix: The prefix the schema binds ``target_ns`` to.
        body: The schema's top-level declarations.

    Returns:
        The schema's ``file://`` URL, for an ``xsi:schemaLocation`` entry.
    """
    own = '' if prefix == 'pds' else f' xmlns:{prefix}="{target_ns}"'
    path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"\n'
        f'           xmlns:pds="{NS_PDS}"{own}\n'
        f'           targetNamespace="{target_ns}" elementFormDefault="qualified">\n'
        f'{body}'
        '</xs:schema>\n',
        encoding='utf-8',
    )
    return path.as_uri()


_PDS_REUSE_BODY = (
    '  <xs:simpleType name="ASCII_Text_Preserved">\n'
    '    <xs:restriction base="xs:string"/>\n'
    '  </xs:simpleType>\n'
    '  <xs:simpleType name="ASCII_NonNegative_Integer">\n'
    '    <xs:restriction base="xs:nonNegativeInteger"/>\n'
    '  </xs:simpleType>\n'
    '  <xs:simpleType name="comment">\n'
    '    <xs:restriction base="pds:ASCII_Text_Preserved"/>\n'
    '  </xs:simpleType>\n'
    '  <xs:element name="comment" type="pds:comment"/>\n'
    '  <xs:element name="sequence_number" type="pds:ASCII_NonNegative_Integer"/>\n'
)
NS_RINGS = 'http://pds.nasa.gov/pds4/rings/v1'
NS_IMG = 'http://pds.nasa.gov/pds4/img/v1'


@pytest.mark.parametrize('rings_first', [False, True])
def test_typeresolver_follows_reused_common_type_in_any_order(
    isolated_xsd_cache: Path, tmp_path: Path, rings_first: bool
) -> None:
    """R-SCH-030: an element typed by a reused ``pds:`` type resolves to its base.

    Mirrors the real rings schema, which declares ``<xs:element name="comment"
    type="pds:comment"/>`` without defining ``pds:comment``. The pds schema
    defines ``pds:comment`` as a restriction of ``pds:ASCII_Text_Preserved``.
    The result is the base type whichever schema the label lists first; before
    in-between types were followed, listing rings first gave ``pds:comment``.
    """
    pds_url = _write_xsd(tmp_path / 'pds.xsd', NS_PDS, 'pds', _PDS_REUSE_BODY)
    rings_url = _write_xsd(
        tmp_path / 'rings.xsd',
        NS_RINGS,
        'rings',
        '  <xs:element name="comment" type="pds:comment"/>\n',
    )
    pairs = [f'{NS_PDS} {pds_url}', f'{NS_RINGS} {rings_url}']
    if rings_first:
        pairs.reverse()
    resolver = SchemaTypeResolver(SchemaCache(isolated_xsd_cache))
    resolver.register_label(Path('label.xml'), _label_root(' '.join(pairs)))

    assert resolver.resolve('rings:comment') == 'pds:ASCII_Text_Preserved'


def test_typeresolver_same_local_name_resolves_in_own_namespace(
    isolated_xsd_cache: Path, tmp_path: Path
) -> None:
    """R-SCH-030: same-named elements in two dictionaries keep their own types.

    Mirrors the real schemas: ``pds:sequence_number`` is an
    ``ASCII_NonNegative_Integer`` while ``img:sequence_number`` restricts
    ``pds:ASCII_Short_String_Collapsed``. Searching by local name alone in
    registration order gave the img element the pds type.
    """
    pds_url = _write_xsd(tmp_path / 'pds.xsd', NS_PDS, 'pds', _PDS_REUSE_BODY)
    img_url = _write_xsd(
        tmp_path / 'img.xsd',
        NS_IMG,
        'img',
        '  <xs:simpleType name="sequence_number">\n'
        '    <xs:restriction base="pds:ASCII_Short_String_Collapsed"/>\n'
        '  </xs:simpleType>\n'
        '  <xs:element name="sequence_number" type="img:sequence_number"/>\n',
    )
    resolver = SchemaTypeResolver(SchemaCache(isolated_xsd_cache))
    resolver.register_label(
        Path('label.xml'), _label_root(f'{NS_PDS} {pds_url} {NS_IMG} {img_url}')
    )

    assert resolver.resolve('pds:sequence_number') == 'pds:ASCII_NonNegative_Integer'
    assert resolver.resolve('img:sequence_number') == 'pds:ASCII_Short_String_Collapsed'
    assert (
        resolver.resolve('sequence_number', namespace_uri=NS_IMG)
        == 'pds:ASCII_Short_String_Collapsed'
    )


def test_typeresolver_type_cycle_stops(isolated_xsd_cache: Path, tmp_path: Path) -> None:
    """R-SCH-030: in-between types that refer back to each other do not loop forever."""
    url = _write_xsd(
        tmp_path / 'cycle.xsd',
        NS_PDS,
        'pds',
        '  <xs:simpleType name="loop_a"><xs:restriction base="pds:loop_b"/></xs:simpleType>\n'
        '  <xs:simpleType name="loop_b"><xs:restriction base="pds:loop_a"/></xs:simpleType>\n'
        '  <xs:element name="cyclic" type="pds:loop_a"/>\n',
    )
    resolver = SchemaTypeResolver(SchemaCache(isolated_xsd_cache))
    resolver.register_label(Path('label.xml'), _label_root(f'{NS_PDS} {url}'))

    assert resolver.resolve('pds:cyclic') in {'pds:loop_a', 'pds:loop_b'}


_DOC_PDS_BODY = (
    '  <xs:simpleType name="comment">\n'
    '    <xs:annotation>\n'
    '      <xs:documentation>The comment attribute is a\n'
    '        character string expressing one or more remarks.</xs:documentation>\n'
    '    </xs:annotation>\n'
    '    <xs:restriction base="pds:ASCII_Text_Preserved"/>\n'
    '  </xs:simpleType>\n'
    '  <xs:element name="comment" type="pds:comment"/>\n'
    '  <xs:element name="undocumented" type="pds:ASCII_Real"/>\n'
)
_DOC_RINGS_BODY = (
    '  <xs:complexType name="background_signal">\n'
    '    <xs:annotation>\n'
    '      <xs:documentation>background_signal indicates the anticipated\n'
    '        signal.</xs:documentation>\n'
    '    </xs:annotation>\n'
    '    <xs:simpleContent>\n'
    '      <xs:extension base="rings:background_signal_WO_Units"/>\n'
    '    </xs:simpleContent>\n'
    '  </xs:complexType>\n'
    '  <xs:element name="background_signal" type="rings:background_signal"/>\n'
    '  <xs:element name="comment" type="pds:comment"/>\n'
)


def _doc_resolver(isolated_xsd_cache: Path, tmp_path: Path) -> SchemaTypeResolver:
    """Return a resolver over a documented pds schema and a rings schema."""
    pds_url = _write_xsd(tmp_path / 'pds_doc.xsd', NS_PDS, 'pds', _DOC_PDS_BODY)
    rings_url = _write_xsd(tmp_path / 'rings_doc.xsd', NS_RINGS, 'rings', _DOC_RINGS_BODY)
    resolver = SchemaTypeResolver(SchemaCache(isolated_xsd_cache))
    resolver.register_label(
        Path('label.xml'), _label_root(f'{NS_RINGS} {rings_url} {NS_PDS} {pds_url}')
    )
    return resolver


def test_describe_returns_type_documentation_with_whitespace_collapsed(
    isolated_xsd_cache: Path, tmp_path: Path
) -> None:
    """R-LBL-020: the element's definition comes from its type's xs:documentation."""
    resolver = _doc_resolver(isolated_xsd_cache, tmp_path)
    assert resolver.describe('rings:background_signal') == (
        'background_signal indicates the anticipated signal.'
    )


def test_describe_reused_common_type_uses_common_definition(
    isolated_xsd_cache: Path, tmp_path: Path
) -> None:
    """R-LBL-020: ``rings:comment`` (typed ``pds:comment``) gets the pds definition."""
    resolver = _doc_resolver(isolated_xsd_cache, tmp_path)
    expected = 'The comment attribute is a character string expressing one or more remarks.'
    assert resolver.describe('rings:comment') == expected
    assert resolver.describe('comment', namespace_uri=NS_PDS) == expected


def test_describe_undocumented_element_returns_none(
    isolated_xsd_cache: Path, tmp_path: Path
) -> None:
    """R-LBL-020: an element no schema documents has no description."""
    resolver = _doc_resolver(isolated_xsd_cache, tmp_path)
    assert resolver.describe('pds:undocumented') is None
    assert resolver.describe('pds:no_such_element') is None


def test_auto_column_descriptions_cover_every_auto_token() -> None:
    """R-LBL-020, R-AUTO-001: every auto token has a fixed description."""
    assert set(AUTO_COLUMN_DESCRIPTIONS) == set(AUTO_COLUMN_TYPES)
    assert all(text.strip() for text in AUTO_COLUMN_DESCRIPTIONS.values())


def test_typeresolver_deep_query_direct_element_type_decides(
    isolated_xsd_cache: Path, tmp_path: Path
) -> None:
    """R-SCH-030: a bare ``xs:element/@type`` resolves via a deep Appendix G query.

    This gives the fallback tail of the 22-query chain real behavioral coverage.
    The crafted schema declares ONLY ``<xs:element name="direct_typed_leaf"
    type="pds:ASCII_Real"/>`` -- no ``complexType``, no ``xs:extension``, and no
    ``xs:restriction`` anywhere. Reasoning against Appendix G's order shows the
    ONLY non-empty query is #22 (``.//*[local-name()='element' and
    @name='{tag}']/@type``), which therefore DECIDES the result:

    * Query #1 (``.//xs:complexType[@name='{tag}']//xs:extension/@base``) matches
      only a NAMED ``complexType``; there is none here, so it returns empty and
      cannot subsume this slot.
    * Queries #2/#3 need a descendant ``restriction`` under the element/attribute;
      there is none. Queries #4-#17 need a ``simpleType``/``complexType`` named
      ``direct_typed_leaf``; none exists. Queries #18-#20 need an inline
      ``complexType``/``simpleType`` child; the element has neither. Query #21
      targets an ``attribute``.

    The schema is loaded through the public API via a ``file://`` URL (served by
    the session's ``requests_file.FileAdapter``, no network), proving the deep
    query fires end-to-end and returns the prefixed base type.
    """
    xsd_path = tmp_path / 'deep_direct_type.xsd'
    xsd_path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"\n'
        f'           xmlns:pds="{NS_PDS}"\n'
        f'           targetNamespace="{NS_PDS}"\n'
        '           elementFormDefault="qualified">\n'
        '  <xs:element name="direct_typed_leaf" type="pds:ASCII_Real"/>\n'
        '</xs:schema>\n',
        encoding='utf-8',
    )
    resolver = SchemaTypeResolver(SchemaCache(isolated_xsd_cache))
    resolver.register_label(Path('label.xml'), _label_root(f'{NS_PDS} {xsd_path.as_uri()}'))

    assert resolver.resolve('pds:direct_typed_leaf') == 'pds:ASCII_Real'


def test_typeresolver_unresolved_xpath_raises_schemaresolutionerror(
    isolated_xsd_cache: Path,
) -> None:
    """T-SCH-030, R-SCH-050: an unknown leaf raises with its name in the message."""
    _seed_cache(isolated_xsd_cache, PDS_URL, 'pds_v1_basic.xsd')
    resolver = SchemaTypeResolver(SchemaCache(isolated_xsd_cache))
    resolver.register_label(Path('label.xml'), _label_root(f'{NS_PDS} {PDS_URL}'))

    with pytest.raises(SchemaResolutionError) as exc_info:
        resolver.resolve('pds:no_such_element')
    assert 'no_such_element' in str(exc_info.value)


def test_typeresolver_cross_label_namespace_consistency_first_url_fixed(
    isolated_xsd_cache: Path,
) -> None:
    """R-SCH-040: two labels sharing a namespace URL register without error."""
    _seed_cache(isolated_xsd_cache, PDS_URL, 'pds_v1_basic.xsd')
    resolver = SchemaTypeResolver(SchemaCache(isolated_xsd_cache))
    resolver.register_label(Path('one.xml'), _label_root(f'{NS_PDS} {PDS_URL}'))
    resolver.register_label(Path('two.xml'), _label_root(f'{NS_PDS} {PDS_URL}'))

    assert resolver.resolve('logical_identifier') == 'pds:ASCII_LID'


def test_typeresolver_cross_label_namespace_inconsistency_raises(
    isolated_xsd_cache: Path,
) -> None:
    """T-SCH-020, R-SCH-040: a second URL for a bound namespace names both URLs."""
    _seed_cache(isolated_xsd_cache, PDS_URL, 'pds_v1_basic.xsd')
    resolver = SchemaTypeResolver(SchemaCache(isolated_xsd_cache))
    resolver.register_label(Path('one.xml'), _label_root(f'{NS_PDS} {PDS_URL}'))

    with pytest.raises(SchemaVersionError) as exc_info:
        resolver.register_label(Path('two.xml'), _label_root(f'{NS_PDS} {PDS_URL_ALT}'))
    message = str(exc_info.value)
    assert PDS_URL in message
    assert PDS_URL_ALT in message


@pytest.mark.parametrize('schema_location', [None, '', '   '])
def test_typeresolver_no_schemalocation_raises_schemaresolutionerror(
    isolated_xsd_cache: Path, schema_location: str | None
) -> None:
    """R-SCH-050: a missing or empty ``xsi:schemaLocation`` raises a resolution error."""
    resolver = SchemaTypeResolver(SchemaCache(isolated_xsd_cache))

    with pytest.raises(SchemaResolutionError) as exc_info:
        resolver.register_label(Path('label.xml'), _label_root(schema_location))
    assert 'no xsi:schemaLocation' in str(exc_info.value)


@pytest.mark.parametrize(
    ('token', 'expected'),
    [
        ('lid', 'pds:ASCII_LID'),
        ('lidvid', 'pds:ASCII_LIDVID_LID'),
        ('filespec', 'pds:ASCII_File_Specification_Name'),
        ('filename', 'pds:ASCII_File_Name'),
        ('bundle_name', 'pds:ASCII_Text_Preserved'),
    ],
)
def test_auto_column_types_all_five_keys_present(
    isolated_xsd_cache: Path, token: str, expected: str
) -> None:
    """R-AUTO-001, section 8.2: each of the five auto tokens maps to its fixed type."""
    resolver = SchemaTypeResolver(SchemaCache(isolated_xsd_cache))
    assert resolver.auto_column_type(token) == expected
    assert AUTO_COLUMN_TYPES[token] == expected
    assert len(AUTO_COLUMN_TYPES) == 5


def test_auto_column_types_unknown_token_keyerror(isolated_xsd_cache: Path) -> None:
    """Internal contract: an unknown auto token raises ``KeyError`` naming the token."""
    resolver = SchemaTypeResolver(SchemaCache(isolated_xsd_cache))

    with pytest.raises(KeyError) as exc_info:
        resolver.auto_column_type('frobnicate')
    assert 'frobnicate' in str(exc_info.value)


def test_register_label_parses_multiple_xsds_listed_in_schemalocation(
    isolated_xsd_cache: Path,
) -> None:
    """R-SCH-010: every ``.xsd`` URL in ``xsi:schemaLocation`` is fetched and searched."""
    _seed_cache(isolated_xsd_cache, PDS_URL, 'pds_v1_basic.xsd')
    _seed_cache(isolated_xsd_cache, GEOM_URL, 'geom_v1.xsd')
    resolver = SchemaTypeResolver(SchemaCache(isolated_xsd_cache))
    resolver.register_label(
        Path('label.xml'),
        _label_root(f'{NS_PDS} {PDS_URL} {NS_GEOM} {GEOM_URL}'),
    )

    assert resolver.resolve('logical_identifier') == 'pds:ASCII_LID'
    assert resolver.resolve('method') == 'geom:ASCII_Short_String_Collapsed'


def test_register_label_ignores_non_xsd_schemalocation_entries(
    isolated_xsd_cache: Path,
) -> None:
    """R-SCH-010: ``xsi:schemaLocation`` entries not ending in ``.xsd`` are skipped."""
    _seed_cache(isolated_xsd_cache, PDS_URL, 'pds_v1_basic.xsd')
    resolver = SchemaTypeResolver(SchemaCache(isolated_xsd_cache))
    schema_location = f'{NS_PDS} {PDS_URL} http://example.com/cat some_catalog.xml'
    resolver.register_label(Path('label.xml'), _label_root(schema_location))

    assert resolver.resolve('logical_identifier') == 'pds:ASCII_LID'


def test_resolve_xpath_preserves_namespace_prefix(isolated_xsd_cache: Path) -> None:
    """Spec section 11.3: the resolved type keeps the XSD namespace prefix."""
    _seed_cache(isolated_xsd_cache, PDS_URL, 'pds_v1_basic.xsd')
    resolver = SchemaTypeResolver(SchemaCache(isolated_xsd_cache))
    resolver.register_label(Path('label.xml'), _label_root(f'{NS_PDS} {PDS_URL}'))

    result = resolver.resolve('pds:logical_identifier')
    assert result == 'pds:ASCII_LID'
    assert result.startswith('pds:')


def test_register_label_with_non_default_scheme_uses_registered_adapter(
    isolated_xsd_cache: Path,
) -> None:
    """R-FS-005: a non-default scheme resolves through a caller-registered adapter."""
    session = requests.Session()
    session.mount('ftp://', _StubAdapter(_seed_bytes('pds_v1_basic.xsd')))
    resolver = SchemaTypeResolver(SchemaCache(isolated_xsd_cache, session=session))
    ftp_url = 'ftp://example.com/pds.xsd'
    resolver.register_label(Path('label.xml'), _label_root(f'{NS_PDS} {ftp_url}'))

    assert resolver.resolve('logical_identifier') == 'pds:ASCII_LID'


def test_typeresolver_prefixed_leaf_resolves_against_its_own_namespace(
    isolated_xsd_cache: Path, tmp_path: Path
) -> None:
    """R-SCH-030: when two registered schemas define the SAME leaf local-name,
    a prefixed leaf tag resolves against the schema of ITS OWN namespace, not
    whichever schema registered first. Regression for the namespace-prefix bug
    where resolution matched by bare local-name across all trees."""
    pds_xsd = tmp_path / 'pds_collision.xsd'
    pds_xsd.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"\n'
        f'           xmlns:pds="{NS_PDS}" targetNamespace="{NS_PDS}"\n'
        '           elementFormDefault="qualified">\n'
        '  <xs:element name="shared_leaf" type="pds:ASCII_Real"/>\n'
        '</xs:schema>\n',
        encoding='utf-8',
    )
    geom_xsd = tmp_path / 'geom_collision.xsd'
    geom_xsd.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"\n'
        f'           xmlns:geom="{NS_GEOM}" targetNamespace="{NS_GEOM}"\n'
        '           elementFormDefault="qualified">\n'
        '  <xs:element name="shared_leaf" type="geom:ASCII_Integer"/>\n'
        '</xs:schema>\n',
        encoding='utf-8',
    )
    schema_location = f'{NS_PDS} {pds_xsd.as_uri()} {NS_GEOM} {geom_xsd.as_uri()}'
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<Product_Observational xmlns="{NS_PDS}" xmlns:geom="{NS_GEOM}"'
        f' xmlns:xsi="{NS_XSI}" xsi:schemaLocation="{schema_location}">'
        '<Identification_Area/></Product_Observational>'
    )
    root = etree.fromstring(xml.encode('utf-8'))
    resolver = SchemaTypeResolver(SchemaCache(isolated_xsd_cache))
    resolver.register_label(Path('label.xml'), root)

    # pds registers first; without namespace-awareness both would resolve to
    # pds:ASCII_Real. Each prefix must select its own namespace's type.
    assert resolver.resolve('pds:shared_leaf') == 'pds:ASCII_Real'
    assert resolver.resolve('geom:shared_leaf') == 'geom:ASCII_Integer'


def test_typeresolver_conflicting_prefix_binding_falls_back_safely(
    isolated_xsd_cache: Path, tmp_path: Path
) -> None:
    """When two labels bind the SAME canonical prefix to DIFFERENT namespaces,
    the prefix is ambiguous, so resolve() must not silently prefer one schema:
    it falls back to the registration-order scan (R-SCH-030) and still returns a
    valid base type rather than erroring or reintroducing a prefix-gated version
    of the namespace-blind bug."""
    ns_rings = 'http://pds.nasa.gov/pds4/rings/v1'
    geom_xsd = tmp_path / 'g.xsd'
    geom_xsd.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"\n'
        f'           xmlns:geom="{NS_GEOM}" targetNamespace="{NS_GEOM}"\n'
        '           elementFormDefault="qualified">\n'
        '  <xs:element name="shared_leaf" type="geom:ASCII_Integer"/>\n'
        '</xs:schema>\n',
        encoding='utf-8',
    )
    rings_xsd = tmp_path / 'r.xsd'
    rings_xsd.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"\n'
        f'           xmlns:rings="{ns_rings}" targetNamespace="{ns_rings}"\n'
        '           elementFormDefault="qualified">\n'
        '  <xs:element name="shared_leaf" type="rings:ASCII_Real"/>\n'
        '</xs:schema>\n',
        encoding='utf-8',
    )
    resolver = SchemaTypeResolver(SchemaCache(isolated_xsd_cache))
    # Label A binds prefix ``x`` to the geom namespace...
    root_a = etree.fromstring(
        f'<Product_Observational xmlns="{NS_PDS}" xmlns:x="{NS_GEOM}"'
        f' xmlns:xsi="{NS_XSI}" xsi:schemaLocation="{NS_GEOM} {geom_xsd.as_uri()}">'
        '<Identification_Area/></Product_Observational>'.encode()
    )
    resolver.register_label(Path('a.xml'), root_a)
    # ...label B binds the SAME prefix ``x`` to the rings namespace.
    root_b = etree.fromstring(
        f'<Product_Observational xmlns="{NS_PDS}" xmlns:x="{ns_rings}"'
        f' xmlns:xsi="{NS_XSI}" xsi:schemaLocation="{ns_rings} {rings_xsd.as_uri()}">'
        '<Identification_Area/></Product_Observational>'.encode()
    )
    resolver.register_label(Path('b.xml'), root_b)

    # ``x`` is now ambiguous: no fast path, safe fall back to a full scan.
    assert resolver.resolve('x:shared_leaf') in {'geom:ASCII_Integer', 'rings:ASCII_Real'}


def test_typeresolver_pds_prefix_follows_a_non_pds_default_namespace(
    isolated_xsd_cache: Path, tmp_path: Path
) -> None:
    """R-XP-010: canonical XPaths alias the label's default namespace to ``pds``,
    even when that namespace isn't the PDS one. A ``pds:`` leaf must then resolve
    against the default namespace's schema, not the PDS schema registered first,
    and the prefix must not be treated as ambiguous."""
    ns_other = 'http://example.com/other/v1'
    pds_xsd = tmp_path / 'pds_shared.xsd'
    pds_xsd.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"\n'
        f'           xmlns:pds="{NS_PDS}" targetNamespace="{NS_PDS}"\n'
        '           elementFormDefault="qualified">\n'
        '  <xs:element name="shared_leaf" type="pds:ASCII_Real"/>\n'
        '</xs:schema>\n',
        encoding='utf-8',
    )
    other_xsd = tmp_path / 'other_shared.xsd'
    other_xsd.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"\n'
        f'           xmlns:oth="{ns_other}" targetNamespace="{ns_other}"\n'
        '           elementFormDefault="qualified">\n'
        '  <xs:element name="shared_leaf" type="oth:ASCII_Integer"/>\n'
        '</xs:schema>\n',
        encoding='utf-8',
    )
    schema_location = f'{NS_PDS} {pds_xsd.as_uri()} {ns_other} {other_xsd.as_uri()}'
    root = etree.fromstring(
        f'<Product_Observational xmlns="{ns_other}" xmlns:p="{NS_PDS}"'
        f' xmlns:xsi="{NS_XSI}" xsi:schemaLocation="{schema_location}">'
        '<Identification_Area/></Product_Observational>'.encode()
    )
    resolver = SchemaTypeResolver(SchemaCache(isolated_xsd_cache))
    resolver.register_label(Path('label.xml'), root)

    assert resolver.resolve('pds:shared_leaf') == 'oth:ASCII_Integer'


def test_typeresolver_unbound_pds_prefix_falls_back_to_pds_namespace(
    isolated_xsd_cache: Path,
) -> None:
    """With no label or schema binding it, ``pds`` still means the PDS
    namespace; any other unbound prefix has no namespace."""
    resolver = SchemaTypeResolver(SchemaCache(isolated_xsd_cache))

    assert resolver._namespace_for_prefix('pds') == NS_PDS
    assert resolver._namespace_for_prefix('nosuch') is None
