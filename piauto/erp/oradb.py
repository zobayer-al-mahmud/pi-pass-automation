"""Read-only Oracle access for headless PI capture — resolves each PI's internal ``P_PI_NO`` and its
attachment reference so the Preview (HTTP rwservlet) and the attachment can be fetched with NO ERP
GUI, mouse, or window focus.

HARD RULES (enforced in code):
  * SELECT-only. ``run_select`` refuses anything that is not a single SELECT/WITH statement.
  * Bind variables only — callers pass params; SQL is never built by string-concatenating values.
  * Credentials come from environment variables, never from code or the repo, and are REDACTED from
    all log output and error messages.
  * No DDL/DML/commit is ever issued; sessions are used read-only, with a bounded call timeout.

Nothing here runs until credentials are configured AND the object/column names are supplied (after
the DBA handover + one-time discovery). ``resolve_pis`` refuses to run while unconfigured, so this
module cannot accidentally fire a production query during review.

Config (see .env.example / docs/dba_handover.md):
  PIAUTO_ORA_HOST, PIAUTO_ORA_PORT, PIAUTO_ORA_SERVICE, PIAUTO_ORA_USER, PIAUTO_ORA_PASSWORD,
  PIAUTO_ORA_MODE (thin|thick), PIAUTO_ORA_CONNECT_TIMEOUT, PIAUTO_ORA_CALL_TIMEOUT_MS,
  PIAUTO_ORA_POOL_MIN, PIAUTO_ORA_POOL_MAX,
  PIAUTO_PI_VIEW, PIAUTO_PI_COL_NUMBER, PIAUTO_PI_COL_ENTRY, PIAUTO_PI_COL_PPINO,
  PIAUTO_ATT_TABLE, PIAUTO_ATT_COL_PPINO, PIAUTO_ATT_COL_DOC, PIAUTO_ATT_COL_NAME.
"""
from __future__ import annotations

import logging
import os
import re

log = logging.getLogger("piauto.erp.oradb")

_SELECT_ONLY = re.compile(r"^\s*(select|with)\b", re.IGNORECASE)
_FORBIDDEN = re.compile(r"\b(insert|update|delete|merge|drop|create|alter|truncate|grant|revoke|"
                        r"commit|rollback|begin|call|execute|savepoint|lock)\b", re.IGNORECASE)
# a bare identifier, so object/column names from env can't carry SQL
_IDENT = re.compile(r"^[A-Za-z][A-Za-z0-9_$#]*(\.[A-Za-z][A-Za-z0-9_$#]*)?$")


def _redact(text: str) -> str:
    """Remove the password (and user:pass in any DSN) from a string before it is logged/raised."""
    s = str(text)
    pw = os.environ.get("PIAUTO_ORA_PASSWORD")
    if pw:
        s = s.replace(pw, "***")
    return re.sub(r"(//)[^/@\s]+:[^/@\s]+@", r"\1***:***@", s)


class _RedactFilter(logging.Filter):
    def filter(self, record):  # noqa: A003
        try:
            record.msg = _redact(record.msg)
            if record.args:
                record.args = tuple(_redact(a) if isinstance(a, str) else a for a in record.args)
        except Exception:
            pass
        return True


log.addFilter(_RedactFilter())


def _cfg() -> dict:
    try:  # load .env (never overwrites real env vars) so credentials reach any entry point
        from .. import envload
        envload.load_env()
    except Exception:
        pass
    missing = [k for k in ("PIAUTO_ORA_HOST", "PIAUTO_ORA_SERVICE", "PIAUTO_ORA_USER",
                           "PIAUTO_ORA_PASSWORD") if not os.environ.get(k)]
    if missing:
        raise RuntimeError("Oracle config missing env vars: " + ", ".join(missing)
                           + " (see docs/dba_handover.md)")
    return {
        "host": os.environ["PIAUTO_ORA_HOST"],
        "port": int(os.environ.get("PIAUTO_ORA_PORT", "1521")),
        "service": os.environ["PIAUTO_ORA_SERVICE"],
        "user": os.environ["PIAUTO_ORA_USER"],
        "password": os.environ["PIAUTO_ORA_PASSWORD"],
        "mode": (os.environ.get("PIAUTO_ORA_MODE", "thin") or "thin").lower(),
        "connect_timeout": int(os.environ.get("PIAUTO_ORA_CONNECT_TIMEOUT", "15")),
        "call_timeout_ms": int(os.environ.get("PIAUTO_ORA_CALL_TIMEOUT_MS", "30000")),
        "pool_min": int(os.environ.get("PIAUTO_ORA_POOL_MIN", "1")),
        "pool_max": int(os.environ.get("PIAUTO_ORA_POOL_MAX", "4")),
    }


_POOL = None


def _pool():
    """Lazily create a small read-only connection pool (reused across queries)."""
    global _POOL
    if _POOL is not None:
        return _POOL
    import oracledb
    c = _cfg()
    if c["mode"] == "thick":
        oracledb.init_oracle_client()  # needs an Oracle Instant Client on PATH
    dsn = oracledb.makedsn(c["host"], c["port"], service_name=c["service"])
    try:
        _POOL = oracledb.create_pool(
            user=c["user"], password=c["password"], dsn=dsn,
            min=c["pool_min"], max=c["pool_max"], increment=1,
            tcp_connect_timeout=c["connect_timeout"], timeout=300,  # idle conns reaped after 5 min
        )
    except Exception as e:  # never leak the password in the error
        raise RuntimeError("Oracle pool creation failed: " + _redact(e)) from None
    log.info("Oracle read-only pool ready (host=%s service=%s user=%s mode=%s)",
             c["host"], c["service"], c["user"], c["mode"])
    return _POOL


def close_pool():
    global _POOL
    if _POOL is not None:
        try:
            _POOL.close()
        finally:
            _POOL = None


def run_select(sql: str, params: dict | None = None):
    """Run ONE parameterised SELECT/WITH and return a list of dict rows. Refuses anything else.
    Uses the read-only pool with a bounded call timeout; never commits."""
    if not _SELECT_ONLY.match(sql) or _FORBIDDEN.search(sql):
        raise ValueError("run_select accepts a single read-only SELECT/WITH statement only")
    c = _cfg()
    conn = _pool().acquire()
    try:
        try:
            conn.call_timeout = c["call_timeout_ms"]   # bound runaway queries (ms)
        except Exception:
            pass
        cur = conn.cursor()
        try:
            cur.execute(sql, params or {})
            cols = [d[0].lower() for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        finally:
            cur.close()
        return rows
    except Exception as e:
        log.error("read-only query failed: %s", _redact(e))
        raise RuntimeError("Oracle query failed: " + _redact(e)) from None
    finally:
        conn.close()  # returns the connection to the pool (no commit)


def _ident(name: str, what: str) -> str:
    """Validate an object/column name from config so it can be interpolated into SQL safely."""
    if not name or not _IDENT.match(name):
        raise ValueError(f"{what} is not a valid Oracle identifier: {name!r} "
                         f"(configure it after discovery; see docs/dba_handover.md)")
    return name


# --- discovery (docs/db_integration_spec.md §2); run once, read-only ------------------------------
DISCOVER_PI_COLUMNS = """
SELECT table_name, column_name FROM all_tab_columns
 WHERE column_name IN ('P_PI_NO','PI_NO','PI_NUMBER','PI_NR','ENTRY_NO','PI_ENTRY_NO','PI_ID')
 ORDER BY table_name, column_name
"""

DISCOVER_ATTACHMENT_COLUMNS = """
SELECT table_name, column_name, data_type FROM all_tab_columns
 WHERE data_type IN ('BLOB','CLOB','BFILE')
    OR column_name LIKE '%ATTACH%' OR column_name LIKE '%DOC%' OR column_name LIKE '%FILE%'
 ORDER BY table_name, column_name
"""

DISCOVER_VIEWS = """
SELECT view_name FROM all_views
 WHERE view_name LIKE '%PI%REG%' OR view_name LIKE '%PI%LIST%' OR view_name LIKE '%GR_1317%'
 ORDER BY view_name
"""


def discover():
    """Run the three read-only discovery queries and return their rows (needs only the granted
    objects to be visible). Safe to run against the restricted account."""
    return {
        "pi_columns": run_select(DISCOVER_PI_COLUMNS),
        "attachment_columns": run_select(DISCOVER_ATTACHMENT_COLUMNS),
        "views": run_select(DISCOVER_VIEWS),
    }


# --- production mapping (object/column names come from config after discovery) --------------------
def resolve_pis(pi_numbers):
    """Return {pi_number: {'pi_number','entry_no','p_pi_no'}} for the given PI numbers.

    Verifies the mapping: each requested PI must resolve to EXACTLY ONE P_PI_NO; missing or
    duplicate ids are reported rather than silently returning the wrong document.
    """
    view = _ident(os.environ.get("PIAUTO_PI_VIEW", ""), "PIAUTO_PI_VIEW")
    col_no = _ident(os.environ.get("PIAUTO_PI_COL_NUMBER", ""), "PIAUTO_PI_COL_NUMBER")
    col_entry = _ident(os.environ.get("PIAUTO_PI_COL_ENTRY", ""), "PIAUTO_PI_COL_ENTRY")
    col_ppino = _ident(os.environ.get("PIAUTO_PI_COL_PPINO", ""), "PIAUTO_PI_COL_PPINO")
    pi_numbers = list(pi_numbers)
    binds = {f"p{i}": v for i, v in enumerate(pi_numbers)}
    inlist = ", ".join(f":p{i}" for i in range(len(pi_numbers)))
    sql = (f"SELECT {col_no} AS pi_number, {col_entry} AS entry_no, {col_ppino} AS p_pi_no "
           f"FROM {view} WHERE {col_no} IN ({inlist})")
    rows = run_select(sql, binds)
    by_pi: dict[str, list] = {}
    for r in rows:
        by_pi.setdefault(str(r["pi_number"]), []).append(r)
    out, problems = {}, []
    for pi in pi_numbers:
        hits = by_pi.get(str(pi), [])
        if len(hits) == 1 and hits[0].get("p_pi_no") is not None:
            out[str(pi)] = hits[0]
        else:
            problems.append(f"{pi}: {len(hits)} row(s)" + ("" if hits else " (not found)"))
    if problems:
        log.warning("PI->P_PI_NO mapping issues: %s", "; ".join(problems))
    return {"resolved": out, "problems": problems}


def fetch_attachment_meta(p_pi_no):
    """Return attachment rows for ONE P_PI_NO (keyed by the PI's own id, so results belong to that
    PI by construction). The caller inspects the configured doc column's type (BLOB vs path vs
    doc-id) — discovery, not assumption, decides how the bytes are then retrieved."""
    table = _ident(os.environ.get("PIAUTO_ATT_TABLE", ""), "PIAUTO_ATT_TABLE")
    col_ppino = _ident(os.environ.get("PIAUTO_ATT_COL_PPINO", ""), "PIAUTO_ATT_COL_PPINO")
    col_doc = _ident(os.environ.get("PIAUTO_ATT_COL_DOC", ""), "PIAUTO_ATT_COL_DOC")
    col_name = os.environ.get("PIAUTO_ATT_COL_NAME", "")
    name_sel = f", {_ident(col_name, 'PIAUTO_ATT_COL_NAME')} AS doc_name" if col_name else ""
    sql = (f"SELECT {col_ppino} AS p_pi_no, {col_doc} AS doc{name_sel} "
           f"FROM {table} WHERE {col_ppino} = :id")
    rows = run_select(sql, {"id": p_pi_no})
    for r in rows:  # ownership self-check: every row must belong to the requested PI
        if str(r.get("p_pi_no")) != str(p_pi_no):
            raise RuntimeError(f"attachment row p_pi_no {r.get('p_pi_no')} != requested {p_pi_no}")
    return rows


def fetch_attachment_blob(p_pi_no):
    """Read the attachment BLOB bytes for ONE P_PI_NO (used when discovery shows the doc column is a
    BLOB/BFILE). Returns (bytes | None, doc_name | None). The LOB is read inside the cursor scope."""
    table = _ident(os.environ.get("PIAUTO_ATT_TABLE", ""), "PIAUTO_ATT_TABLE")
    col_ppino = _ident(os.environ.get("PIAUTO_ATT_COL_PPINO", ""), "PIAUTO_ATT_COL_PPINO")
    col_doc = _ident(os.environ.get("PIAUTO_ATT_COL_DOC", ""), "PIAUTO_ATT_COL_DOC")
    col_name = os.environ.get("PIAUTO_ATT_COL_NAME", "")
    name_sel = f", {_ident(col_name, 'PIAUTO_ATT_COL_NAME')}" if col_name else ""
    sql = f"SELECT {col_doc}{name_sel} FROM {table} WHERE {col_ppino} = :id"
    c = _cfg()
    conn = _pool().acquire()
    try:
        try:
            conn.call_timeout = c["call_timeout_ms"]
        except Exception:
            pass
        cur = conn.cursor()
        try:
            cur.execute(sql, {"id": p_pi_no})
            row = cur.fetchone()
        finally:
            cur.close()
        if not row:
            return (None, None)
        doc, name = row[0], (row[1] if len(row) > 1 else None)
        if doc is None:
            data = None
        elif hasattr(doc, "read"):   # oracledb LOB
            data = doc.read()
        else:
            data = bytes(doc)
        return (data, name)
    except Exception as e:
        log.error("attachment blob read failed: %s", _redact(e))
        raise RuntimeError("Oracle attachment read failed: " + _redact(e)) from None
    finally:
        conn.close()
