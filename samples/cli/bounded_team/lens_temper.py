"""Optional advisory reviews of the contract before the owner approves it."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

from astromech.operations import PreIssuanceFailure
from astromech.processtree import StopSignals
from astromech.runner import StageContext, StageOutput

from . import setupcheck
from .agent import CLAUDE_CODE, AgentStopped, BadAnswer, Role, wait_for
from .answers import list_in, tidy
from .contract import _stop_if, as_markdown, write_whole
from .roles import RETRIES, crew
from .runlog import Level, RunLog, Speaker
from .vendors import ask

_LENSES = {
    "implementation": Speaker.IMPLEMENTATION_LENS,
    "test-strategy": Speaker.TEST_STRATEGY_LENS,
    "risk": Speaker.RISK_LENS,
}
_SEVERITIES = ("critical", "major", "minor")  # Lens Temper's own words
_BLANK = re.compile(r"\{\{([^{}]*)\}\}")
_TEMPLATE = Path("reviews/reviewer-template.md")

_ANSWER_FORMAT = {
    "type": "object",
    "additionalProperties": False,
    "required": ["findings", "questions"],
    "properties": {
        "findings": {"type": "array", "items": {
            "type": "object",
            "additionalProperties": False,
            "required": ["severity", "problem", "smallest_fix"],
            "properties": {
                "severity": {"type": "string", "enum": list(_SEVERITIES)},
                "problem": {"type": "string"},
                "smallest_fix": {"type": "string"},
            },
        }},
        "questions": {"type": "array", "items": {"type": "string"}},
    },
}
_FORMAT_NOTE = (
    "\n\nAnswer format: Return a JSON object with findings and questions arrays. "
    "Each finding has a severity (" + ", ".join(_SEVERITIES) + "), a problem, "
    "and a smallest_fix, all strings. Each question is a string."
)


def _lens_files(lens: str) -> tuple[Path, Path]:
    return (Path(f"reviews/lenses/lens-{lens}.md"),
            Path(f"reviews/manifests/lenses/{lens}.json"))


def _folder(parameters: Mapping[str, str]) -> Path | None:
    value = parameters.get("lens-temper", "").strip()
    return Path(value).resolve() if value else None


def setup_problems(parameters: Mapping[str, str]) -> list[str]:
    folder = _folder(parameters)
    if folder is None:
        return []
    if not folder.is_dir():
        return [f"the Lens Temper folder is missing: {folder}"]
    paths = [_TEMPLATE, *(path for lens in _LENSES for path in _lens_files(lens))]
    return [f"the Lens Temper file is missing: {folder / path}"
            for path in paths if not (folder / path).is_file()]


class LensTemper:
    def __init__(self, claude: Sequence[str] = ("claude",)) -> None:
        self._claude = tuple(claude)

    def observe(self, ctx: StageContext) -> str:
        return "not reviewed"

    def desired(self, ctx: StageContext) -> str | None:
        return None

    def act(self, ctx: StageContext) -> None:
        folder = _folder(ctx.parameters)
        if folder is None:
            ctx.record_output(StageOutput(nothing_to_do=True))
            return

        from .lock import _file, _unchanged

        data, fingerprint = _unchanged(ctx)
        contract = json.loads(data)
        work = setupcheck.path_parameter(ctx.parameters, "work")
        branch = setupcheck.text_parameter(ctx.parameters, "branch")
        log = setupcheck.open_log(ctx)
        reviewer = crew(ctx.parameters.get("models") or CLAUDE_CODE,
                        ctx.parameters.get("crew", "")).lens_reviewer
        proposed_plan = as_markdown(contract, fingerprint, plain=True)
        common = {
            "pass_id": f"{ctx.run_id}-lens-temper",
            "target_path": _file(ctx, "contract.md").name,
            "target_revision": fingerprint,
            "review_input_revision": _revision(proposed_plan),
            "feature_request": contract["job"],
            "intent_card": "No separate intent card was supplied.",
            "proposed_plan": proposed_plan,
            "relevant_context": f"The project is in the working directory, on the "
                                f"starting commit {contract['commit']} for {branch}.",
            "constraints": _bullets(contract["not_in_scope"]),
            "previous_adjudications": "None.",
        }
        template = _read_text(folder / _TEMPLATE)
        common["template_revision"] = _revision(template)
        prompts = {lens: _prompt(template, folder, lens, common) for lens in _LENSES}

        with StopSignals() as signals, ThreadPoolExecutor(max_workers=len(_LENSES)) as pool:
            reviews = {
                lens: pool.submit(self._review, replace(reviewer, speaker=speaker, progress=False),
                                  prompts[lens], work, log)
                for lens, speaker in _LENSES.items()
            }
            wait_for(reviews.values(), signals)
        problems = setupcheck.git_problems(work, branch)
        answers = {}
        for lens, finished in reviews.items():
            try:
                answers[lens] = finished.result()
            except AgentStopped as error:
                problems.append(str(error))
        _stop_if(problems, log)

        saved = {"fingerprint": fingerprint, "model": reviewer.model, "reviews": answers}
        ctx.ensure_lease()
        write_whole(_file(ctx, "lens-temper.json"),
                    (json.dumps(saved, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
        ctx.record_output(StageOutput(text="Lens Temper reviews complete"))

    def _review(self, role: Role, prompt: str, work: Path, log: RunLog) -> dict[str, Any]:
        problem = ""
        for attempt in range(1, RETRIES + 2):
            log.write(role.speaker, f"Reviewing the contract (attempt {attempt})")
            try:
                return _check_answer(ask(role, prompt, _ANSWER_FORMAT, folder=work, log=log,
                                         attempt=attempt, claude=self._claude))
            except BadAnswer as error:
                problem = str(error)
                log.write(role.speaker, f"The answer can't be used: {problem}", Level.WARNING)
            except AgentStopped as error:
                raise AgentStopped(f"{role.speaker.value}: {error}") from error
        raise AgentStopped(f"{role.speaker.value} gave no usable answer after "
                           f"{1 + RETRIES} tries: {problem}")


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as error:
        raise PreIssuanceFailure(f"cannot read Lens Temper file {path}: {error}") from error


def _revision(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _bullets(items: Sequence[str]) -> str:
    return "\n".join(f"- {item}" for item in items) or "None."


def _prompt(template: str, folder: Path, lens: str, common: Mapping[str, str]) -> str:
    lens_path, manifest_path = (folder / path for path in _lens_files(lens))
    lens_text = _read_text(lens_path)
    try:
        owned = json.loads(_read_text(manifest_path))["cross_cutting_ownership"]["primary"]
        if not isinstance(owned, list) or not all(isinstance(name, str) and name.strip()
                                                  for name in owned):
            raise ValueError("expected a list of names")
    except (KeyError, TypeError, ValueError) as error:
        raise PreIssuanceFailure(
            f"invalid cross_cutting_ownership.primary in {manifest_path}: {error}") from error

    values = {**common, "review_lens": lens_text, "lens_revision": _revision(lens_text),
              "cross_cutting_owned": _bullets(owned)}

    def fill(blank: re.Match[str]) -> str:
        name = blank[1].strip()
        if name not in values:
            raise PreIssuanceFailure(f"unknown Lens Temper template blank {blank[0]}")
        return values[name]

    return (_BLANK.sub(fill, template) + _FORMAT_NOTE).replace("\r\n", "\n").replace("\r", "\n")


def _check_answer(answer: Mapping[str, Any]) -> dict[str, Any]:
    try:
        if set(answer) != {"findings", "questions"}:
            raise BadAnswer("expected findings and questions")
        findings = []
        for item in list_in(answer, "findings"):
            if not isinstance(item, dict) or set(item) != {"severity", "problem", "smallest_fix"}:
                raise BadAnswer("each finding needs a severity, problem and smallest fix")
            severity = tidy(item["severity"]).lower()
            if severity not in _SEVERITIES:
                raise BadAnswer(f"unknown severity {severity}")
            findings.append({"severity": severity, "problem": tidy(item["problem"]),
                             "smallest_fix": tidy(item["smallest_fix"])})
        questions = [tidy(question) for question in list_in(answer, "questions")]
    except (TypeError, AttributeError) as error:
        raise BadAnswer("the findings or questions have the wrong shape") from error
    return {"findings": findings, "questions": questions}


def approval_review(path: Path, fingerprint: str) -> str:
    try:
        saved = json.loads(path.read_bytes())
        if saved["fingerprint"] != fingerprint:
            return "## Lens Temper review\n\nThe contract changed after review.\n\n"
        reviews = {lens: _check_answer(saved["reviews"][lens]) for lens in _LENSES}
    except (OSError, ValueError, TypeError, KeyError, BadAnswer) as error:
        raise PreIssuanceFailure(f"cannot read the Lens Temper review {path}: {error}") from error

    findings = [(lens, item) for lens, answer in reviews.items() for item in answer["findings"]]
    findings.sort(key=lambda pair: _SEVERITIES.index(pair[1]["severity"]))
    lines = ["## Lens Temper review", ""]
    if model := saved.get("model"):
        lines += [f"By {model}.", ""]
    for lens, item in findings:
        lines.extend([f"- {item['severity'].capitalize()} ({lens}): {item['problem']}",
                      f"  Smallest fix: {item['smallest_fix']}"])
    if not findings:
        lines.append("No findings.")
    questions = [f"- ({lens}) {question}" for lens, answer in reviews.items()
                 for question in answer["questions"]]
    if questions:
        lines.extend(["", "### Questions for you", "", *questions])
    return "\n".join(lines) + "\n\n"
