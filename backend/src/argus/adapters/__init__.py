"""Source adapters. Each connector is an independently disableable subpackage implementing SourceAdapter.

Factory convention (used by connection tests, read-only estimates, the run binder and the event explorer):
every package exposes

    from_source_config(cfg: SourceConfig, settings: Settings, *, run_id: str | None = None,
                       stage: bool = False, quota_check: Callable[[], object] | None = None) -> SourceAdapter

Non-secret connection settings come from `cfg.options`; credentials from `settings.read_secret(cfg.secret_ref)`.
Approved artifacts (field mapping, search template, view or connector definition) are *configuration
references*: `cfg.options["definition"]` names a JSON file `<config_dir>/sources/<name>.json` that the operator
places after approval (see `common.load_definition`). The file must carry `approved: true` and `approved_by`;
adapters refuse unapproved definitions. Per kind it holds:

    file_export  {"format": FileFormat, "mapping": FieldMapping, "bounds": ImportBounds}; options.path is the
                 absolute operator path of the designated export; it must resolve (symlinks followed) to a
                 regular file inside settings.import_dir (ARGUS_IMPORT_DIR; unset: file exports are refused)
    elastic      {"mapping": FieldMapping}
    splunk       {"mapping": FieldMapping, "search": SearchTemplate}
    sql          ApprovedView
    rest         RestConnector

`run_id`, `stage` and `quota_check` matter to file_export only (other kinds ignore them): `stage=True` copies the
export into that run's scratch directory (worker runs), calling `quota_check` (the job's scratch quota check) after
every written chunk; otherwise the designated file is read in place, read-only (connection
tests, estimates, event browsing).

Source identity: `cfg.options["subject_identity"]` is required by the run binder and is either "direct" (the
source's subject field holds the authorized subject id itself) or "directory" (aliases are resolved through an
identity directory for namespace `cfg.options["identity_namespace"]`).

Deep links: `cfg.options["link_template"]` (optional) is an http(s) URL template with `{source_id}`,
`{source_event_id}` and `{raw_locator}` placeholders, rendered URL-encoded as text for the analyst and never
fetched by the server.
"""
