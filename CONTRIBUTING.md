# Contributing

Thanks for looking. This is a small project; small, focused changes are the easiest to
review.

## Set-up

Python 3.11 or newer.

```bash
git clone https://github.com/Aryan774-code/llm-gateway.git
cd llm-gateway
python -m venv .venv
# Windows: .venv\Scripts\activate      macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
```

Add the optional SDK if you touch the Anthropic adapter: `pip install -e ".[dev,anthropic]"`.
No test needs an account, an API key or the network.

## The checks

Run all of them before you push. CI runs the same ones on Python 3.11 to 3.14 on Linux
and on Windows.

```bash
python -m pytest --cov=llm_gateway     # tests; CI fails under 96% coverage on Linux
ruff check .                           # lint
mypy src                               # types
python -m build && twine check dist/*  # packaging
python scripts/loadtest.py             # only if you touched the request path
```

## Rules

- **Every fix needs a test, and the test must fail first.** Write the test, run it against
  the unfixed code, see it fail for the right reason, then fix. Say so in the pull request.
- **No new runtime dependencies** without discussion. The gateway depends on FastAPI,
  pydantic and uvicorn only.
- **Tests stay offline.** Use the mock provider or a stub client. Never call a live API.
- **Property tests are repeatable.** The default hypothesis profile is derandomised. To
  hunt for new failures run `HYPOTHESIS_PROFILE=explore python -m pytest tests/test_properties.py`;
  turn anything it finds into an ordinary test with the failing input written out.
- **Documentation is tested.** `tests/test_docs.py` replays the `curl` examples in the
  README and the tutorial, and fails when a command-line option or a setting is missing
  from `docs/reference.md`. If you change behaviour, update the example output.
- **User-visible changes go in `CHANGELOG.md`**, with behaviour changes called out.
- **Think about Windows:** pass `encoding=` to every `open`, do not assume `/`, and close
  files and databases before deleting them.
- **Do not put test counts in the README.** They go stale.

## Out of scope

These were decided against for now; please open an issue before working on them:
streaming responses, limits shared across several processes, and HTTPS termination.

## Releases

The maintainer tags `vX.Y.Z` on a green `main`. The tag must equal the version in
`src/llm_gateway/__init__.py`; the release workflow runs the whole test workflow on
the tag, stops if anything fails, and then builds the wheel and sdist and attaches them to a GitHub Release with that version's changelog section.
If that release was already published by hand, the workflow leaves it as it is and only
adds the files it lacks.

## Security problems

Do not open a public issue. See [SECURITY.md](SECURITY.md).
