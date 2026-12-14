# Third-party and provenance notices

This repository is an optional plugin split out of the public PraxisMesh source. It retains the original MIT copyright notice and carries no old Git history, deployment credentials, sessions, account databases, or downloaded third-party source trees. Owned code is licensed under MIT per the root LICENSE.

FastAPI, Uvicorn, HTTPX, PyYAML, setuptools, pytest, and Playwright are installed as external dependencies and are not relicensed under this repository's MIT license; their licenses are those of the corresponding distributions. PraxisMesh is an optional host dependency. SeatMux, CPA, and official clients are external integrations that are not vendored here; using them remains subject to their own licenses, terms of service, authentication, and permission requirements.

Protocol and layering reference notes are recorded in docs/magpie-refactor.md; a reference design does not mean a third-party implementation is bundled. New external code must retain its actual copyright and a compatible license; code of unknown origin must never be relabeled as MIT.
