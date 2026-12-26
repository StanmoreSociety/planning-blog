# Stanmore planning

An on-demand, human-reviewed workflow for new planning applications in
**HA7 with Harrow as the planning authority**, across all wards. The workflow
accesses planning records through the PlanNexus API as an intermediary; a Copilot session applies the
[Planning Underdog skills](https://github.com/SeagullTwo/uk-planning-skills)
to prepare Jekyll drafts. It does not publish posts or submit representations.

## Set up

Use Python 3 and a PlanNexus Data Feed key with document-download allowance.
Put the key in an owner-only file at `~/.plannexus` (or set
`PLANNEXUS_API_KEY_FILE` to another private file). Never commit the key.

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

In a Copilot session in this repository, ask: **“Fetch and assess new HA7
applications in Harrow.”** The repository instructions describe the required assessment
and review process. To fetch evidence without starting an assessment:

```sh
.venv/bin/python scripts/fetch_applications.py
```

The first run looks back seven days using PlanNexus's `changed_since` feed and
its first-publication date. Later successful runs resume from the previous
server checkpoint with a one-day overlap; failed runs do not advance it. The
first successful run after the scope changes also looks back at least seven
days, so an older checkpoint cannot hide newly included wards. The checkpoint
is local to this checkout. To choose a different
starting point without changing the saved checkpoint:

```sh
.venv/bin/python scripts/fetch_applications.py --since 2026-12-18T00:00:00Z
```

PlanNexus's incremental feed requires the Data Feed plan and only covers what
it records. Council publication delays, missing first-publication dates and
provider coverage can affect completeness. A missing authority, postcode or
publication date is reported for manual review rather than silently treated as
an out-of-scope application. Verify uncertain or boundary cases against the
council. Ward is recorded when available but is not used as a filter.

## Blocked applications and retries

The public `_data/retry-ledger.json` records application IDs, references,
blocker categories and counts, last-attempt dates and next-retry dates.
It contains no document contents, local paths, raw error messages or keys.
Because this repository is public, only put information suitable for public
view in the ledger. Dates use UTC; the next retry is one calendar month after
the initial failure or a due retry, clamped to the last day of a shorter
month. An earlier attempt triggered by a fresh search does not postpone it.

To retry entries whose date has arrived, independently of the new-application
search and its checkpoint:

```sh
.venv/bin/python scripts/fetch_applications.py --retry-due
```

To retry specific applications already in the ledger immediately, without
waiting for their monthly retry dates:

```sh
.venv/bin/python scripts/fetch_applications.py --retry PL/2919/26 --retry PL/2969/26 --retry PL/3317/26
```

For document downloads, an HTTP 502 is treated as a temporary fetch failure
and retried once after 60 seconds. If it still fails, the document remains
blocked for later retry; other documents are processed. A document HTTP 404
is not retried immediately: PlanNexus reports that the council no longer
lists the file, so check the current council record. Historical 404s from
before the provider corrected its handling may instead have been temporary.

An unsuccessful retry records the latest blocker categories and a new retry
date. If the listing cannot be retrieved, earlier blocker counts remain as
last-known information. Once all documents are acquired and rendered, the
ledger says `ready_for_review`; it does **not** mean they have been reviewed
or that the application passed. After completing the assessment, a reviewer
can remove the entry. A failed or uncertain scope check stays blocked.
An earlier application whose decision evidence is needed for a current
assessment can have its own ledger entry; resolving that entry still requires
a reviewer to complete the current application's assessment.

Ledger changes must be explicitly shared. By default each worktree has its own
ignored evidence cache; configure each worktree to use the same evidence
directory to avoid unnecessary downloads. No monthly schedule or automatic
Git synchronisation is configured. In particular, check consultation
deadlines promptly instead of waiting for a retry.

## Evidence and drafts

By default the fetcher writes a manifest and PDFs under
`.planning-data/applications/`, which is ignored by Git. To use an existing
shared evidence directory, set `PLANNEXUS_DATA_DIR` to its absolute path, or
create the ignored file `.planning-data/storage.json` with:

```json
{"evidence_directory": "/absolute/path/to/private/planning-data"}
```

The environment variable takes precedence. A configured directory must
already exist; if it is unavailable, the fetcher stops rather than silently
using a different cache. Configuration and the search checkpoint remain local
to each worktree. The public retry ledger remains in this repository, not in
the evidence directory. Avoid concurrent fetches into the same shared folder.

The evidence directory can contain sensitive information and must remain
private. It is not automatically committed or pushed. Manifest paths for
`pdf`, `text`, `other_file` and `rendered_pages` are relative to the
application folder containing the manifest; a referenced file may not exist
when its download or extraction failed. `ready_for_review` means acquisition
completed, not that any page has been reviewed. The workflow uses paid
PlanNexus document downloads, caches PDFs to avoid
repeat charges, and extracts available PDF text. On macOS, every PDF page is
rendered with Swift and PDFKit; its path appears in the manifest. Review every
page, including photographs, diagrams and form fields: extracted text alone
can miss important visual evidence.

An incomplete listing, duplicate download key, non-PDF, unreadable PDF or
failed download blocks assessment. Inspect the manifest for each affected
application. For a document whose 502 persists, retry later; for a missing
PDF, obtain the correct file through the council's normal public interface if
necessary, verify it matches the manifest entry, save it as the indicated
`pdf` path, and rerun the fetch. Non-PDF documents remain blocked:
the current workflow cannot review them, and renaming them to `.pdf` does not
make them PDFs. Do not circumvent portal access challenges. The automatic
renderer needs macOS Swift and PDFKit; without them, PDF evidence blocks
assessment.

Copilot must inspect every listed document and applicable current policies
before preparing a balanced, source-linked assessment in `_drafts/`. Posts
explain what was reviewed, relevant circumstances, the checks, findings and
limits. When no clear cause for objection is disclosed, they include the
Society's qualified disclaimer rather than suggesting the application is
unobjectionable. If evidence cannot be obtained or reviewed, a status-only
draft explains the blocker and next action without presenting an assessment
as complete. Existing drafts and published posts are not overwritten. The
toolkit is MIT-licensed and its instructions are retrieved from the upstream
project; its output is not legal advice and needs human review.

Draft maps are centred on the latitude and longitude supplied by PlanNexus.
Postcode- and street-level coordinates show approximate areas, **not verified
property locations**. If coordinates are missing or invalid, do not invent a
location. Pages embed an OpenStreetMap view with a marker; no map API key is
needed. Map data is credited to OpenStreetMap contributors.

`_drafts/` is unpublished by Jekyll, **not private**: drafts pushed to this
public repository are visible. To preview locally:

```sh
bundle install
bundle exec jekyll serve --drafts --baseurl ""
```

Review sources, policy currency, conclusions and privacy before moving an
approved draft into `_posts/` with Jekyll's dated filename. Changes pushed to
`main` are published through GitHub Pages; no automatic Harrow submission is
configured.
