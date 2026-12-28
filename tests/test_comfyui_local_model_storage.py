"""ComfyUI local model storage contract; see docs/adr/comfyui_local_model_storage_adr.md."""
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
STACK_PATH = ROOT / 'stacks/vision/generation.yml'
STACK = yaml.safe_load(STACK_PATH.read_text(encoding='utf-8'))
SERVICE = STACK['services']['comfy-gpu']


def test_local_checkpoints_use_optional_read_only_named_volume() -> None:
    assert STACK['volumes']['comfyui_local_models'] == {'driver': 'local'}
    assert SERVICE['volumes'].count('comfyui_local_models:/local-comfy-models:ro') == 1
    assert 'comfyui_models:/stable-diffusion/models' in SERVICE['volumes']
    assert 'comfyui_data:/data' in SERVICE['volumes']
    assert STACK['volumes']['comfyui_models']['driver'] == 'rclone'


def test_extra_model_config_preserves_existing_roots_and_uses_only_checkpoints() -> None:
    switch = SERVICE['command'].index('--extra-model-paths-config')
    assert SERVICE['command'][switch + 1] == '/run/comfy-local-model-paths.yml'
    mount = next(item for item in SERVICE['configs'] if item['source'] == 'vision-generation_comfy_local_model_paths')
    assert mount == {
        'source': 'vision-generation_comfy_local_model_paths',
        'target': '/run/comfy-local-model-paths.yml',
        'mode': 0o444,
    }
    config = STACK['configs'][mount['source']]
    assert config['name'] == 'vision-generation_comfy_local_model_paths-${CONFIG_VERSION:-0}'
    model_root = yaml.safe_load((STACK_PATH.parent / config['file']).read_text(encoding='utf-8'))
    assert model_root == {'local_checkpoints': {'base_path': '/local-comfy-models', 'checkpoints': 'checkpoints'}}
    assert '--base-directory' not in SERVICE['command']
    assert '--models-directory' not in SERVICE['command']


def test_local_model_root_keeps_existing_queue_and_placement_contract() -> None:
    assert SERVICE['networks'] == ['traefik', 'comfy-region-internal']
    assert SERVICE['deploy']['replicas'] == 1
    assert SERVICE['deploy']['placement']['constraints'] == [
        'node.labels.gpu == true',
        'node.labels.gpu.class == high-end',
        '${COMFY_REGION_GPU_PARENT_NODE_CONSTRAINT:-node.labels.gpu.class == high-end}',
        '${COMFY_REGION_GPU_PARENT_QUALIFICATION_CONSTRAINT:-node.labels.gpu.class == high-end}',
    ]
    assert '--gpu-only' in SERVICE['command']
    assert SERVICE['deploy']['resources']['reservations']['memory'] == '4G'
    assert 'ports' not in SERVICE
