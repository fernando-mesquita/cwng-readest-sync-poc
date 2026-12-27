# CWNG–Readest Sync — Proof of Concept

An independent, self-hosted Python bridge between [Calibre-Web NextGen](https://github.com/new-usemame/Calibre-Web-NextGen) (CWNG) and [Readest](https://github.com/readest/readest). This independent, experimental proof of concept (PoC) is based on bridge **0.4.4**. It is not an official integration or a supported production release.

The goal is to demonstrate the feasibility of library synchronization and bidirectional annotation interoperability through the existing APIs, without modifying either application or requiring the Calibre Desktop plugin.

This repository is shared for technical review and upstream collaboration. It does not propose a separate product or commit to ongoing maintenance, support, updates or future compatibility. The upstream projects may independently evaluate or adapt the approach.

## How it works

- CWNG is the source of catalogue metadata. A case-sensitive `@readest` tag declares which books should be available in Readest.
- The bridge reads the Calibre library and its SQLite catalogue through a read-only mount. It uploads one selected format per tagged book and updates metadata and covers without overwriting the active reading file.
- Compatible EPUB highlights and comments are mirrored in both directions through the native APIs, with identity checks, stable IDs, snapshots and conflict detection.
- Removing the tag requests removal of the managed Readest copy only. The next reconciliation checks identity and reading data, and may block removal. Books never managed by the bridge are not removed. CWNG books are not deleted.
- Periodic reconciliation does **not** write reading progress. A separate legacy manual CLI option exists but is not recommended for unattended use.

The runtime uses Python 3.12 and its standard library, with no resident bridge server, additional database or AI API. The optional example systemd units use an ephemeral rootless Podman container.

## Review and testing

```sh
python3 -m unittest discover -s tests -v
python3 bridge.py --help
podman build -f Containerfile -t cwng-readest-sync:0.4.4 .
```

The offline suite contains 93 tests using synthetic books and mocked API responses; they are not a live integration certification. See [architecture](ARCHITECTURE.md), [example setup](SETUP.md) and [upstream provenance](UPSTREAM.md). Use disposable accounts and an example library if performing integration tests. Reconciliation without `--apply` can still access APIs, refresh sessions and write local reports.

## Scope and caveats

The code depends on observed API contracts, not guaranteed public stable interfaces. EPUB identity checks are conservative and cannot establish universal semantic equivalence. Conflicting or unverified notes are not automatically merged. There is no distributed transaction, and offline reader changes may be unsent. The optional timer must not be enabled until backup, review and isolated integration testing are complete.

No personal library, account credentials, deployment configuration, operational reports, private commit history or scheduled CI are included.

## License

AGPL-3.0; see [LICENSE](LICENSE). The Readest-derived files retain their upstream copyright and modification notices. This is an independent project, not endorsed by the upstream maintainers.

**🦎 Nando & Borges**
