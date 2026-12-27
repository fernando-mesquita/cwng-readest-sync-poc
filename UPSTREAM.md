# Upstream provenance

- [Readest](https://github.com/readest/readest), reference [214c0d89017a05f5d12978944b6c67ccb0975fba](https://github.com/readest/readest/tree/214c0d89017a05f5d12978944b6c67ccb0975fba/apps/readest-calibre-plugin): `api.py` and `wire.py` originate from the Readest Calibre plugin, copyright 2026 Bilingify LLC, AGPL v3. `wire.py` retains the upstream implementation. `api.py` was modified by the bridge project to fail closed on incomplete book and storage listings; its modification notice is retained. The default Supabase anon key is the public upstream client identifier, not a user session or service-role credential.
- [Calibre-Web NextGen](https://github.com/new-usemame/Calibre-Web-NextGen): native KOSync/authentication, annotation and metadata interfaces. Compatibility was observed in the original project against historical 4.1.x releases; this reference snapshot has not undergone independent live integration testing.
- Readest reference API contracts include `apps/readest-app/src/pages/api/sync.ts`, storage endpoints, transformation helpers and the native XPointer conventions. The observed Readest client version was 0.12.26; this does not establish the deployed backend commit.
- [EPUB 3.3](https://www.w3.org/TR/epub-33/) defines package manifest and spine structure.

The remaining bridge code is distributed under the original AGPL-3.0 license. This independent reference snapshot is not a fork of either upstream project. Preserve all notices, the license, and corresponding source obligations.
