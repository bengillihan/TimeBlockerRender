# TimeBlocker

Flask application for planning, categorizing, and reviewing time. The hosted service uses a PostgreSQL database; do not point a development checkout at a live database.

- Install dependencies with `uv sync --locked` for development. For the pip-based deployment, `build.sh` installs `requirements.txt`.
- Set a development `DATABASE_URL` and `SESSION_SECRET`. Use OAuth credentials and callback settings for the host you actually use.
- See `Procfile` and `railway.json` for deployment configuration. Use `/health` for a startup check.
- Older import and deployment notes describe historical migrations; they are not current hosting setup.
