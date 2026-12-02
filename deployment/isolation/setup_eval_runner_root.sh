#!/usr/bin/env bash
# Minimal, auditable one-time OS UID isolation setup for Chapter 3 multi-harness evaluation.
# Run once with sudo on tencent_agent_4c8g:
#   sudo bash /home/agent/workspace/graduation-projects/PrincipiaBlastFoam-DSH/deployment/isolation/setup_eval_runner_root.sh
set -euo pipefail

# 1. Lock /home/agent to 0700 so unprivileged eval_runner has zero access to private keys, configs, or DSH git workspace
chmod 0700 /home/agent

# 2. Create unprivileged account `eval_runner` with no sudo/wheel/agent group membership
if ! id -u eval_runner >/dev/null 2>&1; then
    useradd -m -s /bin/bash eval_runner
fi
chmod 0700 /home/eval_runner

# 3. Stage read-only runtime & code mirrors under /opt/c3-eval-runtime and /opt/c3-public-blastfoam-kg
mkdir -p /opt/c3-eval-runtime /opt/c3-public-blastfoam-kg /var/tmp/c3-eval-runs
chmod 1777 /var/tmp/c3-eval-runs
rsync -a --delete /home/agent/workspace/runtime/ /opt/c3-eval-runtime/runtime/
rsync -a --delete /home/agent/workspace/.venv/ /opt/c3-eval-runtime/venv/
rsync -a --delete --exclude='.git' /home/agent/workspace/deepseek-harness/ /opt/c3-eval-runtime/deepseek-harness/
rsync -a --delete --exclude='.git' --exclude='outputs' /home/agent/workspace/graduation-projects/PrincipiaBlastFoam-DSH/ /opt/c3-eval-runtime/principia-app/
cp -f /home/agent/workspace/graduation-projects/PrincipiaBlastFoam-DSH/docs/public_blastfoam_kg_snapshot.json /opt/c3-public-blastfoam-kg/public_blastfoam_kg_snapshot.json
chown -R root:root /opt/c3-eval-runtime /opt/c3-public-blastfoam-kg
chmod -R a+rX /opt/c3-eval-runtime /opt/c3-public-blastfoam-kg

# 4. Allow `agent` exclusively to spawn/clean isolated evaluation tasks as `eval_runner` without password prompt
cat > /etc/sudoers.d/90-c3-agent-eval-runner <<'SUDO'
agent ALL=(eval_runner) NOPASSWD: ALL
SUDO
chmod 0440 /etc/sudoers.d/90-c3-agent-eval-runner
visudo -cf /etc/sudoers.d/90-c3-agent-eval-runner

# 5. Compatibility symlink /data/OpenFOAM -> /opt/OpenFOAM
if [ ! -e /data/OpenFOAM ]; then
    mkdir -p /data
    ln -s /opt/OpenFOAM /data/OpenFOAM
fi

echo "SUCCESS: eval_runner UID=$(id -u eval_runner) isolated; /home/agent locked 0700; /opt/c3-eval-runtime synced."
