# Third-party notices

The project license applies to InvoiceFlow's own code and assets.

## Generated API client

The common client runtime in `frontend/src/api/generated/core/` was generated
with [openapi-typescript-codegen](https://github.com/ferdikoomen/openapi-typescript-codegen)
0.31.0, copyright (c) Ferdi Koomen. Its [MIT notice](licenses/openapi-typescript-codegen-MIT.txt)
is included with this source tree.

## Dependencies installed during a local build

The dependency lock files identify the versions used to build and test the
edition. Python, npm and container dependencies are installed from their
respective distributions under their own terms.

| Component | Distribution and license information |
| --- | --- |
| React, React DOM, React Router and Tailwind CSS | MIT as recorded in the [frontend lock file](frontend/package-lock.json) |
| PDF.js | Apache-2.0 per the frontend lock file. The browser build includes its PDF worker with Mozilla's license notice. |
| FastAPI, Pydantic and SQLAlchemy | MIT per the Python distributions |
| Psycopg and psycopg-binary | LGPL-3.0-only per the Python distributions |
| pypdfium2 | BSD-3-Clause, Apache-2.0 and dependency notices carried in the Python distribution |
| PostgreSQL | [PostgreSQL License](https://www.postgresql.org/about/licence/) |

The three invoice PDFs in `backend/tests/fixtures/invoices/` are synthetic
InvoiceFlow fixtures. The upload page serves byte-identical copies from
`frontend/public/samples/`, and the worker recognizes those exact bytes.
The review and approval screenshots and the silent WebM walkthrough in
`docs/` were captured in InvoiceFlow with the synthetic `uncertain.pdf`.
The walkthrough includes on-screen labels and uses no external footage
or audio.
