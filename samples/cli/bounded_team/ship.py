"""The stages of the Release runbook.

    start      is this exactly the code Build accepted?
    checklist  the Release Manager lists what must be true, seeing no verdicts
    verdict    the Release Manager goes through its list
    prepare    make the commit, and write the pull request for you to read
    open-pr    you approve, then the branch is pushed and the pull request opened
    merge      you approve, then it is merged once its checks have passed

If the Release Manager says HOLD, the run ends. It doesn't go back to Build by
itself: you decide what happens next.
"""

from __future__ import annotations

import hashlib
import json
import re
import textwrap
import time
from collections.abc import Iterable, Sequence
from pathlib import Path

from astromech.operations import PreIssuanceFailure
from astromech.runner import StageContext, StageOutput

from . import usage
from .azuredevops import AzureDevOps, read_address
from .candidate import difference, make_commit, push, tree_of
from .contract import write_whole
from .github import GitHub
from .hosts import Host, Standing
from .job import Job, JobStage
from .manager import (
    CHECKLIST_FORMAT, HOLD, RELEASE_FORMAT, check_checklist, check_verdict, checklist_prompt,
    reasons, verdict_prompt,
)
from .record import Record, ReleaseRecord, load_record, load_release
from .roles import approved_role
from .runlog import Level, Speaker
from .setupcheck import (
    ai_problems, folder_problems, head_commit, on_server, path_parameter, repo_problems,
)

_MANAGER = Speaker.RELEASE_MANAGER
_GH, _AZ = ("gh",), ("az",)  # the commands that sign in

# How long an approved merge waits for the checks, and how often it looks.
_CHECKS_SECONDS = 2 * 60 * 60.0
_LOOK_SECONDS = 15.0
_MISSES = 5  # looks in a row that get no answer, before it stops


def host_for(repo: str, work: Path, gh: Sequence[str], az: Sequence[str]) -> Host:
    """Azure DevOps if the address says so. `gh` knows the rest: GitHub, and a
    company's own GitHub under any name."""
    address = read_address(repo)
    return AzureDevOps(az, address) if address else GitHub(gh, work)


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
                                        tree=built.attempts[-1].tree)
        self.same_contract()

    def built(self) -> Record:
        """Build's record, if it ended with accepted code for this contract."""
        if not self.build_path.is_file():
            self.stop(f"there is no Build record at {self.build_path}: check the build parameter")
        built = load_record(self.build_path)
        if built.contract != self.fingerprint:
            self.stop("that Build run was for a different contract")
        if not built.accepted:
            self.stop("that Build run has not ended with accepted code")
        return built

    def begin(self) -> None:
        """At the start of a stage: the accepted code, whoever used the copy since."""
        self.same_code(self.get_back(self.record.tree))

    def same_code(self, now: str | None = None) -> None:
        """Stop unless the code is exactly what Build accepted."""
        different = self.leftovers(self.record.tree, now)
        if different or head_commit(self.work) != self.contract["commit"]:
            self.stop("the code in the work copy is not what Build accepted: "
                      + (", ".join(different) or "it is at another commit"))


class Start(JobStage):
    """Is everything ready, and is this exactly the code Build accepted?"""

    def __init__(self, claude: Sequence[str] = ("claude",), gh: Sequence[str] = _GH,
                 az: Sequence[str] = _AZ) -> None:
        self._claude = tuple(claude)
        self._gh = tuple(gh)
        self._az = tuple(az)

    def act(self, ctx: StageContext) -> None:
        release = Release(ctx)
        problems = [*folder_problems(release.work, release.state),
                    *repo_problems(release.work, release.repo),
                    *ai_problems(approved_role(release.contract, _MANAGER).models, self._claude)]
        for name, path in (("contract", release.contract_path), ("build", release.build_path)):
            if path.is_relative_to(release.work):
                problems.append(f"the {name} parameter is inside the work copy, where the "
                                "agents could change it")
        # Find out now if the host won't answer, not after the owner has said yes.
        try:
            host = host_for(release.repo, release.work, self._gh, self._az)
            if host.signed_in():
                host.find(release.branch)
            else:
                problems.append(f"{host.name} is signed out: run `{host.sign_in}`")
        except PreIssuanceFailure as error:
            problems.append(str(error))
        if problems:
            release.stop("; ".join(problems))
        release.begin()
        usage.begin(release.log, release.build_path.name.removesuffix(".build.json"))
        release.save()


class Checklist(JobStage):
    """The Release Manager says what must be true, before it sees any verdict."""

    def __init__(self, claude: Sequence[str] = ("claude",)) -> None:
        self._claude = tuple(claude)

    def act(self, ctx: StageContext) -> None:
        release = Release(ctx)
        if release.record.checklist:
            return  # written down just before the run was cut off
        release.begin()
        wanted = [item["id"] for item in release.contract["requirements"]]
        checklist = release.ask(
            _MANAGER, checklist_prompt(release.for_agents(), len(wanted)), CHECKLIST_FORMAT,
            lambda answer: check_checklist(answer, wanted), self._claude)
        release.same_code()
        release.record.checklist = checklist
        release.save()


class Judge(JobStage):
    """The Release Manager goes through its checklist."""

    def __init__(self, claude: Sequence[str] = ("claude",)) -> None:
        self._claude = tuple(claude)

    def act(self, ctx: StageContext) -> None:
        release = Release(ctx)
        record = release.record
        if not record.result:
            release.begin()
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
        release.begin()
        title = record.result["title"]
        record.commit = make_commit(
            release.work, record.tree, release.contract["commit"], title)
        longest = host_for(release.repo, release.work, _GH, _AZ).longest
        text = _fit(_pull_request(release), longest).encode("utf-8")
        record.text = hashlib.sha256(text).hexdigest()
        write_whole(release.text_path, text)
        release.save()
        release.say("The pull request is ready for you to read and approve. "
                    "Nothing has been sent yet")
        ctx.record_output(StageOutput(
            digests=(record.commit, record.text), text=f"commit {record.commit}"))


class OpenPullRequest(JobStage):
    """Push the branch and open the pull request. The owner has approved it."""

    def __init__(self, gh: Sequence[str] = _GH, az: Sequence[str] = _AZ) -> None:
        self._gh = tuple(gh)
        self._az = tuple(az)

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
        host = host_for(release.repo, work, self._gh, self._az)
        found = host.find(branch)
        there = on_server(work, branch)
        if (there and there != record.commit) or any(
                pr.commit not in ("", record.commit) or not pr.open for pr in found):
            release.stop(f"the branch {branch} has already been used for something else")
        now = on_server(work, release.into)
        if not now:
            release.say(f"Could not check whether {release.into} has moved since this work "
                        "began", Level.WARNING)
        elif now != release.contract["commit"]:
            release.say(f"{release.into} has moved since this work began. The review "
                        "has not seen the two together", Level.WARNING)

        ctx.ensure_lease()  # still our run? From here on it is public.
        if not there:
            push(work, record.commit, branch)
        if found:
            url = found[0].url
        else:
            title, body = _split(text)
            url = host.create(branch=branch, into=release.into, title=title, body=body)
        record.url = url
        release.save()
        release.say(f"The pull request is open: {url}")
        ctx.record_output(StageOutput(digests=(record.commit,), text=url))


class MergePullRequest(JobStage):
    """Merge the pull request, once the owner says so and its checks have passed.

    The owner can say so while the checks are still running."""

    def __init__(self, gh: Sequence[str] = _GH, az: Sequence[str] = _AZ) -> None:
        self._gh = tuple(gh)
        self._az = tuple(az)
        self._seen: tuple[str, float, Standing, str] | None = None

    def for_approval(self, ctx: StageContext) -> str:
        """The panel asks every second, so the host is only asked now and then."""
        release = Release(ctx)
        url, now = release.record.url, time.monotonic()
        if self._seen is None or self._seen[0] != url or now > self._seen[1]:
            host, warning = self._host(release), ""
            try:
                standing = host.standing(url, release.record.commit)
                if not standing.merged and (standing.waiting or not standing.problem):
                    warning = _not_merged_yet(host, release.into, url)
                again = 10 if standing.waiting else 60
            except PreIssuanceFailure as error:
                standing, again = Standing(problem=str(error)), 10
            self._seen = url, now + again, standing, warning
        standing, warning = self._seen[2:]
        if standing.waiting:
            # It doesn't say which checks: a yes is refused if these words change under it.
            about = (f"{self._host(release).name} hasn't finished its checks. You can approve "
                     "now: it will only be merged if they pass.")
        elif standing.problem:
            raise PreIssuanceFailure(standing.problem)
        else:
            about = "It is already merged." if standing.merged else standing.checks
        return (f"Merge this pull request into {release.into}:\n\n"
                f"{release.record.result['title']}\n{url}\n\n{about}{warning}")

    def act(self, ctx: StageContext) -> None:
        release = Release(ctx)
        url, commit = release.record.url, release.record.commit
        host = self._host(release)
        standing = self._once_checked(release, host)
        if standing.problem:
            release.stop(f"{standing.problem}. Nothing was merged")
        ctx.ensure_lease()
        if not standing.merged:
            host.merge(url, commit)
        release.say(f"Merged into {release.into}")
        ctx.record_output(StageOutput(digests=(commit,)))

    def _once_checked(self, release: Release, host: Host) -> Standing:
        """How the pull request is doing when its checks have finished. It may also have
        changed since the owner looked."""
        end, said, misses, sure = time.monotonic() + _CHECKS_SECONDS, "", 0, True
        while True:
            try:
                standing = host.standing(release.record.url, release.record.commit)
                misses = 0
            except PreIssuanceFailure as error:
                misses += 1
                standing = Standing(problem=str(error), waiting=misses < _MISSES)
            if standing.waiting:
                sure = False
                if time.monotonic() > end:
                    return Standing(problem=f"{standing.problem}. It has waited long enough")
                if standing.problem != said:
                    said = standing.problem
                    release.say(f"{said}. It will only be merged if the checks pass")
            elif sure or standing.problem or standing.merged:
                return standing
            else:
                sure = True  # look once more: another check can start when one ends
            time.sleep(_LOOK_SECONDS)

    def _host(self, release: Release) -> Host:
        return host_for(release.repo, release.work, self._gh, self._az)


def _not_merged_yet(host: Host, into: str, url: str) -> str:
    """A warning about other pull requests into this branch. It never stops the merge."""
    try:
        others = host.others(into, url)
    except PreIssuanceFailure as error:
        return f"\n\nWARNING: can't tell if anything else is waiting to be merged: {error}"
    if not others:
        return ""
    return (f"\n\nWARNING: also waiting to be merged into {into}. These checks haven't seen "
            "them together:\n" + "\n".join(f"- {one}" for one in others))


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

    Whatever an AI wrote goes in a code block. There its long lines are wrapped,
    but every word is shown: nothing hidden, nobody notified, no issue closed.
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
        "This was checked by reading. The code and its tests have not been run.", "",
        "## What was not checked", "",
        _block([f"- {item['what']}" for item in record.result["not_checked"]] or ["Nothing"]), "",
        "## Notes", "", _block([f"- {note}" for note in record.result["notes"]] or ["None"]), "",
        "## Facts", "",
        f"- Commit `{record.commit}`, made from `{contract['commit']}`",
        f"- From `{release.branch}` into `{release.into}`", ""])


def _fit(text: str, longest: int | None) -> str:
    """The title and body, with the end of the body left out if the host has no room
    for it. This is done before the owner reads it, so they see what will be sent."""
    title, body = _split(text)
    if longest is None or _length(body) <= longest:
        return text
    note = f"\nThe rest is left out: only {longest} characters fit here.\n"
    kept: list[str] = []
    fence = ""  # what closes the code block we are in
    for line in body.splitlines():
        closes = fence  # what would close it after this line
        if fence:
            closes = "" if line == fence else fence
        elif line.startswith("```"):
            closes = line.removesuffix("text")
        if _length("\n".join([*kept, line, *filter(None, [closes]), note])) > longest:
            break
        kept.append(line)
        fence = closes
    return "\n".join([f"# {title}", "", *kept, *filter(None, [fence]), note])


def _length(text: str) -> int:
    """As Azure DevOps counts it: an emoji is two."""
    return len(text.encode("utf-16-le")) // 2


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
