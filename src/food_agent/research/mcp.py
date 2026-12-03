"""One pinned, capability-aware MCP session for a research run."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from food_agent.contracts import (
    AgentToolCatalogPort,
    AgentToolExecutionContext,
    ContextualToolExecutorPort,
    PlatformChannel,
    SourceCall,
    ToolCall,
)


class ManagedMcpToolSession:
    """Pin the managed catalog once and route all calls through that snapshot.

    A workflow never discovers or calls a remote tool directly.  It asks this
    session for a semantic capability (for example ``notes.search``); the
    session resolves the current policy-approved public tool and translates
    the provider-neutral arguments to the discovered schema.
    """

    def __init__(
        self,
        catalog: AgentToolCatalogPort | None,
        executor: ContextualToolExecutorPort | None,
    ) -> None:
        self._catalog = catalog
        self._executor = executor
        self._context: AgentToolExecutionContext | None = None
        self._snapshot: Any = None
        self._closed = True

    @property
    def snapshot_ref(self) -> str | None:
        return getattr(self._snapshot, "snapshot_ref", None)

    @property
    def snapshot(self) -> Any:
        return self._snapshot

    async def open(self, context: AgentToolExecutionContext) -> None:
        if self._snapshot is not None and not self._closed:
            if self._context == context:
                return
            await self.close()
        self._context = context
        self._closed = False
        if self._catalog is None or self._executor is None:
            return
        self._snapshot = await self._catalog.snapshot(context)

    async def call(
        self,
        platform: PlatformChannel,
        capability: str,
        arguments: Mapping[str, Any],
    ) -> SourceCall:
        if self._closed or self._context is None:
            return _failure(platform.value, capability, "MCP_SESSION_NOT_OPEN")
        if platform not in self._context.platforms:
            return _failure(platform.value, capability, "MCP_PLATFORM_DENIED")
        if self._catalog is None or self._executor is None or self._snapshot is None:
            return _failure(platform.value, capability, "MCP_NOT_CONFIGURED")

        normalized_cap = capability
        for p in (platform.value, "xhs_pc", "xhs", "dianping", "dp", "ctrip", "geo"):
            if normalized_cap.startswith(p + "."):
                normalized_cap = normalized_cap[len(p) + 1:]
                break
        matches = tuple(
            item
            for item in self._snapshot.projection
            if item.platform == platform and (
                item.capability in (capability, normalized_cap)
                or item.public_name in (capability, normalized_cap)
            )
        )
        if len(matches) == 0:
            return _failure(platform.value, capability, "MCP_CAPABILITY_UNAVAILABLE")
        if len(matches) > 1:
            return _failure(platform.value, capability, "MCP_CAPABILITY_AMBIGUOUS")
        projection = matches[0]
        try:
            definition = next(
                item for item in self._snapshot.tools if item.name == projection.public_name
            )
            translated, argument_metadata = _translate_arguments(
                definition.input_schema, arguments
            )
        except (StopIteration, TypeError, ValueError) as exc:
            return _failure(
                platform.value,
                capability,
                "MCP_ARGUMENT_SCHEMA_UNSUPPORTED",
                message=type(exc).__name__,
            )

        if any(isinstance(v, str) and "${" in v and "}" in v for v in translated.values()):
            return _failure(
                platform.value,
                capability,
                "MCP_ARGUMENT_UNRESOLVED_PLACEHOLDER",
                message="arguments contain unresolved template placeholder",
            )

        call = ToolCall(
            call_id=f"research:{uuid4().hex}",
            tool_name=definition.name,
            arguments=translated,
            timeout_ms=definition.timeout_ms,
        )
        try:
            result = await self._executor.execute(
                snapshot_ref=self._snapshot.snapshot_ref,
                call=call,
                context=self._context,
            )
        except Exception as exc:  # the session is the source failure boundary
            return _failure(
                platform.value,
                capability,
                "MCP_EXECUTION_FAILED",
                message=type(exc).__name__,
                retryable=True,
            )
        if not result.success:
            error = result.error
            metadata = dict(result.metadata)
            metadata.update(argument_metadata)
            return SourceCall(
                source=platform.value,
                operation=capability,
                success=False,
                error_code=error.code if error else "MCP_TOOL_FAILED",
                error_message=error.message if error else None,
                retryable=bool(error.retryable) if error else False,
                metadata=metadata,
                raw_payload=result.model_dump(mode="json"),
            )
        metadata = dict(result.metadata)
        metadata.update(argument_metadata)
        return SourceCall(
            source=platform.value,
            operation=capability,
            success=True,
            data=result.output,
            metadata=metadata,
            raw_payload=result.model_dump(mode="json"),
        )

    async def close(self) -> None:
        snapshot_ref = self.snapshot_ref
        self._snapshot = None
        self._closed = True
        if snapshot_ref is not None and self._catalog is not None:
            await self._catalog.release(snapshot_ref)

    async def __aenter__(self) -> ManagedMcpToolSession:
        if self._context is None:
            raise RuntimeError("ManagedMcpToolSession.open(context) must be called first")
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()


class UnavailableMcpToolSession(ManagedMcpToolSession):
    """Fail-closed session used when no account-service policy is configured."""

    def __init__(self) -> None:
        super().__init__(None, None)

    async def open(self, context: AgentToolExecutionContext) -> None:
        self._context = context
        self._closed = False


def _resolve_local_schema_ref(
    root_schema: Mapping[str, Any], sub_schema: Any
) -> Mapping[str, Any]:
    if not isinstance(sub_schema, Mapping):
        return {}
    ref = sub_schema.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/"):
        parts = ref[2:].split("/")
        cur: Any = root_schema
        for p in parts:
            if isinstance(cur, Mapping) and p in cur:
                cur = cur[p]
            else:
                cur = None
                break
        if isinstance(cur, Mapping):
            return cur
    return sub_schema


def unwrap_single_request_input_schema(schema: Mapping[str, Any]) -> dict[str, Any]:
    """Flatten FastMCP ``{"properties": {"request": {"$ref": ...}}}`` schemas for LLM planners."""
    props = schema.get("properties")
    if isinstance(props, Mapping) and list(props.keys()) == ["request"]:
        resolved = _resolve_local_schema_ref(schema, props["request"])
        if isinstance(resolved.get("properties"), Mapping):
            flattened = dict(resolved)
            flattened.setdefault("type", "object")
            return flattened
    return dict(schema)


def _translate_arguments(
    schema: Mapping[str, Any], arguments: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Map provider-neutral arguments to one discovered schema.

    MCP descriptors are authoritative.  The adapter therefore never sends
    unknown keys, and records every dropped or bounded value in the call
    metadata so an operator can distinguish a provider limit from missing
    evidence.  Numeric bounds are applied only at the transport boundary;
    collectors continue pagination when the provider exposes a cursor.
    """

    properties = schema.get("properties", {})
    if not isinstance(properties, Mapping):
        raise ValueError("tool schema properties must be an object")

    # Transparently support FastMCP single-Pydantic-model `request` wrapper schemas
    if list(properties.keys()) == ["request"] and "request" not in arguments:
        inner_schema = _resolve_local_schema_ref(schema, properties["request"])
        if isinstance(inner_schema.get("properties"), Mapping):
            inner_translated, inner_meta = _translate_arguments(inner_schema, arguments)
            req_required = schema.get("required", ())
            if not inner_translated and isinstance(req_required, (list, tuple)) and "request" not in req_required:
                return {}, inner_meta
            return {"request": inner_translated}, inner_meta

    translated: dict[str, Any] = {}
    used: set[str] = set()
    adjustments: list[dict[str, Any]] = []
    for name, raw_property_schema in properties.items():
        property_schema = _resolve_local_schema_ref(schema, raw_property_schema)
        value, source_name = _argument_value(str(name), arguments)
        if value is not _MISSING:
            used.add(source_name)
            # Optional continuation/context arguments are represented as
            # ``None`` by the source port when there is no cursor yet.  Do
            # not send JSON null to a provider schema that declares a string
            # or integer; omission is the contractually correct value.
            if value is None:
                continue
            coerced = _coerce_schema_type(value, property_schema, str(name))
            effective = _apply_numeric_bounds(coerced, property_schema)
            translated[str(name)] = effective
            if effective != value:
                adjustments.append(
                    {
                        "field": str(name),
                        "requested": value,
                        "effective": effective,
                    }
                )
    required = schema.get("required", ())
    if isinstance(required, (list, tuple)):
        missing = [str(name) for name in required if str(name) not in translated]
        if missing:
            raise ValueError("missing required arguments: " + ",".join(missing))
    dropped = sorted(str(name) for name in arguments if name not in used)
    metadata: dict[str, Any] = {}
    if adjustments:
        metadata["argument_adjustments"] = adjustments
    if dropped:
        metadata["dropped_arguments"] = dropped
    return translated, metadata


_MISSING = object()


def _argument_value(name: str, arguments: Mapping[str, Any]) -> tuple[Any, str]:
    if name in arguments:
        return arguments[name], name
    snake = _snake(name)
    aliases: dict[str, tuple[str, ...]] = {
        "query": ("keyword", "text", "q"),
        "keyword": ("query", "text", "q"),
        "limit": ("count", "max_comments", "page_size", "pageSize"),
        "count": ("limit", "max_comments", "page_size", "pageSize"),
        "maxcomments": ("max_comments", "limit", "count", "page_size", "pageSize"),
        "noteid": ("note_id", "noteId", "id"),
        "shopid": ("shop_id", "shopId", "id", "poi_id"),
        "hotelid": ("hotel_id", "hotelId", "id"),
        "cityid": ("city_id", "cityId"),
        "city": ("city_name", "cityName", "location", "geo"),
        "checkin": ("check_in", "checkIn", "checkin_date", "start_date", "depart_date", "date"),
        "checkout": ("check_out", "checkOut", "checkout_date", "end_date", "return_date"),
        "departdate": ("depart_date", "departDate", "date", "check_in"),
        "area": ("district", "region", "business_area", "zone", "landmark"),
        "brands": ("brand", "chain", "preferred_brands", "brand_list"),
        "maxprice": ("max_price", "budget", "price_limit", "max_budget"),
        "minopenorrenovationyear": (
            "min_open_or_renovation_year",
            "min_year",
            "open_year",
            "renovation_year",
            "after_year",
        ),
        "bedpreference": ("bed_preference", "bed_type", "room_type", "bed"),
        "origin": ("from", "start", "departure", "from_location", "start_location"),
        "destination": ("to", "end", "arrival", "target", "to_location", "end_location"),
        "origins": ("from_list", "origin_list", "starts"),
        "destinations": ("to_list", "destination_list", "targets", "shops"),
        "location": ("center", "coord", "point", "place"),
        "page": ("page_no", "pageNo"),
        "cursor": ("next_cursor", "nextCursor"),
        "offset": ("start", "start_index", "page_offset"),
        "timeoutseconds": ("timeout", "timeoutSeconds"),
        "detailurl": ("url", "shop_url", "shopUrl"),
        "reviewfilter": ("filter", "review_type", "reviewType"),
        "sorttype": ("sort", "order"),
    }
    candidates = (snake, name, *aliases.get(snake.replace("_", ""), ()))
    for candidate in candidates:
        if candidate in arguments:
            return arguments[candidate], candidate
    return _MISSING, ""


def _effective_branch_schema(property_schema: Any) -> Mapping[str, Any]:
    if not isinstance(property_schema, Mapping):
        return {}
    if property_schema.get("type"):
        return property_schema
    any_of = property_schema.get("anyOf") or property_schema.get("oneOf")
    if isinstance(any_of, list):
        non_null = [b for b in any_of if isinstance(b, Mapping) and b.get("type") != "null"]
        if len(non_null) == 1:
            return non_null[0]
    return property_schema


def _coerce_schema_type(value: Any, property_schema: Any, name: str) -> Any:
    branch = _effective_branch_schema(property_schema)
    if not branch:
        return value
    schema_type = branch.get("type")
    if schema_type == "string":
        if not isinstance(value, str):
            if isinstance(value, Mapping):
                for k in ("shop_id", "hotel_id", "id", "provider_id", "value", "keyword"):
                    if k in value and isinstance(value[k], (str, int)):
                        value = str(value[k])
                        break
            elif isinstance(value, (int, float)):
                value = str(value)
        if isinstance(value, str) and name.casefold() in {"shop_id", "shopid"}:
            if ":" in value:
                value = value.split(":")[-1]
        return value
    if schema_type == "integer" and not isinstance(value, int):
        if isinstance(value, str):
            if value.isdigit() or (value.startswith("-") and value[1:].isdigit()):
                return int(value)
            default = branch.get("default")
            if isinstance(default, int):
                return default
        elif isinstance(value, float):
            return int(value)
    if schema_type == "number" and not isinstance(value, (int, float)):
        if isinstance(value, str):
            try:
                return float(value)
            except ValueError:
                pass
    return value


def _apply_numeric_bounds(value: Any, property_schema: Any) -> Any:
    branch = _effective_branch_schema(property_schema)
    if not branch:
        return value
    schema_type = branch.get("type")
    if schema_type not in {"integer", "number"} or not isinstance(value, (int, float)):
        return value
    effective: int | float = value
    minimum = branch.get("minimum")
    maximum = branch.get("maximum")
    if isinstance(minimum, (int, float)):
        effective = max(effective, minimum)
    if isinstance(maximum, (int, float)):
        effective = min(effective, maximum)
    if schema_type == "integer":
        return int(effective)
    return effective


def _snake(value: str) -> str:
    output: list[str] = []
    for char in value:
        if char.isupper():
            output.extend(("_", char.lower()))
        else:
            output.append(char)
    return "".join(output).lstrip("_")


def _failure(
    source: str,
    operation: str,
    code: str,
    *,
    message: str | None = None,
    retryable: bool = False,
) -> SourceCall:
    return SourceCall(
        source=source,
        operation=operation,
        success=False,
        error_code=code,
        error_message=message,
        retryable=retryable,
        metadata={"failed_at": datetime.now(UTC).isoformat()},
    )


translate_mcp_arguments = _translate_arguments

__all__ = [
    "ManagedMcpToolSession",
    "UnavailableMcpToolSession",
    "translate_mcp_arguments",
    "unwrap_single_request_input_schema",
]
