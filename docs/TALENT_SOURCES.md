# Talent sources (zero-copy) — setup for the client's IT team

Hirava searches the candidate data you already have **where it is**. It keeps only the connection settings (passwords
and keys encrypted) and an activity log. A search filters your source, reads only the matching résumés, ranks them
against a job and shows evidence; nothing is stored. A candidate is copied into Hirava only when a recruiter clicks
**Add to job** for that person.

Every source should use an account that can **only read**. Connect sources in **RMS → Talent sources → Sources →
Connect a source** (administrators only).

## Choose a source type

| Your data is in | Choose | What Hirava needs |
|---|---|---|
| A PostgreSQL table or view | PostgreSQL database | Host, port, database, read-only user and password, schema, table; field mapping |
| A MySQL or MariaDB table or view | MySQL / MariaDB database | Same as PostgreSQL (schema is optional) |
| Another ATS or HR system with an API | Any ATS or API | API address (https), search path, where records are in the response, field mapping, API key or token |
| Résumé files you do not want to expose at all | Any ATS or API + the Hirava connector agent | The agent runs inside your network; Hirava talks only to the agent |
| Amazon S3 | Amazon S3 bucket | Bucket, folder (prefix), region, read-only access key |
| Google Cloud Storage | Google Cloud Storage bucket | Bucket, folder (prefix), HMAC key of a view-only service account |
| Azure Blob Storage | Azure Blob container | A container SAS URL with Read and List only |
| A share mounted on the Hirava server (on-premise installs) | Server folder | A folder the Hirava administrator has allowed |

Résumé files can be PDF (with a text layer), Word (.docx) or text. Scanned PDFs without text cannot be read.

## Databases (PostgreSQL, MySQL/MariaDB)

1. Create a user that can only `SELECT` from the candidate table or a view over it. A view is the best way to expose
   only the columns Hirava should see.

   PostgreSQL:
   ```sql
   CREATE ROLE hirava_ro LOGIN PASSWORD '…';
   GRANT USAGE ON SCHEMA ats TO hirava_ro;
   GRANT SELECT ON ats.candidates_for_hirava TO hirava_ro;
   ```
   MySQL / MariaDB:
   ```sql
   CREATE USER 'hirava_ro'@'%' IDENTIFIED BY '…';
   GRANT SELECT ON ats.candidates_for_hirava TO 'hirava_ro'@'%';
   ```
2. Allow Hirava's address through the database firewall, and use SSL (`verify-full` with your CA certificate is best).
3. In Hirava, save the source once; the test lists the table's columns. Map at least **Record ID**, and ideally name,
   email, phone, skills, total experience, location, current title, résumé text and last updated.

Hirava opens every session read-only with a 15-second statement limit and a row limit, and sends all values as
bound parameters. Table and column names must be plain identifiers.

## Any ATS or API

Hirava calls your API's search address with `skills`, `min_experience`, `max_experience`, `location` and `limit`
(GET query string or POST JSON; rename them under **Search parameter names** if your API uses other names). Tell
Hirava:

- **Records in the response at** — the dotted path to the list, for example `data.items`.
- **Field mapping** — the dotted path of each detail inside a record, for example `profile.email`.
- **Résumé path** (optional) — for example `/candidates/{ref}/resume`, returning a PDF/Word/text file, or JSON with the
  résumé text in a `text` field.
- **Sign-in** — bearer token, an API key header (for example `X-API-Key`) or user name and password.

Rules Hirava enforces: https only, no redirects, responses up to 10 MB, and no private-network addresses (unless an
on-premise install sets `TALENT_SOURCE_ALLOW_PRIVATE=true`).

## Hirava connector agent (keep everything inside your network)

`tools/talent_connector_agent.py` is a small Python program (standard library; `pypdf` and `python-docx` add PDF and
Word text). It serves your résumé folder read-only to Hirava:

```
set HIRAVA_AGENT_KEY=<a random key of at least 24 characters>
python talent_connector_agent.py --folder D:\Resumes --port 8443 --cert agent.crt --key agent.key
```

Publish it over HTTPS (its own certificate, or behind your reverse proxy or API gateway with an IP allow-list for
Hirava). In Hirava choose **Any ATS or API**, enter the agent's https address, click **Use Hirava connector agent
settings** and enter the same key.

## Cloud storage

- **Amazon S3:** an IAM user or role limited to `s3:ListBucket` (on the bucket, with a prefix condition if you like)
  and `s3:GetObject` (on the folder).
- **Google Cloud Storage:** a service account with **Storage Object Viewer** on the bucket; create an HMAC key for it
  (Cloud Storage → Settings → Interoperability) and enter the access ID and secret.
- **Azure Blob Storage:** container → **Shared access tokens** → permissions **Read** and **List** only, with an expiry
  date and, ideally, Hirava's IP range. Paste the full Blob SAS URL. Issue a new one before it expires.

### Search index (file sources)

Without an index, every search reads every file. With **Keep a search index** ticked, each file is read once (and again
only when it changes) and later searches read only files that can match. The index keeps **no résumé text and no
contact details** — only stated experience, the location line and keyed hashes of the résumé's words — and entries are
deleted after the number of days you choose. **Refresh index** after many files change; **Delete index** removes it.

## Matching

Each candidate's score combines required skills, the job-description fit (how much of the job's key vocabulary the
résumé covers, with common synonyms such as JS/JavaScript and K8s/Kubernetes, worked out inside Hirava without any
external AI), experience, location, notice period and compensation. A recruiter can change how much each part counts
for one search under **Scoring weights**. Scores support, not replace, the recruiter's decision.

## Audit

**Activity log** (administrators) records every connection change, test, index build, search (with the purpose and
the records read), résumé view or download, and every candidate added to a job.
