"""Route modules. Importing this package registers every route on the
shared Flask app (dashboard/flask_app.py)."""
from . import agents_ui, api, web  # noqa: F401
