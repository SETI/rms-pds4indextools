"""XSD download cache and PDS4 base-type resolution for pds4indextools.

This module implements spec section 11 (R-SCH-010..R-SCH-070) plus R-FS-005
(URL-scheme handling). It exposes two classes and one frozen mapping.

:class:`~pds4indextools.schema_types.SchemaCache` owns the on-disk XSD
download cache. It downloads each schema URL at most once (R-SCH-010,
R-SCH-020), storing the body under ``sha256(url).hexdigest() + '.xsd'`` in a
cache directory that defaults to ``platformdirs.user_cache_dir`` when the
caller passes none. Downloads flow through a hardened
:class:`requests.Session` (SSL verification on, capped redirects, a package
User-Agent, and a ``requests-file`` adapter mounted on ``file://`` so
``file://`` URLs resolve without network). Writes are atomic
(``write-temp-then-os.replace``) so concurrent workers cannot observe a
partial cache file. Network failures raise
:exc:`~pds4indextools.errors.SchemaNetworkError` (R-SCH-060) and an
unparseable cache file raises
:exc:`~pds4indextools.errors.SchemaCacheError` (R-SCH-070). The cache is
single-threaded; concurrent in-process callers MUST serialize access
externally.

:class:`~pds4indextools.schema_types.SchemaTypeResolver` holds the XSD trees
registered for a single run and resolves an XPath leaf tag to a PDS4 base
type. It enforces R-SCH-040 (each namespace binds to exactly one schema URL
per run) and raises :exc:`~pds4indextools.errors.SchemaResolutionError` when
no registered tree yields a type (R-SCH-050).

Resolution runs the 22 XPath queries of Appendix G in order against every
registered XSD tree and returns the first non-empty result. The 22 query
strings are reproduced VERBATIM from Appendix G as the module-level
``_XSD_QUERIES`` tuple below (they are physically unbreakable and exceed the
100-column lint gate if inlined here as prose, so they live in the tuple
where implicit string concatenation preserves them byte-for-byte). Query
template variables: ``{tag}`` is the leaf local-name and ``{ns}`` is the
namespace prefix ``pds:``. Their one-sentence rationales, in the same order:

1. A named complexType whose (possibly deep) extension records the base type.
2. A top-level element with an inline restriction anywhere beneath it.
3. A top-level attribute with an inline restriction anywhere beneath it.
4. A named simpleType whose direct child is a restriction.
5. A named simpleType whose restriction is nested under a union or list.
6. A named complexType whose direct child is an extension.
7. A named complexType with an extension one level down (e.g. a content model).
8. A named complexType with an extension two levels down.
9. A named complexType with an extension three levels down.
10. A nillable extension whose child records a nilReason instead of a base.
11. A ``Science_Facets`` member element that names its type directly.
12. A unit-bearing complexType whose extension is the ``_WO_Units`` base.
13. A simpleContent extension that is a direct child of the complexType.
14. A simpleContent extension one level down.
15. A simpleContent extension two levels down.
16. A simpleContent extension three levels down.
17. Any simpleContent extension anywhere beneath the complexType.
18. An element with an inline complexType/simpleContent extension.
19. An element with an inline simpleType restriction.
20. An attribute with an inline simpleType restriction.
21. An attribute that names its type directly.
22. An element that names its type directly.

The chain is run first against the schema of the leaf's own namespace, then
against the other registered schemas, so two dictionaries that declare an
element of the same local name (e.g. ``pds:sequence_number`` and
``img:sequence_number``) each resolve to their own type. When the first match
names an in-between type rather than a PDS4 base type, the chain is re-run on
that type name in its own namespace until a base type is reached. A base type
is one whose name starts with ``ASCII_`` or ``UTF8_`` (in the PDS4 dictionaries
these are all defined in the ``pds:`` namespace). Two kinds of
in-between type occur in the PDS4 dictionaries: the ``<tag>_WO_Units`` wrapper
that a unit-bearing complexType extends (e.g.
``rings:minimum_projected_sun_diameter_WO_Units`` becomes ``pds:ASCII_Real``)
and a common-dictionary type reused by name (e.g. ``rings:comment`` is typed
``pds:comment``, which becomes ``pds:ASCII_Text_Preserved``). A type that the
registered schemas cannot follow further is returned as is.

The base type is returned verbatim with its XSD namespace prefix (e.g.
``pds:ASCII_LID``); the consumer strips the prefix at label-write time per
spec section 11.3.
"""

import contextlib
import hashlib
import os
import urllib.parse
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType

import platformdirs
import requests
import requests_file
from lxml import etree

from pds4indextools._logging import module_logger
from pds4indextools._version import __version__
from pds4indextools.errors import (
    SchemaCacheError,
    SchemaNetworkError,
    SchemaResolutionError,
    SchemaVersionError,
)

__all__ = [
    'AUTO_COLUMN_DESCRIPTIONS',
    'AUTO_COLUMN_TYPES',
    'SchemaCache',
    'SchemaTypeResolver',
]

_logger = module_logger('schema_types')

# XML namespaces used when evaluating the Appendix G queries and when reading
# the ``xsi:schemaLocation`` attribute off a label root.
_XS_NAMESPACE = 'http://www.w3.org/2001/XMLSchema'
_PDS_NAMESPACE = 'http://pds.nasa.gov/pds4/pds/v1'
_XSI_NAMESPACE = 'http://www.w3.org/2001/XMLSchema-instance'

# The fixed namespace prefix substituted for ``{ns}`` in the query chain
# (Appendix G): every base type is recorded against the ``pds:`` prefix.
_PDS_PREFIX = 'pds:'

# Advisory only (R-FS-005): schemes with a builtin adapter on the default
# session. Other schemes succeed iff the caller registered an adapter.
_URL_SCHEMES_WITH_BUILTIN_ADAPTERS: tuple[str, ...] = ('http', 'https', 'file')

# Name prefixes of the PDS4 base types (``pds:ASCII_Real``, ``pds:UTF8_Text_Preserved``,
# ...). ``resolve`` keeps following in-between types until it reaches a type
# whose name starts with one of these (R-SCH-030).
_BASE_TYPE_PREFIXES: tuple[str, ...] = ('ASCII_', 'UTF8_')

# Default download timeout in seconds (R-SCH-010).
_DEFAULT_TIMEOUT_SECONDS = 30.0

# The 22 XSD-resolution queries (Appendix G) as DATA. ``resolve`` runs them in
# order against every registered tree and returns the first non-empty match.
_XSD_QUERIES: tuple[str, ...] = (
    ".//xs:complexType[@name='{tag}']//xs:extension/@base",
    ".//*[local-name()='element' and @name='{tag}']"
    "/descendant::*[local-name()='restriction']/@base",
    ".//*[local-name()='attribute' and @name='{tag}']"
    "/descendant::*[local-name()='restriction']/@base",
    ".//*[local-name()='simpleType' and @name='{tag}']/*[local-name()='restriction']/@base",
    ".//*[local-name()='simpleType' and @name='{tag}']"
    "/descendant::*[local-name()='restriction']/@base",
    ".//*[local-name()='complexType' and @name='{tag}']/*[local-name()='extension']/@base",
    ".//*[local-name()='complexType' and @name='{tag}']/*/*[local-name()='extension']/@base",
    ".//*[local-name()='complexType' and @name='{tag}']/*/*/*[local-name()='extension']/@base",
    ".//*[local-name()='complexType' and @name='{tag}']/*/*/*/*[local-name()='extension']/@base",
    ".//*[local-name()='complexType' and @name='{tag}']//*[local-name()='extension']/*/@nilReason",
    ".//*[local-name()='complexType' and @name='Science_Facets']"
    "//*[local-name()='element' and @name='{tag}']/@type",
    ".//xs:complexType[@name='{tag}']"
    "//xs:extension[@base='{ns}{tag}_WO_Units']"
    "/xs:attribute[@name='unit']/@type",
    ".//*[local-name()='complexType' and @name='{tag}']"
    "/*[local-name()='simpleContent']/*[local-name()='extension']/@base",
    ".//*[local-name()='complexType' and @name='{tag}']"
    "/*/*[local-name()='simpleContent']/*[local-name()='extension']/@base",
    ".//*[local-name()='complexType' and @name='{tag}']"
    "/*/*/*[local-name()='simpleContent']/*[local-name()='extension']/@base",
    ".//*[local-name()='complexType' and @name='{tag}']"
    "/*/*/*/*[local-name()='simpleContent']/*[local-name()='extension']/@base",
    ".//*[local-name()='complexType' and @name='{tag}']"
    "/descendant::*[local-name()='simpleContent']/*[local-name()='extension']/@base",
    ".//*[local-name()='element' and @name='{tag}']"
    "/*[local-name()='complexType']/*[local-name()='simpleContent']"
    "/*[local-name()='extension']/@base",
    ".//*[local-name()='element' and @name='{tag}']"
    "/*[local-name()='simpleType']/*[local-name()='restriction']/@base",
    ".//*[local-name()='attribute' and @name='{tag}']"
    "/*[local-name()='simpleType']/*[local-name()='restriction']/@base",
    ".//*[local-name()='attribute' and @name='{tag}']/@type",
    ".//*[local-name()='element' and @name='{tag}']/@type",
)

# Auto-column type table (R-AUTO-001, spec section 8.2). A frozen view
# prevents accidental mutation by callers (codebase-analysis section 5).
AUTO_COLUMN_TYPES: Mapping[str, str] = MappingProxyType(
    {
        'lid': 'pds:ASCII_LID',
        'lidvid': 'pds:ASCII_LIDVID_LID',
        'filespec': 'pds:ASCII_File_Specification_Name',
        'filename': 'pds:ASCII_File_Name',
        'bundle_name': 'pds:ASCII_Text_Preserved',
    }
)


# Fixed label descriptions for the auto-column tokens (spec section 8.2,
# R-LBL-020); an auto column has no schema element to take a definition from.
AUTO_COLUMN_DESCRIPTIONS: Mapping[str, str] = MappingProxyType(
    {
        'lid': 'The logical identifier (LID) of the product described by the label.',
        'lidvid': 'The versioned logical identifier (LIDVID) of the product described by '
        'the label.',
        'filespec': 'The path of the label file, relative to the bundle root.',
        'filename': 'The file name of the label.',
        'bundle_name': 'The name of the bundle that contains the label.',
    }
)

# Where a PDS4 dictionary records an element's definition: the
# ``xs:annotation/xs:documentation`` of the simpleType or complexType named
# after the element, or (rarely) of the element declaration itself.
_DOCUMENTATION_QUERIES: tuple[str, ...] = (
    ".//*[(local-name()='simpleType' or local-name()='complexType') and @name='{tag}']"
    "/*[local-name()='annotation']/*[local-name()='documentation']",
    ".//*[local-name()='element' and @name='{tag}']"
    "/*[local-name()='annotation']/*[local-name()='documentation']",
)


def _xsd_documentation(xsd_tree: etree._Element, target_name: str) -> str | None:
    """Return the definition an XSD records for ``target_name``, or ``None``.

    Parameters:
        xsd_tree: The parsed root of one XSD.
        target_name: The element's local-name (no namespace prefix).

    Returns:
        The first non-blank ``xs:documentation`` text found by
        ``_DOCUMENTATION_QUERIES``, with runs of whitespace collapsed to one
        space, or ``None`` when the schema documents no such name.
    """
    for template in _DOCUMENTATION_QUERIES:
        matches = xsd_tree.xpath(template.format(tag=target_name))
        if not isinstance(matches, list):
            continue
        for match in matches:
            if isinstance(match, etree._Element):
                text = ' '.join(''.join(str(t) for t in match.itertext()).split())
                if text:
                    return text
    return None


def _xsd_query(
    xsd_tree: etree._Element,
    target_name: str,
    namespaces: dict[str, str],
) -> str | None:
    """Run the 22-query Appendix G chain and return the first non-empty match.

    Parameters:
        xsd_tree: The parsed root :class:`lxml.etree._Element` of one XSD.
        target_name: The leaf local-name to resolve (no namespace prefix).
        namespaces: The prefix-to-URI map used to evaluate the queries; MUST
            bind at least ``xs`` and ``pds``.

    Returns:
        The base type recorded in the XSD (prefix preserved, e.g.
        ``pds:ASCII_LID``), or ``None`` if all 22 queries are empty.

    Implements the resolution chain of spec section 11.2 (R-SCH-030) and
    Appendix G.
    """
    for template in _XSD_QUERIES:
        query = template.format(tag=target_name, ns=_PDS_PREFIX)
        matches = xsd_tree.xpath(query, namespaces=namespaces)
        if isinstance(matches, list) and matches:
            return str(matches[0])
    return None


class SchemaCache:
    """On-disk cache and downloader for PDS4 XSD schema files.

    Downloads each schema URL at most once and caches the body forever under
    ``sha256(url).hexdigest() + '.xsd'``. The default cache directory is
    ``platformdirs.user_cache_dir('pds4indextools')`` (R-SCH-020). The
    default session verifies SSL, caps redirects at five, sends a package
    User-Agent, and mounts a ``requests-file`` adapter on ``file://`` so
    ``file://`` URLs resolve locally (R-FS-005). Cache writes are atomic
    (``write-temp-then-os.replace``) so concurrent workers never see a
    partial file. The cache is single-threaded; concurrent in-process
    callers MUST serialize access externally.

    Parameters:
        cache_dir: The cache directory :class:`~pathlib.Path`, or ``None`` to
            use ``platformdirs.user_cache_dir('pds4indextools')`` (R-SCH-020).
        session: A pre-built :class:`requests.Session` to download through, or
            ``None`` to build the hardened default session.
        timeout: The per-request download timeout in seconds (R-SCH-010).

    Implements spec section 11.2 (R-SCH-010, R-SCH-020, R-SCH-060, R-SCH-070)
    and R-FS-005.
    """

    def __init__(
        self,
        cache_dir: Path | None = None,
        *,
        session: requests.Session | None = None,
        timeout: float = _DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        """Store the cache directory, download session, and timeout.

        Parameters:
            cache_dir: The cache directory, or ``None`` for the platform cache.
            session: A pre-built session, or ``None`` for the default session.
            timeout: The per-request download timeout in seconds.
        """
        if cache_dir is None:
            cache_dir = Path(platformdirs.user_cache_dir('pds4indextools'))
        self.cache_dir = cache_dir
        self._timeout = timeout
        self._session = session if session is not None else self._build_session()

    @staticmethod
    def _build_session() -> requests.Session:
        """Build the hardened default download session.

        Returns:
            A :class:`requests.Session` with SSL verification on, redirects
            capped at five, a package User-Agent, and a ``requests-file``
            adapter mounted on ``file://`` (R-FS-005, codebase-analysis
            section 7).
        """
        session = requests.Session()
        session.mount('file://', requests_file.FileAdapter())
        session.verify = True
        session.max_redirects = 5
        session.headers['User-Agent'] = f'rms-pds4indextools/{__version__}'
        return session

    def _cache_path(self, url: str) -> Path:
        """Return the cache-file path for ``url`` (``sha256(url).hexdigest() + '.xsd'``)."""
        digest = hashlib.sha256(url.encode('utf-8')).hexdigest()
        return self.cache_dir / f'{digest}.xsd'

    def fetch(self, url: str) -> bytes:
        """Return the body bytes for ``url``, downloading and caching on a miss.

        Parameters:
            url: The schema URL to fetch.

        Returns:
            The schema body bytes, read from cache on a hit or downloaded and
            cached on a miss.

        Raises:
            SchemaCacheError: If ``url`` contains userinfo (a username or
                password); such URLs are refused rather than cached
                (codebase-analysis section 7).
            SchemaNetworkError: If the download fails with a transport error or
                a non-2xx status (R-SCH-060).

        A cache hit issues no network request; a miss downloads once and
        writes the body atomically before returning (R-SCH-010, R-SCH-020).
        """
        parsed = urllib.parse.urlparse(url)
        if parsed.username or parsed.password:
            raise SchemaCacheError('URL contains userinfo; refuse to cache')

        cache_path = self._cache_path(url)
        if cache_path.is_file():
            return cache_path.read_bytes()

        _logger.debug('schema cache miss; downloading %s', url)
        body = self._download(url)
        self._store(cache_path, body)
        return body

    def _download(self, url: str) -> bytes:
        """Download ``url`` through the session and return the body bytes.

        Parameters:
            url: The schema URL to download.

        Returns:
            The response body bytes.

        Raises:
            SchemaNetworkError: On any transport error or non-2xx status
                (R-SCH-060).
        """
        try:
            response = self._session.get(url, timeout=self._timeout)
        except requests.RequestException as exc:
            raise SchemaNetworkError(f'failed to download XSD from {url}: {exc}') from exc
        try:
            response.raise_for_status()
            body = response.content
        except requests.RequestException as exc:
            raise SchemaNetworkError(f'failed to download XSD from {url}: {exc}') from exc
        finally:
            response.close()
        return body

    def _store(self, cache_path: Path, body: bytes) -> None:
        """Write ``body`` to ``cache_path`` atomically.

        Parameters:
            cache_path: The final cache-file path.
            body: The schema body bytes to store.

        The body is written to ``<cache_path>.tmp.<pid>`` then renamed with
        :func:`os.replace`; on any interruption the temp file is removed so no
        partial or orphaned file remains (critique skill section 6).

        Raises:
            SchemaCacheError: If the cache directory cannot be created or the
                file cannot be written.
        """
        tmp_path = cache_path.with_name(f'{cache_path.name}.tmp.{os.getpid()}')
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            tmp_path.write_bytes(body)
            os.replace(tmp_path, cache_path)
        except OSError as exc:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
            raise SchemaCacheError(
                f'cannot write to XSD cache directory {self.cache_dir}: {exc}'
            ) from exc
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise

    def parse_xsd(self, url: str) -> etree._Element:
        """Fetch ``url`` and parse it into an XSD element tree.

        Parameters:
            url: The schema URL to fetch and parse.

        Returns:
            The parsed root :class:`lxml.etree._Element`.

        Raises:
            SchemaCacheError: If the cached bytes are not well-formed XML
                (R-SCH-070).
            SchemaNetworkError: If the download fails (R-SCH-060).

        The cache is single-threaded; concurrent in-process callers MUST
        serialize access externally (codebase-analysis section 5).
        """
        body = self.fetch(url)
        try:
            return etree.fromstring(body)
        except etree.XMLSyntaxError as exc:
            raise SchemaCacheError(f'corrupt cached XSD for {url}: {exc}') from exc


class SchemaTypeResolver:
    """Per-run resolver of XPath leaf tags to PDS4 base types.

    Holds the XSD trees registered for a single run and the namespace-to-URL
    bookkeeping that enforces R-SCH-040 (each namespace binds to exactly one
    schema URL per run). :meth:`resolve` runs the 22-query Appendix G chain
    against the leaf's own namespace's tree first, then the others, and
    follows any in-between type to a PDS4 base type.

    Parameters:
        cache: The :class:`~pds4indextools.schema_types.SchemaCache` used to
            download and parse the registered XSDs.

    Implements spec section 11.2 (R-SCH-030, R-SCH-040, R-SCH-050) and the
    auto-column table of spec section 8.2 (R-AUTO-001).
    """

    def __init__(self, cache: SchemaCache) -> None:
        """Store the cache and initialise empty tree/namespace bookkeeping.

        Parameters:
            cache: The schema cache used to download and parse XSDs.
        """
        self._cache = cache
        self._trees: dict[str, etree._Element] = {}
        self._namespace_urls: dict[str, str] = {}
        # Canonical XPath prefix -> namespace URI, accumulated from label nsmaps
        # so :meth:`resolve` can prefer the schema of a leaf tag's own namespace.
        # The default namespace is aliased to ``pds`` (R-XP-010).
        self._prefixes: dict[str, str] = {}
        # Prefixes bound to conflicting URIs across labels in this run: dropped
        # to the safe full scan rather than preferring one namespace's schema.
        self._ambiguous_prefixes: set[str] = set()

    def register_label(self, label_path: Path, root: etree._Element) -> None:
        """Register every ``.xsd`` URL declared in a label's ``xsi:schemaLocation``.

        Parameters:
            label_path: The label file :class:`~pathlib.Path`, attached to any
                raised error for diagnostic context.
            root: The parsed label root :class:`lxml.etree._Element`.

        Raises:
            SchemaResolutionError: If the label declares no (or an empty)
                ``xsi:schemaLocation`` attribute (R-SCH-050).
            SchemaVersionError: If a namespace already bound to one URL is
                re-declared with a different URL (R-SCH-040).
            SchemaNetworkError: If a schema download fails (R-SCH-060).
            SchemaCacheError: If a cached schema is unparseable (R-SCH-070).

        Each ``namespace-URI schema-URL`` pair whose URL ends in ``.xsd`` is
        downloaded (once) and parsed. The first label to declare a namespace
        fixes its URL for the whole run (R-SCH-040). The root's namespace
        prefixes are recorded so :meth:`resolve` can map a prefixed leaf tag
        to its own namespace's schema; the default namespace counts as
        ``pds``. A prefix that labels bind to different namespaces is
        ambiguous and selects no schema.
        """
        schema_location = root.get(f'{{{_XSI_NAMESPACE}}}schemaLocation')
        if schema_location is None or not schema_location.strip():
            raise SchemaResolutionError(
                'no xsi:schemaLocation declared in label', file_path=label_path
            )

        for prefix, uri in root.nsmap.items():
            key = _PDS_PREFIX.rstrip(':') if prefix is None else prefix
            existing = self._prefixes.get(key)
            if existing is not None and existing != uri:
                # Same canonical prefix bound to different URIs across labels:
                # it may not select a schema, so resolve() falls back to the
                # full registration-order scan (R-SCH-030) for this prefix.
                self._ambiguous_prefixes.add(key)
            else:
                self._prefixes.setdefault(key, uri)

        tokens = schema_location.split()
        for namespace_uri, url in zip(tokens[::2], tokens[1::2], strict=False):
            if not url.endswith('.xsd'):
                continue
            existing = self._namespace_urls.get(namespace_uri)
            if existing is not None and existing != url:
                raise SchemaVersionError(
                    f'namespace {namespace_uri} already bound to {existing}; label declares {url}',
                    file_path=label_path,
                )
            self._namespace_urls[namespace_uri] = url
            if url not in self._trees:
                self._trees[url] = self._cache.parse_xsd(url)

    def resolve(self, xpath_leaf_tag: str, namespace_uri: str | None = None) -> str:
        """Resolve an XPath leaf tag to its PDS4 base type.

        Parameters:
            xpath_leaf_tag: The canonical leaf tag (e.g. ``pds:logical_identifier``);
                the local-name is matched against the schemas and the prefix
                selects the leaf's own namespace.
            namespace_uri: The leaf's namespace URI, when the caller knows it
                (e.g. from the parsed element); it overrides the prefix.

        Returns:
            The base type recorded in the XSD, with its namespace prefix
            preserved (e.g. ``pds:ASCII_LID``); the consumer strips the prefix
            at label-write time per spec section 11.3.

        Raises:
            SchemaResolutionError: If no registered XSD yields a base type for
                the tag (R-SCH-050).

        Runs the 22-query Appendix G chain against the schema of the leaf's
        own namespace first and then the other registered trees in
        registration order, and follows any in-between type to a PDS4 base
        type (R-SCH-030).
        """
        prefix, _, target_name = xpath_leaf_tag.rpartition(':')
        if namespace_uri is None and prefix:
            namespace_uri = self._namespace_for_prefix(prefix)
        match = self._query_trees(target_name, self._tree_for_namespace(namespace_uri))
        if match is None:
            raise SchemaResolutionError(f'no PDS4 base type for {xpath_leaf_tag}')
        result, tree = match

        # The first match may name an in-between type instead of a base type:
        # a ``<tag>_WO_Units`` wrapper (``rings:minimum_projected_sun_diameter_WO_Units``)
        # or a common-dictionary type reused by name (``pds:comment``). Re-run
        # the chain on that type in its own namespace until an ``ASCII_*`` or
        # ``UTF8_*`` base type is reached. A type that cannot be followed
        # further is returned unchanged.
        seen: set[tuple[str | None, str]] = set()
        while True:
            type_prefix, _, type_name = result.rpartition(':')
            type_uri = tree.nsmap.get(type_prefix or None)
            if type_prefix == '' and type_uri is None:
                type_uri = tree.get('targetNamespace')
            if type_uri == _XS_NAMESPACE:
                break
            if type_name.startswith(_BASE_TYPE_PREFIXES):
                break
            if (type_uri, type_name) in seen:
                break
            seen.add((type_uri, type_name))
            type_tree = self._tree_for_namespace(type_uri)
            match = self._query_trees(type_name, tree if type_tree is None else type_tree)
            if match is None:
                break
            result, tree = match
        return result

    def describe(self, xpath_leaf_tag: str, namespace_uri: str | None = None) -> str | None:
        """Return the dictionary definition of an XPath leaf element.

        Parameters:
            xpath_leaf_tag: The canonical leaf tag (e.g. ``rings:background_signal``);
                the prefix selects the leaf's own namespace, as in :meth:`resolve`.
            namespace_uri: The leaf's namespace URI, when the caller knows it;
                it overrides the prefix.

        Returns:
            The ``xs:documentation`` text the registered schemas give for the
            element, with whitespace collapsed, or ``None`` if none of them
            documents it. The schema of the leaf's own namespace is searched
            first, then the others in registration order, so an element that
            reuses a common-dictionary type (``rings:comment`` is typed
            ``pds:comment``) gets the common dictionary's definition.

        Implements R-LBL-020.
        """
        prefix, _, target_name = xpath_leaf_tag.rpartition(':')
        if namespace_uri is None and prefix:
            namespace_uri = self._namespace_for_prefix(prefix)
        own = self._tree_for_namespace(namespace_uri)
        trees = list(self._trees.values())
        if own is not None:
            trees = [own] + [t for t in trees if t is not own]
        for tree in trees:
            text = _xsd_documentation(tree, target_name)
            if text is not None:
                return text
        return None

    def _namespace_for_prefix(self, prefix: str) -> str | None:
        """Return the namespace URI bound to ``prefix``, or ``None`` if unknown.

        Parameters:
            prefix: A namespace prefix from a canonical XPath (e.g. ``rings``).

        Returns:
            ``None`` if labels in this run bind ``prefix`` to different
            namespaces; otherwise the URI the labels bind it to, else the URI
            a registered schema binds it to, else the PDS namespace for an
            otherwise unbound ``pds``, else ``None``.
        """
        if prefix in self._ambiguous_prefixes:
            return None
        uri = self._prefixes.get(prefix)
        if uri is not None:
            return uri
        for tree in self._trees.values():
            uri = tree.nsmap.get(prefix)
            if uri is not None:
                return uri
        if prefix == _PDS_PREFIX.rstrip(':'):
            return _PDS_NAMESPACE
        return None

    def _tree_for_namespace(self, namespace_uri: str | None) -> etree._Element | None:
        """Return the registered schema whose namespace is ``namespace_uri``.

        Parameters:
            namespace_uri: A namespace URI, or ``None``.

        Returns:
            The tree registered for that namespace's schema URL, else a
            registered tree whose ``targetNamespace`` is ``namespace_uri``,
            else ``None``.
        """
        if namespace_uri is None:
            return None
        url = self._namespace_urls.get(namespace_uri)
        if url is not None and url in self._trees:
            return self._trees[url]
        for tree in self._trees.values():
            if tree.get('targetNamespace') == namespace_uri:
                return tree
        return None

    def _query_trees(
        self,
        target_name: str,
        preferred: etree._Element | None,
    ) -> tuple[str, etree._Element] | None:
        """Run the query chain over the registered trees and return the first match.

        Parameters:
            target_name: The local-name to resolve (no namespace prefix).
            preferred: A tree to search before the others (the schema of the
                name's own namespace), or ``None`` to search in registration
                order only.

        Returns:
            ``(base_type, tree)`` for the first non-empty match, or ``None``
            if no registered tree yields a type.
        """
        trees = list(self._trees.values())
        if preferred is not None:
            trees = [preferred] + [t for t in trees if t is not preferred]
        for tree in trees:
            namespaces = {'xs': _XS_NAMESPACE, 'pds': _PDS_NAMESPACE}
            for prefix, uri in tree.nsmap.items():
                if prefix is not None:
                    namespaces[prefix] = uri
            result = _xsd_query(tree, target_name, namespaces)
            if result is not None:
                return result, tree
        return None

    def auto_column_type(self, token: str) -> str:
        """Return the fixed PDS4 type for one of the five auto-column tokens.

        Parameters:
            token: One of ``lid``, ``lidvid``, ``filespec``, ``filename``, or
                ``bundle_name`` (spec section 8.2).

        Returns:
            The fixed PDS4 type string for ``token`` (e.g. ``pds:ASCII_LID``).

        Raises:
            KeyError: If ``token`` is not one of the five auto-column tokens;
                the caller guarantees it is (R-AUTO-001).

        Implements the auto-column type table of spec section 8.2.
        """
        return AUTO_COLUMN_TYPES[token]
