"""Check the NRC-67 "Check IRB" model reading on labelled synthetic posts: misses, false hits, cost.

Usage (calls Amazon Bedrock with the caller's AWS credentials; no database):
    uv run python -m scripts.eval_irb --model <id> [--profile <aws profile>] [--budget-usd 0.25]
        [--cases <file>] [--prices <file>] [--dry-run] [--out-json <file>]

Each case gets exactly the request production sends (irb_judging.build_request) and its answer goes
through production's verification (irb_judging.verify). One call per case; the first answer is
scored. Reported: names found of the names expected (recall), suggestions that were not expected
(false suggestions), answers production would reject, latency and cost from the price file.
Before any call the worst case (every answer at the output cap) is estimated and the script refuses
to start above --budget-usd; it also stops once the measured spend reaches it.
"""

import argparse
import asyncio
import json
import math
import time
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Final

import boto3
from botocore.config import Config
from pydantic import BaseModel, ConfigDict, Field

from app.core.config import Settings
from app.models.enums import ValidationInputKind
from app.services import irb_judging, judging
from app.services.providers.base import ProviderConfigError, ProviderError
from app.services.providers.bedrock_judge import BedrockTextJudge
from app.services.providers.text_judge import TextJudge

DATA = Path(__file__).parent / "data"
DEFAULT_CASES: Final = DATA / "irb_eval_cases.json"
DEFAULT_PRICES: Final = DATA / "bedrock_judge_prices.json"
DEFAULT_BUDGET_USD: Final = Decimal("0.25")
# Characters per input token for the pre-run estimate: low, so the estimate is on the high side.
CHARS_PER_TOKEN: Final = 3
_TOKENS_PER_PRICE_UNIT: Final = 1_000_000


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EvalCase(_Model):
    id: str = Field(min_length=1)
    language: str
    text: str = Field(min_length=1)
    known: list[str] = Field(default_factory=list)
    expect: list[str]


class CaseFile(_Model):
    note: str = Field(alias="_note")
    cases: list[EvalCase]


class Price(_Model):
    input: Decimal = Field(ge=0)
    output: Decimal = Field(ge=0)


class PriceFile(_Model):
    note: str = Field(alias="_note")
    source: str
    published: str
    models: dict[str, Price]


@dataclass
class CaseResult:
    case_id: str
    language: str
    found: list[str] = field(default_factory=list)
    missed: list[str] = field(default_factory=list)
    extra: list[str] = field(default_factory=list)
    invalid: str | None = None
    provider_error: str | None = None
    latency_ms: int | None = None
    cost_usd: Decimal = Decimal(0)


def _same(left: str, right: str) -> bool:
    return left.casefold() == right.casefold()


def score(case: EvalCase, names: list[str]) -> tuple[list[str], list[str], list[str]]:
    """(found, missed, extra) names; a suggestion that is part of an expected name counts."""
    found = [want for want in case.expect if any(_same(want, name) for name in names)]
    missed = [want for want in case.expect if want not in found]
    extra = [name for name in names if not any(_same(want, name) for want in case.expect)]
    return found, missed, extra


def worst_case_usd(cases: CaseFile, price: Price, max_output_tokens: int) -> Decimal:
    total = Decimal(0)
    for case in cases.cases:
        request = irb_judging.build_request(
            case.text, ValidationInputKind.TEXT, case.known, max_output_tokens
        )
        tokens_in = math.ceil((len(request.system) + len(request.user)) / CHARS_PER_TOKEN)
        total += (
            tokens_in * price.input + max_output_tokens * price.output
        ) / _TOKENS_PER_PRICE_UNIT
    return total


async def run_cases(
    judge: TextJudge, cases: CaseFile, price: Price, max_output_tokens: int, budget_usd: Decimal
) -> list[CaseResult]:
    results: list[CaseResult] = []
    spent = Decimal(0)
    for case in cases.cases:
        if spent >= budget_usd:
            break
        result = CaseResult(case_id=case.id, language=case.language)
        request = irb_judging.build_request(
            case.text, ValidationInputKind.TEXT, case.known, max_output_tokens
        )
        started = time.monotonic()
        try:
            reply = await judge.judge(request)
        except ProviderConfigError as error:
            result.provider_error = error.message
            results.append(result)
            break
        except ProviderError as error:
            result.provider_error = error.message
            results.append(result)
            continue
        result.latency_ms = reply.latency_ms or round((time.monotonic() - started) * 1000)
        result.cost_usd = (
            Decimal(reply.input_tokens or 0) * price.input
            + Decimal(reply.output_tokens or 0) * price.output
        ) / _TOKENS_PER_PRICE_UNIT
        spent += result.cost_usd
        try:
            suspicions = irb_judging.verify(reply, case.text, ())
        except judging.InvalidJudgeAnswerError as error:
            result.invalid = error.failure.value
            results.append(result)
            continue
        # Names already known are dropped by production through the listed spans; do the same.
        names = [s.text for s in suspicions if not any(_same(s.text, k) for k in case.known)]
        result.found, result.missed, result.extra = score(case, names)
        results.append(result)
    return results


def report(results: list[CaseResult], cases: CaseFile) -> str:
    expected = sum(len(case.expect) for case in cases.cases)
    found = sum(len(r.found) for r in results)
    extra = sum(len(r.extra) for r in results)
    invalid = [r for r in results if r.invalid]
    errors = [r for r in results if r.provider_error]
    cost = sum((r.cost_usd for r in results), Decimal(0))
    lines = [
        f"cases run {len(results)}/{len(cases.cases)}; names found {found}/{expected}; "
        f"false suggestions {extra}; rejected answers {len(invalid)}; "
        f"provider errors {len(errors)}; cost {cost:.5f} USD",
    ]
    lines.extend(
        f"- {r.case_id}: missed={r.missed} extra={r.extra} "
        f"invalid={r.invalid} error={r.provider_error}"
        for r in results
        if r.missed or r.extra or r.invalid or r.provider_error
    )
    return "\n".join(lines)


def _default(name: str) -> object:
    return Settings.model_fields[name].default


def _judge(args: argparse.Namespace) -> BedrockTextJudge:
    config = Config(
        connect_timeout=args.timeout,
        read_timeout=args.timeout,
        retries={"max_attempts": args.retries, "mode": "standard"},
    )
    client = boto3.Session(profile_name=args.profile).client(
        "bedrock-runtime", region_name=args.region, config=config
    )
    return BedrockTextJudge(
        model_id=args.model,
        client=client,
        max_output_tokens=args.max_output_tokens,
        call_budget_seconds=args.timeout * (args.retries + 1),
    )


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--model", required=True, help="Bedrock model id")
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--prices", type=Path, default=DEFAULT_PRICES)
    parser.add_argument("--budget-usd", type=Decimal, default=DEFAULT_BUDGET_USD)
    parser.add_argument("--profile", default=None, help="AWS profile (default: the usual chain)")
    parser.add_argument("--region", default=_default("aws_region"))
    parser.add_argument(
        "--max-output-tokens", type=int, default=_default("validation_model_max_output_tokens")
    )
    parser.add_argument(
        "--timeout", type=float, default=_default("validation_model_timeout_seconds")
    )
    parser.add_argument("--retries", type=int, default=_default("bedrock_max_retries"))
    parser.add_argument("--dry-run", action="store_true", help="estimate the cost and stop")
    parser.add_argument("--out-json", type=Path, default=None)
    return parser.parse_args()


async def _main(args: argparse.Namespace) -> int:
    cases = CaseFile.model_validate_json(args.cases.read_text(encoding="utf-8"))
    prices = PriceFile.model_validate_json(args.prices.read_text(encoding="utf-8"))
    if args.model not in prices.models:
        print(f"No price for {args.model} in {args.prices}; refusing to run.")
        return 2
    price = prices.models[args.model]
    estimate = worst_case_usd(cases, price, args.max_output_tokens)
    print(
        f"Worst-case estimate {estimate:.4f} USD for {len(cases.cases)} cases "
        f"(budget {args.budget_usd:.2f} USD)."
    )
    if estimate > args.budget_usd:
        print("Estimate is above the budget; nothing was called.")
        return 2
    if args.dry_run:
        return 0
    results = await run_cases(_judge(args), cases, price, args.max_output_tokens, args.budget_usd)
    print(report(results, cases))
    if args.out_json:
        args.out_json.write_text(
            json.dumps([r.__dict__ for r in results], default=str, indent=1), encoding="utf-8"
        )
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(_main(_arguments())))


if __name__ == "__main__":
    main()
