# Our installation

`docker-compose.live.yml` builds the app from this repository and runs it with PostgreSQL, the worker, a proxy with HTTPS and a mail catcher.

1. `cp .env.example .env`, then set `SECRET_KEY`, `ENCRYPTION_KEY_SALT`, `PLATFORM_FACEBOOK_APP_ID`, `PLATFORM_FACEBOOK_APP_SECRET`,
   `FACEBOOK_WEBHOOK_VERIFY_TOKEN`, `PLATFORM_LINKEDIN_PERSONAL_CLIENT_ID`, `PLATFORM_LINKEDIN_PERSONAL_CLIENT_SECRET` and `UNSPLASH_ACCESS_KEY`.
   Any random text will do: the sandbox accepts it.
2. `docker compose -f docker-compose.live.yml up -d --build`
3. The app is on https://localhost:20900, its mail on http://localhost:20903.

## The sandbox

`networks/server.py` answers as Bluesky, Mastodon, DEV.to, LinkedIn, Facebook, Unsplash and two blogs with a feed. It keeps what was posted, lets
made-up followers react after a while, and calls our Facebook webhook when someone comments. A password or key that contains "wrong" is refused.
