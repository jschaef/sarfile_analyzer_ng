"""MCP server (Streamable HTTP) for the SAR File Analyzer API.

Environment:
    SAR_API_URL        Base URL of the REST API (default http://127.0.0.1:8100)
    SAR_API_USERNAME   API user (existing analyzer account)
    SAR_API_PASSWORD   API password
    SAR_MCP_HOST       Bind address (default 127.0.0.1)
    SAR_MCP_PORT       Port (default 8200)
    SAR_MCP_OUTPUT_DIR Where generated PNG/PDF files are written
                       (default: <repo>/mcp_server/output)

Run:
    python -m mcp_server.server

Needs the mcp SDK 2.x (MCPServer; 1.x called it FastMCP).

The server is stateful (MCPServer default) - required for Streamable HTTP
clients behind reverse proxies. When proxying, force HTTP/1.1 and forward
/mcp unchanged: the server serves exactly /mcp and answers /mcp/ with a 307
back to /mcp, so no rewrite is needed (and none towards /mcp/).
"""

import base64
import os
import time
from pathlib import Path
from typing import Any

import httpx
from mcp.server.mcpserver import Context, MCPServer
# mcp 2.x hides the text of any other exception from the client; only
# ToolError reaches the agent with its message ("API error 400: ...").
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.utilities.types import Image

API_URL = os.getenv("SAR_API_URL", "http://127.0.0.1:8100").rstrip("/")
API_PREFIX = "/api/v1"
OUTPUT_DIR = Path(
    os.getenv("SAR_MCP_OUTPUT_DIR", Path(__file__).resolve().parent / "output")
)
MAX_INLINE_IMAGE_BYTES = int(os.getenv("SAR_MCP_MAX_INLINE_IMAGE", 800_000))

_verify_setting: object | None = None


def _ssl_verify() -> object:
    """TLS verification for the httpx client talking to the API.

    Default: httpx default (certifi + SSL_CERT_FILE if set), i.e. Python's
    strict RFC-5280 checks. Set SAR_MCP_TLS_RELAX_STRICT=1 to keep CA pinning
    but clear VERIFY_X509_STRICT — needed when the CA chain is not
    strict-clean (e.g. a private Sub-CA whose basicConstraints are not marked
    critical, which Python >=3.13 rejects). Trust is unchanged; only the RFC
    format nitpick is relaxed (same leniency curl/Node have by default).
    """
    global _verify_setting
    if _verify_setting is None:
        if os.getenv("SAR_MCP_TLS_RELAX_STRICT", "").lower() in ("1", "true", "yes"):
            import ssl

            ctx = ssl.create_default_context(cafile=os.getenv("SSL_CERT_FILE"))
            ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
            _verify_setting = ctx
        else:
            _verify_setting = True
    return _verify_setting

mcp = MCPServer(
    "sar-analyzer",
    instructions=(
        "Analyze Linux sysstat/sar files: upload SAR files (converted to "
        "parquet automatically), list headers/metrics, fetch statistics and "
        "render charts as PNG or PDF. Charts are saved to the output "
        "directory; small PNGs are also returned inline."
    ),
)

# Per-MCP-session credentials: sessions start on the service account from the
# environment; the `login` tool switches a single session to another analyzer
# user without affecting other connected clients. Key 0 = env default.
_DEFAULT_KEY = 0
_sessions: dict[int, dict] = {}


def _default_creds() -> dict:
    return {
        "username": os.getenv("SAR_API_USERNAME"),
        "password": os.getenv("SAR_API_PASSWORD"),
        "token": None,
        "expiry": 0.0,
    }


def _session_key(ctx: Context | None) -> int:
    session = getattr(ctx, "session", None) if ctx else None
    return id(session) if session is not None else _DEFAULT_KEY


def _creds(session_key: int) -> dict:
    if session_key not in _sessions:
        _sessions[session_key] = _default_creds()
    return _sessions[session_key]


def _login_creds(client: httpx.Client, creds: dict) -> str:
    if not creds["username"] or not creds["password"]:
        raise ToolError(
            "No credentials: configure SAR_API_USERNAME/PASSWORD "
            "or use the login tool"
        )
    response = client.post(
        f"{API_URL}{API_PREFIX}/token",
        json={"username": creds["username"], "password": creds["password"]},
    )
    if response.status_code == 401:
        raise ToolError(f"Login failed for {creds['username']!r}: invalid credentials")
    response.raise_for_status()
    data = response.json()
    creds["token"] = data["access_token"]
    creds["expiry"] = data.get("expires_at", time.time() + 3600)
    return creds["token"]


def _request(
    method: str,
    path: str,
    *,
    session_key: int = _DEFAULT_KEY,
    expect_json: bool = True,
    **kwargs,
) -> Any | httpx.Response:
    """Authenticated API call with automatic (re-)login for the session's user."""
    creds = _creds(session_key)
    with httpx.Client(timeout=300.0, verify=_ssl_verify()) as client:
        if not creds["token"] or time.time() > creds["expiry"] - 60:
            _login_creds(client, creds)
        headers = {"Authorization": f"Bearer {creds['token']}"}
        response = client.request(
            method, f"{API_URL}{API_PREFIX}{path}", headers=headers, **kwargs
        )
        if response.status_code == 401:
            headers = {"Authorization": f"Bearer {_login_creds(client, creds)}"}
            response = client.request(
                method, f"{API_URL}{API_PREFIX}{path}", headers=headers, **kwargs
            )
        if response.status_code >= 400:
            try:
                detail = response.json().get("detail", response.text)
            except Exception:
                detail = response.text
            raise ToolError(f"API error {response.status_code}: {detail}")
        return response.json() if expect_json else response


def _save_output(payload: bytes, filename: str) -> Path:
    target = OUTPUT_DIR / filename
    try:
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
    except OSError as exc:
        raise ToolError(f"Cannot write {target}: {exc}") from exc
    return target


def _filename_from_response(response: httpx.Response, fallback: str) -> str:
    disposition = response.headers.get("content-disposition", "")
    if 'filename="' in disposition:
        return disposition.split('filename="')[1].rstrip('"')
    return fallback


def _chart_result(response: httpx.Response, fallback_name: str) -> list:
    """Save the chart and return [description, Image?]."""
    payload = response.content
    filename = _filename_from_response(response, fallback_name)
    target = _save_output(payload, filename)
    result: list = [f"Saved: {target} ({len(payload)} bytes)"]
    if (
        response.headers.get("content-type", "").startswith("image/png")
        and len(payload) <= MAX_INLINE_IMAGE_BYTES
    ):
        result.append(Image(data=payload, format="png"))
    return result


# --------------------------------------------------------------------------
# tools
# --------------------------------------------------------------------------
@mcp.tool()
def login(username: str, password: str, ctx: Context) -> dict:
    """Log this MCP session in as a different analyzer user.

    Only affects the current session: uploads, files and charts then belong
    to that user (upload/<username>/). Other connected clients keep their
    own login. Without login, the session uses the configured service
    account."""
    creds = {"username": username, "password": password, "token": None, "expiry": 0.0}
    with httpx.Client(timeout=60.0, verify=_ssl_verify()) as client:
        _login_creds(client, creds)
    _sessions[_session_key(ctx)] = creds
    me = _request("GET", "/users/me", session_key=_session_key(ctx))
    return {"logged_in_as": me["username"], "role": me["role"]}


@mcp.tool()
def logout(ctx: Context) -> dict:
    """Reset this MCP session back to the configured service account."""
    _sessions.pop(_session_key(ctx), None)
    default_user = os.getenv("SAR_API_USERNAME")
    return {"logged_in_as": default_user, "note": "back to service account"}


@mcp.tool()
def whoami(ctx: Context) -> dict:
    """Show which analyzer user this MCP session currently acts as."""
    return _request("GET", "/users/me", session_key=_session_key(ctx))


@mcp.tool()
def create_user(username: str, password: str, ctx: Context, role: str = "user") -> dict:
    """Create a new analyzer user (web UI + API login).

    The session's current user needs the admin role. Roles: 'user' or 'admin'.
    """
    return _request(
        "POST",
        "/users",
        session_key=_session_key(ctx),
        json={"username": username, "password": password, "role": role},
    )


@mcp.tool()
def list_users(ctx: Context) -> dict:
    """List all analyzer users and their roles (admin only)."""
    return _request("GET", "/users", session_key=_session_key(ctx))


@mcp.tool()
def disk_usage(ctx: Context) -> dict:
    """Disk usage of the server-side upload directories, per user (admin only).

    Shows total/sar/pdf/tmp bytes and file counts per user, largest consumers
    first, and flags directories of deleted accounts (orphan_user).
    """
    return _request("GET", "/admin/disk-usage", session_key=_session_key(ctx))


@mcp.tool()
def cleanup_old_files(
    ctx: Context,
    days: int = 30,
    username: str | None = None,
    dry_run: bool = True,
) -> dict:
    """Delete uploaded SAR files and generated PDFs older than `days` days
    (default 30), plus orphaned upload temp files and empty legacy chart
    directories (admin only).

    By default this is a DRY RUN that only previews what would be removed.
    Review the preview, then call again with dry_run=False to really delete.
    Optional `username` limits the cleanup to one user's directory.
    """
    return _request(
        "POST",
        "/admin/cleanup",
        session_key=_session_key(ctx),
        json={"days": days, "username": username, "dry_run": dry_run},
    )


@mcp.tool()
def list_sar_files(ctx: Context) -> dict:
    """List the SAR files (parquet) available for analysis."""
    return _request("GET", "/files", session_key=_session_key(ctx))


@mcp.tool()
def upload_sar_file(
    ctx: Context,
    file_path: str | None = None,
    content_base64: str | None = None,
    filename: str | None = None,
) -> dict:
    """Upload a SAR file (ASCII or binary 'saXXXXXXXX') and convert it to
    parquet.

    Prefer file_path: it is read where THIS MCP server runs and streamed to
    the API without base64. When the server runs locally (stdio), a normal
    local path just works. Only use content_base64 (+ filename) as a
    fallback when the file is not reachable from the server's filesystem;
    avoid it for large files (it inflates the request by ~33% and is passed
    inline).
    """
    if file_path:
        path = Path(file_path).expanduser()
        if not path.exists():
            raise ToolError(f"File not found: {path}")
        if not path.is_file():
            raise ToolError(f"Not a regular file: {path}")
        try:
            content = path.read_bytes()
        except OSError as exc:
            raise ToolError(f"Cannot read {path}: {exc}") from exc
        name = filename or path.name
    elif content_base64 and filename:
        try:
            content = base64.b64decode(content_base64)
        except ValueError as exc:
            raise ToolError(f"content_base64 is not valid base64: {exc}") from exc
        name = filename
    else:
        raise ToolError("Provide file_path or (content_base64 and filename)")
    return _request(
        "POST", "/files", session_key=_session_key(ctx), files={"files": (name, content)}
    )


@mcp.tool()
def delete_sar_file(name: str, ctx: Context) -> dict:
    """Delete an uploaded SAR file (parquet) from the server."""
    return _request("DELETE", f"/files/{name}", session_key=_session_key(ctx))


@mcp.tool()
def get_file_info(name: str, ctx: Context) -> dict:
    """OS details, time range, restarts and all headers (with aliases and
    metrics) of a SAR file."""
    return _request("GET", f"/files/{name}", session_key=_session_key(ctx))


@mcp.tool()
def get_header_details(name: str, header: str, ctx: Context) -> dict:
    """Metrics, sub-devices (CPUs, disks, NICs, ...) and time range for one
    header of a SAR file. `header` accepts an alias like 'CPU' or 'Load'."""
    return _request(
        "GET", f"/files/{name}/headers/{header}", session_key=_session_key(ctx)
    )


@mcp.tool()
def get_statistics(
    name: str,
    header: str,
    ctx: Context,
    metric: str | None = None,
    device: str | None = None,
    start: str | None = None,
    end: str | None = None,
) -> dict:
    """describe() statistics (count/mean/std/min/max/quartiles) for a header
    or a single metric. start/end accept 'HH:MM[:SS]' or ISO timestamps."""
    params = {
        k: v
        for k, v in {
            "header": header,
            "metric": metric,
            "device": device,
            "start": start,
            "end": end,
        }.items()
        if v is not None
    }
    return _request(
        "GET", f"/files/{name}/statistics", session_key=_session_key(ctx), params=params
    )


@mcp.tool()
def find_anomalies(
    name: str,
    ctx: Context,
    headers: str | None = None,
    metrics: str | None = None,
    start: str | None = None,
    end: str | None = None,
    top: int = 20,
) -> dict:
    """What stands out in a sar file, without being told what to look for.

    Use this to answer "is there anything odd in this file". Two criteria:
    "spike" (the maximum sits far above the upper quartile AND well above the
    median) and "elevated" (a percent metric spends a tenth of its samples at
    or above 80). Every finding carries its numbers - median, quartile, peak,
    sample count - so you can judge it instead of trusting the label.

    Findings come back strongest first; READ THE RANKING, NOT THE COUNT. A busy
    machine produces many, a quiet one almost none. `headers` and `metrics` are
    comma separated and narrow the search (aliases work too), e.g.
    metrics="ldavg-1,%iowait". For a specific value band use
    find_metric_range instead.
    """
    params = {
        k: v
        for k, v in {
            "headers": headers,
            "metrics": metrics,
            "start": start,
            "end": end,
            "top": top,
        }.items()
        if v is not None
    }
    return _request(
        "GET", f"/files/{name}/anomalies", session_key=_session_key(ctx), params=params
    )


@mcp.tool()
def find_metric_range(
    name: str,
    header: str,
    metric: str,
    ctx: Context,
    min: float | None = None,
    max: float | None = None,
    start: str | None = None,
    end: str | None = None,
    limit: int = 500,
) -> dict:
    """Where a metric lies between min and max, and on which devices.

    Call it WITHOUT min/max first: that returns only the value range
    (value_min/value_max) plus the covered time span, which is what you need to
    pick sensible bounds. With bounds it returns the number of matches, a
    summary per device (count, first, last, peak) and up to `limit` matching
    samples.

    Works for headers with sub-devices (every CPU, every interface - not just
    the 'all' aggregate) and for headers without them, such as Load; those
    report device null. start/end accept 'HH:MM[:SS]' or ISO timestamps.
    """
    params = {
        k: v
        for k, v in {
            "header": header,
            "metric": metric,
            "min": min,
            "max": max,
            "start": start,
            "end": end,
            "limit": limit,
        }.items()
        if v is not None
    }
    return _request(
        "GET", f"/files/{name}/threshold", session_key=_session_key(ctx), params=params
    )


@mcp.tool()
def get_data(
    name: str,
    header: str,
    ctx: Context,
    metric: str | None = None,
    device: str | None = None,
    start: str | None = None,
    end: str | None = None,
    max_rows: int = 200,
) -> dict:
    """Raw time-series data for a header/metric as records. Large results are
    truncated to max_rows (increase deliberately if needed)."""
    params = {
        k: v
        for k, v in {
            "header": header,
            "metric": metric,
            "device": device,
            "start": start,
            "end": end,
        }.items()
        if v is not None
    }
    data = _request(
        "GET", f"/files/{name}/data", session_key=_session_key(ctx), params=params
    )
    if data["rows"] > max_rows:
        data["data"] = data["data"][:max_rows]
        data["truncated_to"] = max_rows
    return data


@mcp.tool()
def generate_chart(
    file: str,
    header: str,
    ctx: Context,
    metric: str | None = None,
    device: str | None = None,
    start: str | None = None,
    end: str | None = None,
    backend: str = "bokeh",
    format: str = "png",
    width: int = 1200,
    height: int = 400,
    font_size: int = 12,
) -> list:
    """Render a chart for one SAR file as PNG or PDF.

    With `metric` a single-metric detail chart, without it an overview of all
    metrics of the header. backend: 'bokeh' (like the web UI, needs Firefox
    on the API host) or 'altair' (browserless). The file is saved to the
    output directory; small PNGs are also returned inline.
    """
    body = {
        "file": file,
        "header": header,
        "metric": metric,
        "device": device,
        "start": start,
        "end": end,
        "backend": backend,
        "format": format,
        "width": width,
        "height": height,
        "font_size": font_size,
    }
    response = _request(
        "POST",
        "/charts/single",
        session_key=_session_key(ctx),
        json=body,
        expect_json=False,
    )
    return _chart_result(response, f"{file}_{header}.{format}")


@mcp.tool()
def generate_overview(
    file: str,
    ctx: Context,
    aliases: list[str] | None = None,
    start: str | None = None,
    end: str | None = None,
    backend: str = "bokeh",
    format: str = "pdf",
    width: int = 1200,
    height: int = 400,
) -> list:
    """Graphical overview across several headers of one SAR file.

    Default headers: CPU, Kernel tables, Load, Memory utilization, Swap
    utilization. format 'pdf' = one multi-page PDF, 'png' = zip of PNGs.
    """
    body = {
        "file": file,
        "aliases": aliases,
        "start": start,
        "end": end,
        "backend": backend,
        "format": format,
        "width": width,
        "height": height,
    }
    response = _request(
        "POST",
        "/charts/overview",
        session_key=_session_key(ctx),
        json=body,
        expect_json=False,
    )
    suffix = "pdf" if format == "pdf" else "zip"
    return _chart_result(response, f"{file}_overview.{suffix}")


@mcp.tool()
def compare_files(
    files: list[str],
    header: str,
    metric: str,
    ctx: Context,
    device: str | None = None,
    mode: str = "overlay",
    backend: str = "bokeh",
    format: str = "png",
    width: int = 1200,
    height: int = 400,
) -> list:
    """Compare one metric across several SAR files (different days/hosts).

    mode 'overlay' stacks all days onto one 24h axis (one color per day),
    'sequential' keeps the real time axis.
    """
    body = {
        "files": files,
        "header": header,
        "metric": metric,
        "device": device,
        "mode": mode,
        "backend": backend,
        "format": format,
        "width": width,
        "height": height,
    }
    response = _request(
        "POST",
        "/charts/multi",
        session_key=_session_key(ctx),
        json=body,
        expect_json=False,
    )
    return _chart_result(response, f"multi_{header}_{metric}.{format}")


if __name__ == "__main__":
    # streamable-http (default): remote server on the host, zero client
    #   install, but client-local file uploads must go base64-through-context.
    # stdio: run this same server LOCALLY (per user, in the gemini/claude
    #   config), pointed at the remote SAR_API_URL. Then upload_sar_file with
    #   a LOCAL file_path streams the bytes straight to the API (no base64).
    transport = os.getenv("SAR_MCP_TRANSPORT", "streamable-http")
    if transport == "stdio":
        mcp.run(transport="stdio")
    else:
        # mcp 2.x takes host/port at run time, no longer in the constructor
        mcp.run(
            transport=transport,
            host=os.getenv("SAR_MCP_HOST", "127.0.0.1"),
            port=int(os.getenv("SAR_MCP_PORT", "8200")),
        )
