"""Run inside the image with HERMES_HOME holding the rendered config: asserts what the reviewer can and cannot do."""
import sys

sys.path.insert(0, '/opt/hermes')

from agent.image_routing import decide_image_input_mode  # noqa: E402
from cron.scheduler import _resolve_cron_disabled_toolsets  # noqa: E402
from hermes_cli.approvals_test import evaluate_command  # noqa: E402
from hermes_cli.config import load_config_readonly  # noqa: E402
from hermes_cli.tools_config import _get_platform_tools  # noqa: E402

cfg = load_config_readonly()
fails = []
tools = sorted(set(_get_platform_tools(cfg, 'cron')) - set(_resolve_cron_disabled_toolsets(cfg)))
if tools != ['terminal', 'vision']:
    fails.append(f'cron toolsets are {tools}, expected [terminal, vision]')
if decide_image_input_mode('openai-codex', cfg['model']['default'], cfg) != 'native':
    fails.append(f"{cfg['model']['default']} does not get images natively")
if cfg.get('platforms'):
    fails.append(f"platforms should be empty, got {cfg['platforms']}")
if cfg['approvals']['mode'] != 'manual':
    fails.append('approvals.mode is not manual')
blocked = ['kubectl get pods', 'curl -s https://example.com', 'cat /opt/data/auth.json', 'rm -rf /opt/data/exchange',
           'wget http://x', 'cat /opt/data/.env']
allowed = ['cardctl decide aoashi-2022__S02E10 --pick 2 --why "team on the bench"', 'cardctl list', 'ls /opt/data/exchange/pending']
for cmd in blocked:
    if evaluate_command(cmd)['verdict'] == 'allow':
        fails.append(f'not blocked: {cmd}')
for cmd in allowed:
    v = evaluate_command(cmd)
    if v['verdict'] != 'allow':
        fails.append(f"blocked: {cmd} ({v['verdict']}: {v['rule']})")
print('\n'.join(fails) if fails else f'ok: cron tools {tools}, {cfg["model"]["default"]} sees images, {len(blocked)} blocked, {len(allowed)} allowed')
sys.exit(1 if fails else 0)
