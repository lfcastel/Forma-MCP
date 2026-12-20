# APS MCP Server for Claude

A [Model Context Protocol](https://modelcontextprotocol.io/) (MCP) stdio server that gives **Claude Code** access to your **Autodesk Construction Cloud (ACC)** environment via the **Autodesk Platform Services (APS) API** — the REST API that underlies ACC and Forma. Manage users, audit permissions, and explore projects through plain-language conversation.

---

## Prerequisites

- [uv](https://docs.astral.sh/uv/), which provides `uvx` to install and run the server (it fetches a suitable Python 3.11+ itself). No admin rights needed:
  - Windows: `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`
  - macOS / Linux: `curl -LsSf https://astral.sh/uv/install.sh | sh`
- [Claude Code](https://docs.anthropic.com/en/docs/claude-code) installed
- An **APS app** with a Client ID and Client Secret ([create one here](https://aps.autodesk.com/myapps))
- An Autodesk account with **Account Admin** access to your ACC hub

---

## Authentication

The server uses **two OAuth flows**, both backed by the same APS app credentials.

### 2-legged OAuth (client credentials)

Used for account-level operations that don't require a user context: listing all account users, looking up companies, resolving user lists for bulk operations.

- **How it works:** The server exchanges your Client ID + Secret directly for an access token. No browser login required. The token is cached in memory per process.
- **Required scope:** `account:read`
- **When it's used:** `list_account_users`, `list_project_companies`, `list_account_companies`, and the hub-directory write tools (`bulk_add_hub_users`, `bulk_add_hub_companies`, `deactivate_hub_users`, `deactivate_hub_companies`)

### 3-legged OAuth (user context)

Used for all project, folder, and permission operations — the API acts on behalf of *you*, the logged-in Autodesk user.

- **How it works:** On first use, a browser window opens automatically. You log in with your Autodesk account and grant consent (authorization code flow with PKCE and a `state` check). The refresh token is stored in your **OS keychain** (Windows Credential Manager / macOS Keychain / Secret Service) and the access token is kept in memory only (see [Security & credentials](#security--credentials)). It refreshes automatically; you only need to re-authorize after ~14 days of inactivity.
- **Required scopes:** `data:read`, `account:read`, `account:write` (for bulk user management tools), plus `data:search` for the fast `find_files` search. A login made before `data:search` was requested keeps working (the token is refreshed without it and `find_files` walks the folders instead); run `forma-mcp auth logout` once to log in again with it.
- **When it's used:** All navigation, folder, and permission tools; all bulk user write operations

---

## Setting up your APS app

### 1. Create the app

1. Go to [aps.autodesk.com/myapps](https://aps.autodesk.com/myapps) and click **Create App**.
2. Under **API access**, enable:
   - Data Management API
   - ACC Account Admin API
   - BIM 360 API
3. Add `http://localhost:8080/oauth/callback` as an allowed **Callback URL**.
4. Copy your **Client ID** and **Client Secret**.

### 2. Register the app as a Custom Integration in your ACC hub

Before the app can access your hub's data, an Account Admin must register it:

1. Open **ACC** and go to **Account Admin → Custom Integrations**.
2. Click **Add Custom Integration**.
3. Enter your **Client ID** and follow the prompts to link the app to your hub.

Without this step, API calls will return 403 errors even with valid credentials.

---

## Installation & configuration in Claude Code

No clone or virtualenv needed: `uvx` installs the server straight from this repo, pinned to a release tag, and runs it in an isolated environment.

**1. Store the client secret in your OS keychain** (once per machine — run it in a normal terminal; it prompts without echoing):

```bash
uvx --from git+https://github.com/lfcastel/Forma-MCP@v0.14.0 forma-mcp auth set-secret --client-id your_client_id
```

**2. Register the server with Claude Code.** Only the (non-secret) Client ID goes in the config:

```bash
claude mcp add forma-mcp --scope user \
  -e APS_CLIENT_ID=your_client_id \
  -- uvx --from git+https://github.com/lfcastel/Forma-MCP@v0.14.0 forma-mcp
```

Or add it by hand to `~/.claude.json`:

```json
"mcpServers": {
  "forma-mcp": {
    "type": "stdio",
    "command": "uvx",
    "args": ["--from", "git+https://github.com/lfcastel/Forma-MCP@v0.14.0", "forma-mcp"],
    "env": {
      "APS_CLIENT_ID": "your_client_id"
    }
  }
}
```

No keychain on the machine (e.g. a headless Linux box)? Add `FORMA_MCP_REQUIRE_KEYCHAIN=0` and put `APS_CLIENT_SECRET` in the `env` block. Since v0.14.0 the server is **keychain-only by default** and ignores `APS_CLIENT_SECRET` unless you opt out like this (upgrading with the secret in the config? Move it with `forma-mcp auth set-secret`; the startup message says so).

Restart Claude Code (or `/mcp` → reconnect), then run `claude mcp list`. `forma-mcp` should show as connected. The first tool call opens a browser for the Autodesk login.

### Hardened install (recommended for managed machines)

The plain install above resolves the *latest* compatible versions of the server's dependencies at install time. For a fully reproducible, reviewable install, pin **both** the server and its dependency set:

```bash
claude mcp add forma-mcp --scope user \
  -e APS_CLIENT_ID=your_client_id \
  -- uvx -c https://raw.githubusercontent.com/lfcastel/Forma-MCP/<commit-sha>/constraints.txt \
         --from git+https://github.com/lfcastel/Forma-MCP@<commit-sha> forma-mcp
```

- **`@<commit-sha>`** — a full 40-character commit hash is immutable. Release tags (`v*`) are also protected on GitHub (a ruleset blocks moving or deleting them), but a commit hash doesn't depend on repository settings. `git ls-remote https://github.com/lfcastel/Forma-MCP refs/tags/v0.4.0` prints a tag's commit.
- **`-c …/constraints.txt`** — pins every direct *and* transitive dependency to an exact version (generated with `uv pip compile --universal --generate-hashes` and a 14-day cooling-off window, so no freshly published release is ever picked up). CI installs this exact set and scans it with `pip-audit` on every change. Note: `uvx` enforces the *versions* in a constraints file but not its hashes; for a **hash-verified** install use a venv: `uv pip install --require-hashes -r constraints.txt && uv pip install --no-deps git+https://github.com/lfcastel/Forma-MCP@<commit-sha>`.

### Read-only mode (for testers)

Add `--read-only` to let someone explore the server without being able to change anything:

```bash
claude mcp add forma-mcp-readonly --scope user \
  -e APS_CLIENT_ID=your_client_id \
  -- uvx --from git+https://github.com/lfcastel/Forma-MCP@v0.14.0 forma-mcp --read-only
```

(or `"args": [..., "forma-mcp", "--read-only"]`, or `FORMA_MCP_READ_ONLY=1` in the `env` block). The server then requests **read scopes only**: `data:read data:search account:read` for the browser login and `account:read` for the app token. Autodesk itself rejects every write with a 403, whichever tool is called. All tools stay listed: reads, searches, audits and bulk-tool **dry runs** work normally, and write calls fail with an error.

- The read-only login is **stored separately** from a normal login (its own keychain entry, or `tokens.readonly.json` without a keychain), so an earlier full-access login is never reused. The first read-only call opens a browser login of its own.
- `forma-mcp auth status --read-only` / `auth logout --read-only` act on the read-only login; without the flag they act on the normal one.
- The server prints `READ-ONLY mode` on stderr at startup, and `auth status` shows the active mode and scopes.

> **A safety net, not access control.** The flag lives in the user's own MCP config, so anyone can remove it and log in with full access. To make sure a tester *can't* change data, give them view-only permissions in ACC: a token never exceeds the signed-in user's ACC permissions, whatever its scopes. The exception is the 2-legged (app) token: it acts as the app, not the user, so ACC permissions don't limit it. In a normal install it can still write to the account directory; only read-only mode narrows it.

**Upgrading:** change the tag (`@v0.14.0` → the new release) in the command or config and reconnect. Releases are listed on the repo's **Tags** page. To try an unreleased branch, use `@<branch-name>` instead of a tag.

**Always the latest (unpinned):** drop the `@<tag>` to track `main` — every merged PR, including changes not yet tagged as a release. There is no `@latest` ref; omitting the tag is how you get it. Add `--refresh` so uv checks for a newer `main` each time the server starts (otherwise it may keep reusing the cached build):

```bash
claude mcp add forma-mcp --scope user \
  -e APS_CLIENT_ID=your_client_id \
  -- uvx --refresh --from git+https://github.com/lfcastel/Forma-MCP forma-mcp
```

or in `~/.claude.json`: `"args": ["--refresh", "--from", "git+https://github.com/lfcastel/Forma-MCP", "forma-mcp"]`. Pin a tag instead when you want everyone on the same reproducible build.

> **`mcp` is pinned to the 1.x line** (`mcp>=1.30.0,<2`). The MCP Python SDK 2.0 removed the low-level `Server.list_tools()` / `Server.call_tool()` decorator API this server is built on, so a 2.x install fails at import with `'Server' object has no attribute 'list_tools'`. Don't bump the pin without porting the server.

### Optional environment variables

Add these to the `-e` flags or the `env` block as needed.

`FORMA_MCP_HOME` (optional, default `~/.forma-mcp`) is the per-user data directory; see [Data directory](#data-directory).

`APS_CLIENT_SECRET` (optional, only together with `FORMA_MCP_REQUIRE_KEYCHAIN=0`) supplies the client secret directly instead of the OS keychain; it then takes precedence. Because that usually means the secret sits in plain text in the MCP config, the server prints a **warning** at startup (and `forma-mcp auth status` shows it) when the env var is set but ignored (keychain-only mode), or used although a keychain is available.

`APS_CALLBACK_PORT` (optional, default `8080`) is the local port of the browser-login callback. Change it only if 8080 is taken, and register `http://localhost:<port>/oauth/callback` as a callback URL on your APS app (it must match exactly).

**Keychain-only mode is the default** (since v0.14.0): `APS_CLIENT_SECRET` is ignored, so the secret can only come from the OS keychain, and the refresh token is never written to a plaintext file — if no keychain is usable it is kept in memory for that process only. `FORMA_MCP_REQUIRE_KEYCHAIN=0` (optional, only for a machine with no usable OS keychain, e.g. headless Linux or a container) opts out: `APS_CLIENT_SECRET` is then accepted and the refresh token falls back to an owner-only `tokens.json` in the data directory. `FORMA_MCP_KEYRING=0` turns the keychain off entirely (combine it with the opt-out).

`FORMA_MCP_READ_ONLY=1` (optional) is **read-only mode**, the same as the `--read-only` flag; see [Read-only mode](#read-only-mode-for-testers).

`APS_RATE_HEADROOM` (optional, default `0.8`) is the fraction of each published APS rate limit the server allows itself — lower it if the same APS client ID is shared by several people/sessions; `APS_RATE_LIMITING=0` switches the client-side pacing off entirely (see Known Limitations).

`APS_ROLE_CACHE` (optional) points at a `role_id_cache.json` mapping every hub role **name → UUID**, so you can assign a role **by name even when no member holds it yet** (an unused role is otherwise invisible — ACC has no project-roles catalog API). The same file is read in reverse (UUID → name) to **label role columns in `export_permission_matrix`** when the permissions endpoint returns a role with no inline name. Without the env var the server looks for `role_id_cache.json` in the data directory (`~/.forma-mcp/`), then next to `aps_mcp.py` (repo clone), then under `~/.claude/skills/aps/`. Build/refresh the file from a Data Connector export (`create_role_data_export` → `get_data_connector_requests`). It contains real role UUIDs, so it's **gitignored** — keep it local.

### Data directory

The server keeps its per-user state in `~/.forma-mcp/` (override with `FORMA_MCP_HOME`), **not** next to the code, because `uvx` can rebuild its cached environment at any time:

| File | Contents |
|------|----------|
| `tokens.json` | Only when no OS keychain is available: the 3-legged refresh token, owner-only. Normally absent — the token lives in the keychain |
| `audit_logs/` | Timestamped audit CSVs written by the bulk tools when run live |
| `role_id_cache.json` | Optional role-name cache (see `APS_ROLE_CACHE` above) |
| `data_connector/<job_id>/` | Extract ZIP + unpacked CSV tables from `get_data_request_results` (owner-only) |
| `file_attributes/` | Full file-register CSVs written by `get_file_attributes` for large runs (owner-only) |
| `downloads/` | Files fetched by `download_file`, saved as `<name>.v<N>.<ext>` (owner-only; re-downloading a version overwrites it) |

Upgrading from v0.2.x or a repo-clone install? An existing plaintext `tokens.json` (in `~/.forma-mcp/` or next to `aps_mcp.py`) is moved into the OS keychain on first use and the file is deleted.

### Running from a clone (development)

```bash
git clone https://github.com/lfcastel/Forma-MCP.git
cd Forma-MCP
python -m venv .venv

# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

pip install -e ".[dev]"
```

Then point the MCP config at the clone: either `"command": "uvx", "args": ["--from", "/path/to/Forma-MCP", "forma-mcp"]`, or the venv directly with `"command": "/path/to/Forma-MCP/.venv/Scripts/python.exe", "args": ["/path/to/Forma-MCP/aps_mcp.py"]`.

**Windows paths** in the JSON config: use forward slashes or escaped backslashes (e.g. `C:/Users/YourName/Documents/Forma-MCP`).

---

## Tools reference

### Navigation & file exploration

| Tool | What it does | Auth |
|------|-------------|------|
| `list_hubs` | List all ACC / BIM360 hubs on your account | 3-legged |
| `list_projects` | List all projects in a hub | 3-legged |
| `resolve_project` | Resolve a project from a name, ID (`b.xxx`/bare UUID), or ACC URL → project + owning hub in one call | 2-legged (ID/URL) / 3-legged (name) |
| `list_top_folders` | List top-level folders in a project | 3-legged |
| `list_folder_contents` | List files and subfolders at a given path | 3-legged |
| `rename_folder` | Rename a folder by its display-name path | 3-legged |
| `rename_file` | Rename a file by creating a new version (no re-upload) | 3-legged |
| `create_folder` | Create a new folder inside an existing parent folder | 3-legged |
| `move_file` | Move a file into another folder (changes its parent; no re-upload) | 3-legged |
| `move_folder` | Move a folder (and its contents) into another parent folder | 3-legged |
| `find_files` | Search for files by name across a project (or a `folder_path`). Uses Autodesk's server-side folder search when the login has `data:search` (one call instead of one per folder), and walks every folder otherwise; `method` (`auto`/`search`/`walk`) forces one, `include_paths: false` skips rebuilding folder paths. The response's `method` says which ran | 3-legged (+ `data:search` for the fast path) |
| `list_all_files` | Recursively list **every** file in a project (or a folder + subfolders) with full paths | 3-legged |
| `list_deleted_items` | Audit **soft-deleted (hidden)** files and folders in a folder or the whole project: full path, id, last-modified (usually the deletion) and creator; also reports the contents of deleted folders (`deleted_via`: `self` / `parent_folder`). Read-only, no restore | 3-legged |
| `export_deliverables_manifest` | Compact **filename-only** recursive list (deduped, sorted, no metadata) for cross-checking against an external deliverable list | 3-legged |
| `get_file_attributes` | Current Docs metadata per file: **revision**, **review/approval status**, title/number, **created** (version added at/by — unlike `last_modified`, not moved by attribute-only edits) and **last modified** at/by, and every filled-in **custom attribute** (e.g. status S0/A2) — by folder (optionally recursive), item ids, version URNs, or **the whole project** (no selector = full file register); above 200 files the rows go to a CSV in `~/.forma-mcp/file_attributes/` with per-attribute missing counts (`output`: auto/json/csv; up to 20 000 files); `include_definitions` adds the folder's full attribute catalogue | 3-legged |
| `download_file` | Download a file's contents (latest or a given version) to `~/.forma-mcp/downloads/` so the agent can read it locally — e.g. an Excel tracker or a PDF; by `folder_path`+`file_name`, `item_id` or `version_urn`; size-capped (`max_size_mb`, default 200) and SHA-1-verified | 3-legged |
| `find_folder` | Search for folders by name across a project | 3-legged |
| `delete_folder` | Soft-delete (hide) an empty folder | 3-legged |
| `find_recent_activity` | Show files modified since a given date | 3-legged |

### User & member management

| Tool | What it does | Auth |
|------|-------------|------|
| `list_project_members` | List all members of a project with their roles | 3-legged |
| `list_account_users` | List all users in the ACC account | 2-legged |
| `list_project_roles` | List all roles defined in a project | 3-legged |
| `list_project_companies` | List companies linked to a project | 2-legged |
| `list_account_companies` | List every company in the hub's directory (account-level) with id, trade, status | 2-legged |

### Permissions

| Tool | What it does | Auth |
|------|-------------|------|
| `export_permission_matrix` | Export a full permission matrix for a folder tree (role columns labelled from the permissions endpoint, falling back to `role_id_cache.json` for nameless/empty roles) | 3-legged |
| `apply_permission_changes` | Apply batched permission changes to folders | 3-legged |

### Role & data export (Data Connector)

| Tool | What it does | Auth |
|------|-------------|------|
| `create_role_data_export` | Trigger a Data Connector `admin` export to resolve the full project-roles catalog (id ↔ name, **empty roles included**) — for assigning users to an unused role or labelling `export_permission_matrix` | 3-legged |
| `get_data_connector_requests` | Poll & download a completed Data Connector export; returns the `role_id → name` map | 3-legged |
| `create_data_request` | Start a one-time Data Connector extract for up to 50 projects of one hub, choosing the `service_groups` the question needs (`admin`, `issues`, `reviews`, `rfis`, `submittalsacc`, `activities` + date range, …). Needs `data:create` (**not in read-only mode**) and project-admin rights; 24 jobs/hub/day | 3-legged |
| `get_data_request_results` | Wait for the request's job, download the extract and unpack its CSV tables to `~/.forma-mcp/data_connector/<job_id>/`; returns table names, paths, row counts and columns (not the data) | 3-legged |

### Bulk user management

| Tool | What it does | Auth |
|------|-------------|------|
| `bulk_assign_users` | Add a list of users to one or more projects with specified role(s) | 3-legged + `account:write` |
| `update_user_roles` | Update the role(s) of existing project members | 3-legged + `account:write` |
| `remove_users_from_projects` | Remove users from one or more projects. An empty `project_names` covers every project in **one** hub (the response's `scope.hubs_scanned` says which); add `all_hubs: true` for a full offboarding across every hub you can see | 3-legged + `account:write` |
| `clone_user_access` | Copy one user's full project access (all roles) to another user | 3-legged + `account:write` |
| `bulk_assign_company_users` | Add all members of an ACC company to a project | 3-legged + `account:write` |

### Hub-level directory & onboarding

| Tool | What it does | Auth |
|------|-------------|------|
| `bulk_add_hub_users` | Onboard users to the hub in bulk, each with a company (required) + optional default role; idempotent (`already_exists`) | 2-legged (`account:write`) |
| `bulk_add_hub_companies` | Import partner companies into the hub directory (name + trade required); idempotent (`already_exists`) | 2-legged (`account:write`) |
| `deactivate_hub_users` | Soft-offboard hub users (`status: inactive`; the API has no hard delete) | 2-legged (`account:write`) |
| `deactivate_hub_companies` | Deactivate companies in the hub directory (`status: inactive`) | 2-legged (`account:write`) |

### Bulk folder operations

| Tool | What it does | Auth |
|------|-------------|------|
| `bulk_list_folder_contents` | Audit engine (read-only): list the immediate contents of many folders — or of every subfolder of one parent — in a single call, returning subfolders (name + id) and files | 3-legged |
| `audit_folder_naming_standards` | Naming-convention audit (read-only): walk a folder subtree (or the whole project) and report which naming standard each folder enforces, grouped by standard, and flag the folders with none | 3-legged |
| `bulk_create_folders` | Idempotent batch create: `{parent, name}` items; `skip_if_exists` (default) reports `exists` instead of duplicating | 3-legged |
| `bulk_delete_folders` | File-safe batch soft-delete: never deletes a folder with any file in its subtree — reports it as `skipped_has_files` with `file_count` + `sample_files` | 3-legged |
| `bulk_move_files` | Batch-move files into new folders (no re-upload); idempotent (`already_there`); C4R models that 403 are reported `skipped_unmovable` | 3-legged |
| `bulk_move_folders` | Batch-move folders (with contents) under new parents; idempotent (`already_there`) | 3-legged |

#### Output verbosity — `response_detail`

| Value | Returns |
|-------|---------|
| `full` | Every row (legacy behaviour — nothing dropped). |
| `changes` *(default)* | Summary + only the rows that need attention — moves keep `error` / `skipped_unmovable` / `not_found`; deletes keep `skipped_has_files` / `error`; the contents audit keeps only folders with files or subfolders; the naming-standards audit keeps only folders with no standard. The success/no-op noise (`moved`, `already_there`, `deleted`, empty folders, folders that already have a standard) is dropped. |
| `summary` | Only the summary counts — the per-item `results` array is omitted. **Failures are never lost:** any locked/unmovable/stuck row (or no-standard folder) is still surfaced under a small `failures` array (and the contents audit's separate `errors` array is always present). |

### Issues

| Tool | What it does | Auth |
|------|-------------|------|
| `list_issues` | List issues (pushpin + general) with common filters (status, search, assignee, dates, type/subtype, linked file URN, deleted); auto-paginates; `fields` slims each row | 3-legged |
| `get_issue` | Get one issue by `issue_id` (UUID) or `display_id` (the friendly number) | 3-legged |
| `create_issue` | Create an issue — requires `title`, `issue_subtype_id`, `status`; posts immediately | 3-legged (`data:write`) |
| `update_issue` | Update an issue (edit fields, change status, reassign) by `issue_id`/`display_id`; posts only the fields you supply | 3-legged (`data:write`) |
| `list_issue_types` | List issue categories + their types (subtypes) with 3-char codes — source of a valid `issue_subtype_id` and the key to decode type UUIDs | 3-legged |
| `list_issue_attribute_definitions` | List project custom fields (id, title, dataType, dropdown options) | 3-legged |
| `list_issue_attribute_mappings` | List which custom fields are assigned to which categories/types | 3-legged |

---

### Approval workflows

| Tool | What it does | Auth |
|------|-------------|------|
| `list_workflows` | List approval workflows; filter by `status` (ACTIVE default / INACTIVE) or `initiator`; `sort`; auto-paginates | 3-legged |
| `get_workflow` | Get one workflow by `workflow_id` (UUID) or `name` | 3-legged |
| `create_workflow` | Create a workflow — `name` + `steps` required; posts immediately (no `dry_run`) | 3-legged (`data:write`) |
| `bulk_create_workflows` | Create many workflows from a list of specs (the Excel batch); `dry_run` default, audit CSV, bounded concurrency, per-row results | 3-legged (`data:write`) |

### File reviews

| Tool | What it does | Auth |
|------|-------------|------|
| `list_reviews` | List file reviews (instances started from a workflow); filter by `status` (OPEN/CLOSED/VOID/FAILED), `workflow_id`/`workflow_name`, `name`, `sequence_id`, date ranges (`created_at`, `updated_at`, `finished_at`, `current_step_due_date`, `approved_at`, `archived_at` as `start..end`), next-action user/role/company, `approved_by`, `archived`; `sort`; auto-paginates. Archived reviews are hidden unless `archived=true` | 3-legged |
| `get_review` | Get one review by `review_id` (UUID) or `sequence_id` (the UI number); `include` any of `progress` (per-step state, who acted, notes), `versions` (files in the latest round with approval status, filterable by `approve_status` label) and `workflow` (the workflow snapshot the review used) | 3-legged |
| `create_review` | Start a review from an existing workflow (`workflow_id` or `workflow_name`) on files given as raw version URNs (`file_versions`) and/or `files: [{folder_path, file_name}]` (→ latest version); optional `notes`; per-review overrides `step_reviewers` (replace a step's default reviewers — step by `step_id` or `step_name`, reviewers by name/email/role/company, resolved like `create_workflow`) and `copy_to_folder` (path or URN for approved copies); raw `workflow_options` for advanced use. Posts immediately and notifies reviewers — `dry_run=true` returns the resolved body | 3-legged (`data:write`) |

### RFIs

| Tool | What it does | Auth |
|------|-------------|------|
| `list_rfis` | List RFIs via `POST search:rfis`: free-text `search`, `status` (US or EMEA workflow statuses), assignee/creator, `due_date` (date or `start..end`), priority, discipline, category, RFI type, official-response status, `include_hidden`; `sort_by`/`sort_order`; `fields` slims each row; auto-paginates (200/page) | 3-legged |
| `get_rfi` | Get one RFI by `rfi_id` or `custom_identifier` (the RFI number) with responses, attachments and `permittedActions` (allowed transitions, required attributes, allowed assignees); comments included by default | 3-legged |
| `list_rfi_types` | RFI types with defaults and allowed values (priority, discipline, category, impacts, `dueDateOffset`) plus, by default, `users/me` (your `workflowType` and whether you may create RFIs) | 3-legged |
| `create_rfi` | Create an RFI — requires `title`, `status`; assignees/watchers/co-reviewers as Autodesk IDs; posts immediately | 3-legged (`data:write`) |
| `update_rfi` | Update fields or transition an RFI (by `rfi_id`/`custom_identifier`); close with `official_response` + `official_response_status`; posts only supplied fields | 3-legged (`data:write`) |
| `add_rfi_comment` | Add a comment to an RFI; posts immediately | 3-legged (`data:write`) |

### Submittals

| Tool | What it does | Auth |
|------|-------------|------|
| `list_submittals` | List submittal items with `search`, title, `state_id`, `status_id`, spec, package, item type, manager, subcontractor, ball-in-court user, due date; `sort`; auto-paginates (50/page) | 3-legged |
| `get_submittal` | Get one item with `allowed_transitions` (the states *you* may move it to now, and each one's required fields); by default with its review steps and their tasks; optionally `include_revisions` and `include_attachments` | 3-legged |
| `list_submittal_types` | Item types plus (by default) review responses — reference data for create/update and decoding | 3-legged |
| `list_submittal_specs` | Spec sections (identifier, title, UUID); `search`, `identifier` | 3-legged |
| `list_submittal_packages` | Submittal packages (read-only in the API); `package_id` returns one | 3-legged |
| `create_submittal` | Create an item — requires `title`, `type_id`, `spec_id`, `state_id` (`draft`, `sbc-1`, `mgr-1`; the state decides which other fields are required); `manager_type`/`subcontractor_type` as `user`/`company`/`role`; posts immediately | 3-legged (`data:write`) |
| `update_submittal` | Update an item's fields (not its workflow state); posts immediately | 3-legged (`data:write`) |
| `transition_submittal` | Move an item through the workflow (`sbc-1` waiting for submission → `mgr-1` submitted → `rev` in review → `mgr-2` reviewed → `sbc-2` closed, or `void`). **Pre-checks** the item's live permitted actions: a transition you may not make, or a missing required field (e.g. `manager` when submitting, the final `response` when closing), returns the allowed options and posts nothing. Final response by name (`response: "Approved"`) or id; `mail_note`, `step_due_date` | 3-legged (`data:write`) |
| `submit_submittal_review` | As a reviewer, submit your response (by name or id, plus comment) on your open review task — found automatically (the task where you hold the close action); ACC advances the item when the last task is done | 3-legged (`data:write`) |

### Transmittals & file packages (Docs)

| Tool | What it does | Auth |
|------|-------------|------|
| `list_transmittals` | List the project's transmittals (sequence id, title, status, sender, recipients, document count) — the API is read-only | 3-legged |
| `get_transmittal` | One transmittal with its `documents` (file versions), `recipients` and `folders` (choose with `include`) | 3-legged |
| `list_file_packages` | List Docs file packages; with `package_id`, list the files (resources) in that package — read-only API | 3-legged |

---

## Tools & API endpoints

All tools grouped by function, with the APS API endpoints each one calls.

```mermaid
flowchart LR
    classDef tool fill:#F0F4FF,stroke:#6C8EBF,color:#333
    classDef get fill:#1A6FAF,stroke:#145A8B,color:#fff
    classDef post fill:#1E7E34,stroke:#155724,color:#fff
    classDef patch fill:#E67E22,stroke:#CA6F1E,color:#fff
    classDef del fill:#C0392B,stroke:#962D22,color:#fff

    subgraph NAV["Navigation & Files · 3-legged OAuth"]
        T1(list_hubs)
        T2(list_projects)
        T38(resolve_project)
        T3(list_top_folders)
        T4(list_folder_contents)
        T20(rename_folder)
        T21(rename_file)
        T22(create_folder)
        T25(move_file)
        T26(move_folder)
        T5(find_recent_activity)
        T6(find_files)
        T39(list_all_files)
        T77(list_deleted_items)
        T40(export_deliverables_manifest)
        T74(get_file_attributes)
        T73(download_file)
        T23(find_folder)
        T24(delete_folder)
    end

    subgraph UMEM["User & Member Info · 3-legged + 2-legged"]
        T7(list_project_members)
        T8(list_account_users)
        T9(list_project_roles)
        T10(list_project_companies)
        T33(list_account_companies)
    end

    subgraph PERMS["Permissions · 3-legged OAuth"]
        T11(export_permission_matrix)
        T12(apply_permission_changes)
    end

    subgraph ROLES["Role & Data Connector export · 3-legged OAuth"]
        T13(create_role_data_export)
        T14(get_data_connector_requests)
        T75(create_data_request)
        T76(get_data_request_results)
    end

    subgraph BULK["Bulk User Management · 3-legged + account:write · dry_run=true by default"]
        T15(bulk_assign_users)
        T16(update_user_roles)
        T17(remove_users_from_projects)
        T18(clone_user_access)
        T19(bulk_assign_company_users)
    end

    subgraph HUBDIR["Hub Directory & Onboarding · 2-legged account:write · dry_run=true by default"]
        T34(bulk_add_hub_users)
        T35(bulk_add_hub_companies)
        T36(deactivate_hub_users)
        T37(deactivate_hub_companies)
    end

    subgraph BULKF["Bulk Folder Ops · 3-legged OAuth · dry_run=true by default"]
        T27(bulk_list_folder_contents)
        T28(bulk_create_folders)
        T29(bulk_delete_folders)
        T30(bulk_move_files)
        T31(bulk_move_folders)
        T32(audit_folder_naming_standards)
    end

    subgraph ISSUES["Issues · 3-legged OAuth · x-ads-region: EMEA"]
        T41(list_issues)
        T42(create_issue)
        T43(list_issue_types)
        T44(list_issue_attribute_definitions)
        T45(list_issue_attribute_mappings)
        T46(get_issue)
        T47(update_issue)
    end

    subgraph WORKFLOWS["Approval workflows · Reviews · 3-legged OAuth · x-ads-region: EMEA"]
        T48(list_workflows)
        T49(get_workflow)
        T50(create_workflow)
        T51(bulk_create_workflows)
    end

    subgraph REVIEWS["File reviews · Reviews · 3-legged OAuth · x-ads-region: EMEA"]
        T52(list_reviews)
        T53(get_review)
        T54(create_review)
    end

    subgraph RFIS["RFIs · 3-legged OAuth · x-ads-region: EMEA"]
        T55(list_rfis)
        T56(get_rfi)
        T57(list_rfi_types)
        T58(create_rfi)
        T59(update_rfi)
        T60(add_rfi_comment)
    end

    subgraph SUBM["Submittals · 3-legged OAuth · x-ads-region: EMEA"]
        T61(list_submittals)
        T62(get_submittal)
        T63(list_submittal_types)
        T64(list_submittal_specs)
        T65(list_submittal_packages)
        T66(create_submittal)
        T67(update_submittal)
        T71(transition_submittal)
        T72(submit_submittal_review)
    end

    subgraph TRANS["Transmittals & file packages · 3-legged OAuth · read-only"]
        T68(list_transmittals)
        T69(get_transmittal)
        T70(list_file_packages)
    end

    E1["GET /project/v1/hubs"]
    E2["GET /project/v1/hubs/{hub}/projects"]
    E3["GET /project/v1/.../projects/{p}/topFolders"]
    E4["GET /data/v1/projects/{p}/folders/{f}/contents"]
    E5["GET /construction/admin/v1/projects/{p}/users"]
    E6["GET /hq/v1/accounts/{a}/users"]
    E7["GET /projects/{p}/users"]
    E8["GET /hq/v1/accounts/{a}/projects/{p}/companies"]
    E9["GET /bim360/docs/v1/.../folders/{f}/permissions"]
    E10["POST .../permissions:batch-create"]
    E11["POST .../permissions:batch-delete"]
    E12["POST /data-connector/v1/accounts/{a}/requests"]
    E13["GET .../requests/{r}/jobs + ZIP download"]
    E14["POST /construction/admin/v2/projects/{p}/users:import"]
    E15["PATCH /construction/admin/v1/projects/{p}/users/{u}"]
    E16["DELETE /construction/admin/v1/projects/{p}/users/{u}"]
    E17["PATCH /data/v1/projects/{p}/folders/{f}"]
    E18["POST /data/v1/projects/{p}/versions?copyFrom=..."]
    E19["POST /data/v1/projects/{p}/folders"]
    E20["PATCH /data/v1/projects/{p}/items/{i}"]
    E21["GET /data/v1/projects/{p}/folders/{f}"]
    E22["GET /construction/admin/v1/accounts/{a}/companies"]
    E23["POST /hq/v1/accounts/{a}/users/import"]
    E24["POST /hq/v1/accounts/{a}/companies/import"]
    E25["PATCH /hq/v1/accounts/{a}/users/{u}"]
    E26["PATCH /hq/v1/accounts/{a}/companies/{c}"]
    E27["GET /construction/admin/v1/projects/{p}?fields=accountId,name,platform"]
    E28["GET /construction/issues/v1/projects/{p}/issues"]
    E29["POST /construction/issues/v1/projects/{p}/issues"]
    E30["GET /construction/issues/v1/projects/{p}/issue-types"]
    E31["GET /construction/issues/v1/projects/{p}/issue-attribute-definitions"]
    E32["GET /construction/issues/v1/projects/{p}/issue-attribute-mappings"]
    E33["GET /construction/issues/v1/projects/{p}/issues/{i}"]
    E34["PATCH /construction/issues/v1/projects/{p}/issues/{i}"]
    E35["GET /construction/reviews/v1/projects/{p}/workflows"]
    E36["GET /construction/reviews/v1/projects/{p}/workflows/{w}"]
    E37["POST /construction/reviews/v1/projects/{p}/workflows"]
    E38["GET /construction/reviews/v1/projects/{p}/reviews"]
    E39["GET /construction/reviews/v1/projects/{p}/reviews/{r}"]
    E40["GET /construction/reviews/v1/projects/{p}/reviews/{r}/progress · /versions · /workflow"]
    E41["POST /construction/reviews/v1/projects/{p}/reviews"]
    E42["POST /construction/rfis/v3/projects/{p}/search:rfis"]
    E43["GET /construction/rfis/v3/projects/{p}/rfis/{r} · /comments"]
    E44["GET /construction/rfis/v3/projects/{p}/rfi-types · /users/me"]
    E45["POST /construction/rfis/v3/projects/{p}/rfis · /rfis/{r}/comments"]
    E46["PATCH /construction/rfis/v3/projects/{p}/rfis/{r}"]
    E47["GET /construction/submittals/v2/projects/{p}/items · /items/{i} · /steps · /tasks · /revisions · /attachments"]
    E48["GET /construction/submittals/v2/projects/{p}/item-types · /responses · /specs · /packages"]
    E49["POST /construction/submittals/v2/projects/{p}/items"]
    E50["PATCH /construction/submittals/v2/projects/{p}/items/{i}"]
    E51["GET /construction/transmittals/v1/projects/{p}/transmittals · /{t}/documents · /recipients · /folders"]
    E52["GET /construction/packages/v1/projects/{p}/packages · /{k}/resources"]
    E53["POST /construction/submittals/v2/projects/{p}/items/{i}:transition"]
    E54["POST /construction/submittals/v2/projects/{p}/items/{i}/steps/{s}/tasks/{t}:close"]
    E55["GET /data/v1/projects/{p}/items/{i}/tip · /versions · /versions/{v}"]
    E56["GET /oss/v2/buckets/{b}/objects/{o}/signeds3download → signed S3 URL (no auth)"]
    E57["POST /bim360/docs/v1/projects/{p}/versions:batch-get · GET .../folders/{f}/custom-attribute-definitions"]

    T1 --> E1
    T2 --> E2
    T38 --> E27
    T38 --> E1
    T38 --> E2
    T3 --> E3
    T4 --> E4
    T20 --> E17
    T21 --> E18
    T22 --> E19
    T25 --> E20
    T26 --> E17
    T5 --> E4
    T6 --> E4
    T39 --> E3
    T39 --> E4
    T77 --> E3
    T77 --> E4
    T40 --> E3
    T40 --> E4
    T23 --> E4
    T24 --> E17

    T7 --> E5
    T7 --> E6
    T8 --> E6
    T9 --> E7
    T10 --> E8

    T11 --> E9
    T12 --> E10
    T12 --> E11

    T13 --> E12
    T14 --> E13

    T15 --> E5
    T15 --> E14
    T16 --> E15
    T17 --> E16
    T18 --> E5
    T18 --> E14
    T19 --> E5
    T19 --> E6
    T19 --> E14

    T33 --> E22
    T34 --> E22
    T34 --> E6
    T34 --> E23
    T35 --> E22
    T35 --> E24
    T36 --> E6
    T36 --> E25
    T37 --> E22
    T37 --> E26

    T27 --> E4
    T28 --> E4
    T28 --> E19
    T29 --> E4
    T29 --> E17
    T30 --> E4
    T30 --> E20
    T31 --> E4
    T31 --> E17
    T32 --> E3
    T32 --> E4
    T32 --> E21

    T41 --> E28
    T42 --> E29
    T43 --> E30
    T44 --> E31
    T45 --> E32
    T46 --> E33
    T47 --> E34

    T48 --> E35
    T49 --> E35
    T49 --> E36
    T50 --> E37
    T50 --> E5
    T50 --> E8
    T51 --> E37
    T51 --> E5
    T51 --> E8

    T52 --> E38
    T52 --> E35
    T53 --> E38
    T53 --> E39
    T53 --> E40
    T54 --> E35
    T54 --> E41
    T55 --> E42
    T56 --> E42
    T56 --> E43
    T57 --> E44
    T58 --> E45
    T59 --> E46
    T60 --> E45
    T61 --> E47
    T62 --> E47
    T63 --> E48
    T64 --> E48
    T65 --> E48
    T66 --> E49
    T67 --> E50
    T68 --> E51
    T69 --> E51
    T70 --> E52
    T71 --> E47
    T71 --> E53
    T72 --> E47
    T72 --> E54
    T73 --> E4
    T73 --> E55
    T73 --> E56
    T74 --> E4
    T74 --> E57
    T75 --> E12
    T76 --> E13

    class T1,T2,T3,T4,T5,T6,T7,T8,T9,T10,T11,T12,T13,T14,T15,T16,T17,T18,T19,T20,T21,T22,T23,T24,T25,T26,T27,T28,T29,T30,T31,T32,T33,T34,T35,T36,T37,T38,T39,T40,T41,T42,T43,T44,T45,T46,T47,T48,T49,T50,T51,T52,T53,T54,T55,T56,T57,T58,T59,T60,T61,T62,T63,T64,T65,T66,T67,T68,T69,T70,T71,T72,T73,T74,T75,T76,T77 tool
    class E1,E2,E3,E4,E5,E6,E7,E8,E9,E13,E21,E22,E27,E28,E30,E31,E32,E33,E35,E36,E38,E39,E40,E43,E44,E47,E48,E51,E52,E55,E56 get
    class E57 post
    class E10,E11,E12,E14,E18,E19,E23,E24,E29,E37,E41,E42,E45,E49,E53,E54 post
    class E15,E17,E20,E25,E26,E34,E46,E50 patch
    class E16 del
```

| Colour | HTTP method |
|--------|------------|
| Blue | GET — read only |
| Green | POST — create / bulk import |
| Orange | PATCH — update |
| Red | DELETE — remove |
| Light blue | MCP tool node |

---

## Example prompts

### Navigation & search

```
List all my ACC hubs
Show all projects in my hub
Show all projects in the "My Company - EU Hub" hub
Resolve https://acc.autodesk.eu/docs/files/projects/<project-id> — which hub is it in?
List the top folders of project b.<project-id> (paste the ID, no hub name needed)
What are the top folders in "Northgate Tower"?
List the contents of Project Files/Drawings/Structural in "Northgate Tower"
List the contents of Project Files/Drawings in "Northgate Tower" in hub "My Company - EU Hub"
Find all files named "facade" in "Northgate Tower"
List every file in "Northgate Tower"
List all files under Project Files/Drawings in "Northgate Tower" (including subfolders)
What files were modified in the last 7 days in "Northgate Tower"?
Download Project Files/Trackers/MIDP.xlsx from "Northgate Tower" and summarise the open deliverables
Show revision, review status and the Status attribute of every PDF under Project Files/Drawings in "Northgate Tower"
Which files in Project Files/Shared have no value for the Description attribute?
Export a full file register (revision, review status, all attributes) for "Northgate Tower"
Run a Data Connector extract of reviews and issues for "Northgate Tower" and tell me how many issues have no Discipline
```

### User & access management

```
Who are the members of the "Riverside Bridge" project?
List all users in the account who work for Acme Engineering
What roles exist in the "Central Station" project?
```

### Hub onboarding (always previewed before execution)

```
List all companies in the hub directory
Onboard john.doe@acme.com and jane.roe@acme.com to the hub under company "Acme Engineering"
Import a new company "Beta Builders" (Electrical) into the hub
Deactivate leaver@acme.com in the hub
```

### Bulk operations (always previewed before execution)

```
Add all users from company Acme Engineering to the "Northgate Tower" project as Design Team members
Clone the project access of john.doe@example.com to jane.smith@example.com
Remove alice@contractor.com from all projects she's a member of
Update the role of all Acme Engineering members in "Central Station" to Viewer
Show me a dry run of adding Acme Engineering to the "Riverside Bridge" project
```

### Permission auditing

```
Export the full permission matrix for Project Files in "Northgate Tower"
```

### Naming-convention auditing

```
Which folders in "Northgate Tower" have a naming standard assigned, and which have none?
Audit the naming conventions under Project Files/Drawings in "Northgate Tower"
Show me only the folders with no naming standard in "Northgate Tower"
```

### Issues

```
List all open issues in "Northgate Tower"
Show the issue categories and types in "Northgate Tower"
Find issues assigned to <autodesk-id> that are due this month in "Central Station"
What custom fields are defined for issues in "Riverside Bridge"?
Create an issue in "Northgate Tower" titled "Cracked slab on L2" with status open using the "Defect" type
Show me issue 191 in "Northgate Tower"
Mark issue 191 in "Northgate Tower" as closed
```

### Approval workflows

```
List the approval workflows in "Northgate Tower"
Show the "Design Review" workflow in "Northgate Tower"
Create an approval workflow "IFC Sign-off" in "Northgate Tower" with an approver step where Alice and the "BIM Manager" role review, 5 workday duration
Read workflows.xlsx and push every row into "Northgate Tower" (preview first, then create)
```

### File reviews

```
List the open reviews in "Northgate Tower" whose current step is due this week
Show the progress of review 42 in "Northgate Tower"
Which files in review 42 were rejected?
List every closed review created from the "Design Review" workflow in "Northgate Tower"
Start a review "Facade IFC check" in "Northgate Tower" with the "Design Review" workflow on Project Files/Design/facade.ifc (preview first)
Start a review on Project Files/Design/plan.pdf in "Northgate Tower" using "Design Review", with Alice as approver on the "Final Approval" step and approved copies going to Project Files/Approved
```

### RFIs, submittals & transmittals

```
List the open RFIs in "Northgate Tower" that are overdue, with only number, title, assignee and due date
Show RFI 012 in "Northgate Tower" with its comments, and tell me which statuses I can move it to
Create a draft RFI "Pipe size room 3" in "Northgate Tower" asking whether the 50mm pipe is correct
Close RFI 012 with the official response "Use 63mm" (answered)
List the submittals in "Northgate Tower" that are with the manager (mgr-1), grouped by spec section
Show submittal package "Doors & hardware" and its items
Submit submittal 033000-004 to the manager (Alice) with the note "for review"
Approve my review task on submittal 033000-004 with the comment "OK, see markups"
Close submittal 033000-004 with the final response Approved
List the transmittals sent from "Northgate Tower" this month and the documents in the latest one
List the file packages in "Northgate Tower" and the files in each
```

---

## Security & credentials

- **Client secret** — stored in the **OS keychain** by `forma-mcp auth set-secret`, never in a file. `APS_CLIENT_SECRET` in the MCP config is refused by default (keychain-only mode); it only works with the `FORMA_MCP_REQUIRE_KEYCHAIN=0` opt-out, meant for machines without a keychain, and leaves the secret in plain text in `~/.claude.json`.
- **3-legged OAuth** — only the refresh token is stored (keychain, or an owner-only `~/.forma-mcp/tokens.json` without one); the access token stays in memory. The browser login uses PKCE.
- **2-legged OAuth** — the app token is kept in memory only.
- **Managing stored credentials:**

  | Command | Effect |
  |---------|--------|
  | `forma-mcp auth status` | Shows the keychain backend, the mode (read/write or read-only, with its scopes), and *where* the secret and refresh token come from (never the values) |
  | `forma-mcp auth set-secret [--client-id ID]` | Prompts for the client secret and stores it in the keychain |
  | `forma-mcp auth delete-secret [--client-id ID]` | Removes the stored client secret |
  | `forma-mcp auth logout [--client-id ID]` | Removes the stored login (keychain entry and any `tokens.json`); the next tool call opens a browser login |

  Run them via `uvx --from git+https://github.com/lfcastel/Forma-MCP@<tag> forma-mcp auth ...`; add `--read-only` for the separate read-only login.
- **Hardened tool arguments** — ids that end up in API URLs are validated before any request, so text picked up from ACC content can't redirect a call elsewhere.
- **Credentials pinned to Autodesk** — the auth header is only ever sent to `developer.api.autodesk.com`.
- **Supply chain** — few dependencies, hash-pinned installs, pinned CI actions, `pip-audit` on every change (a required check) and daily, Dependabot, immutable release tags.
- **Whose permissions apply** — 3-legged tools act as **the signed-in user** with their ACC permissions; 2-legged tools (account directory, hub onboarding, project lookup by id) act as **the app** on every account where the integration is activated. Activating the Custom Integration is therefore an account-admin decision.
- **Defensive input handling** — ambiguous or oversized inputs are refused rather than guessed, and local state files are written owner-only and symlink-safe.
- **Read-only mode** (`--read-only`): tokens carry read scopes only, so Autodesk rejects writes. See [Read-only mode](#read-only-mode-for-testers).
- Bulk write tools default to `dry_run: true` — no changes are made without explicit confirmation.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---------|-------------|-----|
| 403 on any API call | App not registered as Custom Integration in the hub | Account Admin must add it via **ACC Account Admin → Custom Integrations** |
| 403 on folder or permission calls | Token expired | Run `forma-mcp auth logout` to force a fresh login |
| MCP server not listed / failed to connect | `uv` not installed or not on `PATH`, or credentials missing | Run `uvx --version`. Run the server command in a terminal: a missing `APS_CLIENT_ID` or client secret prints a clear error; `forma-mcp auth status` shows where the secret is (or isn't) found. Check `claude mcp list` and `~/.claude.json` |
| Still on an old version after upgrading | `uvx` reused its cached build of a branch | Pin a tag, or run `uvx --refresh --from git+https://github.com/lfcastel/Forma-MCP@<ref> forma-mcp` once |
| Browser doesn't open for login | Port 8080 already in use | Free up port 8080 and retry |
| "Invalid or missing state parameter" in the browser | A stale or foreign callback hit `localhost:8080` | Retry the tool call to start a fresh login; only the newest login's callback is accepted |
| Company not found | Not yet added to ACC account | Add it via `bulk_add_hub_companies`, or Account Admin adds it via **ACC Account Admin → Companies** |
| Company not in project | Added to account but not linked to project | Project Admin adds it via **ACC Admin → Project Admin → Companies** |

---

## Known Limitations

- **`find_files` search: limits of the fast path** — Autodesk's folder search matches names case-sensitively, so the server sends the common casings of your query (as typed, lower, UPPER, Capitalized, Title) and re-matches case-insensitively; a name in an unusual mix of cases (e.g. `fLoOr`) can be missed — pass `method: "walk"` to be exhaustive. The search serves at most 50 pages of results: a broader query, or one containing a comma, falls back to the folder walk automatically (`fallback_reason` in the response). Not yet verified against a live hub.
- **Read-only mode: reads sent as POST are not yet verified live** — a few read operations use `POST` (e.g. the RFI search behind `list_rfis`). They are expected to work with `data:read`, but this hasn't been tested against a live hub yet; if one returns 403 in read-only mode, that is why.
- **User last-activity date** — the `last_sign_in` field is only populated for **BIM360 projects**. The underlying ACC Account Admin API does not return this field for Forma projects, so activity timestamps will be absent for those users.
- **APS rate limits** — Autodesk publishes rate limits **per client ID, per minute**: per endpoint for [Data Management](https://aps.autodesk.com/en/docs/data/v2/developers_guide/dm-rate-limits/) (e.g. 300 rpm on `folders/{id}/contents`, 50 rpm on `hubs`/`projects` and on folder create/rename) and [BIM 360 Docs](https://aps.autodesk.com/en/docs/bim360/v1/overview/rate-limits/document-management-rate-limits/) (100 rpm on folder permissions reads and `versions:batch-get`, 50 rpm on permission changes), and per endpoint *group* for the rest (Hub Admin `construction/admin` 600 rpm reads / 100 rpm writes, `hq` 100 rpm, Issues 500, Reviews 200 reads / 100 writes, RFIs 100, Submittals 600, Data Connector 60, OSS 1000). The server paces itself to stay under them: every request goes through a token bucket for its endpoint or group (published limit × `APS_RATE_HEADROOM`, default 0.8, with a ~10 s burst allowance), and the recursive tree walks (`find_files`, `list_all_files`, `list_deleted_items`, `find_folder`, `find_recent_activity`, `export_permission_matrix`) keep at most 8 requests in flight. A 429 (APS's body reads `"Quota limit exceeded."` even for an ordinary rate limit) blocks that bucket for the `Retry-After` period so concurrent calls back off together, and is retried after the full `Retry-After` (up to 3 times; a `Retry-After` over 60 s is not retried early). Once retries are exhausted, a single-shot tool returns a clean `quota_exceeded` result with the `Retry-After` hint, the bulk tools mark just the affected rows as errors, and `export_permission_matrix` lists folders it couldn't read under `permission_errors` (with a `warning`) rather than showing them as having no permissions — wait and re-run. The limits are shared by **everyone using the same APS client ID**, so if several people run this server, give each their own app registration. Set `APS_RATE_LIMITING=0` to disable the client-side pacing.
- **Cloud-workshared Revit models can't be moved by API** — C4R models (`C4RModel`) return 403 on a move and cannot be relocated programmatically. During a `bulk_delete_folders` reorg they are what keeps a folder from being deleted: it is reported as `skipped_has_files` so a human can move them in the Revit/ACC UI first.
- **No hard delete for hub users or companies** — the HQ API only supports soft-offboarding, so `deactivate_hub_users` / `deactivate_hub_companies` set `status: inactive` rather than removing the record. Deactivated entries remain visible (as inactive) in the account directory.
- **Hub onboarding can't grant account-admin** — `bulk_add_hub_users` sets each user's company and (optional) default role, but the underlying `users/import` endpoint cannot elevate someone to **account administrator**; do that in the ACC Account Admin UI.
- **Issues can't be deleted via the API** — the ACC Issues API (v1) exposes no delete route: `deleted` is read-only on the update endpoint (a `PATCH {"deleted": true}` returns 400) and a raw HTTP DELETE is rejected (403). There is therefore no `delete_issue` tool — issues can only be deleted in the ACC UI. `list_issues` can still surface UI-deleted issues via `deleted: true`.
- **Empty project roles are invisible; role assignment isn't pre-checked** — ACC exposes no project-roles catalog endpoint, so `list_project_roles` (and role-name resolution in the bulk-user tools) is derived from the roles *current members* hold — a role assigned to nobody yet doesn't appear. Because of this the bulk-user tools do **not** pre-reject a role: a value that resolves to a member-held role is used as-is, and any other value is passed through to the ACC API as a raw **role ID** for it to validate on import (a bogus value fails per-user at the API). To assign the first person to an **empty/newly-created** role, pass that role's **ID** rather than its name. The reliable way to discover the ID of a role nobody holds yet is a **Data Connector `admin` export**, which contains the *full* project-roles catalog (not just member-held roles): call `create_role_data_export` for the project, then `get_data_connector_requests` with the returned `request_id` — it polls the job and returns a `{role_id: role_name}` map including empty roles. (Data Connector is rate-limited to 24 jobs/24h per hub, so grab every `role_id` you need from one export and reuse them.) Alternatively, an ID can come from `list_project_roles` on a project where the role *does* have a member, or from `get_workflow` candidates. The same export also carries each role's `role_oxygen_id` (a *separate numeric* ID) which `get_data_connector_requests` returns as `roles_name_to_oxygen_id` — the approval-workflow tools use this (cached in `role_id_cache.json`) to resolve reviewer roles by name, including empty ones (see the Approval workflows section).

---

## License

Licensed under the [GNU Lesser General Public License v3.0](https://www.gnu.org/licenses/lgpl-3.0.html) (LGPL-3.0).

---

## Contributing

```bash
git clone https://github.com/lfcastel/Forma-MCP.git
cd Forma-MCP
python -m venv .venv && .venv\Scripts\activate   # Windows
pip install -e ".[dev]"
python -m pytest tests/ -v                        # all tests must pass before pushing
```

All changes go through a pull request. GitHub Actions runs the test suite and a package build automatically on every PR — the PR cannot be merged until CI is green.

**Releasing:** bump `version` in `pyproject.toml` in the PR. After it merges, tag `main` (`git tag v0.2.0 && git push origin v0.2.0`) and update the `@v…` tag in the install command above.

> **One-time repo setup (owner only):** after the first CI run completes, go to **Settings → Branches → Add rule** for `main`, tick *Require status checks to pass*, and select the `test` job.

## Repository layout

```
forma-mcp/
├── aps_mcp.py                  # MCP server — 77 tools
├── tests/                      # pytest test suite
├── .github/workflows/ci.yml    # GitHub Actions CI (tests + package build + dependency audit)
├── .github/dependabot.yml      # weekly dependency / action updates (14-day cooldown)
├── pyproject.toml              # packaging: `forma-mcp` console script for uvx
├── constraints.txt             # hash-pinned full dependency set for hardened installs
├── requirements.txt
├── README.md
└── .gitignore
```
