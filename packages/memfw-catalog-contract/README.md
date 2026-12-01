# memfw-catalog-contract

Standard-library-only catalogue contract for MemFW. It provides canonical
`ObjectRef` values, metadata-only records, the three admission profiles and
stable authority/embedder fingerprints. It performs no I/O and stores no body.

Installing the distribution does not alter existing MemFW search or projection
paths. A caller explicitly opts in by importing `memfw_catalog_contract`.
The stable contract is `contracts/catalog-v1.md` in the repository.
