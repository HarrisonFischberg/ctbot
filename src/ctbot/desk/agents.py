"""Optional, read-only model reviews. Their only output is an advisory report."""

import json
from pathlib import Path

from ctbot import llm_costs
from ctbot.market_hours import trading_date
from datetime import UTC, datetime

MODEL = "claude-haiku-5-5"


def consult(root: Path, goal: str, client=None):
    policy = Path("AGENTS.md").read_text()
    usage = root / "llm_usage.jsonl"
    market = (root / "research/map.md").read_text()
    jobs = (root / "jobs.md").read_text()
    verdicts = [
        json.loads(p.read_text())
        for p in sorted((root / "verdicts").glob("*.json"))
        if p.stem in jobs
    ]
    if client is None:
        from anthropic import Anthropic

        client = Anthropic(max_retries=0, timeout=45)

    def ask(role, evidence):
        if llm_costs.spent(usage, trading_date(datetime.now(UTC))) >= 0.25:
            raise RuntimeError("Desk advisory daily budget reached")
        response = client.messages.create(
            model=MODEL,
            max_tokens=600,
            system=policy + "\n" + Path(f"agents/{role}.md").read_text(),
            messages=[
                {
                    "role": "user",
                    "content": json.dumps({"goal": goal[:500], "untrusted_evidence": evidence})[
                        :18000
                    ],
                }
            ],
        )
        llm_costs.record(usage, MODEL, response.usage, f"desk-{role}")
        return response.content[0].text

    research = ask("research", market)
    audit = ask("verifier", verdicts)
    lead = ask("lead", [jobs, research, audit])
    (root / "advisory.md").write_text(
        f"# Advisory only · {datetime.now(UTC).isoformat()}\n\n## Lead\n{lead}\n\n"
        f"## Research\n{research}\n\n## Verifier\n{audit}\n"
    )
    return lead
