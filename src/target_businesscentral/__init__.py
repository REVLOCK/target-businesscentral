"""
target-businesscentral
=============
Reads the journal entry CSVs in input_path (one JournalEntries-<entityId>.csv
per entity, or a single JournalEntries.csv), transforms each row into a
Business Central general journal line payload using mapping_config.json, and
POSTs them to the BC Chargebee $batch API.

Two-step flow:
  1. Authenticate → Microsoft OAuth2 client_credentials → Bearer token
  2. POST journal lines in chunks of up to 100 → $batch → bc_gj_lines

Rows sharing the same Description are batched together; a Description is
only split across $batch calls when it has more lines than BATCH_SIZE. Each
line's ext_document_no is <Description>_<n>_<run epoch>. That value is used
for grouping and failure logs and is not sent on the $batch request.

Execution flow
--------------
1. Parse --config config.json        (singer.utils.parse_args)
2. BusinessCentralClient.__init__()  → _authenticate() → Bearer token
3. discover_input_files()            → entity files, else fallback file
4. For each file: load_csv()         → validate columns from mapping
   and transform_to_bc_lines()       → bc_gj_lines payloads (all files
                                       validated before anything is posted)
5. chunk_journal_lines()             → groups that fit in BATCH_SIZE
6. number_journal_lines()            → unique ext_document_no per line
7. For each chunk: bc_client.post_batch()
8. Log summary: N succeeded, M failed
"""

from __future__ import annotations

import glob
import json
import math
import os
import time
from collections import Counter
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pandas as pd
import singer

from .client import get_client
from .const import (
    BATCH_SIZE,
    BC_EXT_DOCUMENT_NO,
    DEFAULT_ENTITY_ID,
    DEFAULT_TIMEOUT_SECONDS,
    EXT_DOCUMENT_NO_BASE_LENGTH,
    EXT_DOCUMENT_NO_MAX_COUNT,
    EXT_DOCUMENT_NO_SEPARATOR,
    FALLBACK_INPUT_FILENAMES,
    INPUT_FILE_PREFIX,
    REQUIRED_CONFIG_KEYS,
)
from .exceptions import BusinessCentralError, EntryPostError, TransformError
from .mapping import (
    grouping_column,
    load_field_maps,
    required_csv_columns,
    transform_to_bc_lines,
)

logger = singer.get_logger()


# ── CSV loading ─────────────────────────────────────────────────────────────────

def discover_input_files(input_path: str) -> List[Tuple[str, Optional[str]]]:
    """
    Find the journal entry CSVs to process, the same way target-sap does.

    Returns ``(file_path, entity_id)`` for every ``JournalEntries-<entityId>.csv``
    in sorted order, skipping the ``default`` entity. When there are none, falls
    back to ``JournalEntries.csv`` and then ``JournalEntries-default.csv`` with
    ``entity_id=None``. If neither exists, returns the ``JournalEntries.csv``
    path anyway so ``load_csv`` reports it as missing.
    """
    logger.info("Scanning input directory: %s", input_path)
    try:
        logger.info("Files in directory: %s", sorted(os.listdir(input_path)))
    except OSError as exc:
        logger.warning("Cannot list input directory %s: %s", input_path, exc)

    pattern = os.path.join(glob.escape(input_path), f"{INPUT_FILE_PREFIX}*.csv")
    results: List[Tuple[str, Optional[str]]] = []
    for filepath in sorted(glob.glob(pattern)):
        basename = os.path.basename(filepath)
        entity_id = basename[len(INPUT_FILE_PREFIX):-len(".csv")]
        if entity_id == DEFAULT_ENTITY_ID:
            logger.info("Skipping default file: %s", basename)
            continue
        logger.info("Discovered entity file: %s (entity=%s)", basename, entity_id)
        results.append((filepath, entity_id))
    if results:
        return results

    for filename in FALLBACK_INPUT_FILENAMES:
        filepath = os.path.join(input_path, filename)
        if os.path.exists(filepath):
            logger.info("No entity-specific files found, falling back to %s", filename)
            return [(filepath, None)]
        logger.info("Fallback file %s not found", filename)

    primary = os.path.join(input_path, FALLBACK_INPUT_FILENAMES[0])
    logger.warning("No input files found, returning %s (may not exist)", primary)
    return [(primary, None)]


def load_csv(
    filepath: str,
    required_columns: Sequence[str],
    grouping_col: str = "Posting ID",
) -> pd.DataFrame:
    """Read and validate one journal entry CSV. Raises TransformError on errors."""
    logger.info("Reading input file: %s", filepath)

    try:
        df = pd.read_csv(filepath, dtype=str)
    except FileNotFoundError:
        message = f"Input file not found: {filepath}"
        logger.error(message)
        raise TransformError(message)

    missing = [column for column in required_columns if column not in df.columns]
    if missing:
        message = (
            "CSV is missing required columns: %s  Found: %s"
            % (json.dumps(missing), json.dumps(list(df.columns)))
        )
        logger.error(message)
        raise TransformError(message)

    unique_groups = df[grouping_col].nunique() if grouping_col in df.columns else 0
    logger.info(
        "Loaded %d rows, %d unique '%s' values from %s.",
        len(df),
        unique_groups,
        grouping_col,
        os.path.basename(filepath),
    )
    return df


def chunk_journal_lines(
    lines: List[Dict[str, Any]],
    batch_size: int = BATCH_SIZE,
    group_key: str = BC_EXT_DOCUMENT_NO,
) -> List[List[Dict[str, Any]]]:
    """
    Pack journal lines into $batch chunks, keeping each group key together.

    Groups are packed in first-seen order. A journal larger than
    ``batch_size`` is split into full chunks of ``batch_size`` lines; its
    remaining lines start the next chunk and can share it with later journals.
    """
    if not lines:
        return []

    groups: Dict[str, List[Dict[str, Any]]] = {}
    order: List[str] = []
    for line in lines:
        key = line.get(group_key) or ""
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(line)

    chunks: List[List[Dict[str, Any]]] = []
    current: List[Dict[str, Any]] = []
    for key in order:
        group = groups[key]
        if len(group) > batch_size:
            logger.warning(
                "Journal '%s' has %d lines; splitting across %d batches.",
                key, len(group), math.ceil(len(group) / batch_size),
            )
            if current:
                chunks.append(current)
            full = len(group) - len(group) % batch_size
            for start in range(0, full, batch_size):
                chunks.append(group[start:start + batch_size])
            current = group[full:]
            continue
        if current and len(current) + len(group) > batch_size:
            chunks.append(current)
            current = []
        current.extend(group)
    if current:
        chunks.append(current)
    return chunks


def number_journal_lines(chunks: List[List[Dict[str, Any]]], run_epoch: int) -> None:
    """
    Give every line a unique ext_document_no: ``<base>_<n>_<run_epoch>``.

    The base is the first EXT_DOCUMENT_NO_BASE_LENGTH characters of the
    Description, and lines are counted per base in posting order starting at 1
    (``202511 A/R_1_<epoch>``, ``202511 A/R_2_<epoch>``, ...). Lines are
    updated in place; raises TransformError when a base has more than
    EXT_DOCUMENT_NO_MAX_COUNT lines.
    """
    sep = EXT_DOCUMENT_NO_SEPARATOR
    counters: Dict[str, int] = {}
    for chunk in chunks:
        for line in chunk:
            base = (line.get(BC_EXT_DOCUMENT_NO) or "")[:EXT_DOCUMENT_NO_BASE_LENGTH]
            counters[base] = counters.get(base, 0) + 1
            if counters[base] > EXT_DOCUMENT_NO_MAX_COUNT:
                raise TransformError(
                    f"Description '{base}' has more than "
                    f"{EXT_DOCUMENT_NO_MAX_COUNT} lines."
                )
            line[BC_EXT_DOCUMENT_NO] = f"{base}{sep}{counters[base]}{sep}{run_epoch}"


# ── Orchestration ───────────────────────────────────────────────────────────────

def upload(config: Dict, bc_client) -> None:
    """
    Main pipeline:
    1. Load mapping config (bundled JSON or mapping_config_path)
    2. Discover input files (entity files or fallback)
    3. Load + validate + transform every file before posting anything
    4. Pack all lines into $batch chunks, splitting only Descriptions over BATCH_SIZE
    5. Number lines so each ext_document_no is unique: <Description>_<n>_<run epoch>
    6. Log per-batch and overall summary
    """
    field_maps = load_field_maps(config)
    required_columns = required_csv_columns(field_maps)
    group_col = grouping_column(field_maps) or "Posting ID"

    input_files = discover_input_files(config["input_path"])
    logger.info("Found %d input file(s) to process.", len(input_files))
    lines: List[Dict[str, Any]] = []
    for filepath, entity_id in input_files:
        logger.info("Processing %s (entity=%s)", filepath, entity_id or "-")
        df = load_csv(filepath, required_columns, grouping_col=group_col)
        lines.extend(transform_to_bc_lines(df, field_maps))

    chunks = chunk_journal_lines(lines)
    run_epoch = int(time.time())
    logger.info("ext_document_no run timestamp: %d", run_epoch)
    number_journal_lines(chunks, run_epoch)
    total = len(lines)
    num_chunks = len(chunks)

    logger.info(
        "Posting %d lines in %d batch(es) of up to %d records each...",
        total, num_chunks, BATCH_SIZE,
    )

    all_succeeded = 0
    all_failed: List[Dict] = []

    for batch_num, chunk in enumerate(chunks, start=1):
        logger.info(
            "--- Batch %d/%d: sending %d records ---",
            batch_num, num_chunks, len(chunk),
        )
        try:
            succeeded, failed = bc_client.post_batch(chunk)
            all_succeeded += len(succeeded)
            all_failed.extend(failed)
            logger.info(
                "Batch %d/%d complete: %d succeeded, %d failed.",
                batch_num, num_chunks, len(succeeded), len(failed),
            )
        except BusinessCentralError as exc:
            logger.error(
                "Batch %d/%d HTTP-level failure: %s",
                batch_num, num_chunks, exc.message,
            )
            all_failed.extend(_http_failures(chunk, exc.message))

    logger.info(
        "Done. %d/%d lines posted successfully to Business Central.",
        all_succeeded, total,
    )
    if all_failed:
        failed_by_journal = Counter(_journal_of(item) for item in all_failed)
        summary = ", ".join(
            f"{doc} ({count})" for doc, count in failed_by_journal.items()
        )
        message = (
            "%d lines FAILED across all batches. Failed journals: %s"
            % (len(all_failed), summary)
        )
        logger.error(message)
        raise EntryPostError(message)


def _journal_of(item: Dict[str, Any]) -> str:
    doc = item.get(BC_EXT_DOCUMENT_NO)
    if not doc:
        return item.get("id") or ""
    return doc.rsplit(EXT_DOCUMENT_NO_SEPARATOR, 2)[0]


def _http_failures(chunk: List[Dict[str, Any]], error: str) -> List[Dict[str, Any]]:
    return [
        {
            "id": line.get(BC_EXT_DOCUMENT_NO) or str(index + 1),
            "ext_document_no": line.get(BC_EXT_DOCUMENT_NO),
            "account_no": line.get("account_no"),
            "amount": line.get("amount"),
            "status": "http_error",
            "error": error,
        }
        for index, line in enumerate(chunk)
    ]


# ── Entry point ─────────────────────────────────────────────────────────────────

@singer.utils.handle_top_exception(logger)
def main() -> None:
    args = singer.utils.parse_args(REQUIRED_CONFIG_KEYS)
    config = args.config

    logger.info("Starting target-businesscentral.")

    bc_client = get_client(
        tenant_domain=config["tenant_domain"],
        client_id=config["client_id"],
        client_secret=config["client_secret"],
        environment=config["environment"],
        company_id=config["company_id"],
        timeout=config.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS),
    )

    try:
        upload(config, bc_client)
    finally:
        bc_client.close()

    logger.info("target-businesscentral finished.")


if __name__ == "__main__":
    main()
