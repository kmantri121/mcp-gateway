# Contributing

Thanks for helping. Issues and pull requests are both welcome.

## Before you start

- For anything bigger than a small fix, open an issue first, so we can agree on the approach.
- Design decisions and their reasons are in [DECISIONS.md](DECISIONS.md); please read the relevant section before changing behaviour.

## Running it

```bash
cp .env.example .env          # replace every "change-me"
docker compose up -d --build
uv run pytest                 # fast tests, a few seconds
uv run pytest -m system       # full-system tests on a throwaway stack, about 11 minutes
```

## Pull requests

- One change per pull request, with a test that fails without it.
- Both test suites must pass; CI runs them on every pull request.
- Keep secrets out of code, tests, and logs.
- Update the README or DECISIONS.md if behaviour or a decision changes.
