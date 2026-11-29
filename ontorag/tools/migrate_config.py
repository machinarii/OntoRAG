"""Offline, non-destructive migration of OntoRAG's configuration container.

The source is selected exclusively by the deployment anchor. Credentials remain
with the existing backend ClientManagers; this command neither discovers nor
prints them. Stop every writer using either container before migration.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from pathlib import Path

from ontorag.configuration import FileLease
from ontorag.configuration_storage import (
    BACKENDS,
    ConfigurationError,
    ConfigurationStorage,
    read_json,
    write_json,
)


def _encoded(value: dict) -> str:
    """Canonical JSON comparison preserves boolean/number distinctions."""
    try:
        return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ConfigurationError(
            "Configuration export contains invalid JSON values"
        ) from exc


def _validate_anchor(anchor: dict) -> dict:
    try:
        identity = {"uuid": str(uuid.UUID(anchor["uuid"]))}
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ConfigurationError(
            "Missing or malformed configuration anchor; restore it from backup"
        ) from exc
    if (
        type(anchor.get("schema")) is not int
        or anchor != {"schema": 1, "backend": anchor.get("backend"), **identity}
        or anchor["backend"] not in BACKENDS
    ):
        raise ConfigurationError("Unsupported or malformed configuration anchor")
    return identity


async def migrate_configuration(working_dir: str, target_backend: str) -> int:
    """Copy all rows, verify them, and switch the anchor last; return row count.

    An interrupted copy can resume only when every existing target row exactly
    matches its source row and the target identity matches. No source row is
    changed or deleted, and a mismatched target is never overwritten.
    """
    if target_backend not in BACKENDS:
        raise ConfigurationError("Unsupported target configuration backend")
    root = Path(working_dir).resolve()
    if not root.is_dir():
        raise ConfigurationError("Working directory does not exist")
    lease = FileLease(root / ".ontorag_configuration.lock", shared=False, reuse=False)
    lease.acquire()
    stores = []
    failed = True
    try:
        anchor_path = root / "config_storage_anchor.json"
        anchor = read_json(anchor_path)
        identity = _validate_anchor(anchor)
        if anchor["backend"] == target_backend:
            raise ConfigurationError(
                "The configuration anchor already uses the target backend"
            )

        source = ConfigurationStorage(anchor["backend"], str(root))
        stores.append(source)
        await source.initialize()
        if await source.get("$identity") != identity:
            raise ConfigurationError(
                "Source identity does not match the configuration anchor"
            )
        rows = await source.all_rows()
        if rows.get("$identity") != identity:
            raise ConfigurationError(
                "Exported source identity does not match the configuration anchor"
            )

        encoded_rows = _encoded(rows)
        target = ConfigurationStorage(target_backend, str(root))
        stores.append(target)
        await target.initialize()
        existing = await target.all_rows()
        if existing and (
            existing.get("$identity") != identity
            or any(
                key not in rows or _encoded(value) != _encoded(rows[key])
                for key, value in existing.items()
            )
        ):
            raise ConfigurationError(
                "Target configuration contains different identity or data; use an empty target or an identical partial copy"
            )

        # Identity first makes every partial copy attributable and resumable.
        for key in ["$identity", *sorted(key for key in rows if key != "$identity")]:
            if key not in existing:
                await target.put(key, rows[key])
        if _encoded(await target.all_rows()) != encoded_rows:
            raise ConfigurationError(
                "Target configuration verification failed; the source anchor was retained"
            )
        # This lock covers this working directory, not external deployments.
        # Recheck the source and anchor to detect an uncoordinated writer.
        if (
            _encoded(await source.all_rows()) != encoded_rows
            or read_json(anchor_path) != anchor
        ):
            raise ConfigurationError(
                "Source configuration changed during migration; the anchor was not switched"
            )
        write_json(anchor_path, {**anchor, "backend": target_backend})
        failed = False
        return len(rows)
    finally:
        # Finalize every opened/partially initialized client even if another
        # finalizer fails. Shield cleanup so cancellation does not leak leases.
        async def finalize_all():
            return await asyncio.gather(
                *(store.finalize() for store in reversed(stores)),
                return_exceptions=True,
            )

        cleanup = asyncio.create_task(finalize_all())
        try:
            try:
                errors = await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
                raise
            if not failed and any(isinstance(error, BaseException) for error in errors):
                raise ConfigurationError(
                    "Migration committed, but a backend client could not be finalized"
                )
        finally:
            lease.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--working-dir", required=True, help="Existing deployment working directory"
    )
    parser.add_argument("--target-backend", required=True, choices=BACKENDS)
    args = parser.parse_args(argv)
    try:
        count = asyncio.run(
            migrate_configuration(args.working_dir, args.target_backend)
        )
    except ConfigurationError as exc:
        print(f"Configuration migration: {exc}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, asyncio.CancelledError):
        print(
            "Configuration migration interrupted; check the anchor before retrying. Source data was retained.",
            file=sys.stderr,
        )
        return 130
    except Exception:
        # Backend exception text can contain connection details. Keep it out
        # of terminal diagnostics, logs and model-visible tool output.
        print(
            "Configuration migration failed. Check backend availability and the anchor before retrying; source data was retained.",
            file=sys.stderr,
        )
        return 1
    print(f"Configuration migration complete: verified {count} rows; source retained.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
