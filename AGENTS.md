# Rules for agents

## Git

- Branch from `develop` and open pull requests into it. `main` is for releases.

## Tests

- Between edits run `pytest -m "not io" -n 4`, or just the file you changed. Leave the full suite to CI.
- If pytest does not know `-n`, your environment is out of date. Run `python -m pip install --require-hashes -r requirements-dev.txt` with it active. Pulling does not do this.
- Test a rule with a unit test. Use real git, programs or the network only if that is what you are testing, and mark it `io`.
- Never call a real AI, GitHub or Azure from a test.
- If a test fails, find out why before changing it. Don't loosen an assertion, add a retry or lower the coverage gate to get a pass.

## UI

- Treat the UI as a worn, retro mechanical device, not a web page. Every control should look and act like a real 3D part, responding with light, depth and movement, not web effects like highlight borders.
- See the [Droid hold badge roster](docs/droid-hold-badges.md) for UI badge palettes.
