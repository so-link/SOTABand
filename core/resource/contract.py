"""V2 resource ports. These checks are independent of the graph and executor."""

from __future__ import annotations

import math
import re
from typing import Annotated, ClassVar, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationInfo,
    field_validator,
    model_validator,
)


class SpecLoader(yaml.SafeLoader):
    """YAML with JSON booleans. Never mutate PyYAML's shared resolver table."""

    yaml_implicit_resolvers: ClassVar[dict] = {
        key: [(tag, pattern) for tag, pattern in rules if tag != "tag:yaml.org,2002:bool"]
        for key, rules in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key, value in node.value:
            if isinstance(key, yaml.ScalarNode):
                if key.value in seen:
                    raise ValueError(
                        f"duplicate key {key.value!r} at line {key.start_mark.line + 1}"
                    )
                seen.add(key.value)
                # In a field declaration, type: null names a JSON type.
                if (
                    key.value == "type"
                    and value.tag == "tag:yaml.org,2002:null"
                    and value.value == "null"
                ):
                    value.tag = "tag:yaml.org,2002:str"
        return super().construct_mapping(node, deep)


SpecLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool", re.compile(r"^(?:true|false)$", re.IGNORECASE), list("tTfF")
)

PortName = Annotated[str, Field(pattern=r"^[\w-]+$")]
FieldName = Annotated[str, Field(min_length=1, pattern=r"\S")]
ResourceKind = Literal["agent", "tool"]


class _Spec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class FieldSpec(_Spec):
    type: Literal["string", "integer", "number", "boolean", "object", "array", "null"]
    required: bool = True
    nullable: bool = False
    semantic: Literal["file_path", "image_path", "audio_path", "video_path"] | None = None
    description: str = ""
    default: JsonValue = None
    fields: dict[FieldName, FieldSpec] | None = None
    items: FieldSpec | None = None

    @model_validator(mode="after")
    def check_shape(self):
        if self.semantic is not None and self.type != "string":
            raise ValueError("semantic requires string")
        if self.fields is not None and self.type != "object":
            raise ValueError("fields requires object")
        if self.items is not None and self.type != "array":
            raise ValueError("items requires array")
        if "default" in self.model_fields_set:
            _check_value(self, self.default, "default")
        return self


class ExitPortSpec(_Spec):
    fields: dict[FieldName, FieldSpec] = Field(default_factory=dict)


class EntryPortSpec(ExitPortSpec):
    exit_mode: Literal["any", "single"] = "any"
    outcomes: list[list[PortName]] | None = None

    def check_selection(self, ports: set[str]) -> None:
        if not ports or (self.exit_mode == "single" and len(ports) != 1):
            raise ValueError(f"invalid exit selection for exit_mode={self.exit_mode}")
        if self.outcomes is not None and not any(set(o) == ports for o in self.outcomes):
            raise ValueError(f"exit selection {sorted(ports)} not in outcomes")


class ResourceContract(_Spec):
    version: Literal[2] = 2
    entries: dict[PortName, EntryPortSpec] = Field(min_length=1)
    exits: dict[PortName, ExitPortSpec] = Field(min_length=1)
    required_tools: list[Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,99}$")]] = Field(
        default_factory=list
    )
    protocol_mode: Literal["simple", "ports"] = "simple"

    @field_validator("version", mode="before")
    @classmethod
    def check_version(cls, value):
        if type(value) is not int:
            raise ValueError("contract version must be integer 2")
        return value

    @model_validator(mode="after")
    def check_contract(self, info: ValidationInfo):
        kind = (info.context or {}).get("resource_kind")
        if kind == "agent" and "protocol_mode" in self.model_fields_set:
            raise ValueError("protocol_mode is tool-only")
        if kind == "tool" and "required_tools" in self.model_fields_set:
            raise ValueError("required_tools is agent-only")
        if len(set(self.required_tools)) != len(self.required_tools):
            raise ValueError("duplicate required_tools")
        if kind == "tool" or "protocol_mode" in self.model_fields_set:
            if self.protocol_mode == "simple" and (len(self.entries) != 1 or len(self.exits) != 1):
                raise ValueError("multi-port tool requires protocol_mode: ports")
            if self.protocol_mode == "ports" and any(
                "entry_port" in e.fields for e in self.entries.values()
            ):
                raise ValueError("entry_port is reserved by the ports protocol")
        for name, entry in self.entries.items():
            if entry.outcomes is None:
                continue
            if not entry.outcomes:
                raise ValueError(f"entries.{name}.outcomes cannot be empty")
            seen = set()
            for group in entry.outcomes:
                ports = frozenset(group)
                if not ports or len(ports) != len(group) or ports in seen:
                    raise ValueError(f"entries.{name}.outcomes: empty or duplicate exits")
                if missing := ports - self.exits.keys():
                    raise ValueError(f"entries.{name}.outcomes: unknown exits {sorted(missing)}")
                if entry.exit_mode == "single" and len(group) != 1:
                    raise ValueError(f"entries.{name}.outcomes contradicts exit_mode=single")
                seen.add(ports)
        return self

    @classmethod
    def parse(cls, value, resource_kind: ResourceKind, *, role: str | None = None):
        if resource_kind == "agent" and role == "interactive":
            raise ValueError("interactive Agent 不能声明 V2 contract")
        return cls.model_validate(value, context={"resource_kind": resource_kind})

    def tool_params(self, entry_port: str | None, params: dict) -> dict:
        if entry_port is None and len(self.entries) == 1:
            entry_port = next(iter(self.entries))
        if entry_port not in self.entries:
            raise ValueError(f"entry_port must be one of {list(self.entries)}")
        if "entry_port" in params:
            raise ValueError("entry_port is reserved")
        validate_payload(self.entries[entry_port], params, path=f"entries.{entry_port}")
        return {**params, "entry_port": entry_port}

    def validate_outputs(self, entry_port: str, outputs: dict) -> None:
        if entry_port not in self.entries:
            raise ValueError(f"unknown entry_port {entry_port}")
        if not isinstance(outputs, dict):
            raise ValueError("port_outputs must be an object")  # noqa: TRY004
        for port, payload in outputs.items():
            if port not in self.exits:
                raise ValueError(f"unknown exit {port}")
            validate_payload(self.exits[port], payload, path=f"exits.{port}")
        self.entries[entry_port].check_selection(set(outputs))


def is_field_compatible(source: FieldSpec, target: FieldSpec) -> tuple[bool, str]:
    """Can every value guaranteed by source satisfy target without coercion?"""
    if target.required and not source.required:
        return False, "optional source cannot supply a required field"
    if (source.nullable or source.type == "null") and not (
        target.nullable or target.type == "null"
    ):
        return False, "target does not accept null"
    if source.type == "null":
        return True, ""
    if source.type != target.type and (source.type, target.type) != ("integer", "number"):
        return False, f"{source.type} cannot supply {target.type}"
    if (
        target.semantic
        and source.semantic != target.semantic
        and (target.semantic != "file_path" or not source.semantic)
    ):
        return False, f"{source.semantic or 'string'} cannot supply {target.semantic}"
    for key, field in (target.fields or {}).items():
        candidate = (source.fields or {}).get(key)
        if candidate is None:
            if field.required:
                return False, f"{key}: missing source field"
            continue
        ok, reason = is_field_compatible(candidate, field)
        if not ok:
            return False, f"{key}: {reason}"
    if target.items:
        if not source.items:
            return False, "missing array item specification"
        ok, reason = is_field_compatible(source.items, target.items)
        if not ok:
            return False, f"items: {reason}"
    return True, ""


def _check_value(spec: FieldSpec | None, value, path: str) -> None:
    if value is None and (spec is None or spec.nullable or spec.type == "null"):
        return
    kind = {
        str: "string",
        int: "integer",
        float: "number",
        bool: "boolean",
        list: "array",
        dict: "object",
    }.get(type(value))
    if kind is None or (kind == "number" and not math.isfinite(value)):
        raise ValueError(f"{path}: expected {spec.type if spec else 'finite JSON'}, got {value!r}")
    if spec and kind != spec.type and (kind, spec.type) != ("integer", "number"):
        raise ValueError(f"{path}: expected {spec.type}, got {kind}")
    if kind == "array":
        for i, item in enumerate(value):
            _check_value(spec.items if spec else None, item, f"{path}[{i}]")
    if kind == "object":
        _check_fields((spec.fields if spec else None) or {}, value, path)


def _check_fields(fields, payload, path):
    if not isinstance(payload, dict):
        raise ValueError(f"{path}: expected object")  # noqa: TRY004
    for key, spec in fields.items():
        if spec.required and key not in payload:
            raise ValueError(f"{path}.{key}: missing required field")
    for key, value in payload.items():
        if not isinstance(key, str):
            raise ValueError(f"{path}: expected string key")  # noqa: TRY004
        _check_value(fields.get(key), value, f"{path}.{key}")


def validate_payload(port_spec: EntryPortSpec | ExitPortSpec, payload: dict, *, path="$") -> None:
    """Check required fields and real JSON types, without filling or mutating the payload."""
    _check_fields(port_spec.fields, payload, path)
