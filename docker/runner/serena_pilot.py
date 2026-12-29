"""Configure job-local navigation: a snapshot copy, or the live checkout.

Snapshot mode (default) copies tracked sources into a private read-only
workspace. Checkout mode (SERENA_CHECKOUT=1, gated per runner by the
workflow) points the language servers at the real checkout so navigation
reflects the agent's own edits; the project config and any language-server
state are kept out of the publish diff via .git/info/exclude, and the
preflight protected-path gate rejects .serena paths regardless.
"""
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
# is a filesystem regex search, and get_diagnostics_for_file returns LSP
# diagnostics (the PR head CI just ran).
EXTRA_TOOLS = sorted(("search_for_pattern", "get_diagnostics_for_file"))
# Symbolic editing behind the edit canary (SERENA_EDIT_TOOLS=1, honoured in
# checkout mode only): replace_symbol_body rewrites a whole symbol body in
# one call — no oldString text matching, our largest measured error class —
# and the two inserts add code around a named symbol. They require the live
# checkout: a 0400 snapshot cannot take writes, and edits into a copy would
# never reach the publish diff. Bulk and project-wide refactoring tools
# (replace_in_files, rename_symbol) stay excluded.
EDIT_TOOLS = sorted(("replace_symbol_body", "insert_before_symbol", "insert_after_symbol"))

# Untracked paths Serena or the language servers may create inside a live
# checkout. Excluded locally, never published; the preflight gate rejects
# them in a patch as a second line of defence.
CHECKOUT_EXCLUDES = (".serena/", ".pyright/")


def exposed_tools(checkout=False):
    tools = set(TOOLS_BASE)
    if os.environ.get("SERENA_EXTRA_TOOLS") == "1":
        tools |= set(EXTRA_TOOLS)
    if checkout and os.environ.get("SERENA_EDIT_TOOLS") == "1":
        tools |= set(EDIT_TOOLS)
    return sorted(tools)


SEED = Path("/opt/serena-seed/language_servers/static")
CLI = "/opt/serena/.venv/bin/serena"


def tracked(repo, *args):
    return subprocess.check_output(["git", "ls-files", "-z", *args], cwd=repo)


def source_languages(repo):
    languages = set()
    for entry in tracked(repo, "--cached").split(b"\0"):
        path = Path(os.fsdecode(entry))
        if path.suffix not in {".py", ".ts", ".tsx"} or any(
                p.startswith(".") or p == "node_modules" for p in path.parts):
            continue
        languages.add("python" if path.suffix == ".py" else "typescript")
    if not languages:
        raise ValueError("No navigation sources")
    return languages


def want_checkout(repo):
    # A tracked .serena directory would collide with the pilot's own project
    # config (an edit would surface in the publish diff and trip the gate),
    # so the live-checkout mode only runs on repos without one.
    if os.environ.get("SERENA_CHECKOUT") != "1":
        return False
    return not any(p.startswith(b".serena/") for p in tracked(repo).split(b"\0"))


def exclude_from_publish(repo):
    # info/exclude is a common repository file: linked worktrees (the runner
    # reuses one bare cache) read it from the common dir, not from their own
    # per-worktree gitdir. Writing to the latter leaves .serena visible to
    # git add -A and the publish diff trips the protected-path gate.
    git_dir = Path(subprocess.check_output(
        ["git", "rev-parse", "--git-common-dir"], cwd=repo).decode().strip())
    if not git_dir.is_absolute():
        git_dir = repo / git_dir
    exclude = git_dir / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude.read_text() if exclude.exists() else ""
    lines = existing.splitlines()
    missing = [line for line in CHECKOUT_EXCLUDES if line not in lines]
    if missing:
        exclude.write_text("\n".join(lines + missing) + "\n")


def snapshot(repo, root):
    # Copy only regular tracked sources. Do not follow symlinks or load project
    # plugins, dependencies, language server configuration or Serena overrides.
    languages = source_languages(repo)
    for entry in tracked(repo, "--cached").split(b"\0"):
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
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "tsconfig.json").write_text('{"include":["**/*.ts","**/*.tsx"]}')
    return languages


def configure(repo, work):
    checkout = want_checkout(repo)
    editable = checkout and os.environ.get("SERENA_EDIT_TOOLS") == "1"
    tools = exposed_tools(checkout)
    config = work / "opencode.json"
    cfg = json.loads(config.read_text()) if config.exists() else {}
    servers = cfg.setdefault("mcp", {}).setdefault("servers", {})
    if set(servers) - {"orm-lens", "playwright"}:
        raise ValueError("Expected filtered MCP config")
    home = work / "navigation-home"
    home.mkdir(mode=0o700)
    if checkout:
        root = repo
        exclude_from_publish(repo)
        languages = source_languages(repo)
    else:
        root = work / "navigation-source"
        root.mkdir(mode=0o700)
        languages = snapshot(repo, root)
    (root / ".serena").mkdir(exist_ok=True)
    (root / ".serena/project.yml").write_text(json.dumps(dict(
        project_name="mrmap", language_servers=sorted(languages),
        read_only=not editable, fixed_tools=tools)))
    # Pyright creates its own resource directory even with a fixed executable.
    static = home / "language_servers/static"
    static.mkdir(parents=True)
    (static / "TypeScriptLanguageServer").symlink_to(
        SEED / "TypeScriptLanguageServer", target_is_directory=True)
    # Neutralize the built-in connection prompt: opencode injects the MCP initialize
    # instructions verbatim, and the stock text commands the model to call
    # initial_instructions, which fixed_tools deliberately does not expose.
    # With the edit canary on, the same injection point carries the edit-tool
    # decision rule: prompt prose in the task guidance never fired at the
    # moment of editing (zero replace_symbol_body uses across canary sessions
    # while edit failed on oldString mismatches), so the rule lives where the
    # model reads the tool catalog itself.
    connection = ('Use only the tools listed in this server\'s tool catalog. '
                  'Other Serena tool names are unavailable here and calling them will fail.')
    if editable:
        connection += (' Editing rule: when your change replaces the entire body of a '
                       'function, method or class, call replace_symbol_body instead of the '
                       'built-in edit tool - it takes the complete new code in body and '
                       'cannot fail with oldString mismatches. Take name_path from '
                       'find_symbol. Use insert_before_symbol or insert_after_symbol to add '
                       'code next to an existing symbol, and the built-in edit tool only for '
                       'small in-place tweaks that do not span a whole symbol body.')
    templates = home / "prompt_templates"
    templates.mkdir()
    (templates / "connection_prompt.yml").write_text(json.dumps(dict(
        prompts={"connection_prompt": connection})))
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
