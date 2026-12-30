"""Initialize the bundled KiCad 10 profile before starting an editor."""
import json
import os
import shutil
from pathlib import Path


def _read(path):
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(value, dict):
            raise ValueError('expected an object')
        return value
    except (ValueError, UnicodeError) as exc:
        raise RuntimeError(f'KiCad 配置无法读取，请检查 {path}') from exc


def _write(path, value):
    if path.exists() and _read(path) == value:
        return
    temporary = path.with_suffix('.json.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    os.replace(temporary, path)


def prepare_profile(config_home, runtime):
    # KICAD_CONFIG_HOME is the parent; KiCad itself appends its settings version.
    directory = Path(config_home) / '10.0'
    runtime = Path(runtime)
    directory.mkdir(parents=True, exist_ok=True)
    common_path = directory / 'kicad_common.json'
    common = _read(common_path)
    common.setdefault('meta', {}).setdefault('version', 6)
    appearance = common.setdefault('appearance', {})
    marker = directory / 'yolopcb-profile.json'
    previous = _read(marker)
    if (not previous and appearance.get('app_theme') == 1) or (previous.get('appearance_default') == 'light' and appearance.get('app_theme') == 0):
        # Remove prior workbench-forced themes once. AUTO (2) is KiCad's own
        # default; canvas and layer colors are not changed.
        appearance['app_theme'] = 2
    appearance.setdefault('app_theme', 2)
    common.setdefault('environment', {}).setdefault('vars', {})
    common.setdefault('api', {}).update(enable_server=True, interpreter_path=str(runtime / 'bin/pythonw.exe'))
    # KiCad 10 STARTWIZARD_PROVIDER_PRIVACY::NeedsUserInput checks these fields.
    # Record the workbench defaults once; do not enable data collection or replace user choices.
    common.setdefault('do_not_show_again', {}).update(update_check_prompt=True, data_collection_prompt=True)
    _write(common_path, common)
    _write(marker, {'version': 2, 'appearance_default': 'native'})

    manager_path = directory / 'kicad.json'
    manager = _read(manager_path)
    manager.setdefault('meta', {}).setdefault('version', 0)
    manager.setdefault('system', {}).setdefault('check_for_kicad_updates', False)
    manager.setdefault('pcm', {}).setdefault('check_for_updates', False)
    _write(manager_path, manager)

    pcb_path = directory / 'pcbnew.json'
    if not pcb_path.exists():
        _write(pcb_path, {'window': {'size_x': 1400, 'size_y': 900}})
    for name in ('fp-lib-table', 'sym-lib-table'):
        target = directory / name
        if not target.exists():
            shutil.copy2(runtime / 'share/kicad/template' / name, target)
    design_blocks = directory / 'design-block-lib-table'
    if not design_blocks.exists():
        design_blocks.write_text('(design_block_lib_table (version 7))\n', encoding='utf-8')
    return directory
