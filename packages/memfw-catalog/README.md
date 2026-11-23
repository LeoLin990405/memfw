# memfw-catalog

Read-only L0 scanner and shadow SQLite catalogue. It stores metadata and content
hashes, never object bodies. Builds use a temporary database and atomic replace;
any failure preserves the previous catalogue. No projection is wired by default.
