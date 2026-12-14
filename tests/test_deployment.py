import json
import importlib
import time
from datetime import datetime

import pytest

from app import create_app
from app.models import ServiceStatus, ServiceStatusEnum
from app.services.config_manager import ConfigManager
from app.services.status_checker import StatusChecker


@pytest.fixture
def application(monkeypatch, tmp_path):
    monkeypatch.setattr(StatusChecker, "start_periodic_checks", lambda self: None)
    monkeypatch.setenv("FLASK_ENV", "development")
    monkeypatch.setenv("SERVICE_LOG_PATH", str(tmp_path / "logs" / "watchdoggo-日志.log"))
    monkeypatch.setenv("SUBSCRIPTIONS_FILE", str(tmp_path / "subscriptions.json"))
    monkeypatch.delenv("VAPID_PUBLIC_KEY", raising=False)
    return create_app()


def test_static_assets_version_and_vapid_endpoint(application):
    client = application.test_client()
    assert application.config["LOG_FILE"] != ""
    assert application.status_checker.state_db_path

    dashboard = client.get("/")
    assert dashboard.status_code == 200
    assert b"v2.0.0" in dashboard.data
    assert b"dashboard.js?v=2.0.0" in dashboard.data
    assert b"requestNotificationPermission();" not in dashboard.data
    assert b"subscribeToPush();" not in dashboard.data
    assert dashboard.headers["Cache-Control"] == "no-cache, no-store, must-revalidate"

    for icon in ("icon-192.png", "icon-512.png"):
        response = client.get(f"/static/icons/{icon}")
        assert response.status_code == 200
        assert response.mimetype == "image/png"

    key_response = client.get("/api/vapid-public-key")
    assert key_response.status_code == 200
    assert key_response.get_json() == {"enabled": False, "key": ""}


def test_root_service_worker_replaces_legacy_cache(application):
    client = application.test_client()

    response = client.get("/service-worker.js")
    assert response.status_code == 200
    assert response.mimetype == "application/javascript"
    assert response.headers["Service-Worker-Allowed"] == "/"
    assert response.headers["Cache-Control"] == "no-cache, no-store, must-revalidate"
    assert b"watchdoggo-" in response.data
    assert b"caches.delete" in response.data
    assert b"event.respondWith" not in response.data


def test_subscription_endpoint_validates_and_saves_to_configured_path(
    application, tmp_path
):
    client = application.test_client()

    for invalid in (
        {},
        {"endpoint": "https://[broken", "keys": {"p256dh": "p", "auth": "a"}},
        {"endpoint": "http://push.example.test", "keys": {"p256dh": "p", "auth": "a"}},
        {"endpoint": "https://push.example.test", "keys": []},
    ):
        response = client.post("/api/subscribe", json=invalid)
        assert response.status_code == 400

    subscription = {
        "endpoint": "https://push.example.test/subscription",
        "keys": {"p256dh": "public", "auth": "secret"},
    }
    response = client.post("/api/subscribe", json=subscription)

    assert response.status_code == 200
    subscriptions_file = tmp_path / "subscriptions.json"
    assert json.loads(subscriptions_file.read_text(encoding="utf-8")) == [
        subscription
    ]
    assert subscriptions_file.stat().st_mode & 0o077 == 0


def test_service_configuration_reads_utf8(tmp_path):
    config_path = tmp_path / "services.json"
    config_path.write_text(
        json.dumps(
            {"refresh_interval": 60, "timeout": 5, "services": [], "label": "监控"}
        ),
        encoding="utf-8",
    )

    assert ConfigManager(str(config_path)).load_config()["label"] == "监控"


def test_application_rejects_invalid_service_configuration(monkeypatch, tmp_path):
    monkeypatch.setenv("FLASK_ENV", "development")
    monkeypatch.setenv("SERVICE_LOG_PATH", str(tmp_path / "service.log"))
    config_path = tmp_path / "invalid.json"
    config_path.write_text("{", encoding="utf-8")

    with pytest.raises(RuntimeError, match="Invalid services configuration"):
        create_app(config_path)


def test_status_snapshot_is_shared_between_workers(tmp_path):
    services = [
        {
            "name": "service",
            "url": "https://example.test/status",
            "adapter": "statuspage_io",
            "display_name": "Service",
            "category": "Test",
        }
    ]
    config_path = tmp_path / "services.json"
    config_path.write_text(
        json.dumps({"refresh_interval": 60, "timeout": 5, "services": services}),
        encoding="utf-8",
    )
    config = ConfigManager(str(config_path))
    database = tmp_path / "state" / "statuses.sqlite3"

    writer = StatusChecker(config, str(database))
    reader = StatusChecker(config, str(database))
    assert database.stat().st_mode & 0o077 == 0
    expected = ServiceStatus(
        name="service",
        status=ServiceStatusEnum.DEGRADED,
        last_checked=datetime.now(),
        message="Partial outage",
        response_time=1.5,
    )
    writer._store_status(expected)

    actual = reader.get_service_status("service")

    assert actual.to_dict() == expected.to_dict()
    reader.clear_cache()
    assert writer.get_all_statuses() == {}


def test_stale_statuses_are_pruned_when_service_is_removed(tmp_path):
    config_path = tmp_path / "services.json"
    config_path.write_text(
        json.dumps(
            {
                "refresh_interval": 60,
                "timeout": 5,
                "services": [
                    {
                        "name": "service",
                        "url": "https://example.test/status",
                        "adapter": "statuspage_io",
                        "display_name": "Service",
                        "category": "Test",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    database = str(tmp_path / "statuses.sqlite3")
    writer = StatusChecker(ConfigManager(str(config_path)), database)
    writer._store_status(
        ServiceStatus(
            name="service",
            status=ServiceStatusEnum.OPERATIONAL,
            last_checked=datetime.now(),
            message="OK",
            response_time=1.0,
        )
    )
    config_path.write_text(
        json.dumps({"refresh_interval": 60, "timeout": 5, "services": []}),
        encoding="utf-8",
    )

    reader = StatusChecker(ConfigManager(str(config_path)), database)

    assert reader.get_all_statuses() == {}


def test_poller_lock_allows_only_one_worker(tmp_path):
    config_path = tmp_path / "services.json"
    config_path.write_text(
        json.dumps({"refresh_interval": 60, "timeout": 5, "services": []}),
        encoding="utf-8",
    )
    config = ConfigManager(str(config_path))
    database = str(tmp_path / "statuses.sqlite3")
    lock = str(tmp_path / "poller.lock")
    check_calls = []

    first = StatusChecker(config, database, lock)
    second = StatusChecker(config, database, lock)
    first.check_all_services = lambda: check_calls.append("first")
    second.check_all_services = lambda: check_calls.append("second")

    first.start_periodic_checks()
    second.start_periodic_checks()
    try:
        for _ in range(50):
            if check_calls:
                break
            time.sleep(0.02)
        assert len(check_calls) == 1
    finally:
        first.stop_periodic_checks()
        second.stop_periodic_checks()


def test_missing_service_configuration_fails_with_path(monkeypatch, tmp_path):
    monkeypatch.setenv("FLASK_ENV", "development")
    monkeypatch.setenv("SERVICE_LOG_PATH", str(tmp_path / "service.log"))
    missing_path = tmp_path / "missing.json"

    with pytest.raises(RuntimeError, match="missing or unreadable"):
        create_app(missing_path)


def test_production_requires_configured_secret_key(monkeypatch, tmp_path):
    monkeypatch.setenv("FLASK_ENV", "production")
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.setenv("SERVICE_LOG_PATH", str(tmp_path / "service.log"))

    with pytest.raises(RuntimeError, match="SECRET_KEY must be configured"):
        create_app()


def test_wsgi_exports_both_application_names(monkeypatch, tmp_path):
    monkeypatch.setattr(StatusChecker, "start_periodic_checks", lambda self: None)
    monkeypatch.setenv("FLASK_ENV", "development")
    monkeypatch.setenv("SERVICE_LOG_PATH", str(tmp_path / "service.log"))
    monkeypatch.setenv("SUBSCRIPTIONS_FILE", str(tmp_path / "subscriptions.json"))
    module = importlib.import_module("wsgi")

    assert module.application is module.app
    assert module.application.test_client().get("/health").status_code == 200
