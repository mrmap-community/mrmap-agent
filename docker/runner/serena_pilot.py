"""Configure job-local navigation against a snapshot of tracked source files."""
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

TOOLS_BASE = sorted(("find_symbol", "find_referencing_symbols", "get_symbols_overview",
                     "find_implementations", "find_declaration"))
# Read-only extensions behind a workflow-side per-runner canary (env
# SERENA_EXTRA_TOOLS=1, set only for runners listed in the
# SERENA_EXTRA_TOOLS_RUNNERS repository variable). Neither is an editing
# tool, so both survive the project's read_only filter: search_for_pattern
# is a filesystem regex search over the snapshot, and get_diagnostics_for_file
# returns LSP diagnostics for the snapshot state (the PR head CI just ran).
EXTRA_TOOLS = sorted(("search_for_pattern", "get_diagnostics_for_file"))


def exposed_tools():
    if os.environ.get("SERENA_EXTRA_TOOLS") == "1":
        return sorted(set(TOOLS_BASE) | set(EXTRA_TOOLS))
    return list(TOOLS_BASE)


SEED = Path("/opt/serena-seed/language_servers/static")
CLI = "/opt/serena/.venv/bin/serena"


def configure(repo, work):
    tools = exposed_tools()
    config = work / "opencode.json"
    cfg = json.loads(config.read_text()) if config.exists() else {}
    servers = cfg.setdefault("mcp", {}).setdefault("servers", {})
    if set(servers) - {"orm-lens", "playwright"}:
        raise ValueError("Expected filtered MCP config")
    home = work / "navigation-home"
    root = work / "navigation-source"
    home.mkdir(mode=0o700)
    root.mkdir(mode=0o700)
    # Copy only regular tracked sources. Do not follow symlinks or load project
    # plugins, dependencies, language server configuration or Serena overrides.
    paths = subprocess.check_output(["git", "ls-files", "-z", "--cached"], cwd=repo)
    languages = set()
    for entry in paths.split(b"\0"):
        path = Path(os.fsdecode(entry))
        if path.suffix not in {".py", ".ts", ".tsx"} or any(
                p.startswith(".") or p == "node_modules" for p in path.parts):
            continue
        src = repo / path
        if not src.exists() or src.resolve() != src or not stat.S_ISREG(src.lstat().st_mode):
            continue
        dest = root / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(src.read_bytes())
        dest.chmod(0o400)
        languages.add("python" if path.suffix == ".py" else "typescript")
    if not languages:
        raise ValueError("No navigation sources")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "tsconfig.json").write_text('{"include":["**/*.ts","**/*.tsx"]}')
    (root / ".serena").mkdir()
    (root / ".serena/project.yml").write_text(json.dumps(dict(
        project_name="mrmap", language_servers=sorted(languages), read_only=True, fixed_tools=tools)))
    # Pyright creates its own resource directory even with a fixed executable.
    static = home / "language_servers/static"
    static.mkdir(parents=True)
    (static / "TypeScriptLanguageServer").symlink_to(
        SEED / "TypeScriptLanguageServer", target_is_directory=True)
    # Neutralize the built-in connection prompt: opencode injects the MCP initialize
    # instructions verbatim, and the stock text commands the model to call
    # initial_instructions, which fixed_tools deliberately does not expose.
    templates = home / "prompt_templates"
    templates.mkdir()
    (templates / "connection_prompt.yml").write_text(json.dumps(dict(
        prompts={"connection_prompt": "Use only the tools listed in this server's tool catalog. "
               "Other Serena tool names are unavailable here and calling them will fail."})))
    (home / "serena_config.yml").write_text(json.dumps(dict(
        language_backend="LSP", projects=[], fixed_tools=tools, agent_interface="tools",
        web_dashboard=False, gui_log_window=False, ls_specific_settings={
            "python": {"ls_path": "/usr/local/bin/pyright-langserver"}})))
    servers["serena"] = {"type": "local", "command": [
        "/usr/bin/env", "-i", "PATH=/usr/local/bin:/usr/bin:/bin", "LANG=C.UTF-8",
        f"HOME={home}", f"SERENA_HOME={home}", "SERENA_USAGE_REPORTING=false",
        "UV_OFFLINE=1", "npm_config_offline=true", "PYTHONDONTWRITEBYTECODE=1",
        CLI, "start-mcp-server", "--project", str(root), "--agent-interface", "tools",
        "--enable-web-dashboard", "false", "--enable-gui-log-window", "false"]}
    cfg["mcp"].setdefault("timeout", {})["startup"] = 90000
    config.write_text(json.dumps(cfg))


if __name__ == "__main__":
    configure(Path.cwd(), Path(sys.argv[1]).resolve())
