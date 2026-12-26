# Error Catalog — multigit-com/python

Consumer error catalog required by `wellmanifest/logs` for `multigit-com/python`.

## Exceptions (`src/multigit/`)

| Exception | Source | Summary |
| --- | --- | --- |
| `ForgeError` | `src/multigit/forges.py` | Raised when a Git forge origin is unreachable, non-HTTPS (outside localhost), returns non-JSON, or rejects repository listing. |
| `LockerlessError` / `_FallbackError` | `src/multigit/lockerless_bridge.py`, `src/multigit/lockerless_vault_store.py` | Raised when Lockerless returns an empty secret, is unreachable, or uses a non-HTTPS URL outside localhost. |
| `ValueError` | `src/multigit/cli.py`, `src/multigit/layout_coords.py`, `src/multigit/layout_ops.py` | Raised for invalid `--payload` JSON, invalid `<domain>/<org>/<project>` coordinates, or empty command arguments. |
| `FileNotFoundError` | `src/multigit/layout_coords.py` | Raised when the configured workspace root does not exist. |
| `SystemExit` | `src/multigit/__main__.py` | CLI process exit status propagation. |

## Runbook Registration Rule

Whenever `multigit-com/python` introduces a custom structured error code `{CODE}`, register it in this catalog with a matching `errors/{CODE}.md` runbook.
