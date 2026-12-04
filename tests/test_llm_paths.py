"""LLM-backed paths exercised with a fake client (no network): success, malformed output -> fallback."""
from __future__ import annotations

import json

from agentic_sdlc.agents.builders import LLMCodegenAgent, TemplateCodegenAgent
from agentic_sdlc.agents.requirements import RequirementsAgent
from agentic_sdlc.codegen.render import render_tree
from agentic_sdlc.llm import LLMClient, LLMResponse, OfflineLLM
from agentic_sdlc.orchestrator.models import RunStatus, StageSpec

from .conftest import FnAgent, events

SPEC = {"spec": {"kind": "greenfield", "features": ["core", "rate_limit"], "params": {}, "functional": [],
                 "non_functional": [], "acceptance_criteria": []}}


class FakeLLM(LLMClient):
    name = "fake"
    available = True

    def __init__(self, reply):
        super().__init__()
        self.reply = reply
        self.prompts = []

    def complete(self, system, prompt, *, max_tokens=4000):
        self.prompts.append(prompt)
        text = self.reply(prompt) if callable(self.reply) else self.reply
        return self._account(LLMResponse(text, 10, 10))


def _orch(make_orch, llm):
    stages = [StageSpec("requirements", "req"), StageSpec("design", "design_stub", ["requirements"]),
              StageSpec("implementation", "llm_codegen", ["design"], fallback_agent="template_codegen",
                        max_attempts=2, write_scope=["app/", "requirements.txt", "Dockerfile", "pytest.ini"])]
    o = make_orch(stages, [FnAgent("req", lambda c: SPEC), FnAgent("design_stub", lambda c: {"endpoints": []}),
                           LLMCodegenAgent(), TemplateCodegenAgent()])
    o.llm = llm
    return o


def test_llm_codegen_success(make_orch, tmp_path):
    files = render_tree("shortener", {"core", "rate_limit"}, prefixes=("app/",), run_id="x", ac_ids="")
    llm = FakeLLM(json.dumps({"files": files, "notes": "ok"}))
    o = _orch(make_orch, llm)
    assert o.run() is RunStatus.SUCCEEDED
    assert o.stages["implementation"].output["generator"] == "fake"
    assert "feedback_from_previous_attempts" in llm.prompts[0]


def test_llm_malformed_output_retries_then_falls_back(make_orch):
    o = _orch(make_orch, FakeLLM("sorry, I can't produce JSON"))
    assert o.run() is RunStatus.SUCCEEDED
    assert o.stages["implementation"].output["generator"] == "template"
    assert len(events(o, "retry_scheduled")) == 1 and len(events(o, "fallback")) == 1


def test_llm_out_of_scope_file_rejected(make_orch):
    o = _orch(make_orch, FakeLLM(json.dumps({"files": {"app/main.py": "x = 1\n", "../etc/passwd": "pwn"}})))
    assert o.run() is RunStatus.SUCCEEDED
    assert o.stages["implementation"].output["generator"] == "template"


def test_requirements_llm_enrichment_never_resolves_blocking(make_orch):
    llm = FakeLLM(json.dumps({"extra_ambiguities": [{"question": "Which regions?"}],
                              "extra_acceptance_criteria": ["Short URL is <= 30 chars"]}))
    o = make_orch([StageSpec("requirements", "requirements", write_scope=["spec/"])], [RequirementsAgent()],
                  scenario={"requirement": "Build a fast link shortener."})
    o.llm = llm
    o.run()
    out = o.stages["requirements"].output
    assert any(a["id"] == "AMB-llm-1" and not a["blocking"] for a in out["spec"]["ambiguities"])
    assert [a["id"] for a in out["unresolved"]] == ["AMB-fast"]  # still needs a human


def test_offline_llm_is_unavailable():
    import pytest

    from agentic_sdlc.orchestrator.models import LLMUnavailable
    with pytest.raises(LLMUnavailable):
        OfflineLLM().complete("s", "p")
