"""The bounded development team, as Astromech runbooks. Still being built.

    plan.py        the Plan runbook
    build.py       the Build runbook
    release.py     the Release runbook
    setupcheck.py  the setup check
    contract.py    writing the contract
    lock.py        locking the contract once it is approved
    attempt.py     the Build runbook's stages
    ship.py        the Release runbook's stages
    manager.py     what the Release Manager is asked, and the rules for its answers
    hosts.py       what Release needs from the place that hosts the project
    github.py      opens the pull request on GitHub
    azuredevops.py opens the pull request on Azure DevOps
    job.py         what Build and Release share
    verdict.py     what the reviewers are asked, and what counts as a pass
    candidate.py   the code as it is now, and its fingerprint
    record.py      what a run has done so far
    roles.py       the team, its limits, and what it may publish
    modellist.py   the models a role can be given, and which are older
    vendors.py     the AIs that can do the work, and what each offers
    agent.py       asks one AI agent for one answer, with Claude Code
    codex.py       the same, with Codex
    copilot.py     the same, with GitHub Copilot CLI, including Fusion
    grok.py        the same, with Grok
    gemini.py      the same, with Gemini
    agentloop.py   the same, for a droid that works through any endpoint
    filetools.py   the file tools that agent has, and what keeps them in its folder
    endpoint.py    those droids, and how each one is connected
    answers.py     handles words an AI wrote
    runlog.py      the live log
    agentlog.py    puts what an agent does into the live log
    worklog.py     the same, for an AI that doesn't say what it changed
"""
