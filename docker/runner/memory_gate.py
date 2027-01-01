#!/usr/bin/env python3
"""Opt-in OTA memory (gedaechtnis) read-only integration gate for MrMap runners.

Part of the learning-pilot phase 1 (docs/memory-integration.md). Disabled by
default: this gate injects the remote memory MCP, the fixed factory identity
plugin and the read-only tool policies into the job-local OpenCode config
only when ALL of the following hold:

  1. MEMORY_RUNNERS (repository variable) is a comma-separated list of strict
     runner names and contains RUNNER_NAME (same shape as the Serena and
     SonarQube canary gates; a malformed variable enables nothing at all).
  2. The dedicated factory token file is provisioned and readable
     (/etc/opencode/gedaechtnis-token, delivered read-only by the operator;
     the file reference — not the secret — is what lands in the config).
  3. The factory identity plugin shipped in this runner image
     (/opt/mrmap-plugins/ota-sitzung-fabrik/index.js). Old images stay inert.
  4. The read-only system config (/etc/opencode/opencode.json, root-owned and
     mounted read-only) already carries the deny policies for every
     write-capable gedaechtnis tool. System policies outrank project and job
     configs, so the agent cannot lift them at runtime; requiring them here
     keeps a half-provisioned host from ever exposing write tools.

Any unmet condition disables the integration silently (a short reason line is
written to the job log, never the token value). The gate never exits
non-zero: a broken gate must not break the development process.
"""
import argparse
import json
import os
import re
import stat
import sys

TOKEN_PATH = "/etc/opencode/gedaechtnis-token"
SYSTEM_CONFIG_PATH = "/etc/opencode/opencode.json"
PLUGIN_DIR = "/opt/mrmap-plugins/ota-sitzung-fabrik"
MCP_NAME = "gedaechtnis"
# Only the OTA extensions endpoint may be injected; MEMORY_MCP_URL exists for
# the (future) documented relocation, not for arbitrary targets.
URL_ALLOWLIST = (
    re.compile(r"^http://(10\.99\.21\.254|ota-erweiterungen):8091/gedaechtnis/mcp$"),
)
RUNNER_NAME_RE = re.compile(r"^mrmap-runner-docker-[0-9a-f]{12}$")
IDENTITAET_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,39}$")
# Read surface for normal development agents: recall and search only.
READ_TOOLS = ("memory_recall", "memory_search", "document_search")
WRITE_TOOLS = (
    "memory_save",
    "memory_update",
    "memory_forget",
    "document_list",
    "document_versions",
    "document_pages",
    "document_read",
)
DENY_RESOURCES = [f"{MCP_NAME}_{tool}:*" for tool in WRITE_TOOLS]


def deny_policies():
    return [{"action": "tool.use", "resource": r, "effect": "deny"} for r in DENY_RESOURCES]


def system_config_has_denies(path):
    """True only if the root-owned system config denies every write tool."""
    try:
        with open(path, encoding="utf-8") as handle:
            config = json.load(handle)
    except (OSError, ValueError):
        return False
    if not isinstance(config, dict):
        return False
    denied = {
        rule.get("resource")
        for rule in config.get("policies", [])
        if isinstance(rule, dict)
        and rule.get("action") == "tool.use"
        and rule.get("effect") == "deny"
    }
    return all(resource in denied for resource in DENY_RESOURCES)


def enabled_runners():
    raw = os.environ.get("MEMORY_RUNNERS", "")
    if not raw:
        return None
    names = raw.split(",")
    if not names or any(not RUNNER_NAME_RE.match(name) for name in names):
        return "invalid"
    return set(names)


def mcp_entry(url, host, token_path):
    return {
        "type": "remote",
        "url": url,
        "oauth": False,
        "timeout": 15000,
        "headers": {
            # File reference only; the secret never enters the repository,
            # the job environment or the log.
            "Authorization": f"Bearer {{file:{token_path}}}",
            # The runner network reaches the OTA extensions host by IP only;
            # the reverse proxy routes on this Host header.
            "Host": host,
        },
    }


def inject(config, identitaet, url, host, token_path, plugin_dir):
    config.setdefault("mcp", {}).setdefault("servers", {})[MCP_NAME] = mcp_entry(
        url, host, token_path
    )
    plugin = config.setdefault("plugin", [])
    wanted = [plugin_dir, {"server": ["gedaechtnis"], "identitaet": identitaet}]
    if not (isinstance(plugin, list) and any(
        isinstance(e, list) and e and e[0] == plugin_dir for e in plugin
    )):
        plugin.append(wanted)
    policies = config.setdefault("policies", [])
    existing = {
        rule.get("resource")
        for rule in policies
        if isinstance(rule, dict) and rule.get("action") == "tool.use"
    }
    for rule in deny_policies():
        if rule["resource"] not in existing:
            policies.append(rule)
    return config


def write_json(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".memory"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
        handle.write("\n")
    os.replace(tmp, path)


def read_json(path):
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except FileNotFoundError:
        return {}
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--work", required=True, help="job-local $work directory")
    parser.add_argument("--repo", default=None, help="agent checkout (for the .opencode layer)")
    # Advanced overrides, used by the unit tests.
    parser.add_argument("--token-path", default=TOKEN_PATH)
    parser.add_argument("--system-config", default=SYSTEM_CONFIG_PATH)
    parser.add_argument("--plugin-dir", default=PLUGIN_DIR)
    args = parser.parse_args(argv)

    try:
        return run(args)
    except Exception as exc:  # never break the development process
        print(f"memory_gate: disabled unexpectedly ({type(exc).__name__})")
        return 0


def run(args):
    def off(reason):
        print(f"memory_gate: disabled ({reason})")
        return 0

    runners = enabled_runners()
    if runners is None:
        return off("MEMORY_RUNNERS unset")
    if runners == "invalid":
        return off("MEMORY_RUNNERS malformed")
    runner_name = os.environ.get("RUNNER_NAME", "")
    if runner_name not in runners:
        return off("runner not in MEMORY_RUNNERS")

    identitaet = os.environ.get("MEMORY_IDENTITAET", "mrmap-fabrik")
    if not IDENTITAET_RE.match(identitaet):
        return off("MEMORY_IDENTITAET malformed")

    url = os.environ.get("MEMORY_MCP_URL", "http://10.99.21.254:8091/gedaechtnis/mcp")
    if not any(pattern.match(url) for pattern in URL_ALLOWLIST):
        return off("MEMORY_MCP_URL not allowlisted")
    host = os.environ.get("MEMORY_MCP_HOST", "ota-erweiterungen")
    if not re.match(r"^[a-z0-9.-]{1,100}$", host):
        return off("MEMORY_MCP_HOST malformed")

    try:
        token_mode = os.stat(args.token_path).st_mode
        token_ok = (
            stat.S_ISREG(token_mode)
            and not token_mode & (stat.S_IWGRP | stat.S_IWOTH)
            and os.access(args.token_path, os.R_OK)
            and os.path.getsize(args.token_path) > 0
        )
    except OSError:
        token_ok = False
    if not token_ok:
        return off(f"token file {args.token_path} missing or group/world-writable")

    if not os.path.isfile(os.path.join(args.plugin_dir, "index.js")):
        return off("factory plugin not shipped in this image")

    if not system_config_has_denies(args.system_config):
        return off(f"{args.system_config} lacks the gedaechtnis write denies")

    work_config = os.path.join(args.work, "opencode.json")
    config = read_json(work_config)
    if config is None:
        return off("job config is not valid JSON")
    inject(config, identitaet, url, host, args.token_path, args.plugin_dir)
    write_json(work_config, config)
    if config.get("mcp", {}).get("servers") == {} and MCP_NAME not in config["mcp"]["servers"]:
        return off("injection did not land")

    # The tracked repo (and the job-local $work config) project layer can be
    # overridden by a discovered .opencode layer in the checkout; mirror the
    # injection there exactly like the SonarQube integration does, so a
    # checked-in gedaechtnis entry with an unreadable token cannot shadow it.
    if args.repo:
        repo_config = os.path.join(args.repo, ".opencode", "opencode.json")
        payload = read_json(repo_config)
        if payload is None:
            return off("repo .opencode config is not valid JSON")
        inject(payload, identitaet, url, host, args.token_path, args.plugin_dir)
        write_json(repo_config, payload)

    print(f"memory_gate: read-only memory MCP enabled for {runner_name} (identity {identitaet})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
