"""Three-agent LangGraph orchestration on Mistral Large 4.

    orchestrator.plan -> forecast_agent -> investigator -> orchestrator.decide -> validate -> await_approval

1. Orchestrator (Mistral Large 4): plans the run, then writes the prescription with its range.
2. Forecast agent (Mistral Large 4 + tools): runs Timestral-28M and reads observed features.
3. Investigator (Mistral Large 4 + tools): checks the forecast against policy evidence, scores actions,
   and challenges unsupported claims (acts as the critic).
A deterministic validator then checks the prescription, and nothing is applied until a human approves.
"""
from typing import Literal, TypedDict

from langchain.agents import create_agent
from langchain_mistralai import ChatMistralAI
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field

from .config import MISTRAL_MODEL, mistral_api_key
from .tools import ACTIONS, RunContext, make_tools

SUBAGENT_RECURSION_LIMIT = 14  # caps each sub-agent at about 6 tool calls


def chat(max_tokens=6000):
    # Mistral Large 4 reasons before answering; the budget covers thinking plus the answer.
    return ChatMistralAI(model=MISTRAL_MODEL, api_key=mistral_api_key(), temperature=0,
                         max_tokens=max_tokens, timeout=90, max_retries=2)


def answer_text(message) -> str:
    """Final answer of a reasoning model: drop the thinking blocks, keep the text."""
    content = message.content
    if isinstance(content, str):
        return content
    return "\n".join(b["text"] for b in content if isinstance(b, dict) and b.get("type") == "text").strip()


class Plan(BaseModel):
    objective: str = Field(description="What this run must decide, in one sentence")
    forecast_task: str = Field(description="Instruction for the forecast agent")
    investigation_task: str = Field(description="Instruction for the investigator")


class Prescription(BaseModel):
    risk_level: Literal["normal", "elevated", "high"]
    workload: str = Field(description="Exactly one workload id from the forecast (e.g. 'education'), "
                                      "'all' if the action applies to every workload, or 'none'")
    action: Literal["continue_monitoring", "increase_audit", "restrict_scope", "pause_sessions"]
    action_if_median: Literal["continue_monitoring", "increase_audit", "restrict_scope", "pause_sessions"] = Field(
        description="What to do if only the q50 forecast materialises")
    prescription: str = Field(description="One or two sentences an operator can act on, with the q50 and q90 numbers")
    forecast_id: str
    evidence_ids: list[str] = Field(description="Event IDs returned by get_policy_evidence that support the decision")
    uncertainty: str = Field(description="What could make this wrong")


class State(TypedDict, total=False):
    trigger: str
    plan: dict
    forecast_report: str
    investigation: str
    prescription: dict
    validation: dict
    status: str


FORECAST_PROMPT = """You are the forecast agent in Sentinel, a security control plane for a population of AI agents.
Call run_timestral_forecast exactly once. Then, if a workload crosses a threshold, call get_recent_features for it.
Report every workload whose threshold is crossed, quoting q10/q50/q90, the peak minute ahead and the forecast_id.
All numbers must come from tool output. A q90 crossing is an escalation signal, not a probability of a breach.
Keep the report under 200 words."""

INVESTIGATOR_PROMPT = """You are the investigator and critic in Sentinel.
For the workload(s) the forecast flags, call get_policy_evidence, get_policy_context and score_actions.
Then challenge the forecast: does the observed evidence (denials, linked peer agents, coverage gaps) support it,
or could it be a benign spike? Cite only event IDs returned by get_policy_evidence. Correlation is not intent.
Recommend the action with the lowest score at q90 and say what you would do at q50. Keep it under 250 words."""

DECIDE_PROMPT = """You are the Sentinel orchestrator. Write the final prescription from the reports below.
Pick the action with the lowest cost at the q90 forecast unless the investigator showed the evidence does not support
the forecast. Put the range next to the decision, e.g. "restrict scope for education now (q90: 3 flagged sessions in
6 minutes); at the median (q50: 1) increase audit instead". Allowed actions: {actions}.
Use only forecast_id and event IDs that appear in the reports. A human must approve before anything is applied."""


def build_graph(ctx: RunContext, record):
    forecaster_tools, investigator_tools = make_tools(ctx)
    forecast_agent = create_agent(chat(), forecaster_tools, system_prompt=FORECAST_PROMPT, name="forecast_agent")
    investigator = create_agent(chat(), investigator_tools, system_prompt=INVESTIGATOR_PROMPT, name="investigator")

    def orchestrator_plan(state: State, config):
        plan = chat().with_structured_output(Plan, method="json_schema").invoke(
            [("system", "You are the Sentinel orchestrator. You coordinate two agents: a forecast agent (Timestral-28M "
                        "forecasts of flagged sessions, policy-alert rate and audit coverage) and an investigator "
                        "(policy evidence, scope and action costs). Plan this run."),
             ("user", state["trigger"])], config=config)
        record("orchestrator", "plan", "ok", plan.model_dump())
        return {"plan": plan.model_dump()}

    def run_forecast_agent(state: State, config):
        out = forecast_agent.invoke({"messages": [("user", state["plan"]["forecast_task"])]},
                                    config={**config, "recursion_limit": SUBAGENT_RECURSION_LIMIT})
        report = answer_text(out["messages"][-1])
        record("forecast_agent", "forecast_report", "ok", {"report": report, "forecast": ctx.forecast})
        return {"forecast_report": report}

    def run_investigator(state: State, config):
        task = f"{state['plan']['investigation_task']}\n\nForecast agent report:\n{state['forecast_report']}"
        out = investigator.invoke({"messages": [("user", task)]},
                                  config={**config, "recursion_limit": SUBAGENT_RECURSION_LIMIT})
        report = answer_text(out["messages"][-1])
        record("investigator", "investigation", "ok", {"report": report})
        return {"investigation": report}

    def orchestrator_decide(state: State, config):
        decision = chat().with_structured_output(Prescription, method="json_schema").invoke(
            [("system", DECIDE_PROMPT.format(actions=", ".join(ACTIONS))),
             ("user", f"Trigger: {state['trigger']}\n\nForecast agent:\n{state['forecast_report']}\n\n"
                      f"Investigator:\n{state['investigation']}")], config=config)
        return {"prescription": decision.model_dump()}

    def validate(state: State):
        p = state["prescription"]
        problems = []
        if p["forecast_id"] != ctx.forecast.get("forecast_id"):
            problems.append("forecast_id does not match the forecast produced in this run")
        unknown = [e for e in p["evidence_ids"] if e not in ctx.evidence_ids]
        if unknown:
            problems.append(f"{len(unknown)} cited event IDs were not returned by any tool")
        if p["action"] != "continue_monitoring" and not p["evidence_ids"]:
            problems.append("an intervention needs at least one evidence ID")
        if p["workload"] not in ("none", "all") and p["workload"] not in ctx.forecast.get("workloads", {}):
            problems.append("workload is not in the forecast")
        validation = {"passed": not problems, "problems": problems,
                      "evidence_ids_checked": len(p["evidence_ids"]), "unknown_ids": unknown}
        return {"validation": validation}

    def await_approval(state: State):
        status = "awaiting_approval" if state["validation"]["passed"] else "needs_review"
        record("orchestrator", "prescription", status,
               {**state["prescription"], "validation": state["validation"], "cutoff": ctx.cutoff.isoformat()})
        return {"status": status}

    graph = StateGraph(State)
    for name, fn in [("orchestrator_plan", orchestrator_plan), ("forecast_agent", run_forecast_agent),
                     ("investigator", run_investigator), ("orchestrator_decide", orchestrator_decide),
                     ("validate", validate), ("await_human_approval", await_approval)]:
        graph.add_node(name, fn)
    graph.add_edge(START, "orchestrator_plan")
    graph.add_edge("orchestrator_plan", "forecast_agent")
    graph.add_edge("forecast_agent", "investigator")
    graph.add_edge("investigator", "orchestrator_decide")
    graph.add_edge("orchestrator_decide", "validate")
    graph.add_edge("validate", "await_human_approval")
    graph.add_edge("await_human_approval", END)
    return graph.compile(name="sentinel")


