"""Core status checking service for Service Status Monitor."""

import logging
import threading
import time
import json
import sqlite3
import os
from pathlib import Path
from typing import Dict, List
from datetime import datetime

from app.models import ServiceStatus, ServiceStatusEnum
from app.services.config_manager import ConfigManager
from app.services.adapters.base_adapter import BaseServiceAdapter
from app.services.adapters.statuspage_io import StatusPageIOAdapter
from app.services.adapters.custom_html import CustomHTMLAdapter
from app.services.adapters.api_adapter import APIAdapter
from app.services.adapters.ping_adapter import PingAdapter
from app.services.adapters.rss import RSSAdapter
from app.services.adapters.aws_hybrid import AWSHybridAdapter

try:
    import fcntl
except ImportError:
    fcntl = None


logger = logging.getLogger(__name__)


class StatusChecker:
    """Core service for checking and caching service statuses."""
    
    def __init__(
        self,
        config_manager: ConfigManager,
        state_db_path: str = None,
        poller_lock_path: str = None,
    ):
        """Initialize StatusChecker with configuration manager."""
        self.config_manager = config_manager
        self.status_cache: Dict[str, ServiceStatus] = {}
        self.cache_lock = threading.RLock()
        self.background_thread = None
        self.stop_event = threading.Event()
        self.state_db_path = (
            os.path.abspath(state_db_path) if state_db_path else None
        )
        self.poller_lock_path = (
            os.path.abspath(poller_lock_path) if poller_lock_path else None
        )
        if self.state_db_path:
            try:
                Path(self.state_db_path).parent.mkdir(parents=True, exist_ok=True)
                with sqlite3.connect(self.state_db_path, timeout=30) as connection:
                    connection.execute("PRAGMA busy_timeout = 30000")
                    connection.execute("PRAGMA journal_mode = WAL")
                    connection.execute(
                        """CREATE TABLE IF NOT EXISTS service_status (
                            name TEXT PRIMARY KEY,
                            payload TEXT NOT NULL
                        )"""
                    )
                os.chmod(self.state_db_path, 0o600)
            except (OSError, sqlite3.Error) as exc:
                raise RuntimeError(
                    f"Unable to initialize status database {self.state_db_path!r}; "
                    "configure a writable STATUS_DB_PATH."
                ) from exc
        
        # Initialize adapters
        timeout = self.config_manager.get_timeout()
        self.adapters = {
            'statuspage_io': StatusPageIOAdapter(timeout=timeout),
            'custom_html': CustomHTMLAdapter(timeout=timeout),
            'api_adapter': APIAdapter(timeout=timeout),
            'ping': PingAdapter(timeout=timeout),
            'rss': RSSAdapter(),
            'aws_hybrid': AWSHybridAdapter(timeout=timeout)
        }
        self._prune_persisted_statuses()
    
    def check_service_status(self, service_config: Dict) -> ServiceStatus:
        """Check status for a single service."""
        adapter_name = service_config.get('adapter', 'statuspage_io')
        
        if adapter_name not in self.adapters:
            logger.error(f"Unknown adapter: {adapter_name}")
            return ServiceStatus(
                name=service_config['name'],
                status=ServiceStatusEnum.UNKNOWN,
                last_checked=datetime.now(),
                message="Unknown adapter type",
                response_time=0.0,
                error=f"Adapter '{adapter_name}' not found",
                category=service_config.get('category'),
                display_name=service_config.get('display_name'),
                url=service_config.get('url')
            )
        
        try:
            adapter = self.adapters[adapter_name]
            status = adapter.check_status(service_config)
            
            # Add category, display_name, and url information to the status
            status.category = service_config.get('category')
            status.display_name = service_config.get('display_name')
            status.url = service_config.get('url')
            
            # Cache the result
            with self.cache_lock:
                self.status_cache[service_config['name']] = status
            self._store_status(status)
            
            return status
            
        except Exception as e:
            logger.error(f"Error checking status for {service_config['name']}: {e}")
            error_status = ServiceStatus(
                name=service_config['name'],
                status=ServiceStatusEnum.UNKNOWN,
                last_checked=datetime.now(),
                message="Status check failed",
                category=service_config.get('category'),
                display_name=service_config.get('display_name'),
                url=service_config.get('url'),
                response_time=0.0,
                error=str(e)
            )
            
            # Cache the error result
            with self.cache_lock:
                self.status_cache[service_config['name']] = error_status
            self._store_status(error_status)
            
            return error_status

    def _store_status(self, status: ServiceStatus) -> None:
        if not self.state_db_path:
            return
        try:
            with sqlite3.connect(self.state_db_path, timeout=30) as connection:
                connection.execute("PRAGMA busy_timeout = 30000")
                connection.execute(
                    "INSERT OR REPLACE INTO service_status (name, payload) VALUES (?, ?)",
                    (status.name, json.dumps(status.to_dict())),
                )
        except sqlite3.Error:
            logger.exception("Unable to persist status for %s", status.name)

    def _prune_persisted_statuses(self) -> None:
        configured_names = {
            service["name"]
            for service in self.config_manager.get_services()
            if isinstance(service, dict) and isinstance(service.get("name"), str)
        }
        with self.cache_lock:
            for name in set(self.status_cache) - configured_names:
                del self.status_cache[name]
        if not self.state_db_path:
            return
        try:
            with sqlite3.connect(self.state_db_path, timeout=30) as connection:
                connection.execute("PRAGMA busy_timeout = 30000")
                existing_names = {
                    row[0]
                    for row in connection.execute(
                        "SELECT name FROM service_status"
                    ).fetchall()
                }
                removed_names = existing_names - configured_names
                connection.executemany(
                    "DELETE FROM service_status WHERE name = ?",
                    ((name,) for name in removed_names),
                )
        except sqlite3.Error:
            logger.exception("Unable to remove stale service status snapshots")

    def _load_persisted_statuses(self) -> Dict[str, ServiceStatus]:
        if not self.state_db_path:
            return {}
        try:
            with sqlite3.connect(self.state_db_path, timeout=30) as connection:
                connection.execute("PRAGMA busy_timeout = 30000")
                rows = connection.execute(
                    "SELECT payload FROM service_status"
                ).fetchall()
            return {
                status.name: status
                for status in (
                    ServiceStatus(
                        name=payload["name"],
                        status=ServiceStatusEnum(payload["status"]),
                        last_checked=datetime.fromisoformat(payload["last_checked"]),
                        message=payload["message"],
                        response_time=payload["response_time"],
                        error=payload.get("error"),
                        category=payload.get("category"),
                        display_name=payload.get("display_name"),
                        url=payload.get("url"),
                    )
                    for (raw_payload,) in rows
                    for payload in [json.loads(raw_payload)]
                )
            }
        except (sqlite3.Error, ValueError, KeyError, TypeError):
            logger.exception("Unable to read persisted service statuses")
            return {}
    
    def check_all_services(self) -> Dict[str, ServiceStatus]:
        """Check status for all configured services."""
        services = self.config_manager.get_services()
        self._prune_persisted_statuses()
        results = {}
        
        # Use threading for concurrent checks
        threads = []
        thread_results = {}
        
        def check_service_thread(service_config):
            """Thread function to check a single service."""
            try:
                result = self.check_service_status(service_config)
                thread_results[service_config['name']] = result
            except Exception as e:
                logger.error(f"Thread error checking {service_config['name']}: {e}")
                thread_results[service_config['name']] = ServiceStatus(
                    name=service_config['name'],
                    status=ServiceStatusEnum.UNKNOWN,
                    last_checked=datetime.now(),
                    message="Thread execution failed",
                    category='Uncategorized',
                    response_time=0.0,
                    error=str(e)
                )
        
        # Start threads for each service
        for service_config in services:
            thread = threading.Thread(
                target=check_service_thread,
                args=(service_config,),
                name=f"StatusCheck-{service_config['name']}"
            )
            threads.append(thread)
            thread.start()
        
        # Wait for all threads to complete
        for thread in threads:
            thread.join(timeout=60)  # 60 second timeout per thread
            if thread.is_alive():
                logger.warning(f"Thread {thread.name} timed out")
        
        # Collect results
        with self.cache_lock:
            results = dict(self.status_cache)
        
        logger.info(f"Completed status check for {len(results)} services")
        return results
    
    def get_all_statuses(self) -> Dict[str, ServiceStatus]:
        """Get all cached service statuses."""
        self._prune_persisted_statuses()
        persisted = self._load_persisted_statuses()
        if self.state_db_path:
            return persisted
        with self.cache_lock:
            return dict(self.status_cache)
    
    def get_service_status(self, service_name: str) -> ServiceStatus:
        """Get cached status for a specific service."""
        return self.get_all_statuses().get(service_name)
    
    def start_periodic_checks(self) -> None:
        """Start background thread for periodic status checks."""
        if self.background_thread and self.background_thread.is_alive():
            logger.warning("Periodic checks already running")
            return
        
        self.stop_event.clear()
        self.background_thread = threading.Thread(
            target=self._periodic_check_loop,
            name="StatusChecker-Background",
            daemon=True
        )
        self.background_thread.start()
        logger.info("Started status poller coordinator")
    
    def stop_periodic_checks(self) -> None:
        """Stop background thread for periodic status checks."""
        if self.background_thread and self.background_thread.is_alive():
            self.stop_event.set()
            self.background_thread.join(timeout=10)
            if self.background_thread.is_alive():
                logger.warning("Background thread did not stop gracefully")
            else:
                logger.info("Stopped periodic status checks")
    
    def _periodic_check_loop(self) -> None:
        """Background loop for periodic status checks."""
        logger.info("Starting status poller coordination loop")
        lock_handle = None
        try:
            if self.poller_lock_path and fcntl is not None:
                Path(self.poller_lock_path).parent.mkdir(parents=True, exist_ok=True)
                while not self.stop_event.is_set():
                    lock_handle = open(self.poller_lock_path, "a", encoding="utf-8")
                    try:
                        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        logger.info("Acquired status poller lock")
                        break
                    except BlockingIOError:
                        lock_handle.close()
                        lock_handle = None
                        self.stop_event.wait(1)

            if self.stop_event.is_set():
                return

            if self.poller_lock_path and fcntl is None:
                logger.warning(
                    "Cross-process poller locking is unavailable on this platform"
                )
            self.check_all_services()

            while not self.stop_event.is_set():
                try:
                    refresh_interval = self.config_manager.get_refresh_interval()
                    if self.stop_event.wait(timeout=refresh_interval):
                        break
                    logger.info("Performing periodic status check")
                    self.check_all_services()
                except Exception:
                    logger.exception("Error in periodic check loop")
                    self.stop_event.wait(30)
        except OSError:
            logger.exception("Unable to acquire the status poller lock")
        finally:
            if lock_handle:
                lock_handle.close()
            logger.info("Periodic status check loop stopped")
    
    def force_refresh(self) -> Dict[str, ServiceStatus]:
        """Force immediate refresh of all service statuses."""
        logger.info("Forcing immediate status refresh")
        return self.check_all_services()
    
    def clear_cache(self) -> None:
        """Clear the status cache."""
        with self.cache_lock:
            self.status_cache.clear()
        if self.state_db_path:
            try:
                with sqlite3.connect(self.state_db_path, timeout=30) as connection:
                    connection.execute("DELETE FROM service_status")
            except sqlite3.Error:
                logger.exception("Unable to clear persisted service statuses")
        logger.info("Status cache cleared")