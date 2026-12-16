"""Run the pinned Pi runtime from a Runfield Toolkit or the prepared cache."""

from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path

from harbor.agents.installed.base import with_prompt_template
from harbor.agents.installed.pi import Pi
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext

HARBOR_RUNTIME_DIR = Path(__file__).resolve().parents[1] / "utils" / "common" / "Harbor"
sys.path.append(str(HARBOR_RUNTIME_DIR))

from agent_output import exec_logged_agent


class AgentFleetPi(Pi):
    """Run the Agent Fleet Pi fork with an isolated custom-provider config.

    Harbor's built-in Pi integration installs the upstream package through nvm
    for every fresh task image. Agent Fleet instead prepares a pinned,
    fully-installed Pi runtime and a portable Node runtime once on the runner.
    When ``HARBOR_BACKEND_PREINSTALLED_AGENTS=1`` (the Runfield request attaches
    the agent Toolkit), ``setup()`` defers container setup to an inline shell bootstrap
    inside ``run()``, eliminating per-trial setup RPCs and redundant Node V8
    cold starts. Other environments retain the immutable archive fallback and
    never resolve npm dependencies inside the benchmark container.
    """

    def get_version_command(self) -> str | None:
        return 'export PATH="$HOME/.local/bin:$PATH"; pi --version'

    def build_cli_flags(self) -> str:
        # Reasoning strength is configured via settings.json (written from
        # PI_SETTINGS_CONFIG during install), mirroring opencode's
        # config-driven thinking instead of a wrapper-level CLI flag.
        #
        # Pi extensions (.ts) are host-mounted into $PI_EXTENSION_DIR and
        # collected inside the container's run() shell, because the mount
        # point does not exist on the host (see run()). Keep this empty so the
        # -e flags are only ever built where the files actually exist.
        return ""

    async def setup(self, environment: BaseEnvironment) -> None:
        if os.environ.get("HARBOR_BACKEND_PREINSTALLED_AGENTS") == "1":
            resolved_version = str(
                self.version() or os.environ.get("PI_VERSION", "0.81.1")
            )
            self._version = resolved_version
            logs_dir = getattr(self, "logs_dir", None)
            if logs_dir is not None:
                (logs_dir / "setup").mkdir(parents=True, exist_ok=True)
            self._deferred_shared_setup = True
            return
        self._deferred_shared_setup = False
        await super().setup(environment)

    _SHARED_VERSION_READ = (
        'shared_version=""; '
        'if [ -f "$shared_runtime/VERSION" ]; then '
        '  IFS= read -r shared_version < "$shared_runtime/VERSION" || true; '
        "fi; "
    )

    def _shared_runtime_bootstrap_command(self) -> str:
        """Verify the attached runtime and link its executables before the first Pi command."""
        version = str(self.version() or os.environ.get("PI_VERSION", "0.81.1"))
        version_q = shlex.quote(version)
        return (
            f"pi_version={version_q}; "
            "shared_runtime=/opt/runfield/toolkits/pi; "
            'mkdir -p /installed-agent "$HOME/.local/bin" "$HOME/.pi/agent" || exit $?; '
            'mkdir -p "/logs/agent" 2>/dev/null || echo "cannot create /logs/agent; pi log capture disabled" >&2; '
            f"{self._SHARED_VERSION_READ}"
            'if [ -x "$shared_runtime/bin/node" ] && [ -x "$shared_runtime/bin/pi" ] && '
            '   [ -n "$pi_version" ] && [ -f "$shared_runtime/VERSION" ] && '
            '   { [ "$shared_version" = "$pi_version" ] || [ "$shared_version" = "pi $pi_version" ]; }; then '
            '  ln -sf "$shared_runtime/bin/node" "$HOME/.local/bin/node" && '
            '  ln -sf "$shared_runtime/bin/pi" "$HOME/.local/bin/pi" || exit $?; '
            '  export PATH="$HOME/.local/bin:$shared_runtime/bin:$PATH"; '
            "else "
            '  echo "required shared Pi runtime is unavailable or has the wrong version: $pi_version" >&2; '
            "  exit 1; "
            "fi; "
            'printf "%s\\n" "$PI_MODELS_CONFIG" > "$HOME/.pi/agent/models.json" || exit $?; '
            'printf "%s\\n" "$PI_SETTINGS_CONFIG" > "$HOME/.pi/agent/settings.json" || exit $?; '
        )

    async def install(self, environment: BaseEnvironment) -> None:
        version = str(self.version() or os.environ.get("PI_VERSION", "0.81.1"))
        version_q = shlex.quote(version)
        shared_required = (
            "1"
            if os.environ.get("HARBOR_BACKEND_PREINSTALLED_AGENTS") == "1"
            else "0"
        )
        shared_runtime = (
            "/opt/runfield/toolkits/pi"
            if shared_required == "1"
            else '"${PI_SHARED_RUNTIME_DIR:-/opt/agent-fleet/runtime/pi}"'
        )
        await self.exec_as_agent(
            environment,
            command=(
                "set -euo pipefail; "
                'export PATH="$HOME/.local/bin:$PATH"; '
                f"pi_version={version_q}; "
                f"shared_required={shared_required}; "
                f"shared_runtime={shared_runtime}; "
                'cache_dir="${PI_CACHE_DIR:-/opt/tb-opik/python-wheels}"; '
                'pi_runtime_tar="${PI_RUNTIME_TAR_PATH:-$cache_dir/pi-runtime-${pi_version}.tar.gz}"; '
                'node_tar="${PI_NODE_RUNTIME_PATH:-$cache_dir/pi-node-runtime.tar.gz}"; '
                'mkdir -p "$HOME/.local/bin" "$HOME/.pi/agent"; '
                'mkdir -p "/logs/agent" 2>/dev/null || echo "cannot create /logs/agent; pi log capture disabled" >&2; '
                f"{self._SHARED_VERSION_READ}"
                'if [ -x "$shared_runtime/bin/node" ] && [ -x "$shared_runtime/bin/pi" ] && '
                '   [ -n "$pi_version" ] && [ -f "$shared_runtime/VERSION" ] && '
                '   { [ "$shared_version" = "$pi_version" ] || [ "$shared_version" = "pi $pi_version" ]; }; then '
                '  ln -sf "$shared_runtime/bin/node" "$HOME/.local/bin/node"; '
                '  ln -sf "$shared_runtime/bin/pi" "$HOME/.local/bin/pi"; '
                '  export PATH="$HOME/.local/bin:$shared_runtime/bin:$PATH"; '
                'elif [ "$shared_required" = 1 ]; then '
                '  echo "required shared Pi runtime is unavailable or has the wrong version: $pi_version" >&2; '
                '  exit 1; '
                'elif [ -f "$node_tar" ]; then '
                '  node_dir="$(mktemp -d /tmp/tb-pi-node-XXXXXX)"; '
                '  tar -xzf "$node_tar" -C "$node_dir"; '
                '  node_bin="$(find "$node_dir" -path "*/bin/node" -print -quit 2>/dev/null)"; '
                '  if [ -z "$node_bin" ]; then '
                "    echo 'cached Node runtime contains no node binary' >&2; "
                "    exit 1; "
                "  fi; "
                '  node_bin_dir="$(dirname "$node_bin")"; '
                '  ln -sf "$node_bin_dir/node" "$HOME/.local/bin/node"; '
                '  export PATH="$HOME/.local/bin:$node_bin_dir:$PATH"; '
                "fi; "
                'if ! command -v node >/dev/null 2>&1; then '
                "  echo 'Pi setup requires Node and the cached runtime is unavailable' >&2; "
                "  exit 1; "
                "fi; "
                "node_major=\"$(node -p 'process.versions.node.split(\".\")[0]' 2>/dev/null || true)\"; "
                'if [ -z "$node_major" ] || [ "$node_major" -lt 20 ]; then '
                '  echo "Pi setup requires Node 20 or newer (found $(node --version 2>/dev/null || echo unknown))" >&2; '
                "  exit 1; "
                "fi; "
                'if [ ! -x "$HOME/.local/bin/pi" ]; then '
                '  if [ ! -f "$pi_runtime_tar" ]; then '
                "    echo \"cached Pi runtime is unavailable: $pi_runtime_tar\" >&2; "
                "    exit 1; "
                "  fi; "
                '  tar -xzf "$pi_runtime_tar" -C "$HOME/.local"; '
                "fi; "
                'printf "%s\\n" "$PI_MODELS_CONFIG" > "$HOME/.pi/agent/models.json"; '
                'printf "%s\\n" "$PI_SETTINGS_CONFIG" > "$HOME/.pi/agent/settings.json"; '
                "pi --version"
            ),
        )
        self._deferred_shared_setup = False

    @with_prompt_template
    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        if not self.model_name or "/" not in self.model_name:
            raise ValueError("Model name must be in the format provider/model_name")

        provider, model = self.model_name.split("/", 1)
        if not provider or not model:
            raise ValueError("Model name must be in the format provider/model_name")

        env = dict(self._extra_env)
        env.setdefault("PI_OFFLINE", "1")

        skills_command = self._build_register_skills_command()
        if skills_command:
            await self.exec_as_agent(environment, command=skills_command, env=env)

        deferred_bootstrap = (
            self._shared_runtime_bootstrap_command()
            if getattr(self, "_deferred_shared_setup", False)
            else ""
        )

        await exec_logged_agent(
            self,
            environment,
            command=(
                'set -o pipefail; export PATH="$HOME/.local/bin:$PATH"; '
                f"{deferred_bootstrap}"
                "ext_args=(); "
                # Collect any bind-mounted Pi extensions inside the container:
                # the mount point ($PI_EXTENSION_DIR) exists only here, so the
                # -e flags cannot be built on the host.
                "if [[ -n \"${PI_EXTENSION_DIR:-}\" && -d \"$PI_EXTENSION_DIR\" ]]; then "
                '  for ext in "$PI_EXTENSION_DIR"/*.ts; do '
                '    [[ -f "$ext" ]] && ext_args+=( -e "$ext" ); '
                "  done; "
                "fi; "
                f"printf '%s' {shlex.quote(instruction)} | "
                "pi --print --mode json --no-session "
                f"--provider {shlex.quote(provider)} "
                f"--model {shlex.quote(model)} "
                '"${ext_args[@]:-}" '
                "2>&1 "
                "| { grep -v '\"type\":\"message_update\"' || true; } "
                f"| {{ if command -v stdbuf >/dev/null 2>&1; then "
                f"stdbuf -oL tee /logs/agent/{self._OUTPUT_FILENAME}; "
                f"else tee /logs/agent/{self._OUTPUT_FILENAME}; fi }}"
            ),
            env=env,
        )
        if deferred_bootstrap:
            self._deferred_shared_setup = False
