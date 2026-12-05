"""Read-only connectors to client candidate repositories.

Each connector answers three questions without copying the repository:
  test()                  can we reach it, and what does it hold?
  search(skills, filters) a narrowed set of candidate records (Stage A: filter at the source where possible)
  document(ref)           one résumé, fetched on demand (for reading and for "add to job")
Records are plain dicts: ref, name, email, phone, skills, experience, location, notice, current_ctc,
expected_ctc, title, text (résumé text when available), updated_at, file_name.
"""
import re
from io import BytesIO
from pathlib import Path

from fastapi import HTTPException

IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
# Hirava field -> what it means. The admin maps each to a column of the client's table.
MAPPABLE = {
    "id": "Record ID (required)", "name": "Full name", "first_name": "First name", "last_name": "Last name",
    "email": "Email", "phone": "Phone", "skills": "Skills", "experience": "Total experience (years)",
    "location": "Location", "notice": "Notice period", "current_ctc": "Current CTC", "expected_ctc": "Expected CTC",
    "title": "Current job title", "resume_text": "Résumé text", "updated_at": "Last updated",
}
DOC_TYPES = (".pdf", ".docx", ".txt")
MAX_DOC_BYTES = 10 * 1024 * 1024


class SourceError(Exception):
    """A problem reaching or reading the source, worded for the person using Hirava."""


def ident(value, what):
    if not isinstance(value, str) or not IDENT.match(value):
        raise HTTPException(422, f"{what} must be a plain table or column name (letters, digits and _).")
    return value


def document_text(name: str, content: bytes) -> str:
    """Text of a PDF (text layer), Word (.docx) or plain-text résumé. Scanned PDFs return little or no text."""
    lower = name.lower()
    try:
        if lower.endswith(".pdf"):
            from pypdf import PdfReader
            reader = PdfReader(BytesIO(content))
            return "" if reader.is_encrypted else "\n".join((p.extract_text() or "") for p in reader.pages[:30])[:60000]
        if lower.endswith(".docx"):
            from docx import Document
            doc = Document(BytesIO(content))
            parts = [p.text for p in doc.paragraphs]
            for table in doc.tables:
                for row in table.rows:
                    parts.append(" | ".join(cell.text for cell in row.cells))
            return "\n".join(parts)[:60000]
        if lower.endswith(".txt"):
            return content[:200000].decode("utf-8", errors="ignore")[:60000]
    except Exception:
        return ""
    return ""


class PostgresSource:
    """A PostgreSQL table or view, read with a read-only session, a statement timeout and a row limit."""
    kind = "postgres"

    def __init__(self, config: dict, secret: dict):
        self.config, self.secret = config, secret
        self.mapping = {k: ident(v, f"Column for {MAPPABLE.get(k, k)}") for k, v in (config.get("mapping") or {}).items() if v and k in MAPPABLE}

    def connect(self):
        import os
        import tempfile
        import psycopg
        c = self.config
        ca, ca_path = str(c.get("ssl_ca_pem") or "").strip(), None
        try:
            if ca:
                # The client's CA certificate (public) is written to a short-lived file because libpq reads it from disk.
                handle, ca_path = tempfile.mkstemp(suffix=".pem")
                with os.fdopen(handle, "w") as out:
                    out.write(ca)
            return psycopg.connect(host=c.get("host"), port=int(c.get("port") or 5432), dbname=c.get("database"),
                                   user=c.get("username"), password=self.secret.get("password"), sslmode=c.get("sslmode") or "prefer",
                                   **({"sslrootcert": ca_path} if ca_path else {}),
                                   connect_timeout=10, options="-c default_transaction_read_only=on -c statement_timeout=15000")
        except Exception as error:
            raise SourceError(f"Could not connect to the database: {str(error).splitlines()[0][:200]}") from None
        finally:
            if ca_path:
                try:
                    os.unlink(ca_path)
                except OSError:
                    pass

    def table(self):
        from psycopg import sql
        return sql.Identifier(ident(self.config.get("schema") or "public", "Schema"), ident(self.config.get("table"), "Table"))

    def test(self):
        with self.connect() as conn:
            schema, table = self.config.get("schema") or "public", ident(self.config.get("table"), "Table")
            columns = [r[0] for r in conn.execute("SELECT column_name FROM information_schema.columns WHERE table_schema = %s AND table_name = %s "
                                                  "ORDER BY ordinal_position", (schema, table))]
            if not columns:
                raise SourceError(f"Table {schema}.{table} was not found, or this account cannot read it.")
            estimate = conn.execute("SELECT GREATEST(c.reltuples, 0)::bigint FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                                    "WHERE n.nspname = %s AND c.relname = %s", (schema, table)).fetchone()
            unknown = sorted(set(self.mapping.values()) - set(columns))
            if unknown:
                raise SourceError("These mapped columns do not exist: " + ", ".join(unknown))
            if "id" not in self.mapping:
                return {"columns": columns, "records": int(estimate[0]) if estimate else None,
                        "message": "Connected. Map the columns (at least Record ID) and save."}
            return {"columns": columns, "records": int(estimate[0]) if estimate else None, "message": "Connected and the mapping is valid."}

    def _select(self):
        from psycopg import sql
        return sql.SQL(", ").join(sql.SQL("CAST({} AS text) AS {}").format(sql.Identifier(col), sql.Identifier(key))
                                  for key, col in self.mapping.items())

    def search(self, skills, filters, limit):
        from psycopg import sql
        if "id" not in self.mapping:
            raise SourceError("Map the Record ID column before searching this source.")
        where, params = [], []
        number = "NULLIF(substring(CAST({} AS text) from '[0-9]+(?:[.][0-9]+)?'), '')::numeric"
        if "experience" in self.mapping and filters.get("min_experience") is not None:
            where.append(sql.SQL(number + " >= %s").format(sql.Identifier(self.mapping["experience"])))
            params.append(filters["min_experience"])
        if "experience" in self.mapping and filters.get("max_experience") is not None:
            where.append(sql.SQL(number + " <= %s").format(sql.Identifier(self.mapping["experience"])))
            params.append(filters["max_experience"])
        if "location" in self.mapping and filters.get("location"):
            where.append(sql.SQL("CAST({} AS text) ILIKE %s").format(sql.Identifier(self.mapping["location"])))
            params.append(f"%{filters['location']}%")
        text_cols = [self.mapping[k] for k in ("skills", "resume_text", "title") if k in self.mapping]
        if skills and text_cols:
            from app.agents.job_matching import aliases
            patterns = list(dict.fromkeys(f"%{v}%" for s in skills[:20] for v in (s, *aliases(s))))[:40]
            where.append(sql.SQL("({})").format(sql.SQL(" OR ").join(
                sql.SQL("CAST({} AS text) ILIKE ANY(%s)").format(sql.Identifier(col)) for col in text_cols)))
            params.extend([patterns] * len(text_cols))
        query = sql.SQL("SELECT {} FROM {}").format(self._select(), self.table())
        if where:
            query += sql.SQL(" WHERE ") + sql.SQL(" AND ").join(where)
        if "updated_at" in self.mapping:
            query += sql.SQL(" ORDER BY {} DESC NULLS LAST").format(sql.Identifier(self.mapping["updated_at"]))
        query += sql.SQL(" LIMIT %s")
        params.append(int(limit))
        with self.connect() as conn:
            try:
                cur = conn.execute(query, params)
                names = [d.name for d in cur.description]
                return [self.record(dict(zip(names, row))) for row in cur.fetchall()]
            except Exception as error:
                raise SourceError(f"The search query failed at the source: {str(error).splitlines()[0][:200]}") from None

    def record(self, row):
        name = row.get("name") or " ".join(x for x in (row.get("first_name"), row.get("last_name")) if x)
        return {"ref": str(row["id"]), "name": (name or "").strip(), "email": row.get("email"), "phone": row.get("phone"),
                "skills": row.get("skills") or "", "experience": row.get("experience"), "location": row.get("location"),
                "notice": row.get("notice"), "current_ctc": row.get("current_ctc"), "expected_ctc": row.get("expected_ctc"),
                "title": row.get("title"), "text": row.get("resume_text") or "", "updated_at": row.get("updated_at"), "file_name": None}

    def document(self, ref):
        from psycopg import sql
        if "id" not in self.mapping:
            raise SourceError("Map the Record ID column first.")
        query = sql.SQL("SELECT {} FROM {} WHERE CAST({} AS text) = %s LIMIT 1").format(self._select(), self.table(), sql.Identifier(self.mapping["id"]))
        with self.connect() as conn:
            cur = conn.execute(query, (str(ref),))
            row = cur.fetchone()
            if not row:
                raise SourceError("This record no longer exists in the source.")
            record = self.record(dict(zip([d.name for d in cur.description], row)))
        return record, None, None


def mentions(text, skill):
    from app.agents.job_matching import aliases
    variants = sorted({skill, *aliases(skill)}, key=len, reverse=True)
    return any(re.search(r"(?<![A-Za-z0-9])" + re.escape(v).replace(r"\ ", r"[\s-]?") + r"(?![A-Za-z0-9])", text, re.I) for v in variants)


class FileSource:
    """Shared logic for repositories of résumé files (a folder, a cloud bucket or container)."""
    index = None  # a SourceIndex when the admin has switched the derived index on

    def max_files(self):
        return max(1, min(int(self.config.get("max_files") or 2000), 5000))

    def search(self, skills, filters, limit):
        records = []
        for ref, size, stamp in self.listing():
            if size > MAX_DOC_BYTES:
                continue
            text = None
            if self.index is not None:
                # Stage A from the index: only files whose derived attributes fit are read. A new or changed file is
                # read once to refresh its entry.
                fingerprint = f"{size}:{stamp}"
                attributes = self.index.get(ref, fingerprint)
                if attributes is None:
                    text = document_text(ref, self.read(ref))
                    attributes = self.index.put(ref, fingerprint, text)
                if not self.index.fits(attributes, skills, filters):
                    continue
            if text is None:
                text = document_text(ref, self.read(ref))
            if skills and not any(mentions(text, s) for s in skills):
                continue  # Stage A: only files that mention at least one required skill go on to scoring
            records.append({"ref": ref, "name": "", "text": text, "file_name": ref.rsplit("/", 1)[-1], "updated_at": None})
            if len(records) >= limit:
                break
        return records

    def document(self, ref):
        if not ref.lower().endswith(DOC_TYPES):
            raise SourceError("Unsupported file type.")
        content = self.read(ref)
        return {"ref": ref, "name": "", "text": document_text(ref, content), "file_name": ref.rsplit("/", 1)[-1]}, content, ref.rsplit("/", 1)[-1]


class FolderSource(FileSource):
    """Résumés in a folder on the Hirava server or a share mounted there. Only folders the server admin allows."""
    kind = "folder"

    def __init__(self, config: dict, secret: dict, roots: str):
        self.config = config
        allowed = [Path(r.strip()).resolve() for r in (roots or "").split(",") if r.strip()]
        if not allowed:
            raise SourceError("Folder sources are switched off on this server. Ask the Hirava administrator to allow a folder.")
        root = Path(str(config.get("path") or "")).resolve()
        if not any(root == a or a in root.parents for a in allowed):
            raise SourceError("This folder is not one of the folders allowed on this server.")
        self.root = root

    def listing(self):
        if not self.root.is_dir():
            raise SourceError("The folder does not exist or cannot be read.")
        files = self.root.rglob("*") if self.config.get("recursive", True) else self.root.glob("*")
        out = []
        for path in files:
            if path.is_file() and path.suffix.lower() in DOC_TYPES:
                stat = path.stat()
                out.append((path.relative_to(self.root).as_posix(), stat.st_size, int(stat.st_mtime)))
                if len(out) >= self.max_files():
                    break
        return out

    def read(self, ref):
        path = (self.root / ref).resolve()
        if self.root not in path.parents or not path.is_file():
            raise SourceError("This file is not in the source folder.")
        return path.read_bytes()

    def test(self):
        files = self.listing()
        return {"records": len(files), "message": f"Connected. {len(files)} résumé file(s) found (PDF, Word or text)."}


class S3Source(FileSource):
    """Résumé files in an Amazon S3 (or S3-compatible) bucket, read with the client's read-only access key."""
    kind = "s3"
    client_factory = None  # tests replace this with a fake client

    def __init__(self, config: dict, secret: dict):
        self.config, self.secret = config, secret
        self.bucket = str(config.get("bucket") or "").strip()
        if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", self.bucket):
            raise SourceError("Enter a valid bucket name.")
        self.prefix = str(config.get("prefix") or "").lstrip("/")
        endpoint = config.get("endpoint_url") or None
        if endpoint and not str(endpoint).startswith("https://"):
            raise SourceError("A custom S3 endpoint must use https://.")
        self.client = (self.client_factory or self.boto)(config, secret)

    @staticmethod
    def boto(config, secret):
        import boto3
        from botocore.config import Config
        return boto3.client("s3", region_name=config.get("region") or None, endpoint_url=config.get("endpoint_url") or None,
                            aws_access_key_id=secret.get("access_key_id"), aws_secret_access_key=secret.get("secret_access_key"),
                            config=Config(connect_timeout=10, read_timeout=30, retries={"max_attempts": 2}))

    def listing(self):
        out, token = [], None
        try:
            while len(out) < self.max_files():
                kwargs = {"Bucket": self.bucket, "Prefix": self.prefix, "MaxKeys": 1000, **({"ContinuationToken": token} if token else {})}
                page = self.client.list_objects_v2(**kwargs)
                for item in page.get("Contents", []):
                    if item["Key"].lower().endswith(DOC_TYPES):
                        out.append((item["Key"], int(item.get("Size") or 0), str(item.get("ETag") or item.get("LastModified") or "")))
                if not page.get("IsTruncated"):
                    break
                token = page.get("NextContinuationToken")
        except SourceError:
            raise
        except Exception as error:
            raise SourceError(f"Could not list the bucket: {str(error).splitlines()[0][:200]}") from None
        return out[: self.max_files()]

    def read(self, ref):
        if not ref.startswith(self.prefix):
            raise SourceError("This file is not in the source location.")
        try:
            return self.client.get_object(Bucket=self.bucket, Key=ref)["Body"].read(MAX_DOC_BYTES + 1)
        except Exception as error:
            raise SourceError(f"Could not read the file: {str(error).splitlines()[0][:200]}") from None

    def test(self):
        files = self.listing()
        return {"records": len(files), "message": f"Connected. {len(files)} résumé file(s) found under {self.bucket}/{self.prefix}."}


def ca_file(pem):
    """The client's CA certificate (public) in a short-lived file, because database drivers read it from disk."""
    import os
    import tempfile
    handle, path = tempfile.mkstemp(suffix=".pem")
    with os.fdopen(handle, "w") as out:
        out.write(pem)
    return path


class MySqlSource:
    """A MySQL or MariaDB table or view, read in a read-only session with a statement time limit and a row limit.
    Table and column names are validated identifiers quoted with backticks; every value is a bound parameter."""
    kind = "mysql"
    driver = None  # tests replace this with a fake pymysql module

    def __init__(self, config: dict, secret: dict):
        self.config, self.secret = config, secret
        self.mapping = {k: ident(v, f"Column for {MAPPABLE.get(k, k)}") for k, v in (config.get("mapping") or {}).items() if v and k in MAPPABLE}

    def connect(self):
        import os
        driver = self.driver
        if driver is None:
            import pymysql as driver
        c = self.config
        mode = c.get("sslmode") or "prefer"
        pem, path = str(c.get("ssl_ca_pem") or "").strip(), None
        try:
            if pem:
                path = ca_file(pem)
            if mode == "disable":
                options = {"ssl_disabled": True}
            elif path:
                options = {"ssl_ca": path, "ssl_verify_cert": mode in ("verify-ca", "verify-full"), "ssl_verify_identity": mode == "verify-full"}
            elif mode in ("verify-ca", "verify-full"):
                raise SourceError("Paste the server's CA certificate to verify it.")
            elif mode == "require":
                options = {"ssl": {"check_hostname": False}}
            else:
                options = {}
            conn = driver.connect(host=c.get("host"), port=int(c.get("port") or 3306), user=c.get("username"),
                                  password=self.secret.get("password"), database=c.get("database"), charset="utf8mb4",
                                  connect_timeout=10, read_timeout=30, write_timeout=30, autocommit=True, **options)
        except SourceError:
            raise
        except Exception as error:
            raise SourceError(f"Could not connect to the database: {str(error).splitlines()[0][:200]}") from None
        finally:
            if path:
                try:
                    os.unlink(path)
                except OSError:
                    pass
        cur = conn.cursor()
        cur.execute("SET SESSION TRANSACTION READ ONLY")
        for statement in ("SET SESSION MAX_EXECUTION_TIME=15000", "SET SESSION max_statement_time=15"):
            try:  # MySQL and MariaDB name the time limit differently; whichever applies is set.
                cur.execute(statement)
            except Exception:
                pass
        cur.close()
        return conn

    def q(self, name):
        return "`" + ident(name, "Name") + "`"

    def table(self):
        schema = self.config.get("schema")
        return (self.q(schema) + "." if schema else "") + self.q(self.config.get("table"))

    def run(self, query, params):
        conn = self.connect()
        try:
            cur = conn.cursor()
            cur.execute(query, params)
            names = [d[0] for d in cur.description or []]
            rows = cur.fetchall()
            cur.close()
            return names, rows
        except Exception as error:
            raise SourceError(f"The query failed at the source: {str(error).splitlines()[0][:200]}") from None
        finally:
            conn.close()

    def test(self):
        table = ident(self.config.get("table"), "Table")
        schema = self.config.get("schema") or None
        _, rows = self.run("SELECT column_name FROM information_schema.columns WHERE table_schema = COALESCE(%s, DATABASE()) "
                           "AND table_name = %s ORDER BY ordinal_position", (schema, table))
        columns = [r[0] for r in rows]
        if not columns:
            raise SourceError(f"Table {table} was not found, or this account cannot read it.")
        _, estimate = self.run("SELECT table_rows FROM information_schema.tables WHERE table_schema = COALESCE(%s, DATABASE()) "
                               "AND table_name = %s", (schema, table))
        unknown = sorted(set(self.mapping.values()) - set(columns))
        if unknown:
            raise SourceError("These mapped columns do not exist: " + ", ".join(unknown))
        records = int(estimate[0][0]) if estimate and estimate[0][0] is not None else None
        if "id" not in self.mapping:
            return {"columns": columns, "records": records, "message": "Connected. Map the columns (at least Record ID) and save."}
        return {"columns": columns, "records": records, "message": "Connected and the mapping is valid."}

    def select(self):
        return ", ".join(f"CAST({self.q(col)} AS CHAR) AS {self.q(key)}" for key, col in self.mapping.items())

    def search(self, skills, filters, limit):
        from app.agents.job_matching import aliases
        if "id" not in self.mapping:
            raise SourceError("Map the Record ID column before searching this source.")
        where, params = [], []
        number = "CAST(REGEXP_SUBSTR(CAST({} AS CHAR), '[0-9]+([.][0-9]+)?') AS DECIMAL(8,2))"
        if "experience" in self.mapping and filters.get("min_experience") is not None:
            where.append(number.format(self.q(self.mapping["experience"])) + " >= %s")
            params.append(filters["min_experience"])
        if "experience" in self.mapping and filters.get("max_experience") is not None:
            where.append(number.format(self.q(self.mapping["experience"])) + " <= %s")
            params.append(filters["max_experience"])
        if "location" in self.mapping and filters.get("location"):
            where.append(f"LOWER(CAST({self.q(self.mapping['location'])} AS CHAR)) LIKE %s")
            params.append(f"%{filters['location'].lower()}%")
        text_cols = [self.mapping[k] for k in ("skills", "resume_text", "title") if k in self.mapping]
        terms = list(dict.fromkeys(v.lower() for s in skills[:20] for v in (s, *aliases(s))))[:40]
        if terms and text_cols:
            clauses = []
            for col in text_cols:
                for term in terms:
                    clauses.append(f"LOWER(CAST({self.q(col)} AS CHAR)) LIKE %s")
                    params.append(f"%{term}%")
            where.append("(" + " OR ".join(clauses) + ")")
        query = f"SELECT {self.select()} FROM {self.table()}"
        if where:
            query += " WHERE " + " AND ".join(where)
        if "updated_at" in self.mapping:
            query += f" ORDER BY {self.q(self.mapping['updated_at'])} DESC"
        query += " LIMIT %s"
        params.append(int(limit))
        names, rows = self.run(query, params)
        return [PostgresSource.record(self, dict(zip(names, row))) for row in rows]

    def document(self, ref):
        if "id" not in self.mapping:
            raise SourceError("Map the Record ID column first.")
        names, rows = self.run(f"SELECT {self.select()} FROM {self.table()} WHERE CAST({self.q(self.mapping['id'])} AS CHAR) = %s LIMIT 1", (str(ref),))
        if not rows:
            raise SourceError("This record no longer exists in the source.")
        return PostgresSource.record(self, dict(zip(names, rows[0]))), None, None


def guard_url(url, allow_private=False):
    """Outbound calls go only to https addresses on the public internet unless the server explicitly allows private
    networks (an on-premise install). This keeps a source from being pointed at Hirava's own internal services."""
    import ipaddress
    import socket
    from urllib.parse import urlsplit
    parts = urlsplit(str(url or ""))
    if parts.scheme != "https" or not parts.hostname:
        raise SourceError("The address must start with https://.")
    if parts.username or parts.password:
        raise SourceError("Put credentials in the secret fields, not in the address.")
    if allow_private:
        return
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(parts.hostname, parts.port or 443, proto=socket.IPPROTO_TCP)}
    except OSError:
        raise SourceError(f"Could not find the server {parts.hostname}.") from None
    for address in addresses:
        if not ipaddress.ip_address(address.split("%")[0]).is_global:
            raise SourceError("This address points to a private network, which this server does not allow.")


def http_client(**kwargs):
    import httpx
    # No redirects: a source must answer at the address the admin entered.
    return httpx.Client(timeout=httpx.Timeout(30, connect=10), follow_redirects=False, **kwargs)


def limited(response):
    """The response body, refusing anything over the size limit."""
    if int(response.headers.get("content-length") or 0) > MAX_DOC_BYTES or len(response.content) > MAX_DOC_BYTES:
        raise SourceError("The source returned more data than allowed.")
    return response.content


class AzureBlobSource(FileSource):
    """Résumé files in an Azure Blob Storage container, read with a read+list SAS URL the client issues (no SDK)."""
    kind = "azure_blob"
    transport = None  # tests replace this with an httpx.MockTransport

    def __init__(self, config: dict, secret: dict, allow_private=False):
        from urllib.parse import urlsplit
        self.config = config
        sas = str(secret.get("sas_url") or "").strip()
        parts = urlsplit(sas)
        container = parts.path.strip("/")
        if parts.scheme != "https" or "sig=" not in parts.query or not container or "/" in container:
            raise SourceError("Paste the container's SAS URL: https://<account>.blob.core.windows.net/<container>?sv=…&sig=…")
        if self.transport is None:
            guard_url(sas, allow_private)
        self.base, self.sas = f"https://{parts.netloc}/{container}", parts.query
        self.prefix = str(config.get("prefix") or "").lstrip("/")
        self.client = http_client(**({"transport": self.transport} if self.transport else {}))

    def call(self, url, params=""):
        try:
            response = self.client.get(f"{url}?{self.sas}{params}")
        except Exception as error:
            raise SourceError(f"Could not reach the container: {type(error).__name__}") from None
        if response.status_code == 403:
            raise SourceError("Azure refused the SAS URL. Check that it has Read and List permission and has not expired.")
        if response.status_code == 404:
            raise SourceError("The container or file was not found.")
        if response.status_code >= 300:
            raise SourceError(f"Azure answered {response.status_code}.")
        return response

    def listing(self):
        import xml.etree.ElementTree as ET
        from urllib.parse import quote
        out, marker = [], ""
        while len(out) < self.max_files():
            response = self.call(self.base, f"&restype=container&comp=list&maxresults=1000&prefix={quote(self.prefix)}"
                                            + (f"&marker={quote(marker)}" if marker else ""))
            try:
                root = ET.fromstring(limited(response))
            except ET.ParseError:
                raise SourceError("The container listing could not be read.") from None
            for blob in root.iter("Blob"):
                name = blob.findtext("Name") or ""
                if name.lower().endswith(DOC_TYPES):
                    props = blob.find("Properties")
                    size = int((props.findtext("Content-Length") if props is not None else 0) or 0)
                    stamp = (props.findtext("Etag") or props.findtext("Last-Modified") or "") if props is not None else ""
                    out.append((name, size, stamp))
            marker = root.findtext("NextMarker") or ""
            if not marker:
                break
        return out[: self.max_files()]

    def read(self, ref):
        from urllib.parse import quote
        if not ref.startswith(self.prefix) or ".." in ref.split("/"):
            raise SourceError("This file is not in the source location.")
        return limited(self.call(f"{self.base}/{quote(ref)}"))

    def test(self):
        files = self.listing()
        return {"records": len(files), "message": f"Connected. {len(files)} résumé file(s) found in the container."}


class GcsSource(S3Source):
    """Résumé files in a Google Cloud Storage bucket, read through Google's S3-compatible API with an HMAC key of a
    service account that can only view objects."""
    kind = "gcs"

    def __init__(self, config: dict, secret: dict):
        super().__init__({**config, "endpoint_url": "https://storage.googleapis.com", "region": "auto"}, secret)

    @staticmethod
    def boto(config, secret):
        import boto3
        from botocore.config import Config
        # Google's XML API does not accept the newer AWS checksum headers, so they are sent only when required.
        return boto3.client("s3", region_name="auto", endpoint_url="https://storage.googleapis.com",
                            aws_access_key_id=secret.get("access_key_id"), aws_secret_access_key=secret.get("secret_access_key"),
                            config=Config(connect_timeout=10, read_timeout=30, retries={"max_attempts": 2},
                                          request_checksum_calculation="when_required", response_checksum_validation="when_required"))

    def test(self):
        files = self.listing()
        return {"records": len(files), "message": f"Connected. {len(files)} résumé file(s) found in gs://{self.bucket}/{self.prefix}."}


def dig(data, path):
    """Value at a dotted path ('data.items', 'profile.email', 'emails.0')."""
    for part in [p for p in str(path or "").split(".") if p]:
        if isinstance(data, dict):
            data = data.get(part)
        elif isinstance(data, list) and part.isdigit() and int(part) < len(data):
            data = data[int(part)]
        else:
            return None
    return data


class RestSource:
    """Any ATS or HR system with an HTTPS API, or the Hirava connector agent running inside the client's network.

    Search: GET (query string) or POST (JSON) to search_path with skills, min_experience, max_experience, location and
    limit, renamed through `params` when the API uses other names. Records are found at records_path; each Hirava
    field is read from a dotted path in a record (`mapping`). A résumé comes from document_path, where {ref} is the
    record ID: a file (PDF, Word or text) or JSON with the text at document_text_path.
    """
    kind = "rest_api"
    transport = None  # tests replace this with an httpx.MockTransport

    def __init__(self, config: dict, secret: dict, allow_private=False):
        self.config, self.secret = config, secret
        self.base = str(config.get("base_url") or "").rstrip("/")
        if self.transport is None:
            guard_url(self.base, allow_private)
        elif not self.base.startswith("https://"):
            raise SourceError("The address must start with https://.")
        self.mapping = {k: str(v) for k, v in (config.get("mapping") or {}).items() if k in MAPPABLE and v}
        headers = {"Accept": "application/json", "User-Agent": "Hirava-TalentSources/1.0"}
        auth = config.get("auth_type") or "bearer"
        if auth == "bearer" and secret.get("token"):
            headers["Authorization"] = f"Bearer {secret['token']}"
        elif auth == "header" and secret.get("token"):
            headers[str(config.get("auth_header") or "X-API-Key")] = secret["token"]
        extra = {"auth": (secret.get("username") or "", secret.get("password") or "")} if auth == "basic" else {}
        if self.transport:
            extra["transport"] = self.transport
        self.client = http_client(headers=headers, **extra)

    def path(self, template, ref=None):
        from urllib.parse import quote
        path = str(template or "")
        if not path.startswith("/"):
            raise SourceError("API paths must start with /.")
        if ref is not None:
            path = path.replace("{ref}", quote(str(ref), safe=""))
        return self.base + path

    def call(self, method, url, **kwargs):
        try:
            response = self.client.request(method, url, **kwargs)
        except Exception as error:
            raise SourceError(f"Could not reach the API: {type(error).__name__}") from None
        if response.status_code in (401, 403):
            raise SourceError("The API refused the credentials. Check the key or token and its permissions.")
        if response.status_code == 404:
            raise SourceError("The API address or record was not found.")
        if 300 <= response.status_code < 400:
            raise SourceError("The API tried to redirect; enter the final address instead.")
        if response.status_code >= 400:
            raise SourceError(f"The API answered {response.status_code}.")
        limited(response)
        return response

    def query(self, skills, filters, limit):
        names = {"skills": "skills", "min_experience": "min_experience", "max_experience": "max_experience",
                 "location": "location", "limit": "limit", **(self.config.get("params") or {})}
        values = {"skills": ",".join(skills[:20]), "min_experience": filters.get("min_experience"),
                  "max_experience": filters.get("max_experience"), "location": filters.get("location"), "limit": int(limit)}
        return {names[k]: v for k, v in values.items() if v not in (None, "") and names.get(k)}

    def fetch(self, skills, filters, limit):
        params = self.query(skills, filters, limit)
        url = self.path(self.config.get("search_path") or "/candidates")
        if (self.config.get("method") or "GET").upper() == "POST":
            response = self.call("POST", url, json=params)
        else:
            response = self.call("GET", url, params=params)
        try:
            data = response.json()
        except ValueError:
            raise SourceError("The API did not return JSON.") from None
        rows = dig(data, self.config.get("records_path")) if self.config.get("records_path") else data
        if not isinstance(rows, list):
            raise SourceError("No list of records was found at the records path. Check the setting.")
        return rows[: int(limit)]

    def record(self, row):
        def value(key):
            found = dig(row, self.mapping[key]) if key in self.mapping else None
            return None if found is None else found

        def text(key):
            found = value(key)
            return None if found is None else str(found)
        name = value("name") or " ".join(str(x) for x in (value("first_name"), value("last_name")) if x)
        skills = value("skills")
        if isinstance(skills, list):
            skills = ", ".join(str(s.get("name") if isinstance(s, dict) else s) for s in skills)
        return {"ref": text("id"), "name": str(name or "").strip(), "email": text("email"), "phone": text("phone"),
                "skills": skills or "", "experience": text("experience"), "location": text("location"), "notice": text("notice"),
                "current_ctc": text("current_ctc"), "expected_ctc": text("expected_ctc"), "title": text("title"),
                "text": text("resume_text") or "", "updated_at": text("updated_at"), "file_name": None}

    def test(self):
        rows = self.fetch([], {}, 5)
        fields = sorted({k for r in rows if isinstance(r, dict) for k in r})
        if "id" not in self.mapping:
            return {"columns": fields, "records": None, "message": "Connected. Map the fields (at least Record ID) and save."}
        if rows and not any(isinstance(r, dict) and dig(r, self.mapping["id"]) is not None for r in rows):
            raise SourceError(f"The Record ID field '{self.mapping['id']}' was not found in the API's records.")
        return {"columns": fields, "records": None, "message": "Connected and the mapping is valid."}

    def search(self, skills, filters, limit):
        if "id" not in self.mapping:
            raise SourceError("Map the Record ID field before searching this source.")
        records = [self.record(row) for row in self.fetch(skills, filters, limit) if isinstance(row, dict)]
        return [r for r in records if r["ref"]]

    def document(self, ref):
        if not self.config.get("document_path"):
            # Without a résumé endpoint, the record itself (with any résumé text field) is what can be read.
            for row in self.fetch([], {}, 1000):
                if isinstance(row, dict) and str(dig(row, self.mapping.get("id"))) == str(ref):
                    return self.record(row), None, None
            raise SourceError("This record no longer exists in the source.")
        response = self.call("GET", self.path(self.config["document_path"], ref))
        kind = response.headers.get("content-type", "").split(";")[0].strip().lower()
        if kind == "application/json":
            data = response.json()
            record = self.record(data) if isinstance(data, dict) and self.mapping else {}
            record.update(ref=str(ref), text=str(dig(data, self.config.get("document_text_path") or "text") or record.get("text") or ""))
            return {"name": "", "file_name": None, **record}, None, None
        found = re.search(r'filename="?([^";]+)', response.headers.get("content-disposition", ""))
        extension = {"application/pdf": ".pdf", "text/plain": ".txt",
                     "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx"}.get(kind, "")
        safe_ref = re.sub(r"[^A-Za-z0-9_-]", "_", str(ref))[:40]
        file_name = found[1].strip() if found and found[1].strip().lower().endswith(DOC_TYPES) else f"resume-{safe_ref}{extension}"
        if not file_name.lower().endswith(DOC_TYPES):
            raise SourceError("The API returned a résumé in an unsupported format.")
        content = response.content
        return {"ref": str(ref), "name": "", "text": document_text(file_name, content), "file_name": file_name}, content, file_name


KINDS = ("postgres", "mysql", "s3", "gcs", "azure_blob", "folder", "rest_api")


def connector(source, settings, secret: dict, db=None):
    private = bool(getattr(settings, "talent_source_allow_private", False))
    config = source.config or {}
    if source.kind == "postgres":
        made = PostgresSource(config, secret)
    elif source.kind == "mysql":
        made = MySqlSource(config, secret)
    elif source.kind == "s3":
        made = S3Source(config, secret)
    elif source.kind == "gcs":
        made = GcsSource(config, secret)
    elif source.kind == "azure_blob":
        made = AzureBlobSource(config, secret, private)
    elif source.kind == "folder":
        made = FolderSource(config, secret, settings.talent_source_folder_roots)
    elif source.kind == "rest_api":
        made = RestSource(config, secret, private)
    else:
        raise SourceError("Unknown source type.")
    if db is not None and isinstance(made, FileSource) and config.get("index_enabled"):
        from app.modules.talent_sources.index import SourceIndex
        made.index = SourceIndex(db, source, settings)
    return made
