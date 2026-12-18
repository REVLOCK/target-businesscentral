# target-businesscentral

A [Singer](https://www.singer.io/) / [hotglue](https://hotglue.xyz) target that reads `JournalEntries.csv` (or one `JournalEntries-<entityId>.csv` per entity), maps each row to a Business Central general journal line, and POSTs them to the Chargebee `$batch` API.

## Quick Start

1. Install

    ```bash
    pip install git+https://github.com/REVLOCK/target-businesscentral.git
    ```

2. Create the config file

   Create a JSON file called `config.json`. Its contents should look like:

   ```json
   {
       "tenant_domain": "<Azure AD tenant domain>",
       "client_id":     "<Azure AD app client ID>",
       "client_secret": "<Azure AD app client secret>",
       "environment":   "<Business Central environment>",
       "company_id":    "<Business Central company GUID>",
       "input_path":    "<directory with CSV files to upload>"
   }
   ```

3. Run the Target

    ```bash
    target-businesscentral --config config.json
    ```

## What it does

1. Reads every entity file `{input_path}/JournalEntries-<entityId>.csv`, or a single `JournalEntries.csv` when there are none (see [Input CSV](#input-csv)). All files are validated before anything is posted.
2. Loads field mappings from bundled `mapping_config.json` (or `mapping_config_path` if set).
3. Transforms each CSV row into a `bc_gj_lines` payload.
4. Groups lines by `Description` so the lines of one journal stay in a single HTTP call, unless there are more than 100 of them.
5. Numbers each line so its `ext_document_no` is unique: `<Description>_<n>_<run epoch>`, 35 characters at most.
6. POSTs chunks of up to 100 lines to the Business Central `$batch` API.

Business Central has a unique index on External Document No., so each line gets its own key built from the CSV `Description`, a counter, and the run's start time in Unix seconds, for example `202511 A/R_1_1765180000`, `202511 A/R_2_1765180000`. The counter runs per Description across all input files, starting at 1. The timestamp is taken once per run, so **rerunning the same file creates new keys and posts every line again**; Business Central will not reject it as a duplicate.

## Requirements

- Python 3.7.1+

## Configuration

Create a JSON config file (see `sample_config.json`).

### Required keys

| Key | Description | Example |
| --- | --- | --- |
| `tenant_domain` | Azure AD tenant domain | `contoso.onmicrosoft.com` |
| `client_id` | Azure AD app client ID | GUID |
| `client_secret` | Azure AD app client secret | secret |
| `environment` | Business Central environment name | `Sandbox_UK` |
| `company_id` | Business Central company GUID | GUID |
| `input_path` | Directory containing the `JournalEntries*.csv` files | `/path/to/data` |

### Optional keys

| Key | Default | Description |
| --- | --- | --- |
| `timeout_seconds` | `30` | HTTP timeout for auth and `$batch` |
| `mapping_config_path` | bundled `mapping_config.json` | Override the CSV → BC field mapping file |

## Input CSV

Input files are discovered the same way as in `target-sap`, which supports multi-entity sites:

1. Every `{input_path}/JournalEntries-<entityId>.csv`, in name order. `JournalEntries-default.csv` is skipped when entity files exist.
2. If there are no entity files, `{input_path}/JournalEntries.csv`.
3. If that doesn't exist either, `{input_path}/JournalEntries-default.csv`.

```
JournalEntries-teya-cz.csv   ->  read (entity teya-cz)
JournalEntries-teya-sk.csv   ->  read (entity teya-sk)
JournalEntries-default.csv   ->  skipped
```

Every file is loaded, validated and transformed before anything is posted, so a bad file stops the run without partially posting the others. Lines from all files are then batched and numbered together and posted to the same `company_id`, so `ext_document_no` stays unique across entities. The entity ID is only used in logs.

Required columns are derived from mappings with `"required": true`. With the bundled config those are:

| Column | Required | Notes |
| --- | --- | --- |
| `Transaction Date` | yes | Sent as both `posting_date` and `document_date` |
| `Description` | yes | Grouping key and `ext_document_no` base; truncated to 20 characters with a warning, then `_<n>_<run epoch>` is appended |
| `Journal Entry Id` | yes | Sent as the line `description` |
| `Account Number` | yes | Used for both `account_no` and `bal_account_no` |
| `Posting Type` | yes | `Debit` or `Credit` (case-insensitive) |
| `Amount` | yes | Magnitude; sign comes from `Posting Type` |
| `Currency` | yes | Sent as `currency_code` |
| `Customer Location` | no | Country dimension; missing or blank becomes `""` |

Missing required columns or an empty required cell fail the run (`TransformError`). The file is read as strings so account numbers stay `"400100"` rather than `"400100.0"`.

## Field mapping (`mapping_config.json`)

Mapping **data** lives in `src/target_businesscentral/mapping_config.json`. Mapping **code** is the handler registry in `mapping.py`. Operators can swap the JSON without a code change via `mapping_config_path`.

### CSV → Business Central

| BC field | Source | CSV column / rule |
| --- | --- | --- |
| `posting_date` | column | `Transaction Date` |
| `document_date` | column | `Transaction Date` |
| `ext_document_no` | column | `Description`; strip trailing `.0`; max 20 chars (warn on truncate); `number_journal_lines()` then appends `_<n>_<run epoch>`. Kept for grouping and failure logs; omitted from the `$batch` request body |
| `account_no` | column | `Account Number`; strip trailing `.0` |
| `bal_account_no` | column | same `Account Number` |
| `description` | column | `Journal Entry Id`, full and untruncated; strip trailing `.0`; max 100 chars (warn on truncate) |
| `amount` | signed_amount | `Amount`; Credit positive, Debit negative; uses `abs` then sign; rounded to 6 decimals |
| `currency_code` | column | `Currency` |
| `dim_country` | column | `Customer Location`, or `""` |
| `dim_project` | static | always `""` |

### Handlers

| `source` | Behaviour |
| --- | --- |
| `column` | Read a CSV column. Supports `required`, `default`, `value_map`, `max_length`, `warn_on_truncate`, `normalize` (`account` or `token`). |
| `static` | Constant `value` on every row. |
| `signed_amount` | Numeric amount + `sign_column`. Negate when the sign matches `negate_when` (bundled: `DEBIT`). |

Row errors are collected, logged, then raised as a single `TransformError`. An unknown `source` in the JSON raises `MappingConfigError`.

## API calls

Two HTTP steps.

### 1. Authenticate

```
POST https://login.microsoftonline.com/{tenant_domain}/oauth2/v2.0/token
Content-Type: application/x-www-form-urlencoded

grant_type=client_credentials
client_id=...
client_secret=...
scope=https://api.businesscentral.dynamics.com/.default
```

Stores a Bearer token (refreshed 60 seconds before expiry). A 401 on `$batch` triggers one re-auth and retry.

### 2. Post journal lines

```
POST https://api.businesscentral.dynamics.com/v2.0/{tenant_domain}/{environment}/api/Booksy/Chargebee/v1.0/$batch
Authorization: Bearer <token>
Content-Type: application/json
```

`Booksy/Chargebee` is the Business Central custom API publisher/name, not the Python package name.

Body (up to 100 items):

```json
{
  "requests": [
    {
      "method": "POST",
      "id": "1",
      "url": "companies({company_id})/bc_gj_lines",
      "headers": { "Content-Type": "application/json", "Accept": "application/json" },
      "body": {
        "posting_date": "...",
        "document_date": "...",
        "account_no": "...",
        "bal_account_no": "...",
        "description": "CB A/R GBP 202610 2026-12-08T08:35:10.280Z 1",
        "amount": 10.5,
        "currency_code": "USD",
        "dim_country": "",
        "dim_project": ""
      }
    }
  ]
}
```

Per-item HTTP `200`, `201`, or `204` is success. A `200` envelope with a missing, empty, or length-mismatched `responses` array is a hard failure.

### Retry policy

GL posting must not double-post.

| Response | Action |
| --- | --- |
| 401 | Re-authenticate once and retry |
| 429 | Retry with exponential backoff |
| ConnectionError | Retry with exponential backoff (request never reached the server) |
| Timeout | Do **not** retry |
| 5xx | Do **not** retry |

Failures are logged then raised (`TransformError`, `EntryPostError`, `AuthenticationError`, …) so Singer's `handle_top_exception` emits CRITICAL and hotglue surfaces the message.

## Code flow

```mermaid
flowchart TD
  config[config.json] --> main[main parse_args]
  main --> auth[OAuth token]
  main --> upload[upload]
  json[mapping_config.json] --> transform
  csv[JournalEntries CSV files] --> discover[discover_input_files]
  discover --> load[load_csv per file]
  load --> transform[transform_to_bc_lines]
  transform --> chunk[chunk by Description]
  chunk --> number[number_journal_lines]
  number --> batch[post_batch up to 100]
  auth --> batch
  batch --> bc[BC bc_gj_lines]
```

1. `main()` parses `--config` (`singer.utils.parse_args`).
2. `get_client()` authenticates immediately.
3. `upload()` loads mapping, then `discover_input_files()` finds the entity files (or the fallback file).
4. For each file, `load_csv()` validates columns and `transform_to_bc_lines()` applies handlers from `mapping_config.json`. All files are processed before anything is posted.
5. `chunk_journal_lines()` packs by Description without splitting it, max 100 lines per chunk. A single Description with more than 100 lines is split across consecutive batches (with a warning); its leftover lines can share the next batch with later ones.
6. `number_journal_lines()` sets `ext_document_no` to `<Description>_<n>_<run epoch>`, counting per 20-character Description base in posting order, so every key is unique. More than 999 lines for one base raises `TransformError`. The epoch is taken once per run, so rerunning the same file posts it again.
7. Each chunk is `post_batch()`. Remaining chunks still run after an HTTP failure; any failures then raise `EntryPostError`, listing failed lines per journal.
8. The HTTP session is closed in `finally`.

### Modules

| Path | Role |
| --- | --- |
| `src/target_businesscentral/__init__.py` | `main`, `discover_input_files`, `load_csv`, `chunk_journal_lines`, `number_journal_lines`, `upload` |
| `src/target_businesscentral/mapping.py` | Mapping engine (`column`, `static`, `signed_amount`) |
| `src/target_businesscentral/mapping_config.json` | CSV → BC field mappings |
| `src/target_businesscentral/client.py` | OAuth2 + `$batch` |
| `src/target_businesscentral/const.py` | Config keys, URLs, batch size |
| `src/target_businesscentral/exceptions.py` | `BusinessCentralError` hierarchy |
