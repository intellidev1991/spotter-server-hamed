# Django on Vercel

This project is a Django application configured for local development with
[`uv`](https://docs.astral.sh/uv/) and deployment to Vercel.

## Getting Started

Install the dependencies from the lockfile:

```bash
uv sync
```

## Running Locally

Set development-only settings and start Django:

```sh
DJANGO_DEBUG=1 uv run python manage.py runserver 127.0.0.1:8000
```

Open http://127.0.0.1:8000. Django reloads automatically when source files
change. When `DJANGO_SECRET_KEY` is unset, this test project uses a built-in
development key. Set a private `DJANGO_SECRET_KEY` in Vercel for any public
production deployment.

## Deploying to Vercel

Vercel detects `manage.py` and uses `app.wsgi.application` from the Django
settings, so no `vercel.json` is required for this app. Vercel also collects
static files during its build.

```bash
vercel
```

To deploy to production:

```bash
vercel --prod
```

`DJANGO_DEBUG` defaults to off. For a public production deployment, set a
private `DJANGO_SECRET_KEY` in the Vercel project’s environment variables.
Vercel deployment hostnames are allowed automatically; if you use a custom
domain, add its hostname(s) to `DJANGO_ALLOWED_HOSTS` as a comma-separated
list. Do not include schemes or ports.

For details, see the [Vercel Django deployment guide](https://vercel.com/docs/frameworks/full-stack/django)
and the [Django documentation](https://docs.djangoproject.com/).
