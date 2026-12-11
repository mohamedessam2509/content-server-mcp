# Security

## What this connector can and cannot do

It is **read-only**. There is no tool, service method or client method that
creates, updates, moves, deletes or re-permissions a node. That is a deliberate
scope limit: an agent that can write to a records repository needs a different
authority model than this connector offers, so the write path is simply absent
rather than gated.

What it does do, and what to weigh before deploying it:

- it authenticates to Content Server with a credential you supply;
- it reads node metadata, version history and rendition bytes;
- it can mirror metadata and ACLs into a local SQLite file
  (`CSM_DB_PATH`) - that file is a copy of your repository's structure and
  permissions, so treat it as sensitive and put it on encrypted storage;
- it writes rendition files to `CSM_RENDITION_CACHE_DIR`.

## Credential handling

- Credentials come from the environment or a TOML file. Nothing is written to
  disk by the connector, and `Settings.redacted()` is the only representation
  used in logs, `doctor` output and health reports.
- Tickets and tokens live in memory only. They are refreshed on expiry and on a
  single 401.
- Prefer an OTDS OAuth2 client (`CSM_AUTH_MODE=bearer` with
  `CSM_OTDS_CLIENT_ID`/`CSM_OTDS_CLIENT_SECRET`) over a dialog user. A client
  credential cannot be replayed to log into the web UI, which is the main risk
  of `ticket`/`basic` modes.

## Permission model

Two modes, described in [docs/permissions.md](docs/permissions.md):

- `passthrough` (default): the connector acts as the authenticated identity and
  Content Server enforces every ACL. Search rows are filtered by Content Server
  for that same identity, so the server's answer is the answer. This is the mode
  to use unless you have a specific reason not to.
- `mirror`: one credential, another identity's ACLs enforced locally. Local
  enforcement is only as good as the last sync, so a stale ACL is denied rather
  than allowed. Note what that means for search: Content Server filters rows for
  the *service* identity, which can read the mirrored subtree, so the connector's
  own gate is what protects the caller - and anything that returns bytes
  (`cs_list_renditions`, `cs_fetch_rendition`) needs `see_contents`, not just
  `see`. Read the mode's limits before using it in front of real users.

## Reporting a problem

Open a GitHub security advisory (Repository → Security → Report a vulnerability)
rather than a public issue, and include the connector version
(`content-server-mcp --version`), the Content Server release, the auth mode, and
a description of what you expected. Please do not include credentials, tokens or
document contents in a report.
