#!/usr/bin/env python3
"""Bind the Paperclip Codex CLI adapter to receipt MCP without exporting raw CLI events."""

import json
import os
import signal
import subprocess
import sys
import tempfile
from contextlib import suppress
from pathlib import Path
from uuid import UUID

MCP_ENV = [
	"PAPERCLIP_API_KEY", "PAPERCLIP_API_URL", "PAPERCLIP_AGENT_ID",
	"HV_RECEIPT_PILOT_URL", "HV_RECEIPT_PILOT_KEY", "HV_RECEIPT_PILOT_SECRET",
]
FRESH_FLAGS = ("--ignore-user-config", "--ignore-rules", "--ephemeral", "--skip-git-repo-check")


def cli_options(workdir):
	script = Path(__file__).resolve()
	settings = {
		"required": True,
		"default_tools_approval_mode": "approve",
		"command": sys.executable,
		"args": [str(script.with_name("receipt_codex_mcp.py"))],
		"env.PYTHONPATH": str(script.parents[1]),
		"env.HV_RECEIPT_WORKDIR": workdir,
		"env_vars": MCP_ENV,
	}
	return [
		"--enable", "code_mode", "--enable", "code_mode_only", "--enable", "code_mode_only_strict_3p_tools",
		"-c", 'web_search="disabled"',
		*(arg for key, value in settings.items() for arg in ("-c", f"mcp_servers.barauslagen.{key}={json.dumps(value)}")),
	]


def command_for(binary, args, *, assigned, workdir=None):
	# The native adapter can place global config overrides before its subcommand.
	index = 0
	while index < len(args):
		if args[index] in {"-c", "--config"}:
			index += 2
		elif args[index].startswith("--config="):
			index += 1
		else:
			break
	if index >= len(args) or args[index] != "exec":
		if "exec" in args:
			raise ValueError("Unerwartete globale Optionen vor Codex exec.")
		return [binary, *args], False
	prefix, task = args[:index], args[index + 1:]
	if "--dangerously-bypass-approvals-and-sandbox" in args:
		raise ValueError("Für Bon-Aufträge ist ein eingeschränkter Codex-Lauf erforderlich.")
	probe = {"project_doc_max_bytes=0", "features.remote_plugin=false"} <= set(task)
	if not assigned and not probe:
		raise ValueError("Dem Barauslagen-Lauf fehlt der Paperclip-Run-Token.")
	if "resume" in task:
		# ERPNext owns the checkpoint. A resumed issue gets a fresh model turn.
		resume = task.index("resume")
		if not assigned or resume + 1 >= len(task):
			raise ValueError("Ungültige Wiederaufnahme eines Bon-Auftrags.")
		UUID(task[resume + 1])
		task = task[:resume] + task[resume + 2:]
	fresh = [flag for flag in FRESH_FLAGS if flag not in task]
	command = [binary, "-a", "never", *prefix, "exec", *fresh, "--sandbox", "read-only"]
	command += cli_options(workdir) if assigned else ["-c", 'web_search="disabled"']
	if assigned and workdir:
		command += ["-C", workdir]
	return command + task, assigned


def public_event(line):
	try:
		event = json.loads(line)
	except (ValueError, TypeError):
		return None
	if not isinstance(event, dict):
		return None
	kind = event.get("type")
	if kind == "turn.completed":
		usage = event.get("usage") or {}
		counts = {key: value for key, value in usage.items() if type(value) is int}
		return {"type": kind, "usage": counts}
	if kind == "turn.started":
		return {"type": kind}
	if kind in {"turn.failed", "error"}:
		return {"type": "error", "message": "Codex-Lauf fehlgeschlagen. Technischen Pilot-Trace lokal prüfen."}
	return None


def filtered_exec(command, workdir):
	def interrupted(signum, _frame):
		raise SystemExit(128 + signum)

	for sig in (signal.SIGINT, signal.SIGTERM):
		signal.signal(sig, interrupted)
	with subprocess.Popen(
		command, cwd=workdir, start_new_session=True,
		stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
	) as child:
		try:
			for line in child.stdout:
				event = public_event(line)
				if event:
					print(json.dumps(event, ensure_ascii=False), flush=True)
			code = child.wait()
			if code == 0 and not (Path(workdir) / "completed").is_file():
				print(json.dumps({"type": "error", "message": "ERPNext-Auftrag ohne Abschluss. Gespeicherten Fortschritt prüfen."}),
					flush=True)
				return 1
			return code
		finally:
			with suppress(ProcessLookupError):
				os.killpg(child.pid, signal.SIGTERM)
			try:
				child.wait(timeout=3)
			except subprocess.TimeoutExpired:
				with suppress(ProcessLookupError):
					os.killpg(child.pid, signal.SIGKILL)
				child.wait()


def main():
	binary = os.environ.get("HV_RECEIPT_CODEX_BINARY")
	if not binary or not Path(binary).is_absolute():
		print("Absoluten Pfad zur geprüften Codex CLI konfigurieren.", file=sys.stderr)
		return 1
	try:
		with tempfile.TemporaryDirectory(prefix="hv-receipt-run-") as workdir:
			command, filter_events = command_for(binary, sys.argv[1:],
				assigned=bool(os.environ.get("PAPERCLIP_API_KEY")), workdir=workdir)
			return filtered_exec(command, workdir) if filter_events else subprocess.call(command)
	except ValueError as exc:
		print(str(exc), file=sys.stderr)
		return 1


if __name__ == "__main__":
	sys.exit(main())
