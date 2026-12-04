"""Agent registry: name -> instance. Agents are stateless; all state lives in the engine."""
from __future__ import annotations

from .builders import (BrownfieldPatchAgent, DocsAgent, FeatureTestAgent, LLMCodegenAgent, RegressionTestAgent,
                       TemplateCodegenAgent, TestAuthorAgent)
from .design import DesignAgent
from .impact import ImpactAnalysisAgent
from .requirements import RequirementsAgent
from .verifiers import (PerfCheckAgent, ReleaseAgent, ReleaseReadinessAgent, SecurityReviewAgent,
                        ValidationAgent)


def build_agents() -> dict:
    agents = [RequirementsAgent(), DesignAgent(), ImpactAnalysisAgent(), LLMCodegenAgent(), TemplateCodegenAgent(),
              TestAuthorAgent(), DocsAgent(), BrownfieldPatchAgent(), RegressionTestAgent(), FeatureTestAgent(),
              ValidationAgent(), SecurityReviewAgent(), PerfCheckAgent(), ReleaseReadinessAgent(), ReleaseAgent()]
    return {a.name: a for a in agents}
