"""Flask application factory for Service Status Monitor."""

from flask import Flask
import logging
import os
import atexit
from pathlib import Path
from logging.handlers import WatchedFileHandler
from dotenv import load_dotenv

from app.services.config_manager import ConfigManager
from app.services.status_checker import StatusChecker


def _configure_logging(app: Flask) -> None:
    """Configure logging safely for both dev and prod."""
    log_level = os.getenv("LOG_LEVEL", app.config.get("LOG_LEVEL", "INFO")).upper()
    log_path = os.getenv(
        "SERVICE_LOG_PATH",
        app.config["LOG_FILE"]
    )

    log_dir = Path(log_path).parent
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(
            f"Unable to open service log file {log_path!r}; configure a writable "
            "SERVICE_LOG_PATH."
        ) from exc

    root = logging.getLogger()
    root.setLevel(getattr(logging, log_level, logging.INFO))

    fmt = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")

    if not any(getattr(handler, "_watchdoggo_stream", False) for handler in root.handlers):
        stream_h = logging.StreamHandler()
        stream_h.setFormatter(fmt)
        stream_h._watchdoggo_stream = True
        root.addHandler(stream_h)

    existing_file_handler = next((
        handler for handler in root.handlers
        if
        getattr(handler, "_watchdoggo_file", False)
        and getattr(handler, "baseFilename", None) == str(Path(log_path).resolve())
    ), None)
    if existing_file_handler is None:
        try:
            file_h = WatchedFileHandler(log_path, encoding="utf-8")
            os.chmod(log_path, 0o600)
        except OSError as exc:
            raise RuntimeError(
                f"Unable to open service log file {log_path!r}; configure a writable "
                "SERVICE_LOG_PATH."
            ) from exc
        file_h.setFormatter(fmt)
        file_h._watchdoggo_file = True
        root.addHandler(file_h)


def create_app(config_path=None):
    """Create and configure Flask application."""
    project_root = Path(__file__).resolve().parent.parent
    load_dotenv(dotenv_path=project_root / ".env", encoding="utf-8")
    app = Flask(__name__)
    app.config["VERSION"] = "2.0.0"
    app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0

    # ENV: development vs production
    flask_env = os.environ.get("FLASK_ENV", "development").lower()
    if flask_env == "production":
        from config.production import ProductionConfig
        app.config.from_object(ProductionConfig)
        if not app.config.get("SECRET_KEY"):
            raise RuntimeError(
                "SECRET_KEY must be configured in the environment for production."
            )
    else:
        app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-secret-key")
        app.config["DEBUG"] = True

    app.config["LOG_FILE"] = app.config.get("LOG_FILE") or str(
        Path(app.instance_path) / "service_monitor.log"
    )
    app.config["SUBSCRIPTIONS_FILE"] = os.environ.get(
        "SUBSCRIPTIONS_FILE", str(Path(app.instance_path) / "subscriptions.json")
    )
    app.config["SUBSCRIPTIONS_FILE"] = str(
        Path(app.config["SUBSCRIPTIONS_FILE"]).expanduser().resolve()
    )
    app.config["STATUS_DB_PATH"] = str(
        Path(os.environ.get(
            "STATUS_DB_PATH", Path(app.instance_path) / "status.sqlite3"
        )).expanduser().resolve()
    )
    app.config["STATUS_POLLER_LOCK_PATH"] = str(
        Path(os.environ.get(
            "STATUS_POLLER_LOCK_PATH", Path(app.instance_path) / "status-poller.lock"
        )).expanduser().resolve()
    )
    Path(app.instance_path).mkdir(parents=True, exist_ok=True)

    # Configure logging (after config is loaded)
    _configure_logging(app)

    # Resolve services config file
    default_cfg = project_root / "config" / "services.json"
    config_file = Path(
        config_path or os.environ.get("SERVICES_CONFIG_PATH", default_cfg)
    ).expanduser().resolve()
    if not config_file.is_file() or not os.access(config_file, os.R_OK):
        raise RuntimeError(
            f"Services configuration file is missing or unreadable: {config_file}"
        )
    app.config["SERVICES_CONFIG_PATH"] = config_file

    config_manager = ConfigManager(config_file)
    try:
        config_manager.load_config(strict=True)
    except (OSError, ValueError, RuntimeError) as exc:
        raise RuntimeError(
            f"Invalid services configuration at {config_file}: {exc}"
        ) from exc

    @app.context_processor
    def inject_app_version():
        return {"app_version": app.config["VERSION"]}

    # Initialize services
    status_checker = StatusChecker(
        config_manager,
        state_db_path=app.config["STATUS_DB_PATH"],
        poller_lock_path=app.config["STATUS_POLLER_LOCK_PATH"],
    )
    app.config_manager = config_manager
    app.status_checker = status_checker

    # Start background checks once per process
    if not app.config.get("_STATUS_THREAD_STARTED", False):
        status_checker.start_periodic_checks()
        app.config["_STATUS_THREAD_STARTED"] = True

    # Clean shutdown for this process
    def cleanup():
        try:
            status_checker.stop_periodic_checks()
        except Exception:
            pass
    atexit.register(cleanup)

    # Routes
    from app.routes import main
    app.register_blueprint(main)

    # Errors
    @app.errorhandler(404)
    def not_found(_):
        return {"error": "Not found"}, 404

    @app.errorhandler(500)
    def internal_error(_):
        return {"error": "Internal server error"}, 500

    return app
