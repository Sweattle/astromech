"""The stages of the Release runbook.

    start      is this exactly the code Build accepted?
    checks     the project's checks, once more, on that code
    checklist  the Release Manager lists what must be true, seeing no verdicts
    verdict    the Release Manager goes through its list
    prepare    make the commit, and write the pull request for you to read
    open-pr    you approve, then the branch is pushed and the pull request opened

If the Release Manager says HOLD, the run ends. It doesn't go back to Build by
itself: you decide what happens next.
"""

from __future__ import annotations

import hashlib
import json
import re
import textwrap
from collections.abc import Iterable, Sequence

from astromech.operations import PreIssuanceFailure
from astromech.runner import StageContext, StageOutput

from . import github
from .candidate import difference, make_commit, push, tree_of
from .checks import check_problems
from .contract import write_whole
from .job import Job, JobStage
from .manager import (
    CHECKLIST_FORMAT, HOLD, RELEASE_FORMAT, check_checklist, check_verdict, checklist_prompt,
    reasons, verdict_prompt,
)
from .record import Record, ReleaseRecord, load_record, load_release
from .runlog import Level, Speaker
from .setupcheck import (
    claude_problems, folder_problems, head_commit, on_server, path_parameter, repo_problems,
)

_MANAGER = Speaker.RELEASE_MANAGER


class Release(Job):
    """What every stage needs."""

    record: ReleaseRecord

    def __init__(self, ctx: StageContext) -> None:
        super().__init__(ctx)
        self.path = self.state / f"{ctx.run_id}.release.json"
        self.text_path = self.state / f"{ctx.run_id}.pr.md"
        self.build_path = path_parameter(ctx.parameters, "build")
        self.repo, self.branch, self.into = (
            self.contract["publish"][name] for name in ("repo", "branch", "into"))
        if self.path.exists():
            self.record = load_release(self.path)
        else:
            built = self.built()
            # The contract's retries are for the whole job, so Build's count too.
            self.record = ReleaseRecord(self.fingerprint, built.retries_used,
                                        built.attempts[-1].tree)
        self.same_contract()

    def built(self) -> Record:
        """Build's record, if it ended with accepted code for this contract."""
        if not self.build_path.is_file():
            self.stop(f"there is no Build record at {self.build_path}: check the build parameter")
        built = load_record(self.build_path)
        if built.contract != self.fingerprint:
            self.stop("that Build run was for a different contract")
        if not built.attempts or not built.attempts[-1].accepted:
            self.stop("that Build run has not ended with accepted code")
        return built

    def same_code(self) -> None:
        """Stop unless the code is exactly what Build accepted."""
        different = self.leftovers(self.record.tree)
        if different or head_commit(self.work) != self.contract["commit"]:
            self.stop("the code in the work copy is not what Build accepted: "
                      + (", ".join(different) or "it is at another commit"))


class Start(JobStage):
    """Is everything ready, and is this exactly the code Build accepted?"""

    def __init__(self, claude: Sequence[str] = ("claude",), gh: Sequence[str] = ("gh",)) -> None:
        self._claude = tuple(claude)
        self._gh = tuple(gh)

    def act(self, ctx: StageContext) -> None:
        release = Release(ctx)
        problems = [*folder_problems(release.work, release.state),
                    *repo_problems(release.work, release.repo),
                    *check_problems(release.contract["checks"], release.tools, release.work),
                    *claude_problems(self._claude)]
        for name, path in (("contract", release.contract_path), ("build", release.build_path)):
            if path.is_relative_to(release.work):
                problems.append(f"the {name} parameter is inside the work copy, where the "
                                "agents could change it")
        if not github.signed_in(self._gh, release.work):
            problems.append("GitHub is signed out: run `gh auth login`")
        if problems:
            release.stop("; ".join(problems))
        release.same_code()
        release.save()
        release.say(f"Ready. This is the code Build accepted: {release.record.tree}")


class FinalChecks(JobStage):
    """The project's checks, once more, on the code that will go out."""

    def act(self, ctx: StageContext) -> None:
        release = Release(ctx)
        release.same_code()
        release.say("Running the checks")
        problem = release.run_checks()
        release.same_code()
        if problem:
            release.stop(f"the checks fail on the code Build accepted. {problem}")
        release.record.checked = True
        release.save()
        release.say("PASS")


class Checklist(JobStage):
    """The Release Manager says what must be true, before it sees any verdict."""

    def __init__(self, claude: Sequence[str] = ("claude",)) -> None:
        self._claude = tuple(claude)

    def act(self, ctx: StageContext) -> None:
        release = Release(ctx)
        if release.record.checklist:
            return  # written down just before the run was cut off
        release.same_code()
        wanted = [item["id"] for item in release.contract["requirements"]]
        checklist = release.ask(
            _MANAGER, checklist_prompt(release.for_agents()), CHECKLIST_FORMAT,
            lambda answer: check_checklist(answer, wanted), self._claude)
        release.same_code()
        release.record.checklist = checklist
        release.save()
        for item in checklist:
            from_you = "" if item["requirement"] else " (from your words, not the contract's list)"
            release.say(f"CHECK {item['id']}: {item['what']}{from_you}", by=_MANAGER)


class Judge(JobStage):
    """The Release Manager goes through its checklist."""

    def __init__(self, claude: Sequence[str] = ("claude",)) -> None:
        self._claude = tuple(claude)

    def act(self, ctx: StageContext) -> None:
        release = Release(ctx)
        record = release.record
        if not record.result:
            release.same_code()
            base = tree_of(release.work, release.contract["commit"])
            prompt = verdict_prompt(
                release.for_agents(), json.dumps(record.checklist, indent=2, ensure_ascii=False),
                difference(release.work, base, record.tree), _reviews(release.built()))
            result = release.ask(
                _MANAGER, prompt, RELEASE_FORMAT,
                lambda answer: check_verdict(answer, record.checklist, release.work, record.tree),
                self._claude)
            release.same_code()  # a verdict on code that has since changed is worth nothing
            record.result = result
            release.save()

        held = record.result["verdict"] == HOLD
        release.say(record.result["verdict"], Level.ERROR if held else Level.INFO, _MANAGER)
        for note in record.result["notes"]:
            release.say(f"NOTE: {note}", by=_MANAGER)
        if held:
            release.give_up("the Release Manager says it is not ready: "
                            + "; ".join(reasons(record.result, record.checklist)))


class Prepare(JobStage):
    """Make the commit, and write the pull request for the owner to read."""

    def act(self, ctx: StageContext) -> None:
        release = Release(ctx)
        record = release.record
        release.same_code()
        title = record.result["title"]
        record.commit = make_commit(
            release.work, record.tree, release.contract["commit"], title)
        text = _pull_request(release).encode("utf-8")
        record.text = hashlib.sha256(text).hexdigest()
        write_whole(release.text_path, text)
        release.save()
        release.say(f"The pull request is ready to read: {release.text_path}")
        release.say("Everything in it will be public. If you agree with all of it, "
                    "approve open-pr. If not, stop here: nothing has been sent")
        ctx.record_output(StageOutput(
            digests=(record.commit, record.text), text=f"commit {record.commit}"))


class OpenPullRequest(JobStage):
    """Push the branch and open the pull request. The owner has approved it."""

    def __init__(self, gh: Sequence[str] = ("gh",)) -> None:
        self._gh = tuple(gh)

    def for_approval(self, ctx: StageContext) -> str:
        return _as_written(Release(ctx))

    def act(self, ctx: StageContext) -> None:
        release = Release(ctx)
        record, work, branch = release.record, release.work, release.branch
        try:
            text = _as_written(release)
        except PreIssuanceFailure as error:
            release.stop(str(error))
        if tree_of(work, record.commit) != record.tree:
            release.give_up("the commit does not hold the code that was reviewed")

        problems = repo_problems(work, release.repo)  # it was some time ago that Start looked
        if problems:
            release.stop("; ".join(problems))

        # Look first, so that running this again never opens a second one.
        found = github.find(self._gh, work, branch)
        there = on_server(work, branch)
        if (there and there != record.commit) or any(
                pr.commit != record.commit or pr.state != "OPEN" for pr in found):
            release.stop(f"the branch {branch} has already been used for something else")
        if on_server(work, release.into) != release.contract["commit"]:
            release.say(f"{release.into} has moved since this work began. GitHub will test "
                        "the two together", Level.WARNING)

        ctx.ensure_lease()  # still our run? From here on it is public.
        if not there:
            push(work, record.commit, branch)
        if found:
            url = found[0].url
        else:
            title, body = _split(text)
            url = github.create(self._gh, work, branch=branch, into=release.into,
                                title=title, body=body)
        release.say(f"The pull request is open: {url}. Merging it is up to you")
        ctx.record_output(StageOutput(digests=(record.commit,), text=url))


def _as_written(release: Release) -> str:
    """The pull request, if it is still what was written for the owner to read."""
    text = release.text_path.read_bytes() if release.text_path.exists() else b""
    if hashlib.sha256(text).hexdigest() != release.record.text:
        raise PreIssuanceFailure(f"{release.text_path} has changed since it was written for you "
                                 "to read. Put it back, or start a new run")
    return text.decode("utf-8")


def _reviews(built: Record) -> str:
    """Every verdict from Build, the rejections too."""
    return "\n".join(
        f"Attempt {number}, {v.by}: {'PASS' if v.passed else 'REJECT'}"
        + "".join(f"\n  Finding: {text}" for text in v.findings)
        + "".join(f"\n  Note: {text}" for text in v.notes)
        for number, attempt in enumerate(built.attempts, start=1) for v in attempt.verdicts)


def _pull_request(release: Release) -> str:
    """The title, then the body.

    Whatever an AI wrote goes in a code block. There GitHub shows it exactly as
    it is: nothing hidden, nobody notified, no issue closed.
    """
    record, contract = release.record, release.contract
    done = {item["id"]: item for item in record.result["items"]}
    checked = [f"{item['what']}\n  See {done[item['id']]['file']} "
               f"line {done[item['id']]['line']}: {done[item['id']]['why']}"
               for item in record.checklist]
    return "\n".join([
        f"# {record.result['title']}", "",
        "## What was asked for", "", _block(contract["job"].splitlines()), "",
        "## What it does", "",
        _block(f"- {item['must']}" for item in contract["requirements"]), "",
        "## What was checked", "", _block(f"- {text}" for text in checked), "",
        "These passed on exactly this code:", "",
        _block(' '.join(check) for check in contract["checks"]), "",
        "## What was not checked", "",
        _block([f"- {item['what']}" for item in record.result["not_checked"]] or ["Nothing"]), "",
        "## Notes", "", _block([f"- {note}" for note in record.result["notes"]] or ["None"]), "",
        "## Facts", "",
        f"- Commit `{record.commit}`, made from `{contract['commit']}`",
        f"- From `{release.branch}` into `{release.into}`", ""])


def _split(text: str) -> tuple[str, str]:
    title, _, body = text.partition("\n")
    return title.removeprefix("# "), body.lstrip("\n")


def _block(lines: Iterable[str]) -> str:
    """A code block. Its fence is longer than any run of ` inside, so it can't end early."""
    wrapped = [part for text in lines for line in text.splitlines() or [""]
               for part in textwrap.wrap(line, 90, subsequent_indent="  ",
                                         break_long_words=False, break_on_hyphens=False) or [""]]
    inside = "\n".join(wrapped)
    longest = max((len(run) for run in re.findall("`+", inside)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{inside}\n{fence}"
