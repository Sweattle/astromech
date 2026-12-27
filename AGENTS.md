# Rules for agents

- Branch from `develop` and open pull requests into it. `main` is for releases.
- Between edits run `pytest -m "not io" -n 4`, or just the file you changed. Leave the full suite to CI.
- Test a rule with a unit test. Use real git, programs or the network only if that is what you are testing, and mark it `io`.
- Never call a real AI, GitHub or Azure from a test.
- If a test fails, find out why before changing it. Don't loosen an assertion, add a retry or lower the coverage gate to get a pass.
