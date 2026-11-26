#!/usr/bin/env python3
"""Pattern 1: apps -> Azure API Management -> Unity Gateway. Set up and validate.

Everything environment-specific lives in ``config/pattern1.json`` (copy
``config/pattern1.example.json``). Azure calls use the ``az`` CLI, Databricks calls the
``databricks`` CLI. Only the Python standard library is used. Secrets are printed as
``export`` statements for ``eval`` and never written to disk.

Order:
  validate                      offline checks + Bicep compile
  sp [--new-secret]             find or create the Databricks service principal for APIM
  deploy-apim [--what-if]       add the Unity Gateway API, products and keys to APIM
  setup-databricks [--dry-run]  model services, fault-injection provider, grants
  key --consumer <app>          export that app's APIM key
  test                          end-to-end checks through APIM
  burst --model <m> --n 20      parallel requests: which layer answers 429
  usage                         Unity Gateway usage by app (request tags)
  static-egress [--what-if]     optional: one static outbound IP for APIM (v2 + VNet + NAT)
  allow-egress-ip [--remove]    add/remove that IP in a workspace IP access list
  cleanup --yes                 remove what this example created
"""

from __future__ import annotations

import argparse
import base64
import configparser
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE / "config" / "pattern1.json"
TEMPLATE = HERE / "infra" / "main.bicep"
APIM_API_VERSION = "2024-05-01"
FAULT = "$fault_injection"
NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
RATE_LIMIT_KEYS = {"USER": True, "USER_GROUP": True, "SERVICE_PRINCIPAL": True, "SERVICE": False, "USER_DEFAULT": False}


class ConfigError(Exception):
    pass


class CliError(Exception):
    pass


# --------------------------------------------------------------------------- config


def _placeholder(value: object) -> bool:
    return isinstance(value, str) and (value.strip().startswith("<") or not value.strip())


def _public(value: object) -> object:
    if isinstance(value, dict):
        return {k: _public(v) for k, v in value.items() if not k.startswith("_")}
    if isinstance(value, list):
        return [_public(v) for v in value]
    return value


class Config:
    def __init__(self, path: Path) -> None:
        if not path.exists():
            raise ConfigError(f"{path} not found. Copy config/pattern1.example.json to {path.name}.")
        try:
            data = _public(json.loads(path.read_text()))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"{path}: invalid JSON: {exc}") from exc
        assert isinstance(data, dict)
        self.path = path
        self.d: dict = data
        errors = self._validate()
        if errors:
            raise ConfigError("\n".join(f"{path.name}: {e}" for e in errors))

    def _validate(self) -> list[str]:
        d, e = self.d, []
        az, dbx, sp, apim = (d.get(k) or {} for k in ("azure", "databricks", "service_principal", "apim"))
        for key in ("resource_group", "apim_name"):
            if _placeholder(az.get(key)):
                e.append(f"azure.{key} is missing or a placeholder")
        for key in ("host", "profile", "catalog", "schema"):
            if _placeholder(dbx.get(key)):
                e.append(f"databricks.{key} is missing or a placeholder")
        if not str(dbx.get("host", "")).startswith("https://"):
            e.append("databricks.host must start with https://")
        if _placeholder(sp.get("display_name")):
            e.append("service_principal.display_name is required")
        if apim.get("auth_mode", "key") not in ("key", "entra-passthrough"):
            e.append("apim.auth_mode must be key or entra-passthrough")
        if apim.get("auth_mode") == "entra-passthrough":
            entra = apim.get("entra") or {}
            if _placeholder(entra.get("tenant_id")):
                e.append("apim.entra.tenant_id is required for entra-passthrough")
            for i, c in enumerate(apim.get("consumers") or []):
                if not c.get("entra_client_ids"):
                    e.append(f"apim.consumers[{i}].entra_client_ids: list the client app IDs mapped to this app")
        consumers = apim.get("consumers") or []
        if not consumers:
            e.append("apim.consumers needs at least one app")
        for i, c in enumerate(consumers):
            if not re.match(r"^[a-z0-9-]+$", str(c.get("name", ""))):
                e.append(f"apim.consumers[{i}].name: lowercase letters, digits and hyphens")
            tpm = c.get("tokens_per_minute", 0)
            if isinstance(tpm, bool) or not isinstance(tpm, int) or tpm < 0:
                e.append(f"apim.consumers[{i}].tokens_per_minute must be a non-negative integer")
        for i, ms in enumerate(d.get("model_services") or []):
            where = f"model_services[{i}]"
            if not NAME_RE.match(str(ms.get("name", ""))):
                e.append(f"{where}.name is missing or invalid")
            if not ms.get("destinations"):
                e.append(f"{where}.destinations needs at least one entry")
            for group in ("destinations", "fallback"):
                for j, dest in enumerate(ms.get(group) or []):
                    w = f"{where}.{group}[{j}]"
                    if "system_ai" in dest:
                        if _placeholder(dest["system_ai"]):
                            e.append(f"{w}.system_ai is a placeholder")
                    elif _placeholder(dest.get("provider_service")) or _placeholder(dest.get("model")):
                        e.append(f"{w}: set system_ai, or provider_service and model")
                    if dest.get("provider_service") == FAULT and not apim.get("fault_injection"):
                        e.append(f"{w} uses {FAULT} but apim.fault_injection is false")
        return e

    @property
    def az(self) -> dict:
        return self.d["azure"]

    @property
    def dbx(self) -> dict:
        return self.d["databricks"]

    @property
    def sp(self) -> dict:
        return self.d["service_principal"]

    @property
    def apim(self) -> dict:
        return self.d["apim"]

    @property
    def host(self) -> str:
        return self.dbx["host"].rstrip("/")

    @property
    def schema_full(self) -> str:
        return f"{self.dbx['catalog']}.{self.dbx['schema']}"

    @property
    def consumers(self) -> list[dict]:
        return self.apim["consumers"]

    @property
    def outputs_path(self) -> Path:
        return self.path.with_name(f"{self.path.stem}.outputs.json")

    def save_outputs(self, new: dict) -> dict:
        merged = {**(json.loads(self.outputs_path.read_text()) if self.outputs_path.exists() else {}), **new}
        self.outputs_path.write_text(json.dumps(merged, indent=2) + "\n")
        return merged

    def outputs(self) -> dict:
        if not self.outputs_path.exists():
            raise ConfigError("config/<config>.outputs.json not found. Run './pattern1.py deploy-apim' first.")
        return json.loads(self.outputs_path.read_text())

    @property
    def auth_mode(self) -> str:
        return self.apim.get("auth_mode", "key")

    @property
    def prefix(self) -> str:
        return self.apim.get("resource_prefix", "ug")

    @property
    def fault_provider_name(self) -> str:
        return f"{self.schema_full}.ug-p1-fault-injection"


# --------------------------------------------------------------------------- CLIs


def _run(cmd: list[str], *, check: bool = True) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", check=False)  # noqa: TID251
    except FileNotFoundError as exc:
        raise CliError(f"{cmd[0]} is not installed or not on PATH") from exc
    if check and proc.returncode != 0:
        raise CliError((proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}")
    return proc.returncode, proc.stdout, proc.stderr


class Az:
    def __init__(self, cfg: Config) -> None:
        self.exe = shutil.which("az") or "az"
        sub = cfg.az.get("subscription_id")
        self.sub = None if _placeholder(sub) else sub

    def run(self, *args: str, check: bool = True, sub: bool = True) -> str:
        cmd = [self.exe, *args, "--only-show-errors"]
        if sub and self.sub:
            cmd += ["--subscription", self.sub]
        return _run(cmd, check=check)[1]

    def json(self, *args: str, sub: bool = True) -> object:
        out = self.run(*args, "-o", "json", sub=sub)
        return json.loads(out) if out.strip() else {}

    def subscription_id(self) -> str:
        return self.sub or self.run("account", "show", "--query", "id", "-o", "tsv", sub=False).strip()


class Dbx:
    def __init__(self, cfg: Config) -> None:
        self.exe = shutil.which("databricks") or "databricks"
        self.profile = cfg.dbx["profile"]
        parser = configparser.RawConfigParser()
        parser.read(os.environ.get("DATABRICKS_CONFIG_FILE") or Path.home() / ".databrickscfg")
        if not parser.has_section(self.profile):
            raise ConfigError(
                f"Databricks CLI profile {self.profile!r} not found. Run: databricks auth login --host {cfg.host} --profile {self.profile}"
            )
        host = parser.get(self.profile, "host", fallback="").rstrip("/").lower()
        if host and host != cfg.host.lower():
            raise ConfigError(f"Profile {self.profile!r} points at {host}, config says {cfg.host}.")

    def run(self, *args: str, body: dict | None = None, check: bool = True) -> tuple[int, str, str]:
        cmd = [self.exe, *args, "--profile", self.profile, "-o", "json"]
        tmp = None
        try:
            if body is not None:
                fd, tmp = tempfile.mkstemp(suffix=".json")
                os.chmod(tmp, 0o600)
                with os.fdopen(fd, "w") as fh:
                    json.dump(body, fh)
                cmd += ["--json", f"@{tmp}"]
            return _run(cmd, check=check)
        finally:
            if tmp:
                os.unlink(tmp)

    def json(self, *args: str, body: dict | None = None) -> object:
        out = self.run(*args, body=body)[1]
        return json.loads(out) if out.strip() else {}

    def get(self, *args: str) -> dict | None:
        rc, out, err = self.run(*args, check=False)
        if rc == 0:
            return json.loads(out)
        if any(t in (err + out).lower() for t in ("does not exist", "not found", "not_found", "404")):
            return None
        raise CliError((err or out).strip())

    def token(self) -> str:
        out = self.run("auth", "token")[1]
        return json.loads(out)["access_token"]


# --------------------------------------------------------------------------- service principal


def find_sp(dbx: Dbx, cfg: Config) -> dict | None:
    app_id = cfg.sp.get("application_id")
    name = cfg.sp["display_name"]
    filt = f'applicationId eq "{app_id}"' if not _placeholder(app_id) else f'displayName eq "{name}"'
    found = dbx.json("service-principals", "list", "--filter", filt)
    found = found if isinstance(found, list) else []
    return found[0] if found else None


def cmd_sp(args: argparse.Namespace) -> int:
    cfg = Config(Path(args.config))
    dbx = Dbx(cfg)
    sp = find_sp(dbx, cfg)
    if sp is None:
        print(f"Creating service principal {cfg.sp['display_name']!r}", file=sys.stderr)
        sp = dbx.json("service-principals", "create", body={"displayName": cfg.sp["display_name"], "active": True})
    print(f"# service principal {sp['displayName']}: application_id={sp['applicationId']} id={sp['id']}", file=sys.stderr)
    print(f"export UG_SP_CLIENT_ID='{sp['applicationId']}'")
    if args.new_secret:
        lifetime = int(cfg.sp.get("secret_lifetime_days", 90)) * 86400
        secret = dbx.json("service-principal-secrets-proxy", "create", sp["id"], "--lifetime", f"{lifetime}s")
        assert isinstance(secret, dict)
        print(f"export {cfg.sp.get('client_secret_env', 'UG_SP_CLIENT_SECRET')}='{secret['secret']}'")
        print(f"# new OAuth secret {secret.get('id')} expires {secret.get('expire_time')}", file=sys.stderr)
    print("# set service_principal.application_id in config/pattern1.json to this application_id", file=sys.stderr)
    return 0


# --------------------------------------------------------------------------- Entra test app


def cmd_entra_daemon(args: argparse.Namespace) -> int:
    """Create an Entra app registration for an app-to-app caller and add it to the workspace."""
    cfg = Config(Path(args.config))
    entra = cfg.apim.get("entra") or {}
    name = entra.get("daemon_display_name") or f"{cfg.prefix}-p1-test-daemon"
    az, dbx = Az(cfg), Dbx(cfg)
    apps = az.json("ad", "app", "list", "--display-name", name, sub=False)
    app = apps[0] if isinstance(apps, list) and apps else None
    if app is None:
        print(f"# creating Entra app registration {name}", file=sys.stderr)
        app = az.json("ad", "app", "create", "--display-name", name, "--sign-in-audience", "AzureADMyOrg", sub=False)
    assert isinstance(app, dict)
    app_id = app["appId"]
    if az.run("ad", "sp", "show", "--id", app_id, "--query", "id", "-o", "tsv", check=False, sub=False).strip() == "":
        az.run("ad", "sp", "create", "--id", app_id, sub=False)
    found = dbx.json("service-principals", "list", "--filter", f'applicationId eq "{app_id}"')
    if isinstance(found, list) and found:
        sp = found[0]
    else:
        print(f"# adding {name} ({app_id}) to the workspace as a service principal", file=sys.stderr)
        sp = dbx.json("service-principals", "create", body={"applicationId": app_id, "displayName": name, "active": True})
    assert isinstance(sp, dict)
    # Calling Unity Gateway needs a workspace entitlement; workspace-consume is the least privileged one.
    entitlement = entra.get("daemon_entitlement", "workspace-consume")
    if entitlement not in {e.get("value") for e in sp.get("entitlements") or []}:
        print(f"# granting entitlement {entitlement} to {name}", file=sys.stderr)
        dbx.json(
            "service-principals",
            "patch",
            sp["id"],
            body={
                "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
                "Operations": [{"op": "add", "path": "entitlements", "value": [{"value": entitlement}]}],
            },
        )
    cfg.save_outputs({"entraDaemonAppId": app_id})
    print(f"export UG_DAEMON_CLIENT_ID='{app_id}'")
    if args.new_secret:
        end = time.strftime("%Y-%m-%d", time.gmtime(time.time() + int(entra.get("daemon_secret_days", 7)) * 86400))
        cred = az.json(
            "ad",
            "app",
            "credential",
            "reset",
            "--id",
            app_id,
            "--append",
            "--display-name",
            "pattern1-test",
            "--end-date",
            end,
            sub=False,
        )
        assert isinstance(cred, dict)
        print(f"export UG_DAEMON_CLIENT_SECRET='{cred['password']}'")
        print(f"# new client secret, expires {end}", file=sys.stderr)
    print(f"# {name}: appId {app_id} (saved to the outputs file next to the config as entraDaemonAppId)", file=sys.stderr)
    return 0


# --------------------------------------------------------------------------- APIM


AZURE_DATABRICKS_RESOURCE = "2ff814a6-3304-4ab8-85cb-cd0e6f879c1d"
CLIENT_ALIASES = {"azure-cli": "04b07795-8ddb-461a-bbee-02f9e1bf7b46"}


def _xml(value: str) -> str:
    return value.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")


def resolve_client_id(cfg: Config, value: str) -> str:
    if value in CLIENT_ALIASES:
        return CLIENT_ALIASES[value]
    if value == "$entra_daemon":
        app_id = cfg.outputs().get("entraDaemonAppId") if cfg.outputs_path.exists() else None
        if not app_id:
            raise ConfigError("$entra_daemon is not created yet; run './pattern1.py entra-daemon --new-secret' first")
        return app_id
    return value


def caller_auth_policy(cfg: Config) -> str:
    """entra-passthrough: validate the caller's Entra token and map its client app to a consumer."""
    entra = cfg.apim.get("entra") or {}
    audiences = entra.get("audiences") or [AZURE_DATABRICKS_RESOURCE]
    mapping = [(c, [resolve_client_id(cfg, x) for x in c["entra_client_ids"]]) for c in cfg.consumers]
    all_ids = sorted({i for _, ids in mapping for i in ids})
    q = "&quot;"
    lines = [
        f'<validate-azure-ad-token tenant-id="{_xml(entra["tenant_id"])}" header-name="Authorization" '
        'failed-validation-httpcode="401" failed-validation-error-message="A valid Entra ID token for Azure Databricks from an onboarded client app is required." '
        'output-token-variable-name="callerJwt">',
        "    <client-application-ids>",
        *[f"        <application-id>{_xml(i)}</application-id>" for i in all_ids],
        "    </client-application-ids>",
        "    <audiences>",
        *[f"        <audience>{_xml(a)}</audience>" for a in audiences],
        "    </audiences>",
        "</validate-azure-ad-token>",
        f'<set-variable name="callerApp" value="@{{ var j = (Jwt)context.Variables[{q}callerJwt{q}]; '
        f'return j.Claims.GetValueOrDefault({q}azp{q}, j.Claims.GetValueOrDefault({q}appid{q}, {q}{q})); }}" />',
        f'<set-variable name="callerUser" value="@{{ var j = (Jwt)context.Variables[{q}callerJwt{q}]; '
        f'return j.Claims.GetValueOrDefault({q}upn{q}, j.Claims.GetValueOrDefault({q}unique_name{q}, j.Claims.GetValueOrDefault({q}email{q}, {q}{q}))); }}" />',
        "<choose>",
    ]
    for c, ids in mapping:
        arr = ", ".join(f"{q}{_xml(i)}{q}" for i in ids)
        tags = json.dumps({**{k: str(v) for k, v in (c.get("tags") or {}).items() if not _placeholder(v)}, "app": c["name"]})
        lines += [
            f'    <when condition="@(Array.IndexOf(new[] {{ {arr} }}, (string)context.Variables[{q}callerApp{q}]) &gt;= 0)">',
            f'        <set-variable name="consumerName" value="{_xml(c["name"])}" />',
            f'        <set-variable name="consumerTags" value="{_xml(tags)}" />',
        ]
        if c.get("tokens_per_minute", 0) > 0:
            lines.append(
                f'        <llm-token-limit counter-key="{_xml(cfg.prefix + "-" + c["name"])}" tokens-per-minute="{int(c["tokens_per_minute"])}" '
                'estimate-prompt-tokens="false" remaining-tokens-header-name="x-apim-remaining-tokens" />'
            )
        lines.append("    </when>")
    lines += [
        "    <otherwise>",
        '        <return-response><set-status code="403" reason="Forbidden" /><set-header name="Content-Type" exists-action="override"><value>application/json</value></set-header>'
        '<set-body>{"error":{"code":"client_app_not_onboarded","message":"This client application is not onboarded to the Unity Gateway API."}}</set-body></return-response>',
        "    </otherwise>",
        "</choose>",
    ]
    return "\n        ".join(lines)


def apim_parameters(cfg: Config, client_id: str, secret: str) -> dict:
    values = {
        "apimName": cfg.az["apim_name"],
        "loggerName": "" if _placeholder(cfg.az.get("logger_name")) else cfg.az["logger_name"],
        "databricksHost": cfg.host,
        "spClientId": client_id,
        "spClientSecret": secret,
        "apiPath": cfg.apim.get("api_path", "unity-gateway"),
        "consumers": [
            {
                "name": c["name"],
                "displayName": c.get("display_name") or c["name"],
                "tokensPerMinute": c.get("tokens_per_minute", 0),
                "tags": {k: str(v) for k, v in (c.get("tags") or {}).items() if not _placeholder(v)},
            }
            for c in cfg.consumers
        ],
        "backendTimeoutSeconds": cfg.apim.get("backend_timeout_seconds", 300),
        "enableFaultInjection": bool(cfg.apim.get("fault_injection", False)),
        "authMode": cfg.auth_mode,
        "resourcePrefix": cfg.prefix,
        "callerAuthPolicy": caller_auth_policy(cfg) if cfg.auth_mode == "entra-passthrough" else "",
    }
    return {k: {"value": v} for k, v in values.items()}


def cmd_deploy_apim(args: argparse.Namespace) -> int:
    cfg = Config(Path(args.config))
    az = Az(cfg)
    client_id = os.environ.get("UG_SP_CLIENT_ID") or cfg.sp.get("application_id") or ""
    secret_env = cfg.sp.get("client_secret_env", "UG_SP_CLIENT_SECRET")
    secret = os.environ.get(secret_env, "")
    if cfg.auth_mode == "entra-passthrough":
        client_id, secret = "", ""
    elif _placeholder(client_id) or not secret:
        raise ConfigError(
            f'Need the service principal: eval "$(./pattern1.py sp --new-secret)" (sets UG_SP_CLIENT_ID and ${secret_env}).'
        )
    fd, params = tempfile.mkstemp(suffix=".json")
    os.chmod(params, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(
            {
                "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#",
                "contentVersion": "1.0.0.0",
                "parameters": apim_parameters(cfg, client_id, secret),
            },
            fh,
        )
    verb = "what-if" if args.what_if else "create"
    print(f"az deployment group {verb}: Unity Gateway API on APIM {cfg.az['apim_name']} ({cfg.az['resource_group']})")
    started = time.monotonic()
    try:
        out = az.run(
            "deployment",
            "group",
            verb,
            "-g",
            cfg.az["resource_group"],
            "-n",
            f"{cfg.prefix}-pattern1-{cfg.az['apim_name']}",
            "--template-file",
            str(TEMPLATE),
            "--parameters",
            f"@{params}",
            *(() if args.what_if else ("-o", "json")),
        )
    finally:
        os.unlink(params)
    if args.what_if:
        print(out)
        return 0
    result = json.loads(out)
    outputs = {k: v["value"] for k, v in result["properties"].get("outputs", {}).items()}
    outputs = cfg.save_outputs(outputs)
    print(f"{result['properties']['provisioningState']} in {time.monotonic() - started:.0f}s")
    print(json.dumps(outputs, indent=2))
    return 0


def apim_key(az: Az, cfg: Config, consumer: str) -> str:
    url = (
        f"https://management.azure.com/subscriptions/{az.subscription_id()}/resourceGroups/{cfg.az['resource_group']}"
        f"/providers/Microsoft.ApiManagement/service/{cfg.az['apim_name']}/subscriptions/{cfg.prefix}-{consumer}/listSecrets"
        f"?api-version={APIM_API_VERSION}"
    )
    key = az.run("rest", "--method", "post", "--url", url, "--query", "primaryKey", "-o", "tsv", sub=False).strip()
    if not key:
        raise CliError(f"no key for APIM subscription {cfg.prefix}-{consumer}")
    return key


def cmd_key(args: argparse.Namespace) -> int:
    cfg = Config(Path(args.config))
    consumer = args.consumer or cfg.consumers[0]["name"]
    var = args.env or "APIM_KEY_" + consumer.upper().replace("-", "_")
    print(f"export {var}='{apim_key(Az(cfg), cfg, consumer)}'")
    print(f"# APIM key of app {consumer} exported as ${var}", file=sys.stderr)
    return 0


# --------------------------------------------------------------------------- Databricks setup


def provider_ref(cfg: Config, name: str) -> str:
    if name == FAULT:
        name = cfg.fault_provider_name
    full = name if name.count(".") == 2 else f"{cfg.schema_full}.{name}"
    return f"model-provider-services/{full}"


def destination(cfg: Config, d: dict) -> dict:
    out: dict = {"name": d["name"]}
    if "system_ai" in d:
        model = d["system_ai"].removeprefix("system.ai.")
        out["destination_type"] = "DESTINATION_TYPE_PAY_PER_TOKEN_FOUNDATION_MODEL"
        out["pay_per_token_config"] = {"model": f"models/system.ai.{model}"}
    else:
        out["destination_type"] = "DESTINATION_TYPE_EXTERNAL_FOUNDATION_MODEL"
        out["external_model_config"] = {
            "model_provider_service": provider_ref(cfg, d["provider_service"]),
            "target": {
                "model": d["model"],
                "native_api_types": list(d.get("native_api_types") or ["openai/v1/chat/completions"]),
            },
        }
    if "traffic_percentage" in d:
        out["traffic_percentage"] = int(d["traffic_percentage"])
    return out


def rate_limits(raw: list[dict], sp_app_id: str) -> list[dict]:
    out = []
    for r in raw:
        key = r["key"].upper().removeprefix("RATE_LIMIT_KEY_")
        if key not in RATE_LIMIT_KEYS:
            raise ConfigError(f"rate limit key {r['key']!r} not supported")
        limit: dict = {
            "key": f"RATE_LIMIT_KEY_{key}",
            "renewal_period": f"RATE_LIMIT_RENEWAL_PERIOD_{r['renewal_period'].upper().removeprefix('RATE_LIMIT_RENEWAL_PERIOD_')}",
        }
        if RATE_LIMIT_KEYS[key]:
            principal = r.get("principal") or ""
            limit["principal"] = sp_app_id if principal in ("", "$service_principal") else principal
        for f in ("requests", "tokens"):
            if f in r:
                limit[f] = int(r[f])
        out.append(limit)
    return out


def model_service_body(cfg: Config, ms: dict, sp_app_id: str) -> dict:
    routing: dict = {"destinations": [destination(cfg, d) for d in ms["destinations"]]}
    if ms.get("fallback"):
        routing["fallback"] = {"destinations": [destination(cfg, d) for d in ms["fallback"]]}
    config: dict = {"routing": routing}
    if "rate_limits" in ms:
        config["rate_limits"] = rate_limits(ms["rate_limits"], sp_app_id)
    it = ms.get("inference_table") or {}
    if it.get("enabled"):
        config["inference_table"] = {
            "parent": f"schemas/{cfg.schema_full}",
            "table_name_prefix": it.get("table_name_prefix") or ms["name"].replace("-", "_"),
        }
    return {"comment": ms.get("comment", ""), "config": config}


def cmd_setup_databricks(args: argparse.Namespace) -> int:
    cfg = Config(Path(args.config))
    dbx = Dbx(cfg)
    sp_app = ""
    if cfg.auth_mode == "key":
        sp = find_sp(dbx, cfg)
        if sp is None:
            raise ConfigError("Service principal not found. Run './pattern1.py sp --new-secret' first.")
        sp_app = sp["applicationId"]
    dry = args.dry_run
    me = dbx.json("current-user", "me")
    assert isinstance(me, dict)

    def principal(value: str) -> str:
        if value == "$service_principal":
            if not sp_app:
                raise ConfigError("$service_principal is only available with auth_mode key")
            return sp_app
        if value == "$me":
            return me["userName"]
        return resolve_client_id(cfg, value)

    default_grantees = ["$service_principal"] if cfg.auth_mode == "key" else ["$me"]

    for ps in cfg.d.get("provider_services", []):
        full = f"{cfg.schema_full}.{ps['name']}"
        if dbx.get("ai-gateway", "get-model-provider-service", f"model-provider-services/{full}") is not None:
            print(f"provider service {full} exists")
            continue
        key = os.environ.get(ps.get("api_key_env", ""), "")
        if not key:
            raise ConfigError(f"provider service {ps['name']}: export {ps.get('api_key_env')} first")
        body = {
            "comment": ps.get("comment", ""),
            "config": {
                "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_MICROSOFT_FOUNDRY",
                "microsoft_foundry": {"direct": {"base_url": ps["base_url"], "api_key": {"plaintext": key}}},
                "allow_all_targets": False,
                "targets": ps["targets"],
            },
        }
        print(f"create provider service {full} -> {ps['base_url']}")
        if not dry:
            dbx.json("ai-gateway", "create-model-provider-service", f"schemas/{cfg.schema_full}", ps["name"], body=body)

    uses_fault = any(
        d.get("provider_service") == FAULT
        for ms in cfg.d.get("model_services", [])
        for d in [*ms["destinations"], *(ms.get("fallback") or [])]
    )
    if uses_fault:
        name = f"model-provider-services/{cfg.fault_provider_name}"
        if dbx.get("ai-gateway", "get-model-provider-service", name) is None:
            base = cfg.outputs().get("faultInjectionBaseUrl")
            if not base:
                raise ConfigError("APIM fault injection is not deployed (apim.fault_injection true, then deploy-apim).")
            body = {
                "comment": "Test only: APIM endpoint that always answers 503, to exercise fallbacks",
                "config": {
                    "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_CUSTOM",
                    "custom": {"direct": {"base_url": base + "/chat/completions", "api_key": {"plaintext": "not-a-secret"}}},
                    "allow_all_targets": False,
                    "targets": [{"model": "fault", "native_api_types": ["openai/v1/chat/completions"]}],
                },
            }
            print(f"create fault-injection provider {cfg.fault_provider_name} -> {base}")
            if not dry:
                dbx.json(
                    "ai-gateway",
                    "create-model-provider-service",
                    f"schemas/{cfg.schema_full}",
                    cfg.fault_provider_name.split(".")[-1],
                    body=body,
                )
        else:
            print(f"fault-injection provider {cfg.fault_provider_name} exists")

    for ms in cfg.d.get("model_services", []):
        full = f"{cfg.schema_full}.{ms['name']}"
        body = model_service_body(cfg, ms, sp_app or "$service_principal")
        existing = dbx.get("ai-gateway", "get-model-service", f"model-services/{full}")
        if existing is None:
            print(f"create model service {full}")
            if dry:
                print(json.dumps(body, indent=2))
            else:
                created = dbx.json("ai-gateway", "create-model-service", f"schemas/{cfg.schema_full}", ms["name"], body=body)
                print(f"  supported_api_types: {created.get('supported_api_types')}")
        else:
            masks = ["comment", "config.routing.destinations", "config.routing.fallback.destinations"]
            body["config"]["routing"].setdefault("fallback", {"destinations": []})
            if "rate_limits" in body["config"]:
                masks.append("config.rate_limits")
            print(f"update model service {full}: {','.join(masks)}")
            if not dry:
                extra = ["--etag", existing["etag"]] if existing.get("etag") else []
                updated = dbx.json(
                    "ai-gateway", "update-model-service", f"model-services/{full}", ",".join(masks), *extra, body=body
                )
                print(f"  supported_api_types: {updated.get('supported_api_types')}")

    grants: list[tuple[str, str, str, list[str]]] = []
    for ms in cfg.d.get("model_services", []):
        for who in ms.get("grant_to") or default_grantees:
            grants.append((principal(who), "model_service", f"{cfg.schema_full}.{ms['name']}", ["EXECUTE"]))
    for g in cfg.d.get("extra_grants", []):
        for who in g.get("grant_to") or default_grantees:
            grants.append((principal(who), g["securable_type"], g["full_name"], g.get("privileges") or ["EXECUTE"]))
    for who in sorted({g[0] for g in grants}):
        grants[:0] = [(who, "catalog", cfg.dbx["catalog"], ["USE_CATALOG"]), (who, "schema", cfg.schema_full, ["USE_SCHEMA"])]
    for who, kind, name, privs in grants:
        label = f"{who}: {','.join(privs)} on {kind} {name}"
        if dry:
            print(f"would grant {label}")
            continue
        rc, out, err = dbx.run("grants", "update", kind, name, body={"changes": [{"principal": who, "add": privs}]}, check=False)
        print(f"{'granted' if rc == 0 else 'FAILED '} {label}" + ("" if rc == 0 else f"\n  {(err or out).strip()[:300]}"))
    return 0


# --------------------------------------------------------------------------- calls through APIM


def http(url: str, headers: dict, body: dict | None, timeout: int = 300) -> tuple[int, str, dict]:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode() if body is not None else None,
        method="POST" if body is not None else "GET",
        headers={"Content-Type": "application/json", **headers},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode(errors="replace"), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode(errors="replace"), dict(exc.headers)
    except urllib.error.URLError as exc:
        return 0, str(exc.reason), {}


def sse(text: str) -> list[dict]:
    events = []
    for line in text.splitlines():
        if line.startswith("data:") and line[5:].strip() not in ("", "[DONE]"):
            try:
                events.append(json.loads(line[5:].strip()))
            except json.JSONDecodeError:
                pass
    return events


def short(text: str, n: int = 200) -> str:
    return " ".join(text.split())[:n]


class Results:
    def __init__(self) -> None:
        self.rows: list[tuple[str, bool, str]] = []

    def check(self, label: str, ok: bool, detail: str) -> None:
        self.rows.append((label, ok, detail))
        print(f"  {'PASS' if ok else 'FAIL'}  {label}: {detail}")


def chat_body(model: str, prompt: str = "Reply with the single word: pong", **extra: object) -> dict:
    return {"model": model, "messages": [{"role": "user", "content": prompt}], **extra}


def cmd_test(args: argparse.Namespace) -> int:
    cfg = Config(Path(args.config))
    if cfg.auth_mode == "entra-passthrough":
        return test_entra(cfg)
    az = Az(cfg)
    out = cfg.outputs()
    tests = cfg.d.get("tests") or {}
    consumer = tests.get("consumer") or cfg.consumers[0]["name"]
    key = apim_key(az, cfg, consumer)
    unified, openai, anthropic = out["unifiedBaseUrl"], out["openaiBaseUrl"], out["anthropicBaseUrl"]
    h = {"api-key": key}
    services = [f"{cfg.schema_full}.{ms['name']}" for ms in cfg.d.get("model_services", [])]
    primary = services[0] if services else tests.get("anthropic_model")
    r = Results()
    print(f"APIM {out['gatewayUrl']}  app={consumer}  ->  Unity Gateway {cfg.host}\n")

    print("APIM front door (owned by APIM)")
    status, _, _ = http(f"{unified}/chat/completions", {}, chat_body(primary))
    r.check("no APIM key is rejected by APIM", status == 401, f"HTTP {status}")
    status, _, _ = http(f"{unified}/chat/completions", {"api-key": "wrong"}, chat_body(primary))
    r.check("wrong APIM key is rejected by APIM", status == 401, f"HTTP {status}")

    print("\nUnity Gateway through APIM (APIM -> UG as the service principal)")
    for svc in services:
        ms = next(m for m in cfg.d["model_services"] if svc.endswith("." + m["name"]))
        started = time.monotonic()
        status, text, _ = http(f"{unified}/chat/completions", h, chat_body(svc))
        detail = f"HTTP {status} in {time.monotonic() - started:.1f}s"
        if status == 200:
            p = json.loads(text)
            detail += f", model={p.get('model')}, {short(p['choices'][0]['message']['content'] or '', 40)!r}, usage={(p.get('usage') or {}).get('total_tokens')}"
        else:
            detail += f" {short(text)}"
        r.check(f"{ms['name']} unified chat/completions", status == 200, detail)
    status, text, _ = http(f"{unified}/responses", h, {"model": primary, "input": "Reply with the single word: pong"})
    r.check(
        f"{primary.split('.')[-1]} unified responses",
        status == 200,
        f"HTTP {status}" + ("" if status == 200 else f" {short(text)}"),
    )

    status, text, _ = http(f"{unified}/chat/completions", h, chat_body(primary, "Count from 1 to 5.", stream=True))
    events = sse(text)
    usage = next((e["usage"] for e in reversed(events) if e.get("usage")), {})
    r.check(
        f"{primary.split('.')[-1]} streaming chat/completions (APIM unbuffered)",
        status == 200 and len(events) > 1 and bool(usage),
        f"HTTP {status}, {len(events)} chunks, usage={usage.get('total_tokens')}",
    )

    omodel = tests.get("openai_model")
    if omodel:
        status, text, _ = http(f"{openai}/responses", h, {"model": omodel, "input": "Reply with the single word: pong"})
        detail = f"HTTP {status}"
        if status == 200:
            detail += f", usage={(json.loads(text).get('usage') or {}).get('total_tokens')}"
        r.check(f"{omodel} native OpenAI Responses", status == 200, detail if status == 200 else f"{detail} {short(text)}")

    amodel = tests.get("anthropic_model")
    if amodel:
        ah = {**h, "anthropic-version": "2023-06-01"}
        body = {"model": amodel, "max_tokens": 64, "messages": [{"role": "user", "content": "Reply with the single word: pong"}]}
        status, text, _ = http(f"{anthropic}/v1/messages", ah, body)
        detail = f"HTTP {status}"
        if status == 200:
            p = json.loads(text)
            detail += f", {short(p['content'][0].get('text', ''), 30)!r}, usage={p.get('usage')}"
        r.check(f"{amodel} native Anthropic Messages", status == 200, detail if status == 200 else f"{detail} {short(text)}")
        status, text, _ = http(f"{anthropic}/v1/messages", ah, {**body, "stream": True})
        kinds = [e.get("type") for e in sse(text)]
        r.check(
            f"{amodel} native Anthropic Messages stream",
            status == 200 and "message_stop" in kinds,
            f"HTTP {status}, {len(kinds)} events, message_stop={'message_stop' in kinds}",
        )

    print("\nGovernance (owned by Unity Gateway)")
    denied = tests.get("denied_model")
    if denied and not _placeholder(denied):
        status, text, _ = http(f"{unified}/chat/completions", h, chat_body(denied))
        blocked_by_network = "ip acl" in text.lower() or "ip address" in text.lower()
        r.check(
            "model service without a grant for the service principal is rejected",
            status in (403, 404) and not blocked_by_network,
            f"HTTP {status} {short(text, 140)}",
        )

    fault = next(
        (
            f"{cfg.schema_full}.{m['name']}"
            for m in cfg.d.get("model_services", [])
            if any(d.get("provider_service") == FAULT for d in m["destinations"])
        ),
        None,
    )
    if fault:
        status, text, _ = http(f"{unified}/chat/completions", h, chat_body(fault))
        model = json.loads(text).get("model") if status == 200 else None
        r.check(
            "fallback: primary answers 503, fallback serves the request",
            status == 200,
            f"HTTP {status}, served by model={model}" + ("" if status == 200 else f" {short(text)}"),
        )

    quota = tests.get("quota_consumer")
    if quota:
        print(f"\nAPIM per-app token limit (app {quota})")
        qh = {"api-key": apim_key(az, cfg, quota)}
        res = []
        # Waves: APIM counts tokens from each completed response, so one parallel wave can slip under the limit.
        for _ in range(3):
            with ThreadPoolExecutor(8) as pool:
                res += list(pool.map(lambda _: http(f"{unified}/chat/completions", qh, chat_body(primary)), range(8)))
        codes: dict[int, int] = {}
        for s, _, _ in res:
            codes[s] = codes.get(s, 0) + 1
        apim429 = [t for s, t, _ in res if s == 429 and "token limit" in t.lower()]
        r.check(
            "APIM answers 429 itself once the app's token limit is used up",
            bool(apim429),
            f"status counts {codes}" + (f", e.g. {short(apim429[0], 90)}" if apim429 else ""),
        )

    failed = [x for x in r.rows if not x[1]]
    print(f"\n{len(r.rows) - len(failed)}/{len(r.rows)} checks passed")
    for label, _, detail in failed:
        print(f"  FAIL {label}: {detail}")
    print("\nAttribution: './pattern1.py usage' (inference tables now, system.ai_gateway.usage after ~30 min).")
    return 1 if failed else 0


def entra_token_user(az: Az, resource: str = AZURE_DATABRICKS_RESOURCE) -> str:
    return az.run("account", "get-access-token", "--resource", resource, "--query", "accessToken", "-o", "tsv", sub=False).strip()


def entra_token_app(tenant: str, client_id: str, secret: str) -> str:
    data = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": secret,
            "scope": f"{AZURE_DATABRICKS_RESOURCE}/.default",
        }
    ).encode()
    # A new client secret can take up to a minute to be accepted.
    for attempt in range(8):
        req = urllib.request.Request(f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token", data=data, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read())["access_token"]
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")
            if attempt == 7:
                raise CliError(f"Entra token for app {client_id} failed: HTTP {exc.code} {short(detail)}") from exc
            time.sleep(10)
    return ""


def jwt_claims(token: str) -> dict:
    part = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def test_entra(cfg: Config) -> int:
    """entra-passthrough: the caller's own Entra identity reaches Unity Gateway."""
    az = Az(cfg)
    out = cfg.outputs()
    tests = cfg.d.get("tests") or {}
    tenant = cfg.apim["entra"]["tenant_id"]
    unified, anthropic = out["unifiedBaseUrl"], out["anthropicBaseUrl"]
    r = Results()
    user = entra_token_user(az)
    uc = jwt_claims(user)
    who = uc.get("upn") or uc.get("unique_name") or uc.get("email")
    print(f"APIM {out['gatewayUrl']} (entra-passthrough)  ->  Unity Gateway {cfg.host}")
    print(f"user token: {who} via client app {uc.get('appid') or uc.get('azp')}")
    daemon_id, daemon_secret = os.environ.get("UG_DAEMON_CLIENT_ID", ""), os.environ.get("UG_DAEMON_CLIENT_SECRET", "")
    daemon = entra_token_app(tenant, daemon_id, daemon_secret) if daemon_id and daemon_secret else ""
    print(f"app token : {daemon_id or '(none: eval "$(./pattern1.py entra-daemon --new-secret)")'}\n")
    bearer = lambda t: {"Authorization": f"Bearer {t}"}  # noqa: E731
    primary = tests.get("primary_model")
    user_only = tests.get("user_only_model")
    limited = tests.get("user_limited_model")

    print("APIM front door (owned by APIM)")
    status, _, _ = http(f"{unified}/chat/completions", {}, chat_body(primary))
    r.check("no token is rejected by APIM", status == 401, f"HTTP {status}")
    status, _, _ = http(
        f"{unified}/chat/completions", bearer(entra_token_user(az, "https://management.azure.com/")), chat_body(primary)
    )
    r.check("Entra token for another audience is rejected by APIM", status == 401, f"HTTP {status}")

    print("\nUser identity passed through to Unity Gateway")
    status, text, _ = http(f"{unified}/chat/completions", bearer(user), chat_body(primary))
    r.check(
        f"user -> {primary.split('.')[-1]} unified chat",
        status == 200,
        f"HTTP {status}" + ("" if status == 200 else f" {short(text)}"),
    )
    status, text, _ = http(f"{unified}/chat/completions", bearer(user), chat_body(primary, "Count from 1 to 5.", stream=True))
    usage = next((e["usage"] for e in reversed(sse(text)) if e.get("usage")), {})
    r.check(
        "user streaming chat ends with usage", status == 200 and bool(usage), f"HTTP {status}, usage={usage.get('total_tokens')}"
    )
    amodel = tests.get("anthropic_model")
    if amodel:
        body = {"model": amodel, "max_tokens": 64, "messages": [{"role": "user", "content": "Reply with the single word: pong"}]}
        status, text, _ = http(f"{anthropic}/v1/messages", {**bearer(user), "anthropic-version": "2023-06-01"}, body)
        r.check(
            f"user -> {amodel} native Anthropic Messages",
            status == 200,
            f"HTTP {status}" + ("" if status == 200 else f" {short(text)}"),
        )
    if user_only:
        status, text, _ = http(f"{unified}/chat/completions", bearer(user), chat_body(user_only))
        r.check(
            f"user -> {user_only.split('.')[-1]} (granted to the user)",
            status == 200,
            f"HTTP {status}" + ("" if status == 200 else f" {short(text)}"),
        )

    if daemon:
        print("\nApp identity passed through to Unity Gateway")
        status, text, _ = http(f"{unified}/chat/completions", bearer(daemon), chat_body(primary))
        r.check(
            f"app -> {primary.split('.')[-1]} (granted to the app)",
            status == 200,
            f"HTTP {status}" + ("" if status == 200 else f" {short(text)}"),
        )
        if user_only:
            status, text, _ = http(f"{unified}/chat/completions", bearer(daemon), chat_body(user_only))
            r.check(
                f"app -> {user_only.split('.')[-1]} is denied by Unity Gateway (no grant for this app)",
                # No privilege at all: Unity Catalog hides the securable (404 NOT_FOUND) instead of 403.
                (status == 403 and "permission" in text.lower()) or (status == 404 and "does not exist" in text.lower()),
                f"HTTP {status} {short(text, 120)}",
            )

    if limited:
        print(f"\nPer-user rate limit in Unity Gateway ({limited.split('.')[-1]})")
        codes: dict[int, int] = {}
        sample = ""
        for _ in range(int(tests.get("user_limited_requests", 6))):
            status, text, _ = http(f"{unified}/chat/completions", bearer(user), chat_body(limited))
            codes[status] = codes.get(status, 0) + 1
            if status == 429 and not sample:
                sample = short(text, 140)
        r.check(
            "Unity Gateway applies the per-user limit to the real user",
            429 in codes and "rate limit" in sample.lower(),
            f"{codes} {sample}",
        )

    quota = tests.get("quota_consumer")
    if quota and daemon:
        print(f"\nAPIM per-app token limit (app {quota}, keyed by the client app ID)")
        res = []
        for _ in range(3):
            with ThreadPoolExecutor(8) as pool:
                res += list(pool.map(lambda _: http(f"{unified}/chat/completions", bearer(daemon), chat_body(primary)), range(8)))
        codes = {}
        for st, _, _ in res:
            codes[st] = codes.get(st, 0) + 1
        apim429 = [t for st, t, _ in res if st == 429 and "token limit" in t.lower()]
        r.check("APIM answers 429 itself once the app's token limit is used up", bool(apim429), f"status counts {codes}")

    failed = [x for x in r.rows if not x[1]]
    print(f"\n{len(r.rows) - len(failed)}/{len(r.rows)} checks passed")
    for label, _, detail in failed:
        print(f"  FAIL {label}: {detail}")
    print("\nWho Unity Gateway saw: './pattern1.py usage' (inference tables show requester per request).")
    return 1 if failed else 0


def cmd_burst(args: argparse.Namespace) -> int:
    cfg = Config(Path(args.config))
    out = cfg.outputs()
    consumer = args.consumer or cfg.consumers[0]["name"]
    h = {"api-key": apim_key(Az(cfg), cfg, consumer)}
    url = f"{out['unifiedBaseUrl']}/chat/completions"
    with ThreadPoolExecutor(args.concurrency) as pool:
        res = list(pool.map(lambda _: http(url, h, chat_body(args.model)), range(args.n)))
    codes: dict[int, int] = {}
    sources: dict[str, int] = {}
    for status, text, _ in res:
        codes[status] = codes.get(status, 0) + 1
        if status == 429:
            low = text.lower()
            src = (
                "APIM token limit"
                if "token limit is exceeded" in low and "model provider service" not in low
                else "Unity Gateway rate limit"
                if "rate limit" in low
                else "other"
            )
            sources[src] = sources.get(src, 0) + 1
    print(f"{args.model} via app {consumer}: {codes}" + (f", 429 from {sources}" if sources else ""))
    return 0


# --------------------------------------------------------------------------- usage


def sql(dbx: Dbx, query: str) -> list[dict]:
    out = dbx.run("experimental", "aitools", "tools", "query", query)[1]
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return []
    return data if isinstance(data, list) else []


def table(rows: list[dict]) -> None:
    if not rows:
        print("  (no rows yet)")
        return
    cols = list(rows[0])
    w = {c: max(len(c), *(len(str(r.get(c, ""))) for r in rows)) for c in cols}
    print("  " + "  ".join(c.ljust(w[c]) for c in cols))
    for row in rows:
        print("  " + "  ".join(str(row.get(c, "")).ljust(w[c]) for c in cols))


def cmd_usage(args: argparse.Namespace) -> int:
    cfg = Config(Path(args.config))
    dbx = Dbx(cfg)
    for ms in cfg.d.get("model_services", []):
        it = ms.get("inference_table") or {}
        if not it.get("enabled"):
            continue
        name = f"{cfg.schema_full}.{it.get('table_name_prefix') or ms['name'].replace('-', '_')}_payload"
        print(f"\nInference table {name} (last {args.hours}h): requests by app and destination")
        table(
            sql(
                dbx,
                f"SELECT request_tags['app'] AS app, requester, request_tags['apim_caller_user'] AS caller_user, "
                f"destination_name, status_code, count(*) AS requests FROM {name} "
                f"WHERE event_time > now() - INTERVAL {args.hours} HOURS GROUP BY ALL ORDER BY app, destination_name",
            )
        )
    print(f"\nsystem.ai_gateway.usage (last {args.hours}h, lags ~30 min): tokens by app, service and destination")
    table(
        sql(
            dbx,
            f"SELECT request_tags['app'] AS app, request_tags['cost_center'] AS cost_center, service_name, destination_name, "
            f"requester, count(*) AS requests, sum(total_tokens) AS tokens FROM system.ai_gateway.usage "
            f"WHERE event_time > now() - INTERVAL {args.hours} HOURS AND request_tags['apim_subscription'] IS NOT NULL "
            f"GROUP BY ALL ORDER BY app, service_name",
        )
    )
    return 0


# --------------------------------------------------------------------------- validate / cleanup


def cmd_validate(args: argparse.Namespace) -> int:
    cfg = Config(Path(args.config))
    _run([shutil.which("az") or "az", "bicep", "build", "--file", str(TEMPLATE), "--outfile", os.devnull])
    print("Config and Bicep template are valid.")
    print(f"  APIM      : {cfg.az['apim_name']} ({cfg.az['resource_group']}), path /{cfg.apim.get('api_path', 'unity-gateway')}")
    print(f"  apps      : {', '.join(c['name'] + ' (' + str(c.get('tokens_per_minute', 0)) + ' TPM)' for c in cfg.consumers)}")
    print(f"  Databricks: {cfg.host}  schema {cfg.schema_full}  SP {cfg.sp['display_name']}")
    for ms in cfg.d.get("model_services", []):
        print(f"\nmodel service {cfg.schema_full}.{ms['name']}")
        print(json.dumps(model_service_body(cfg, ms, "<sp-application-id>"), indent=2))
    return 0


def cmd_cleanup(args: argparse.Namespace) -> int:
    cfg = Config(Path(args.config))
    services = [f"{cfg.schema_full}.{ms['name']}" for ms in cfg.d.get("model_services", [])]
    apim_items = [
        f"apis/{cfg.apim.get('api_path', 'unity-gateway')}",
        "apis/ug-fault-injection",
        f"backends/{cfg.apim.get('api_path', 'unity-gateway')}",
        *[f"subscriptions/{cfg.prefix}-{c['name']}" for c in cfg.consumers],
        *[f"products/{cfg.prefix}-{c['name']}" for c in cfg.consumers],
        f"namedValues/{cfg.prefix}-sp-client-secret",
        f"namedValues/{cfg.prefix}-sp-client-id",
        f"namedValues/{cfg.prefix}-databricks-host",
    ]
    print("Removes model services: " + ", ".join(services))
    print(f"Removes provider service: {cfg.fault_provider_name}")
    print(f"Removes from APIM {cfg.az['apim_name']}: " + ", ".join(apim_items))
    print(f"Keeps the service principal {cfg.sp['display_name']} (delete it in the workspace if no longer needed).")
    if not args.yes:
        print("\nRe-run with --yes to delete.")
        return 2
    dbx, az = Dbx(cfg), Az(cfg)
    for name in services:
        rc, out, err = dbx.run("ai-gateway", "delete-model-service", f"model-services/{name}", check=False)
        print(f"  {'deleted' if rc == 0 else 'skip   '} {name}" + ("" if rc == 0 else f": {short(err or out, 120)}"))
    rc, out, err = dbx.run(
        "ai-gateway", "delete-model-provider-service", f"model-provider-services/{cfg.fault_provider_name}", check=False
    )
    print(f"  {'deleted' if rc == 0 else 'skip   '} {cfg.fault_provider_name}")
    base = (
        f"https://management.azure.com/subscriptions/{az.subscription_id()}/resourceGroups/{cfg.az['resource_group']}"
        f"/providers/Microsoft.ApiManagement/service/{cfg.az['apim_name']}"
    )
    for item in apim_items:
        rc, _, err = _run(
            [
                az.exe,
                "rest",
                "--method",
                "delete",
                "--url",
                f"{base}/{item}?api-version={APIM_API_VERSION}&deleteSubscriptions=true",
                "--only-show-errors",
            ],
            check=False,
        )
        print(f"  {'deleted' if rc == 0 else 'skip   '} {item}")
    cfg.outputs_path.unlink(missing_ok=True)
    return 0


# --------------------------------------------------------------------------- network


def cmd_static_egress(args: argparse.Namespace) -> int:
    """Move APIM to a v2 SKU with VNet integration behind a NAT gateway (one static outbound IP)."""
    cfg = Config(Path(args.config))
    net = cfg.d.get("network") or {}
    az = Az(cfg)
    apim = az.json("apim", "show", "-g", cfg.az["resource_group"], "-n", cfg.az["apim_name"])
    assert isinstance(apim, dict)
    ids = list(((apim.get("identity") or {}).get("userAssignedIdentities") or {}).keys())
    params = {
        "apimName": apim["name"],
        "location": apim["location"],
        "publisherEmail": apim["publisherEmail"],
        "publisherName": apim["publisherName"],
        "apimSku": net.get("apim_sku", "StandardV2"),
        "userAssignedIdentityIds": ids,
        "vnetAddressPrefix": net.get("vnet_address_prefix", "10.42.0.0/24"),
        "subnetPrefix": net.get("subnet_prefix", "10.42.0.0/27"),
        "tags": apim.get("tags") or {},
    }
    print(f"APIM {apim['name']}: {apim['sku']['name']} -> {params['apimSku']} with VNet integration and a NAT gateway")
    fd, path = tempfile.mkstemp(suffix=".json")
    with os.fdopen(fd, "w") as fh:
        json.dump(
            {
                "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#",
                "contentVersion": "1.0.0.0",
                "parameters": {k: {"value": v} for k, v in params.items()},
            },
            fh,
        )
    verb = "what-if" if args.what_if else "create"
    started = time.monotonic()
    try:
        out = az.run(
            "deployment",
            "group",
            verb,
            "-g",
            cfg.az["resource_group"],
            "-n",
            f"ug-p1-egress-{apim['name']}",
            "--template-file",
            str(HERE / "infra" / "static-egress.bicep"),
            "--parameters",
            f"@{path}",
            *(() if args.what_if else ("-o", "json")),
        )
    finally:
        os.unlink(path)
    if args.what_if:
        print(out)
        return 0
    res = json.loads(out)
    ip = res["properties"]["outputs"]["staticEgressIp"]["value"]
    print(f"{res['properties']['provisioningState']} in {time.monotonic() - started:.0f}s. Static egress IP: {ip}")
    cfg.save_outputs({"staticEgressIp": ip})
    print("Next: ./pattern1.py allow-egress-ip   (adds it to the workspace IP access list)")
    return 0


def cmd_allow_egress_ip(args: argparse.Namespace) -> int:
    """Add (or --remove) APIM's static egress IP to/from a workspace IP access list."""
    cfg = Config(Path(args.config))
    label = (cfg.d.get("network") or {}).get("workspace_ip_access_list")
    if _placeholder(label):
        raise ConfigError("network.workspace_ip_access_list (label of an ALLOW list) is not set")
    ip = cfg.outputs().get("staticEgressIp")
    if not ip:
        raise ConfigError("No staticEgressIp in the outputs file next to the config; run './pattern1.py static-egress' first")
    dbx = Dbx(cfg)
    lists = dbx.json("ip-access-lists", "list")
    lists = lists if isinstance(lists, list) else (lists or {}).get("ip_access_lists", [])
    acl = next((x for x in lists if x.get("label") == label), None)
    if acl is None:
        raise ConfigError(f"No IP access list labelled {label!r} in the workspace")
    cidr = f"{ip}/32"
    current = list(acl.get("ip_addresses") or [])
    present = cidr in current or ip in current
    if args.remove:
        if not present:
            print(f"{cidr} is not in {label}; nothing to do.")
            return 0
        wanted = [x for x in current if x not in (cidr, ip)]
    else:
        if present:
            print(f"{cidr} is already in {label}.")
            return 0
        wanted = [*current, cidr]
    action = "remove" if args.remove else "add"
    print(f"{action} {cidr} {'from' if args.remove else 'to'} IP access list {label} ({len(current)} -> {len(wanted)} entries)")
    if not args.yes:
        print("Re-run with --yes to apply. This changes the workspace's network access settings.")
        return 2
    dbx.json("ip-access-lists", "update", acl["list_id"], body={"ip_addresses": wanted})
    print("Done. IP access list changes can take a few minutes to apply.")
    return 0


# --------------------------------------------------------------------------- entry


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", default=str(DEFAULT_CONFIG))
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("validate").set_defaults(func=cmd_validate)
    s = sub.add_parser("sp", help="find/create the service principal; --new-secret exports a new OAuth secret")
    s.add_argument("--new-secret", action="store_true")
    s.set_defaults(func=cmd_sp)
    s = sub.add_parser("entra-daemon", help="entra-passthrough: create a test Entra app and add it to the workspace")
    s.add_argument("--new-secret", action="store_true")
    s.set_defaults(func=cmd_entra_daemon)
    s = sub.add_parser("deploy-apim")
    s.add_argument("--what-if", action="store_true")
    s.set_defaults(func=cmd_deploy_apim)
    s = sub.add_parser("setup-databricks")
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(func=cmd_setup_databricks)
    s = sub.add_parser("key")
    s.add_argument("--consumer")
    s.add_argument("--env")
    s.set_defaults(func=cmd_key)
    sub.add_parser("test").set_defaults(func=cmd_test)
    s = sub.add_parser("burst")
    s.add_argument("--model", required=True, help="model service three-part name")
    s.add_argument("--consumer")
    s.add_argument("--n", type=int, default=20)
    s.add_argument("--concurrency", type=int, default=10)
    s.set_defaults(func=cmd_burst)
    s = sub.add_parser("usage")
    s.add_argument("--hours", type=int, default=24)
    s.set_defaults(func=cmd_usage)
    s = sub.add_parser("static-egress", help="optional: APIM v2 + VNet integration + NAT gateway (one static outbound IP)")
    s.add_argument("--what-if", action="store_true")
    s.set_defaults(func=cmd_static_egress)
    s = sub.add_parser("allow-egress-ip", help="add (or --remove) APIM's static IP to a workspace IP access list")
    s.add_argument("--remove", action="store_true")
    s.add_argument("--yes", action="store_true")
    s.set_defaults(func=cmd_allow_egress_ip)
    s = sub.add_parser("cleanup")
    s.add_argument("--yes", action="store_true")
    s.set_defaults(func=cmd_cleanup)
    args = p.parse_args(argv)
    try:
        return args.func(args)
    except ConfigError as exc:
        print(f"Config error:\n{exc}", file=sys.stderr)
        return 2
    except CliError as exc:
        print(f"CLI error:\n{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
