"""Fixed RL phase budgets for the pinned Harbor runner."""

import os


def set_agent_timeout(config, seconds):
    maximum = config.agent.max_timeout_sec
    if maximum is not None and seconds > maximum:
        raise ValueError("agent_timeout_sec exceeds the worker's max_timeout_sec")
    config.agent.override_timeout_sec = seconds
    config.agent_timeout_multiplier = 1.0


def apply_build_timeout(trial, seconds):
    # Harbor exposes only a build multiplier. Set the effective duration on the
    # individual trial after Harbor initializes its independent deadlines.
    if seconds is not None:
        trial._environment_build_timeout_sec = seconds


def install_process_timeouts():
    """Apply budgets in a subprocess worker, where Harbor CLI constructs the trial."""
    build = os.environ.get("FLEET_TRIAL_BUILD_TIMEOUT_SEC")
    agent = os.environ.get("FLEET_TRIAL_AGENT_TIMEOUT_SEC")
    if not (build or agent):
        return

    from importlib.util import find_spec
    if find_spec("harbor") is None:  # The launcher also invokes system Python for helper commands.
        return
    from harbor.trial.trial import Trial

    initialize = Trial._init_timeouts

    def init_timeouts(trial):
        if agent:
            set_agent_timeout(trial.config, int(agent))
        initialize(trial)
        apply_build_timeout(trial, int(build) if build else None)

    Trial._init_timeouts = init_timeouts
