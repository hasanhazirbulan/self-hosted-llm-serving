import asyncio
import hmac
import json
import logging
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from time import perf_counter
from typing import Annotated, Literal

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from starlette.requests import ClientDisconnect

from gateway.quota import RATE_LIMIT, REFUND, RESERVE

LOG = logging.getLogger(__name__)
MODEL = os.getenv("MODEL_NAME", "qwen2.5-0.5b")
MAX_BODY = 64 * 1024
MAX_CONTEXT = int(os.getenv("MAX_CONTEXT", "4096"))
TIMEOUT = float(os.getenv("UPSTREAM_TIMEOUT_SECONDS", "120"))
REQUESTS = Counter("llm_gateway_requests_total", "Chat requests by HTTP status", ["team", "status"])
LATENCY = Histogram(
    "llm_gateway_completion_seconds", "Successful chat request duration", ["team"],
    buckets=(.01, .025, .05, .1, .2, .35, .5, .75, 1, 1.5, 2, 3, 5, 8, 12, 20, 30, 60, 120, 180),
)
TOKENS = Counter("llm_gateway_tokens_total", "Reported usage tokens", ["team", "direction"])
COST = Counter("llm_gateway_estimated_cost_usd_total", "Estimated token cost in USD", ["team"])
SETTLEMENT_ERRORS = Counter(
    "llm_gateway_settlement_errors_total", "Failed token quota settlements", ["team"],
)


class Team(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    keys: list[Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{32,128}$")]] = Field(min_length=1)
    requests_per_minute: int = Field(gt=0, le=1_000_000)
    tokens_per_day: int = Field(gt=0, le=1_000_000_000_000)


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1)


class Chat(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    model: str
    messages: list[Message] = Field(min_length=1, max_length=64)
    max_tokens: int = Field(default=128, ge=1, le=1024)
    temperature: float = Field(default=0.7, ge=0, le=2)
    stream: Literal[False] = False


class Usage(BaseModel):
    model_config = ConfigDict(strict=True)
    prompt_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0)


@asynccontextmanager
async def lifespan(application: FastAPI):
    config = json.loads(Path(os.environ["TEAMS_FILE"]).read_text())
    if not isinstance(config, dict) or not config:
        raise ValueError("Team configuration must be a nonempty object")
    teams = {}
    seen_keys = set()
    for name, team_config in config.items():
        if not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name) or name == "unauthenticated":
            raise ValueError("Invalid team name")
        team = Team.model_validate(team_config)
        for key in team.keys:
            if key in seen_keys:
                raise ValueError("API keys must be unique")
            seen_keys.add(key)
        teams[name] = team
        REQUESTS.labels(name, "200")
        LATENCY.labels(name)
        TOKENS.labels(name, "input")
        TOKENS.labels(name, "output")
        COST.labels(name)
        SETTLEMENT_ERRORS.labels(name)
    application.state.teams = teams
    application.state.input_price = float(os.getenv("INPUT_USD_PER_MILLION", "0.10"))
    application.state.output_price = float(os.getenv("OUTPUT_USD_PER_MILLION", "0.30"))
    prices = [application.state.input_price, application.state.output_price]
    if any(not 0 <= price < float("inf") for price in prices):
        raise ValueError("Token prices must be finite nonnegative values")
    async with (
        Redis.from_url(
            os.getenv("REDIS_URL", "redis://localhost:6379/0"),
            decode_responses=True, socket_connect_timeout=1, socket_timeout=2,
            retry=Retry(NoBackoff(), 0),
        ) as redis,
        httpx.AsyncClient(
            base_url=os.getenv("VLLM_URL", "http://localhost:8000"),
            timeout=httpx.Timeout(TIMEOUT, connect=5, pool=5),
            # Kubernetes balances new TCP connections across ready model pods.
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=0),
            trust_env=False,
        ) as upstream,
    ):
        application.state.redis = redis
        application.state.upstream = upstream
        yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/livez")
async def live():
    return {"status": "ok"}


@app.get("/readyz")
async def ready(request: Request):
    try:
        await request.app.state.redis.ping()
    except RedisError as exc:
        raise HTTPException(503, "Quota store unavailable") from exc
    return {"status": "ok"}


@app.get("/metrics")
async def metrics():
    return Response(generate_latest(), headers={"Content-Type": CONTENT_TYPE_LATEST})


async def read_chat(request: Request) -> Chat:
    body = bytearray()
    try:
        async with asyncio.timeout(10):
            async for chunk in request.stream():
                if len(body) + len(chunk) > MAX_BODY:
                    raise HTTPException(413, "Request body exceeds 64 KiB")
                body.extend(chunk)
    except TimeoutError as exc:
        raise HTTPException(408, "Request body timeout") from exc
    except ClientDisconnect as exc:
        raise HTTPException(400, "Incomplete request body") from exc
    try:
        chat = Chat.model_validate_json(body)
    except ValidationError as exc:
        raise HTTPException(422, "Invalid text chat request") from exc
    if chat.model != MODEL:
        raise HTTPException(404, "Unknown model")
    return chat


async def call_upstream(upstream: httpx.AsyncClient, path: str, body: dict) -> dict:
    try:
        async with asyncio.timeout(TIMEOUT):
            result = await upstream.post(path, json=body)
        if result.status_code in (400, 422):
            raise HTTPException(400, "Model rejected the request")
        result.raise_for_status()
        payload = result.json()
        if not isinstance(payload, dict):
            raise ValueError("Expected an object")
        return payload
    except (httpx.TimeoutException, TimeoutError) as exc:
        raise HTTPException(504, "Model server timed out") from exc
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(502, "Model server unavailable or returned an invalid response") from exc


async def complete(request: Request, team_name: str, team: Team):
    redis = request.app.state.redis
    upstream = request.app.state.upstream
    prefix = f"llm:{team_name}"
    retry_after = await redis.eval(RATE_LIMIT, 1, f"{prefix}:rpm", team.requests_per_minute)
    if retry_after:
        raise HTTPException(429, "Team rate limit reached", headers={"Retry-After": str(retry_after)})

    chat = await read_chat(request)
    body = chat.model_dump()
    tokenization = await call_upstream(upstream, "/tokenize", {
        "model": chat.model, "messages": body["messages"], "add_generation_prompt": True,
    })
    prompt_tokens = tokenization.get("count")
    if type(prompt_tokens) is not int or prompt_tokens < 1:
        raise HTTPException(502, "Model server returned an invalid token count")
    reserved = prompt_tokens + chat.max_tokens
    if reserved > MAX_CONTEXT:
        raise HTTPException(400, "Prompt and maximum output exceed the model context limit")
    quota_key, retry_after = await redis.eval(
        RESERVE, 1, f"{prefix}:daily", reserved, team.tokens_per_day,
    )
    if retry_after:
        raise HTTPException(429, "Team daily token quota reached", headers={"Retry-After": str(retry_after)})

    # Retain reservations when generation or usage reporting has an uncertain outcome.
    result = await call_upstream(upstream, "/v1/chat/completions", body)
    try:
        usage = Usage.model_validate(result.get("usage"))
    except ValidationError as exc:
        raise HTTPException(502, "Model server returned invalid token usage") from exc
    consumed = usage.prompt_tokens + usage.completion_tokens
    if usage.prompt_tokens != prompt_tokens or usage.completion_tokens > chat.max_tokens:
        LOG.error("Token usage exceeded or disagreed with admission for team %s", team_name)
    difference = reserved - consumed
    if difference:
        try:
            await redis.eval(REFUND, 1, quota_key, difference)
        except RedisError:
            SETTLEMENT_ERRORS.labels(team_name).inc()
            LOG.warning("Could not settle token reservation for team %s", team_name)

    TOKENS.labels(team_name, "input").inc(usage.prompt_tokens)
    TOKENS.labels(team_name, "output").inc(usage.completion_tokens)
    COST.labels(team_name).inc(
        (usage.prompt_tokens * request.app.state.input_price
         + usage.completion_tokens * request.app.state.output_price) / 1_000_000
    )
    return result


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    started = perf_counter()
    authorization = request.headers.get("authorization", "")
    scheme, _, token = authorization.partition(" ")
    name = "unauthenticated"
    team = None
    if scheme.lower() == "bearer" and re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token):
        for candidate_name, candidate in request.app.state.teams.items():
            matches = [hmac.compare_digest(token, key) for key in candidate.keys]
            if any(matches):
                name, team = candidate_name, candidate
    status = 500
    try:
        if team is None:
            raise HTTPException(401, "Invalid API key", headers={"WWW-Authenticate": "Bearer"})
        result = await complete(request, name, team)
        LATENCY.labels(name).observe(perf_counter() - started)
        status = 200
        return result
    except HTTPException as exc:
        status = exc.status_code
        raise
    except RedisError as exc:
        status = 503
        raise HTTPException(503, "Quota store unavailable") from exc
    finally:
        REQUESTS.labels(name, str(status)).inc()
