Configuration
=============

The index tool is configured with YAML files layered on top of a packaged
default. Each ``--config-file`` is deep-merged onto the default in the order
given (nested mappings merge recursively; lists and scalars replace
wholesale), and the result is validated into an
:class:`~pds4indextools.config.IndexConfig` model. The sections below
describe each top-level key.

The ``columns`` key
-------------------

The ``columns`` key is an ordered list of output-column selectors, each
validated into a :class:`~pds4indextools.config.ColumnSpec`. Exactly one of
``xpath`` or ``auto`` is set per entry, and an optional ``name`` sets the
CSV header. The four entry shapes are:

.. code-block:: yaml

    columns:
      # 1. An XPath selector with an explicit header.
      - xpath: pds:Product_Observational<1>/pds:Identification_Area<1>/pds:title<1>
        name: TITLE
      # 2. An XPath selector with no name; the selector text becomes the header.
      - xpath: pds:Product_Observational<1>/pds:Identification_Area<1>/pds:version_id<1>
      # 3. An auto token with an explicit header.
      - auto: lid
        name: LID
      # 4. A bare auto token; the token text becomes the header.
      - auto: filename

The five auto tokens are the members of
:data:`~pds4indextools.config.AUTO_COLUMN_TOKENS`: ``lid``, ``lidvid``,
``filespec``, ``filename``, and ``bundle_name``.

The entries are validated by these rules:

===================================  ========================================
Rule                                 Behavior
===================================  ========================================
Exactly one selector                 Each entry sets ``xpath`` or ``auto``,
                                     never both and never neither.
Valid auto tokens                    An ``auto`` value must be one of the
                                     five tokens above.
Name charset                         A non-blank ``name`` holds only
                                     printable ASCII with no comma and no
                                     double-quote.
``missing_value`` on ``xpath`` only  An optional string/int/float written
                                     when a label lacks the XPath; rejected
                                     on ``auto`` entries, and its text is
                                     printable ASCII with no double-quote,
                                     and not whitespace-only. ``''`` loads
                                     but is checked against the column type
                                     at run time.
No whitespace in ``xpath``           An ``xpath`` selector contains no
                                     internal whitespace.
No duplicate selectors               Two entries never share the same
                                     ``xpath`` or ``auto`` selector.
No duplicate headers                 Two entries never resolve to the same
                                     header.
Wholesale replacement on merge       A ``columns`` list in a higher-priority
                                     file replaces the lower-priority list
                                     entirely; entries are not merged.
===================================  ========================================

A ``columns`` block is required for ``generate_index_file`` (the check is
enforced by the command-line layer, not the model). To build a starter
block, run ``generate_xpath_list`` to emit every discovered leaf XPath as a
``columns:`` list, edit each ``name:`` or delete unwanted entries, and merge
the result into one of your ``--config-file`` YAMLs.

The ``nillable`` key
--------------------

The ``nillable`` key maps a PDS4 data-type name to a
:class:`~pds4indextools.config.NillableEntry` giving the four replacement
values written when a scraped value carries a ``nilReason`` attribute:
``inapplicable``, ``missing``, ``unknown``, and ``anticipated``.
It is consulted only for nilled elements (``xsi:nil="true"``). An element the
label lacks entirely is filled from the column's
:attr:`~pds4indextools.config.ColumnSpec.missing_value` instead. When some
label lacks a column's element and that column has no ``missing_value``, a
string-typed column (a resolved type whose name contains ``String`` or
``Text``) is filled with ``missing``; for any other type
``run_generate_index_file`` raises one
:exc:`~pds4indextools.errors.ConfigError` after scraping that lists every such
column. ``missing_value: ''`` is allowed on a string-typed column with a
warning and is a ``ConfigError`` on any other column (R-MISS-010,
R-MISS-030).

The ``output`` key
------------------

The ``output`` key is an :class:`~pds4indextools.config.OutputSection`
controlling the CSV format: ``fixed_width`` (a Boolean selecting a
fixed-width character table instead of a comma-delimited one), ``line_ending``
(either ``LF`` or ``CRLF``), and ``sort_by`` (an ordered list of sort keys,
each parsed by :func:`~pds4indextools.config.parse_sort_key`; a ``-`` prefix
sorts descending).

The ``label_contents`` key
--------------------------

The ``label_contents`` key is a
:class:`~pds4indextools.config.LabelContents` holding substitution variables
for the generated index label. Its two required fields are
``logical_identifier`` (the LID of the generated product) and
``product_class`` (``Product_Ancillary`` or
``Product_Metadata_Supplemental``). Optional fields include ``version_id``,
``title``, ``Citation_Information`` (a
:class:`~pds4indextools.config.CitationInformation`), and
``Modification_Detail`` (one or more
:class:`~pds4indextools.config.ModificationDetail` entries). The reference
lists ``Internal_Reference``, ``External_Reference``,
``Source_Product_Internal``, and ``Source_Product_External`` hold
:class:`~pds4indextools.config.InternalReference`,
:class:`~pds4indextools.config.ExternalReference`,
:class:`~pds4indextools.config.SourceProductInternal`, and
:class:`~pds4indextools.config.SourceProductExternal` entries, each of which
requires the keys the PDS4 schema requires; a ``Citation_Information`` block's
``Funding_Acknowledgement`` is a
:class:`~pds4indextools.config.FundingAcknowledgement`. Optional sub-fields
left out are omitted from the label. Unknown keys are passed through to the
label template, except the reserved names below.

The ``xsd_cache_dir`` key
-------------------------

The ``xsd_cache_dir`` key is an optional absolute directory used to cache
downloaded XSD schemas. A relative path, or a path that exists but is not a
directory, is rejected during validation. ``null`` selects the per-user cache
location from :mod:`platformdirs`. A cache directory that cannot be created or
written raises :exc:`~pds4indextools.errors.SchemaCacheError`.

Full example
------------

A complete configuration for the quickstart bundle looks like:

.. code-block:: yaml

    label_contents:
      logical_identifier: urn:nasa:pds:test_simple:index:index
      product_class: Product_Ancillary
      version_id: '1.0'
      title: Simple index file
    output:
      fixed_width: false
      line_ending: LF
    columns:
      - auto: lid
        name: LID
      - auto: filename
        name: FILE_NAME
      - xpath: pds:Product_Observational<1>/pds:Identification_Area<1>/pds:title<1>
        name: TITLE

Reserved BASE variables
-----------------------

The index tool computes several label variables itself and rejects any
``label_contents`` key that would shadow one of them (R-LBL-012). The
reserved names are ``index_file_name``, ``Field_Content``, ``fields``,
``records``, ``Table_Character``, ``Table_Delimited``, ``Product_Ancillary``,
``Product_Metadata_Supplemental``, ``object_length_h``, ``object_length_t``,
and ``maximum_record_length``.
