"""Flask application factory."""
import logging
import mimetypes
import os
from urllib.parse import urlsplit

from flask import Flask, abort, jsonify, redirect, render_template, request
from flask_cors import CORS
from infrastructure.paths import resource_path

log = logging.getLogger(__name__)


def _fix_mimetypes() -> None:
    """Force correct MIME types for web assets.

    On Windows, Python's mimetypes reads the registry, where third-party
    software often re-registers .js as text/plain. Browsers then refuse to
    execute every script ("Expected a JavaScript module…"), freezing the UI.
    """
    for ext, mime_type in (
        (".js", "text/javascript"),
        (".mjs", "text/javascript"),
        (".css", "text/css"),
        (".svg", "image/svg+xml"),
        (".json", "application/json"),
        (".wasm", "application/wasm"),
    ):
        guessed, _ = mimetypes.guess_type(f"x{ext}")
        if guessed and guessed != mime_type:
            log.warning(
                "[startup] system MIME table maps %s to %r (likely a broken "
                "Windows registry entry); forcing %r",
                ext, guessed, mime_type,
            )
        mimetypes.add_type(mime_type, ext)


_STATIC_MIME_BY_EXT = {
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".css": "text/css",
    ".svg": "image/svg+xml",
    ".json": "application/json",
    ".wasm": "application/wasm",
}


def _enforce_static_mime(app: Flask) -> None:
    """Safety net: serve known static extensions with the correct MIME type
    regardless of what the OS MIME table says."""
    @app.after_request
    def _force_static_mimetype(response):
        if response.mimetype == "text/plain" and request.path.startswith(app.static_url_path + "/"):
            for ext, mime_type in _STATIC_MIME_BY_EXT.items():
                if request.path.endswith(ext):
                    response.mimetype = mime_type
                    break
        return response


def _start_background_services() -> None:
    """Start long-lived background services (local only, skipped on Vercel).

    The bundled MCP resource tree is no longer shipped in the repository, so
    there is no local MCP background service to start. External Stdio/SSE MCP
    servers are configured at runtime through ``/api/mcp/servers``.
    """
    if os.environ.get("VERCEL"):
        return


def _run_startup_hooks() -> None:
    try:
        from agent.hooks.models import HookContext
        from data.hooks_store import load_engine

        engine = load_engine()
        engine.run_hooks("startup", HookContext(event_name="startup"))
    except Exception as exc:
        log.warning("[startup] hooks skipped: %s", exc)


def create_app() -> Flask:
    _fix_mimetypes()
    _start_background_services()

    app = Flask(
        __name__,
        template_folder=str(resource_path("templates")),
        static_folder=str(resource_path("static")),
    )
    _enforce_static_mime(app)
    from .auth import (
        SECRET_KEY as _AUTH_SECRET,
        is_cloud_managed as _is_cloud,
        is_desktop_client as _is_desktop,
        run_mode as _run_mode,
    )
    app.secret_key = _AUTH_SECRET
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=bool(_is_cloud()),
        MAX_CONTENT_LENGTH=8 * 1024 ** 3 + 16 * 1024 ** 2,
    )
    @app.errorhandler(413)
    def upload_budget_exceeded(_error):
        return jsonify({"ok": False, "code": "budget_exceeded",
                        "error": "上传内容超过服务器请求预算 / Upload exceeds the server request budget"}), 413

    local_origins = [
        r"http://localhost(?::\d+)?",
        r"http://127\.0\.0\.1(?::\d+)?",
        r"http://\[::1\](?::\d+)?",
    ]
    CORS(
        app,
        resources={r"/api/*": {"origins": local_origins}},
        allow_headers=["Content-Type", "X-Requested-With", "A2A-Version"],
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    )

    from .models          import bp as models_bp
    from .datasource      import bp as datasource_bp
    from .chat            import bp as chat_bp
    from .saved_sessions  import bp as saved_sessions_bp
    from .system          import bp as system_bp
    from .output          import bp as output_bp
    from .mcp             import bp as mcp_bp
    from .dashboard       import bp as dashboard_bp
    from .knowledge       import bp as knowledge_bp
    from .workspace       import bp as workspace_bp
    try:
        from .memory      import bp as memory_bp
    except ImportError:
        memory_bp = None
    from .jobs            import bp as jobs_bp
    from .skills          import bp as skills_bp
    from .commands        import bp as commands_bp
    from .desktop         import bp as desktop_bp
    from .hooks           import bp as hooks_bp
    from .lifecycle       import bp as lifecycle_bp
    from .teams           import bp as teams_bp
    from .business_canvas import bp as business_canvas_bp
    from .workflows       import bp as workflows_bp
    from .workflow_runs   import bp as workflow_runs_bp
    from .auth             import bp as auth_bp
    from .admin            import bp as admin_bp
    from .gpu              import bp as gpu_bp
    from .forecast         import bp as forecast_bp
    from .local_services   import bp as local_services_bp
    from .feishu_bot       import bp as feishu_bot_bp
    from .datasets         import bp as datasets_bp
    from .training         import bp as training_bp
    from .cluster          import bp as cluster_bp

    app.register_blueprint(models_bp)
    app.register_blueprint(datasource_bp)
    app.register_blueprint(chat_bp)
    app.register_blueprint(saved_sessions_bp)
    app.register_blueprint(system_bp)
    app.register_blueprint(output_bp)
    app.register_blueprint(mcp_bp)
    app.register_blueprint(dashboard_bp)
    app.register_blueprint(knowledge_bp)
    app.register_blueprint(workspace_bp)
    if memory_bp:
        app.register_blueprint(memory_bp)
    app.register_blueprint(jobs_bp)
    app.register_blueprint(skills_bp)
    app.register_blueprint(commands_bp)
    app.register_blueprint(desktop_bp)
    app.register_blueprint(hooks_bp)
    app.register_blueprint(lifecycle_bp)
    app.register_blueprint(teams_bp)
    app.register_blueprint(business_canvas_bp)
    app.register_blueprint(workflows_bp)
    app.register_blueprint(workflow_runs_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(gpu_bp)
    app.register_blueprint(forecast_bp)
    app.register_blueprint(local_services_bp)
    app.register_blueprint(feishu_bot_bp)
    app.register_blueprint(datasets_bp)
    app.register_blueprint(training_bp)
    app.register_blueprint(cluster_bp)
    try:
        from infrastructure.feishu_long_connection import start_long_connection

        start_long_connection(app)
    except Exception as exc:
        # The app remains usable when the optional Feishu SDK is unavailable.
        log.warning("[startup] Feishu long connection skipped: %s", type(exc).__name__)
    _run_startup_hooks()
    if _run_mode() != "cloud":
        try:
            from infrastructure.forecast_runtime import resume_enabled
            resume_enabled()
        except Exception as exc:
            log.warning("[forecast] optional auto-start unavailable: %s", type(exc).__name__)
        try:
            from infrastructure.remote_training_recovery import start_remote_reconciliation
            start_remote_reconciliation(app)
        except Exception as exc:
            log.warning("[training] durable reconciliation unavailable: %s", type(exc).__name__)

    @app.before_request
    def reject_cross_origin_writes():
        """Block browser writes from an unrelated origin while preserving CLI use."""
        if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
            return None
        if (request.headers.get("Sec-Fetch-Site") or "").strip().lower() == "cross-site":
            abort(403, description="Cross-origin write rejected")
        origin = (request.headers.get("Origin") or "").strip()
        if not origin:
            return None
        try:
            from infrastructure.local_access import is_loopback_host

            parsed = urlsplit(origin)
            same_origin = parsed.netloc.lower() == request.host.lower()
            request_parts = urlsplit(f"//{request.host}")
            origin_port = parsed.port or (443 if parsed.scheme == "https" else 80)
            request_port = request_parts.port or (443 if request.scheme == "https" else 80)
            local_origin = (
                is_loopback_host(parsed.hostname or "")
                and is_loopback_host(request_parts.hostname or "")
                and origin_port == request_port
            )
        except ValueError:
            same_origin = local_origin = False
        if not same_origin and not local_origin:
            abort(403, description="Cross-origin write rejected")
        return None

    @app.before_request
    def cloud_auth_guard():
        """Require auth for cloud-linked modes; standalone desktop/local is open."""
        mode = _run_mode()
        if mode == "local":
            return None
        path = request.path
        # Exempt auth endpoints, health check, static files, and the login page
        if (path.startswith("/api/auth/")
                or path == "/api/models/catalog"
                or path == "/api/desktop/llm/chat/completions"
                or path == "/api/health"
                or path == "/api/feishu-bot/events"
                or path.startswith("/static/") or path == "/login"
                or path == "/favicon.ico"):
            return None
        if not path.startswith("/api/"):
            return None
        from .auth import current_user
        if not current_user():
            return jsonify({"error": "请先登录", "needs_auth": True}), 401
        return None

    @app.before_request
    def local_remote_access_guard():
        """Keep local/desktop modes loopback-only unless BAA_LOCAL_TOKEN is set."""
        if _run_mode() == "cloud":
            return None
        path = request.path
        if (not path.startswith("/api/")
                or path in {"/api/health", "/api/feishu-bot/events"}):
            return None
        if path == "/api/auth/login":
            # Loopback login calls may arrive through a local proxy header in
            # desktop mode; non-loopback Host/remote callers still need a token.
            from infrastructure.local_access import is_loopback_address
            from .local_access import is_local_hostname

            if is_loopback_address(request.remote_addr) and is_local_hostname():
                return None
        from .local_access import is_local_request_trusted, request_has_valid_local_token

        if is_local_request_trusted() or request_has_valid_local_token():
            return None
        return jsonify({
            "error": "本地模式仅允许本机访问；如需远程访问，请设置 BAA_LOCAL_TOKEN，"
                     "并通过 Authorization: Bearer、X-BAA-Token 或 /local-auth 登录。",
            "code": "local_access_denied",
        }), 403

    @app.get("/local-auth")
    def local_auth():
        """Exchange BAA_LOCAL_TOKEN for an HttpOnly browser cookie."""
        if _run_mode() == "cloud":
            abort(404)
        from infrastructure.local_access import local_access_token, token_matches

        token = (request.args.get("token") or "").strip()
        if not token_matches(token):
            return jsonify({
                "error": "Invalid or missing local access token",
                "code": "local_auth_invalid",
            }), 403
        next_path = (request.args.get("next") or "/").strip()
        if (not next_path.startswith("/") or next_path.startswith("//")
                or any(ch in next_path for ch in ("\\", "\r", "\n", "%"))):
            next_path = "/"
        response = redirect(next_path)
        forwarded_proto = (request.headers.get("X-Forwarded-Proto") or "").strip().lower()
        response.set_cookie(
            "baa_local_token",
            local_access_token(),
            httponly=True,
            samesite="Strict",
            secure=bool(request.is_secure or forwarded_proto == "https"),
            max_age=7 * 24 * 3600,
            path="/",
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/")
    def index():
        mode = _run_mode()
        if mode != "local":
            from .auth import current_user
            if not current_user():
                from .auth import _agreement_ctx
                return render_template("login.html", quota_limit=__import__("data.auth_store", fromlist=["DAILY_TOKEN_LIMIT"]).DAILY_TOKEN_LIMIT, **_agreement_ctx())
        resp = render_template(
            "agent_chat.html",
            desktop_lifecycle_enabled=_is_desktop() and mode != "cloud",
            is_cloud_managed=mode == "cloud",
            run_mode=mode,
        )
        from flask import make_response
        resp = make_response(resp)
        # Always revalidate the HTML entry page so the browser picks up the
        # latest versioned JS/CSS references instead of serving a stale copy
        # that points to an older (unversioned) chat-app.js bundle.
        resp.headers["Cache-Control"] = "no-store, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
        return resp

    @app.get("/api/health")
    def health():
        """Readiness probe without disclosing deployment configuration."""
        if _run_mode() == "cloud":
            from infrastructure.paths import account_storage_ready
            if not account_storage_ready():
                return {
                    "ok": False,
                    "status": "unhealthy",
                    "service": "business-analytics-agent",
                    "code": "persistent_account_storage_unavailable",
                }, 503
        return {
            "ok": True,
            "status": "healthy",
            "service": "business-analytics-agent",
        }

    @app.after_request
    def add_security_headers(response):
        """Apply a restrictive browser baseline while allowing generated charts."""
        if _run_mode() == "cloud" and (
            request.path.startswith("/api/")
            or request.path.startswith("/dashboard/")
            or request.path == "/admin"
        ):
            response.headers["Cache-Control"] = "no-store, must-revalidate"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        is_chart = request.path.startswith("/api/chart/")
        is_drawio = request.path.startswith("/static/drawio/")
        if is_chart:
            # Enforce isolation even for legacy HTML, direct navigation and old clients.
            response.headers["Cache-Control"] = "private, no-store"
            response.headers["Content-Security-Policy"] = (
                "sandbox allow-scripts; "
                "default-src 'none'; "
                "script-src 'unsafe-inline'; "
                "style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data: blob:; "
                "font-src 'self' data:; "
                "connect-src 'none'; "
                "base-uri 'none'; "
                "form-action 'none'; "
                "frame-ancestors 'self'"
            )
        elif is_drawio:
            # Self-hosted draw.io editor must be frameable by the chat page
            # (same origin) and needs worker/wasm for deflate + inline styles.
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "script-src 'self' 'unsafe-inline' 'unsafe-eval' blob:; "
                "worker-src 'self' blob:; "
                "style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data: blob: https:; "
                "font-src 'self' data:; "
                "connect-src 'self'; "
                "frame-src 'self'; "
                "object-src 'none'; "
                "base-uri 'self'; "
                "form-action 'self'; "
                "frame-ancestors 'self'"
            )
            response.headers["Cache-Control"] = "no-store, must-revalidate"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        elif request.path == "/login":
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "script-src 'self' 'unsafe-inline'; "
                "style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; "
                "font-src 'self' data:; "
                "connect-src 'self'; "
                "base-uri 'self'; "
                "form-action 'self'; "
                "frame-ancestors 'none'"
            )
        else:
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "script-src 'self'; "
                "style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data: blob:; "
                "font-src 'self' data:; "
                "connect-src 'self'; "
                "frame-src 'self'; "
                "object-src 'none'; "
                "base-uri 'self'; "
                "form-action 'self'; "
                "frame-ancestors 'none'"
            )
            response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = (
            "camera=(), microphone=(), geolocation=(), payment=(), usb=()"
        )
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        return response

    if _run_mode() != "cloud":
        bind_host = ""
        for name in ("BAA_HOST", "BAA_DESKTOP_HOST"):
            value = (os.environ.get(name) or "").strip()
            if value:
                bind_host = value
                break
        if bind_host:
            from infrastructure.local_access import is_loopback_host, local_access_token

            if not is_loopback_host(bind_host):
                if local_access_token():
                    log.warning(
                        "[security] non-loopback bind %s: remote API access requires BAA_LOCAL_TOKEN",
                        bind_host,
                    )
                else:
                    log.warning(
                        "[security] non-loopback bind %s without BAA_LOCAL_TOKEN: "
                        "remote requests to local/desktop modes are rejected",
                        bind_host,
                    )

    return app
