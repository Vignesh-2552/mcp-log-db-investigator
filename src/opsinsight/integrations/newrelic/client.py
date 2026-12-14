import httpx

from opsinsight.core.config import Settings, get_settings
from opsinsight.core.errors import ToolError
from opsinsight.core.logging_config import get_logger
from opsinsight.core.redaction import redact_text
from opsinsight.integrations.newrelic.models import NrqlRunResult
from opsinsight.integrations.newrelic.queries import NRQL_GRAPHQL_QUERY

logger = get_logger("newrelic.client")


async def run_nrql(query: str, settings: Settings | None = None) -> dict:
    """POSTs the given NRQL to New Relic's NerdGraph GraphQL API and returns
    {"results": [...], "metadata": {...}}."""
    settings = settings or get_settings()
    if not settings.new_relic_api_key or not settings.new_relic_account_id:
        raise ToolError(
            rule="missing_credentials",
            message="NEW_RELIC_API_KEY and NEW_RELIC_ACCOUNT_ID must be set (in .env or the MCP client config's env block).",
        )
    account_id = settings.new_relic_account_id.strip()
    if not account_id.isdigit():
        raise ToolError(
            rule="invalid_account_id",
            message="NEW_RELIC_ACCOUNT_ID must be your numeric New Relic account id.",
            detail=f"Got {account_id!r}. Find the id in New Relic under your account name > Administration.",
        )

    logger.info("Running NRQL query against account %s", settings.new_relic_account_id)
    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.post(
            settings.new_relic_graphql_url,
            headers={
                "Api-Key": settings.new_relic_api_key.get_secret_value(),
                "Content-Type": "application/json",
            },
            json={
                "query": NRQL_GRAPHQL_QUERY,
                "variables": {"accountId": int(account_id), "nrql": query},
            },
        )
    response.raise_for_status()
    try:
        payload = response.json()
    except ValueError as e:
        raise ToolError(rule="newrelic_api_error", message="New Relic API returned a non-JSON response.") from e

    if payload.get("errors"):
        raise ToolError(
            rule="newrelic_api_error",
            message="New Relic API returned an error.",
            detail=redact_text(str(payload["errors"])[:1000]),
        )

    account = ((payload.get("data") or {}).get("actor") or {}).get("account")
    if account is None:
        raise ToolError(
            rule="newrelic_api_error",
            message="New Relic API did not return account data. Check NEW_RELIC_ACCOUNT_ID and API key permissions.",
            detail=redact_text(str(payload)[:1000]),
        )

    nrql_result = account.get("nrql") or {}
    return NrqlRunResult(
        results=nrql_result.get("results", []),
        metadata=nrql_result.get("metadata", {}),
    ).to_dict()
