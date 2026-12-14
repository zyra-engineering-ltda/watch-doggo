# /var/www/html/apps/itd-service-status/wsgi.py
#!/usr/bin/env python3
import os
import sys
from pathlib import Path
from app import create_app

APP_DIR = str(Path(__file__).resolve().parent)

if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

os.environ.setdefault("FLASK_ENV", "production")
application = create_app(os.environ.get("SERVICES_CONFIG_PATH"))
app = application
