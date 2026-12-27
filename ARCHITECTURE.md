# Architecture

This document describes the experimental proof of concept based on bridge 0.4.4. The architecture and observed API contracts are provided for technical review and possible upstream adaptation, not as a supported integration contract.

```text
Optional systemd timer -> ephemeral Podman container
  bridge.py reconcile [--apply]
    /library (read-only) -> metadata.db and book files
    /state (private)     -> sessions, ledger, inventory, backups, reports
    CWNG native API     <-> annotations / position verification
    Readest cloud API   <-> books, metadata, storage, annotations
```

| Module | Purpose |
|---|---|
| bridge.py | CLI, catalogue, upload and metadata, identity verification, reimport, reading orchestration |
| desired.py | Desired-state reconciliation, scoped inventory, removal and recovery |
| reading_sync.py | CWNG client, deterministic note mapping, conflict-aware ledger and manual progress |
| epub_identity.py | Conservative EPUB equivalence, bounded downloads and resource checks |
| api.py | Readest cloud API, Supabase authentication, pagination and hashes |
| wire.py | Format selection, metadata wire records and push planning |

## API contracts

The CWNG client uses native `/kosync/users/auth`, `/kosync/syncs/annotations` and `/kosync/syncs/progress`. Legacy explicit tag operations use CWNG v1 metadata and authentication endpoints. Readest uses `/sync` (books, notes, configs), `/storage/list`, `/storage/upload`, `/storage/download`, `/storage/delete` and signed transfer URLs. Supabase handles Readest authentication. Only HTTPS is accepted for remote CWNG access; HTTP is restricted to the exact local loopback endpoint on port 8083 in the shared-network configuration. No redirect-following for authenticated CWNG requests.

## Reconciliation

1. Acquire a local exclusive lock and resolve account/library scope. Select exact `@readest` tags and one file per book (EPUB, PDF, AZW3, MOBI, AZW, FB2, FBZ, CBZ, TXT, MD, in that order).
2. Match using UUID and compatible partial MD5 identity, verify a unique original object and reject ambiguous or modified files. Update catalogue and cover without replacing an active reading file.
3. For differing EPUB hashes, compare package metadata and SHA-256 resource identities; permit narrowly defined package changes only while preserving the original remote file and identity. Partial MD5 alone is not a full-file cryptographic proof.
4. For equivalent EPUBs, reconcile highlights/comments through native APIs. Stable IDs, private ledger, snapshots and revalidation enable retries. Missing or ambiguous anchors, simultaneous conflicts and deletion propagation are not resolved automatically.
5. After successfully processing the selected books, evaluate removal of managed, untagged remote copies. Recheck tag, identity, reading data and stored objects; block unsafe operations and back up data before deletion. Divergent or non-EPUB copies with active reading data are not eligible. A divergent copy eligible for removal requires a complete verified backup. No local book deletion.

## v0.4.4 conservative EPUB handling

A Calibre cover rewrite may change the order of unique manifest items or the serialization of an explicitly marked SVG title page. The comparison permits only the supported single-image cover structure with matching image, styling, geometry and remaining resources; the spine order is never normalized. For that exception, both sides' active notes must have verified textual chapter anchors; otherwise the entire book's note update is blocked. Manual progress is also blocked in this case. The removal comparator remains stricter and does not use this exception.

## Failure model

The bridge does not run an HTTP service, expose ports, install plugins, or write the Calibre database. It uses snapshots and confirmations, but has no distributed transaction. A partial failure may occur after prior writes. The lock only coordinates processes sharing the same state. Local JSON reports and backups may contain sensitive data. A plan without `--apply` does not write remote books, annotations or removals, but it may renew a session and save local reports. Offline testing must use the mocked test suite.
