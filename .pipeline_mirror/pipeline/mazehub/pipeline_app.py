import os
import sys
import re
import json
import subprocess
import time
import platform
import urllib.request
from pathlib import Path

APP_VERSION = "0.15.2"


def _get_display_name():
    if platform.system() == 'Windows':
        try:
            import ctypes
            import ctypes.wintypes
            size = ctypes.wintypes.DWORD()
            ctypes.windll.secur32.GetUserNameExW(3, None, ctypes.byref(size))
            if size.value > 0:
                buf = ctypes.create_unicode_buffer(size.value)
                ctypes.windll.secur32.GetUserNameExW(3, buf, ctypes.byref(size))
                if buf.value:
                    return buf.value
        except Exception:
            pass
        return os.environ.get('USERNAME', 'unknown')
    return os.environ.get('USER', os.environ.get('USERNAME', 'unknown'))


def convert_exr_to_png(exr_path, png_path, max_size=512):
    try:
        import OpenEXR
        import Imath
    except ImportError:
        return False
    try:
        from PIL import Image
        import numpy as np

        exr = OpenEXR.InputFile(str(exr_path))
        header = exr.header()
        dw = header['dataWindow']
        width = dw.max.x - dw.min.x + 1
        height = dw.max.y - dw.min.y + 1

        channel_names = list(header['channels'].keys())
        if 'A' in channel_names:
            channels = ['R', 'G', 'B', 'A']
        elif all(c in channel_names for c in ['R', 'G', 'B']):
            channels = ['R', 'G', 'B']
        elif len(channel_names) >= 3:
            channels = channel_names[:3]
        else:
            channels = channel_names[:1]

        pixel_type = Imath.PixelType(Imath.PixelType.FLOAT)
        channel_data = []
        for ch in channels:
            raw = exr.channel(ch, pixel_type)
            arr = np.frombuffer(raw, dtype=np.float32)
            channel_data.append(arr.reshape(height, width))
        exr.close()

        img_array = np.stack(channel_data, axis=-1)
        img_array = np.clip(img_array, 0, None)

        # Apply sRGB OETF (linear to sRGB)
        srgb = np.where(
            img_array <= 0.0031308,
            img_array * 12.92,
            1.055 * np.power(img_array, 1.0 / 2.4) - 0.055
        )
        srgb = np.clip(srgb, 0, 1)
        img_array = (srgb * 255).astype(np.uint8)

        if img_array.shape[-1] == 4:
            img = Image.fromarray(img_array, 'RGBA')
        else:
            img = Image.fromarray(img_array[:, :, :3], 'RGB')

        if max(width, height) > max_size:
            img.thumbnail((max_size, max_size), Image.LANCZOS)

        img.save(str(png_path), 'PNG')
        return True
    except Exception as e:
        import traceback
        traceback.print_exc()
        return False


APP_FILE_EXTENSIONS = {
    'Houdini': ['.hip', '.hipnc', '.hiplc'],
    'NukeX': ['.nk'],
    'Maya': ['.ma', '.mb'],
    'Blender': ['.blend'],
    'Mari': ['.mri', '.mra', '.mfb'],
    'SubstancePainter': ['.spp'],
    'Zbrush': ['.ztl', '.zbp'],
    'Photoshop': ['.psd', '.psb'],
    'USD': ['.usd', '.usda', '.usdc', '.usdz'],
}


def _version_key(text):
    parts = []
    for chunk in str(text or '').strip().lstrip('vV').replace('-', '.').replace('+', '.').split('.'):
        digits = ''
        for ch in chunk:
            if ch.isdigit():
                digits += ch
            else:
                break
        parts.append(int(digits) if digits else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:4])


def _tree_version(path):
    try:
        text = (path / 'pipeline_app.py').read_text(encoding='utf-8', errors='ignore')
    except OSError:
        return None
    match = re.search(r'APP_VERSION\s*=\s*["\']([^"\']+)["\']', text)
    return match.group(1) if match else None


def _app_dir():
    if getattr(sys, 'frozen', False):
        exe_dir = Path(sys.executable).resolve().parent
        meipass = Path(getattr(sys, '_MEIPASS', '')) if getattr(sys, '_MEIPASS', '') else None
        candidates = [
            exe_dir / 'mazehub',
            exe_dir / 'pipeline' / 'mazehub',
            exe_dir / '_internal' / 'pipeline' / 'mazehub',
            exe_dir / '_internal' / 'mazehub',
            exe_dir,
        ]
        if meipass:
            candidates += [
                meipass / 'pipeline' / 'mazehub',
                meipass / 'mazehub',
            ]
        valid = [p for p in candidates
                 if p.exists() and (p / 'pipeline_app.py').exists()
                 and (p / 'pipeline_gui.py').exists()]
        best = None
        best_version = None
        for p in valid:
            version = _version_key(_tree_version(p))
            if best is None or version > best_version:
                best = p
                best_version = version
        if best is not None:
            return best
        return exe_dir
    return Path(__file__).resolve().parent


def find_pipeline_dir():
    app_dir = _app_dir()
    if app_dir.name == 'mazehub':
        app_dir = app_dir.parent
    if getattr(sys, 'frozen', False):
        meipass = Path(getattr(sys, '_MEIPASS', '')) if getattr(sys, '_MEIPASS', '') else None
        if meipass:
            try:
                app_dir.resolve().relative_to(meipass.resolve())
                return Path(sys.executable).resolve().parent
            except ValueError:
                pass
    return app_dir


def find_project_root():
    from settings import resolve_project_root
    resolved = resolve_project_root()
    if resolved:
        return resolved

    if getattr(sys, 'frozen', False):
        return None

    this_dir = _app_dir()

    for parent in [this_dir] + list(this_dir.parents):
        root_marker = parent / 'pipeline' / 'mazehub' / 'apps.json'
        mirror_marker = parent / '.pipeline_mirror' / 'pipeline' / 'mazehub' / 'apps.json'
        if root_marker.exists() or mirror_marker.exists():
            return parent

    if this_dir.name == 'mazehub' and this_dir.parent.name == 'pipeline':
        return this_dir.parent.parent

    return this_dir


SHOT_META_FILENAME = '_metadata.json'

DEFAULT_SHOT_META = {
    'frame_range': '1001-1240',
    'frame_rate': '24',
    'date': '',
    'focal_length': '50mm',
    'iso': '800',
    'nd_filter': '6',
    'light_rig': '',
    'description': '',
}


def read_shot_meta(shot_path):
    meta_path = Path(shot_path) / SHOT_META_FILENAME
    if meta_path.exists():
        try:
            with open(meta_path) as f:
                stored = json.load(f)
        except (OSError, ValueError):
            stored = {}
        if isinstance(stored, dict):
            result = dict(DEFAULT_SHOT_META)
            result.update(stored)
            return result
    return dict(DEFAULT_SHOT_META)


def write_shot_meta(shot_path, metadata):
    meta_path = Path(shot_path) / SHOT_META_FILENAME
    clean = {k: metadata.get(k, '') for k in DEFAULT_SHOT_META}
    with open(meta_path, 'w') as f:
        json.dump(clean, f, indent=2)


LIGHT_RIG_META_FILENAME = '_metadata.json'

DEFAULT_LIGHT_RIG_META = {
    'name': '',
    'date': '',
    'time_of_day': '',
    'lighting_description': '',
    'hdri_path': '',
    'photogrammetry_path': '',
    'usd_scene_path': '',
    'nuke_path': '',
    'houdini_path': '',
}


def read_light_rig_meta(rig_path):
    meta_path = Path(rig_path) / LIGHT_RIG_META_FILENAME
    if meta_path.exists():
        try:
            with open(meta_path) as f:
                stored = json.load(f)
        except (OSError, ValueError):
            stored = {}
        if isinstance(stored, dict):
            result = dict(DEFAULT_LIGHT_RIG_META)
            result.update(stored)
            return result
    return dict(DEFAULT_LIGHT_RIG_META)


def write_light_rig_meta(rig_path, metadata):
    meta_path = Path(rig_path) / LIGHT_RIG_META_FILENAME
    clean = {k: metadata.get(k, '') for k in DEFAULT_LIGHT_RIG_META}
    with open(meta_path, 'w') as f:
        json.dump(clean, f, indent=2)


def list_light_rigs(project_root):
    lightrigs_dir = Path(project_root) / 'lightrigs'
    if not lightrigs_dir.exists():
        return []
    return sorted([
        d.name for d in lightrigs_dir.iterdir()
        if d.is_dir() and not d.name.startswith('_')
    ])


ASSET_META_FILENAME = '_metadata.json'

DEFAULT_ASSET_META = {
    'display_name': '',
    'folder_name': '',
}


def read_asset_meta(asset_path):
    meta_path = Path(asset_path) / ASSET_META_FILENAME
    if meta_path.exists():
        with open(meta_path) as f:
            stored = json.load(f)
            result = dict(DEFAULT_ASSET_META)
            result.update(stored)
            return result
    name = Path(asset_path).name
    return {'display_name': name, 'folder_name': name}


def write_asset_meta(asset_path, metadata):
    meta_path = Path(asset_path) / ASSET_META_FILENAME
    clean = {k: metadata.get(k, '') for k in DEFAULT_ASSET_META}
    with open(meta_path, 'w') as f:
        json.dump(clean, f, indent=2)


PRODUCTION_FILENAME = '_production.json'

PRODUCTION_STATUSES = ['Not started', 'Work in progress', 'Pending review', 'Finished']
PRODUCTION_VALUES = {'Not started': 0, 'Work in progress': 50, 'Pending review': 50, 'Finished': 100}

ASSET_CATEGORIES = {
    'Modelling': 'core',
    'Texturing': 'core',
    'Lookdev': 'core',
    'Rigging': 'optional',
    'Groom': 'optional',
    'FX Prep': 'optional',
}

SHOT_CATEGORIES = ['Tracking', 'Paint & Roto', 'Animation', 'FX', 'Lighting', 'Rendering', 'Compositing', 'Colour Grading']


def read_production(item_path):
    prod_path = Path(item_path) / PRODUCTION_FILENAME
    if prod_path.exists():
        with open(prod_path, 'r') as f:
            return json.load(f)
    return {}


def write_production(item_path, data):
    prod_path = Path(item_path) / PRODUCTION_FILENAME
    with open(prod_path, 'w') as f:
        json.dump(data, f, indent=2)


def production_score(data):
    values = [PRODUCTION_VALUES.get(v, 0) for v in data.values() if v != 'Not applicable']
    if not values:
        return ''
    return f'{round(sum(values) / len(values))}%'


def _env_ref(root_var):
    if platform.system() == 'Windows':
        return f'%{root_var}%'
    return f'${root_var}'


def _resolve_ref(value, project_root):
    if platform.system() == 'Windows':
        expanded = value.replace(f'%MAZE_PROJECT_ROOT%', str(project_root))
    else:
        expanded = value.replace(f'$MAZE_PROJECT_ROOT', str(project_root))
    # Normalize path separators
    expanded = expanded.replace('/', os.sep).replace('\\', os.sep)
    return expanded


def setup_environment(project_root, pipeline_dir=None):
    if pipeline_dir is None:
        pipeline_dir = find_pipeline_dir()
    root = str(Path(project_root))
    ROOT_VAR = 'MAZE_PROJECT_ROOT'
    ref = _env_ref(ROOT_VAR)
    project_pipeline = Path(root) / 'pipeline'

    ref_vars = {
        ROOT_VAR: root,
        'MZE': root,
        'MAZE_PROJECT': Path(root).name,
        'MAZE_PIPELINE': str(Path(pipeline_dir)),
        'MAZE_PROJECT_PIPELINE': (
            str(project_pipeline) if project_pipeline.is_dir() else ''),
        'MAZE_ASSETS': f'{ref}/asset',
        'MAZE_SEQUENCES': f'{ref}/sequence',
        'MAZE_ONSET': f'{ref}/onset',
        'MAZE_IO': f'{ref}/IO',
        'MAZE_DEVELOPMENT': f'{ref}/development',
        'MAZE_RND': f'{ref}/rnd',
        'MAZE_MISC': f'{ref}/MISC',
    }

    for key, value in ref_vars.items():
        resolved = _resolve_ref(value, project_root) if key != ROOT_VAR else value
        os.environ[key] = resolved

    return ref_vars


APP_CONTEXT_ENV = {
    'Houdini': {
        'HOUDINI_JOB': '{context_path}/houdini',
        'JOB': '{context_path}/houdini',
    },
    'Maya': {
        'MAYA_PROJECT': '{context_path}/maya',
    },
    'NukeX': {},
    'Blender': {},
    'Mari': {},
    'SubstancePainter': {},
    'Zbrush': {},
    'Photoshop': {},
    'USD': {},
}


def _parse_frame_range(value):
    parts = str(value or '').split('-')
    if len(parts) < 2:
        return '', ''
    try:
        return str(int(float(parts[0].strip()))), str(int(float(parts[1].strip())))
    except ValueError:
        return '', ''


def _parse_frame_rate(value):
    try:
        fps = int(round(float(str(value).strip())))
    except ValueError:
        return ''
    return str(fps) if fps > 0 else ''


def build_context_env(context, project_root, pipeline_dir=None):
    if not context:
        return {}
    if pipeline_dir is None:
        pipeline_dir = find_pipeline_dir()
    ctx_path = Path(context['path'])
    project_pipeline = Path(project_root) / 'pipeline'
    env = {
        'MAZE_CONTEXT_TYPE': context['type'],
        'MAZE_CONTEXT_NAME': context['name'],
        'MAZE_CONTEXT_PATH': str(ctx_path),
        'PIPELINE_DIR': str(Path(pipeline_dir)),
        'MAZE_PROJECT_PIPELINE': (
            str(project_pipeline) if project_pipeline.is_dir() else ''),
        'START_FRAME': '',
        'END_FRAME': '',
        'FRAME_RATE': '',
        'MAZE_LIGHT_RIG_HDRI': '',
        'MAZE_LIGHT_RIG_PHOTOGRAWMETRY': '',
        'MAZE_LIGHT_RIG_USD': '',
        'MAZE_LIGHT_RIG_NUKE': '',
        'MAZE_LIGHT_RIG_HOUDINI': '',
    }

    if context['type'] == 'shot':
        meta = read_shot_meta(ctx_path)
        env['START_FRAME'], env['END_FRAME'] = _parse_frame_range(
            meta.get('frame_range', ''))
        env['FRAME_RATE'] = _parse_frame_rate(meta.get('frame_rate', ''))
    elif context['type'] == 'light_rig':
        meta = read_light_rig_meta(ctx_path)
        env['MAZE_LIGHT_RIG_HDRI'] = meta.get('hdri_path', '')
        env['MAZE_LIGHT_RIG_PHOTOGRAWMETRY'] = meta.get('photogrammetry_path', '')
        env['MAZE_LIGHT_RIG_USD'] = meta.get('usd_scene_path', '')
        env['MAZE_LIGHT_RIG_NUKE'] = meta.get('nuke_path', '')
        env['MAZE_LIGHT_RIG_HOUDINI'] = meta.get('houdini_path', '')

    env['JOB'] = str(ctx_path)
    env['HOUDINI_JOB'] = str(ctx_path)

    app_env = APP_CONTEXT_ENV.get(context.get('app_name', ''), {})
    for key, template in app_env.items():
        resolved = template.format(
            context_path=str(ctx_path),
            project_root=str(project_root),
        )
        env[key] = resolved
    return env


def load_apps_config():
    config_path = _app_dir() / 'apps.json'
    if config_path.exists():
        with open(config_path) as f:
            return json.load(f)
    return {}


def save_apps_config(config):
    config_path = _app_dir() / 'apps.json'
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with open(config_path, 'w') as f:
        json.dump(config, f, indent=4)


def resolve_app_exe(config, version_key=None):
    """Resolve the exe path for an app config, using the given version or the default."""
    versions = config.get('versions', {})
    if not versions:
        return ''
    if version_key and version_key in versions:
        ver = versions[version_key]
        return ver.get('exe', '') if isinstance(ver, dict) else ''
    default = config.get('default_version', '')
    if default and default in versions:
        ver = versions[default]
        return ver.get('exe', '') if isinstance(ver, dict) else ''
    first = next(iter(versions.values()))
    return first.get('exe', '') if isinstance(first, dict) else ''


def _houdini_install_dirs(ver=''):
    system = platform.system()
    roots = []
    if system == 'Windows':
        for base in (os.environ.get('PROGRAMFILES', r'C:\Program Files'),
                     os.environ.get('PROGRAMFILES(X86)', r'C:\Program Files (x86)')):
            sidefx = Path(base) / 'Side Effects Software'
            if sidefx.is_dir():
                roots.append(sidefx)
    elif system == 'Darwin':
        roots.append(Path('/Applications'))
    else:
        roots.extend([Path('/opt'), Path('/usr/local')])

    if system in ('Windows', 'Darwin'):
        patterns = ([f'Houdini {ver}*'] if ver else []) + ['Houdini*']
    else:
        patterns = ([f'hfs{ver}*', f'houdini{ver}*'] if ver else []) + ['hfs*', 'houdini*']

    seen = set()
    dirs = []
    for pattern in patterns:
        for root in roots:
            try:
                hits = sorted(root.glob(pattern), reverse=True)
            except OSError:
                hits = []
            for d in hits:
                if d not in seen:
                    seen.add(d)
                    dirs.append(d)
    return dirs


def resolve_mplay(config):
    """Locate mplay for the default Houdini installation in an app config.

    Order: mplay next to the default version's exe, then the default
    version's install folder, then any installed Houdini, then $HFS."""
    name = 'mplay.exe' if platform.system() == 'Windows' else 'mplay'
    exe = resolve_app_exe(config)
    if exe:
        candidate = Path(exe).parent / name
        if candidate.exists():
            return str(candidate)
    versions = config.get('versions', {}) or {}
    ver = config.get('default_version', '') or next(iter(versions), '')
    for d in _houdini_install_dirs(ver):
        if platform.system() == 'Darwin':
            candidate = d / 'Frameworks' / 'Houdini.framework' / 'Versions' / 'Current' / 'Resources' / 'bin' / name
        else:
            candidate = d / 'bin' / name
        if candidate.exists():
            return str(candidate)
    hfs = os.environ.get('HFS')
    if hfs:
        candidate = Path(hfs) / 'bin' / name
        if candidate.exists():
            return str(candidate)
    return ''


def list_apps(apps_config):
    if not apps_config:
        print('  No applications configured.')
        return
    print()
    for name, cfg in apps_config.items():
        print(f'    {name:20s}  {cfg["display_name"]}')


def launch_app(apps_config, app_name, pipeline_dir):
    cfg = apps_config.get(app_name)
    if not cfg:
        print(f'  Unknown application: {app_name}')
        return

    exec_path = pipeline_dir / cfg['subdir'] / cfg['executable']
    if not exec_path.exists():
        print(f'  Executable not found: {exec_path}')
        return

    print(f'  Launching {cfg["display_name"]}...')
    try:
        if platform.system() == 'Windows':
            subprocess.Popen([str(exec_path)], shell=True)
        elif platform.system() == 'Darwin':
            subprocess.Popen(['open', str(exec_path)])
        else:
            subprocess.Popen(['xdg-open', str(exec_path)])
    except Exception as e:
        print(f'  Failed to launch: {e}')


def find_project_files(project_root, apps_config):
    results = {}
    for app_name in apps_config:
        extensions = APP_FILE_EXTENSIONS.get(app_name, [])
        if not extensions:
            continue
        found = set()
        for ext in extensions:
            for f in sorted(project_root.rglob(f'*{ext}')):
                parts = f.relative_to(project_root).parts
                if any(p.startswith('.') or p == '__pycache__' or p == '.venv' for p in parts):
                    continue
                found.add(f)
        if found:
            results[app_name] = sorted(found)[:20]
    return results


USD_EXTENSIONS = {'.usd', '.usda', '.usdc'}


def discover_usd_files(shot_path):
    usd_dir = Path(shot_path) / 'houdini' / 'USD'
    if not usd_dir.exists():
        return []
    return sorted(
        f for f in usd_dir.iterdir()
        if f.is_file() and f.suffix.lower() in USD_EXTENSIONS
    )


IMAGE_EXTENSIONS = {'.exr', '.png', '.tiff', '.tif', '.jpeg', '.jpg', '.dpx', '.pic', '.mov', '.mp4'}
VIDEO_EXTENSIONS = {'.mov', '.mp4'}


def _clean_stem(stem):
    removed = []
    m = re.search(r'[\s_-]*WINDOWS-[A-Za-z0-9]+', stem)
    if m:
        removed.append(m.group().lstrip(' _-'))
    stem = re.sub(r'[\s_-]*WINDOWS-[A-Za-z0-9]+', '', stem)
    m = re.search(r'[\s_-]*MAC-[A-Za-z0-9]+', stem)
    if m:
        removed.append(m.group().lstrip(' _-'))
    stem = re.sub(r'[\s_-]*MAC-[A-Za-z0-9]+', '', stem)
    m = re.search(r'[\s_-]*Linux-[A-Za-z0-9]+', stem)
    if m:
        removed.append(m.group().lstrip(' _-'))
    stem = re.sub(r'[\s_-]*Linux-[A-Za-z0-9]+', '', stem)
    m = re.search(r'[\s_-]*[A-Za-z0-9]{8,}$', stem)
    if m:
        removed.append(m.group().lstrip(' _-'))
    stem = re.sub(r'[\s_-]*[A-Za-z0-9]{8,}$', '', stem)
    stem = stem.rstrip(' -_')
    return stem, removed


def _normalize_stem(stem):
    stem, _ = _clean_stem(stem)
    stem = re.sub(r'_\d{4,}$', '', stem)
    stem = stem.rstrip('_')
    return stem


def _normalize_stem_nuke(stem):
    stem, _ = _clean_stem(stem)
    stem = re.sub(r'\.\d{4,}$', '', stem)
    stem = re.sub(r'_\d{4,}$', '', stem)
    stem = stem.rstrip('_')
    return stem


def _extract_prefix(stem):
    m = re.match(r'^(.*?)_\d{4,}$', stem)
    if m:
        return m.group(1) + '_'
    return stem + '_'


def discover_image_sequences(shot_path):
    render_subdirs = [
        ('houdini', Path(shot_path) / 'houdini' / 'render'),
        ('blender', Path(shot_path) / 'blender' / 'render'),
        ('maya', Path(shot_path) / 'maya' / 'images'),
        ('nuke', Path(shot_path) / 'nuke' / 'render'),
    ]
    from collections import defaultdict
    sequences = defaultdict(list)
    software_map = {}
    FORMAT_DIRS = {'exr', 'png', 'jpg', 'jpeg', 'tiff', 'tif', 'dpx', 'pic'}
    for software, render_dir in render_subdirs:
        if not render_dir.exists():
            continue
        for f in render_dir.rglob('*'):
            if f.is_file() and f.suffix.lower() in IMAGE_EXTENSIONS:
                sequences[f.parent].append(f)
                software_map[f.parent] = software
    merged = defaultdict(list)
    merged_software = {}
    for folder, files in sequences.items():
        if folder.name.lower() in FORMAT_DIRS and folder.parent is not None:
            key = folder.parent
        else:
            key = folder
        merged[key].extend(files)
        merged_software[key] = software_map.get(folder, 'unknown')
    sequences = merged
    software_map = merged_software
    results = []
    for folder in sorted(sequences):
        files = sorted(sequences[folder])
        rel = folder.relative_to(shot_path)
        software = software_map.get(folder, rel.parts[0] if rel.parts else 'unknown')
        version = None
        for part in rel.parts:
            m = re.search(r'_v(\d+)', part)
            if m:
                version = f'v{m.group(1)}'
                break
        if version is None:
            for f in files:
                m = re.search(r'_v(\d+)', f.stem)
                if m:
                    version = f'v{m.group(1)}'
                    break
        if version is None:
            version = ''
        video_files = [f for f in files if f.suffix.lower() in VIDEO_EXTENSIONS]
        for f in video_files:
            _, removed = _clean_stem(f.stem)
            v_warn = None
            if removed:
                v_warn = 'Duplicate files detected'
            file_version = version
            m = re.search(r'_v(\d+)', f.stem)
            if m:
                file_version = f'v{m.group(1)}'
            v_display = f.stem
            v_display = re.sub(r'_v\d+', '', v_display).rstrip('_')
            if not v_display:
                v_display = folder.name
            results.append({
                'pattern': str(f),
                'prefix': v_display,
                'folder': folder,
                'software': software,
                'version': file_version,
                'format': f.suffix.lstrip('.').upper(),
                'count': 1,
                'pad': 0,
                'first_frame': f.name,
                'last_frame': f.name,
                'warning': v_warn,
            })
        files = [f for f in files if f.suffix.lower() not in VIDEO_EXTENSIONS]
        if len(files) < 2:
            continue
        raw_stems = [f.stem for f in files]
        if software == 'nuke':
            cleaned = [_normalize_stem_nuke(s) for s in raw_stems]
        else:
            cleaned = [_normalize_stem(s) for s in raw_stems]
        unique = sorted(set(cleaned))
        ext = files[0].suffix
        groups = defaultdict(list)
        removed_by_group = defaultdict(list)
        all_digits = all(re.match(r'^\d+$', s) for s in cleaned)
        has_mixed_exts = len(set(f.suffix for f in files)) > 1
        for s, f in zip(cleaned, files):
            _, removed = _clean_stem(f.stem)
            if all_digits:
                group_key = ('', f.suffix) if has_mixed_exts else ''
            else:
                group_key = (s, f.suffix) if has_mixed_exts else s
            groups[group_key].append(f)
            removed_by_group[group_key].append((f, tuple(removed)))
        for group_key, group_files in sorted(groups.items()):
            if len(group_files) < 2:
                continue
            norm_stem = group_key[0] if isinstance(group_key, tuple) else group_key
            ext = group_key[1] if isinstance(group_key, tuple) else files[0].suffix
            prefix = _extract_prefix(norm_stem) if not all_digits else ''
            raw = group_files[0].stem
            frame_match = re.search(r'(\d{4,})$', raw)
            pad = len(frame_match.group(1)) if frame_match else 4
            if all_digits:
                display = folder.name
            else:
                display = prefix.rstrip('_')
                display = re.sub(r'_v\d+', '', display).rstrip('_')
                if not display:
                    display = folder.name
            has_mixed_exts_in_group = len(set(f.suffix for f in group_files)) > 1
            removed_map = dict(removed_by_group[group_key])
            ext_groups = defaultdict(list)
            for f in group_files:
                ext_groups[f.suffix.lstrip('.')].append(f)
            has_format_variants = len(ext_groups) > 1
            has_removed_conflicts = False
            for ext_key, ext_files in ext_groups.items():
                ext_removed = set(removed_map.get(f, ()) for f in ext_files)
                non_empty = [r for r in ext_removed if r]
                if non_empty and len(ext_removed) > 1:
                    has_removed_conflicts = True
            if has_format_variants:
                variant_groups = defaultdict(list)
                for f in group_files:
                    ext_key = f.suffix.lstrip('.')
                    variant_groups[ext_key].append(f)
                for ext_key in sorted(variant_groups.keys()):
                    vf = variant_groups[ext_key]
                    v_warning = None
                    ext_removed = set(removed_map.get(f, ()) for f in vf)
                    non_empty = [r for r in ext_removed if r]
                    if non_empty and len(ext_removed) > 1:
                        v_warning = 'Duplicate files detected'
                    sorted_vf = sorted(vf, key=lambda f: f.stem)
                    results.append({
                        'prefix': display,
                        'folder': folder,
                        'software': software,
                        'version': version,
                        'format': ext_key.upper(),
                        'count': len(vf),
                        'pad': pad,
                        'first_frame': sorted_vf[0].name,
                        'last_frame': sorted_vf[-1].name,
                        'warning': v_warning,
                    })
            elif has_removed_conflicts:
                rm_groups = defaultdict(list)
                for f in group_files:
                    rm_key = removed_map.get(f, ())
                    rm_groups[rm_key].append(f)
                for rm_key in sorted(rm_groups.keys()):
                    rf = rm_groups[rm_key]
                    sorted_rf = sorted(rf, key=lambda f: f.stem)
                    fmt = rf[0].suffix.lstrip('.').upper()
                    results.append({
                        'prefix': display,
                        'folder': folder,
                        'software': software,
                        'version': version,
                        'format': fmt,
                        'count': len(rf),
                        'pad': pad,
                        'first_frame': sorted_rf[0].name,
                        'last_frame': sorted_rf[-1].name,
                        'warning': None,
                    })
            else:
                sorted_gf = sorted(group_files, key=lambda f: f.stem)
                fmt = group_files[0].suffix.lstrip('.').upper()
                results.append({
                    'prefix': display,
                    'folder': folder,
                    'software': software,
                    'version': version,
                    'format': fmt,
                    'count': len(group_files),
                    'pad': pad,
                    'first_frame': sorted_gf[0].name,
                    'last_frame': sorted_gf[-1].name,
                    'warning': None,
                })
    return results


def _subprocess_flags():
    """Spawn child processes without flashing console windows."""
    if os.name == 'nt':
        return {'creationflags': subprocess.CREATE_NO_WINDOW}
    return {'start_new_session': True}


def discover_husk_passes(husk_path, usd_file):
    if not husk_path or not Path(husk_path).exists():
        return [], ''
    try:
        usd_file = Path(usd_file)
        if not sync_file(usd_file):
            return [], f'USD file is missing or did not sync: {usd_file}'

        result = subprocess.run(
            [husk_path, '--list-passes', str(usd_file)],
            capture_output=True, text=True, timeout=30,
            **_subprocess_flags(),
        )
        output = (result.stdout or '') + '\n' + (result.stderr or '')
        passes = []
        for line in output.splitlines():
            cleaned = re.sub(r'\[\d{2}:\d{2}:\d{2}\]\s*', '', line).strip()
            if not cleaned:
                continue
            if any(cleaned.lower().startswith(p) for p in ('error', 'warning', 'fatal', 'failed')):
                continue
            for part in cleaned.split():
                if part.startswith('/') and len(part) > 1:
                    passes.append(part)
        return passes, output
    except subprocess.TimeoutExpired as e:
        return [], f'husk pass discovery timed out: {e}'
    except Exception as e:
        return [], f'husk pass discovery failed: {e}'


# ---- Render output naming -------------------------------------------------
# Like the Maya/Blender USD export: {context}_{name}_v{NNN}, versions counted per name.

def clean_render_name(text):
    """Return (name, error). Empty text gives ('', None): no name, the old layout."""
    words = re.findall(r'[A-Za-z0-9-]+', str(text or ''))
    name = '_'.join(words)
    if not name:
        return '', None
    if any(re.fullmatch(r'[vV]\d+', w) for w in words):
        return '', 'Name can\'t contain a version like "v003": MazeHub adds the version itself'
    return name, None


def render_base_name(context_name, name=''):
    return f'{context_name}_{name}' if name else context_name


def render_version_dir(render_base, context_name, name, version):
    return Path(render_base) / f'{render_base_name(context_name, name)}_v{int(version):03d}'


def render_output_path(render_base, context_name, name, version, render_pass, frame):
    """houdini/render/{ctx}[_{name}]_v{NNN}/{pass}/{ctx}[_{name}]_{pass}_v{NNN}_{frame}.exr

    frame is an int (zero-padded to 4) or a frame token such as '$F4'.
    """
    pass_name = str(render_pass).rstrip('/').split('/')[-1]
    base = render_base_name(context_name, name)
    frame_str = f'{frame:04d}' if isinstance(frame, int) else str(frame)
    return (render_version_dir(render_base, context_name, name, version) / pass_name
            / f'{base}_{pass_name}_v{int(version):03d}_{frame_str}.exr')


def _render_dirs(render_base):
    try:
        return [d.name for d in Path(render_base).iterdir() if d.is_dir()]
    except OSError:
        return []


def existing_render_names(render_base, context_name):
    names = set()
    pattern = re.compile(rf'^{re.escape(context_name)}_(.+)_v(\d{{3,}})$')
    for d in _render_dirs(render_base):
        m = pattern.match(d)
        if m:
            names.add(m.group(1))
    return sorted(names, key=str.lower)


def render_versions(render_base, context_name, name=''):
    pattern = re.compile(rf'^{re.escape(render_base_name(context_name, name))}_v(\d+)$')
    versions = set()
    for d in _render_dirs(render_base):
        m = pattern.match(d)
        if m:
            versions.add(int(m.group(1)))
    return sorted(versions)


# ---- Pass discovery from the main USD layer only ---------------------------
# husk --list-passes composes the whole stage, which downloads every referenced
# layer from OneDrive. These read only the root layer's own specs.

_USDA_WORD_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_:.]*')
_USDA_REF_KEYS = ('subLayers', 'references', 'payload')


def _usda_tokens(text):
    """(kind, value) tokens of a .usda: word, string, asset, punct. Skips comments and <paths>."""
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c.isspace():
            i += 1
        elif c == '#':
            j = text.find('\n', i)
            i = n if j < 0 else j
        elif c in '"\'':
            q3 = c * 3
            if text.startswith(q3, i):
                j = text.find(q3, i + 3)
                j = n if j < 0 else j
                yield 'string', text[i + 3:j]
                i = j + 3
            else:
                j = i + 1
                while j < n and text[j] != c and text[j] != '\n':
                    j += 2 if text[j] == '\\' else 1
                yield 'string', text[i + 1:j]
                i = j + 1
        elif c == '@':
            if text.startswith('@@@', i):
                j = text.find('@@@', i + 3)
                j = n if j < 0 else j
                yield 'asset', text[i + 3:j]
                i = j + 3
            else:
                j = text.find('@', i + 1)
                j = n if j < 0 else j
                yield 'asset', text[i + 1:j]
                i = j + 1
        elif c == '<':
            j = text.find('>', i + 1)
            i = n if j < 0 else j + 1
        else:
            m = _USDA_WORD_RE.match(text, i)
            if m:
                yield 'word', m.group()
                i = m.end()
            else:
                yield 'punct', c
                i += 1


def parse_usda_layer(text):
    """RenderPass prim paths and external layer refs (sublayers, references, payloads)
    defined in one .usda layer's text. Nothing referenced is opened."""
    toks = list(_usda_tokens(text))
    stack = []          # '(' / '[' / ('prim', name) / '{'
    pending = None      # (type, name) of a prim header waiting for its '{'
    passes, refs = [], []
    i = 0
    while i < len(toks):
        kind, val = toks[i]
        in_scope = not stack or not isinstance(stack[-1], str) or stack[-1] == '{'
        if kind == 'word' and val in ('def', 'over', 'class') and in_scope:
            j, type_name = i + 1, ''
            if j < len(toks) and toks[j][0] == 'word':
                type_name = toks[j][1]
                j += 1
            if j < len(toks) and toks[j][0] == 'string':
                pending = (type_name, toks[j][1])
                i = j + 1
                continue
        elif kind == 'word' and val in _USDA_REF_KEYS and i + 1 < len(toks) and toks[i + 1] == ('punct', '='):
            j = i + 2
            if j < len(toks) and toks[j] == ('punct', '['):
                depth, j = 1, j + 1
                while j < len(toks) and depth:
                    if toks[j] == ('punct', '['):
                        depth += 1
                    elif toks[j] == ('punct', ']'):
                        depth -= 1
                    elif toks[j][0] == 'asset' and toks[j][1].strip():
                        refs.append(toks[j][1].strip())
                    j += 1
            elif j < len(toks) and toks[j][0] == 'asset':
                if toks[j][1].strip():
                    refs.append(toks[j][1].strip())
                j += 1
            i = j
            continue
        elif kind == 'punct':
            if val in '([':
                stack.append(val)
            elif val == '{':
                if pending is not None:
                    type_name, name = pending
                    stack.append(('prim', name))
                    if type_name == 'RenderPass':
                        passes.append('/' + '/'.join(e[1] for e in stack if not isinstance(e, str)))
                    pending = None
                else:
                    stack.append('{')
            elif val in ')]}' and stack:
                stack.pop()
        i += 1
    seen = set()
    refs = [r for r in refs if not (r in seen or seen.add(r))]
    return {'passes': passes, 'layer_refs': refs, **_usda_time_codes(text)}


_USDA_TIME_CODE_RE = re.compile(r'\b(start|end)TimeCode\s*=\s*(-?\d+(?:\.\d*)?(?:[eE][-+]?\d+)?)')


def _usda_time_codes(text):
    """start/end frame from a .usda layer header (startTimeCode / endTimeCode), or None."""
    out = {'start': None, 'end': None}
    for name, value in _USDA_TIME_CODE_RE.findall(text):
        if out[name] is None:
            out[name] = int(round(float(value)))
    return out


def _layer_info_hython(usd_file, husk_path=None, timeout=180):
    hython = find_hython(husk_path)
    if not hython or not USD_DEPS_SCRIPT.is_file():
        return None
    try:
        result = subprocess.run(
            [hython, str(USD_DEPS_SCRIPT), '--layer-info', str(usd_file)],
            capture_output=True, text=True, timeout=timeout,
            **_subprocess_flags(),
        )
        body = (result.stdout or '').split('MAZE_LAYER_BEGIN', 1)[1].split('MAZE_LAYER_END', 1)[0]
        data = json.loads(body)
    except (subprocess.TimeoutExpired, OSError, IndexError, ValueError):
        return None
    return None if data.get('error') else data


def scan_main_layer_passes(usd_file, husk_path=None):
    """Find RenderPass prims in the main USD layer only, and list the USD files it references.

    Returns {'passes', 'layer_refs', 'method', 'error'}. Referenced layers are never
    opened or synced, so OneDrive doesn't download them.
    """
    usd_file = Path(usd_file)
    out = {'passes': [], 'layer_refs': [], 'start': None, 'end': None, 'method': '', 'error': ''}
    if not sync_file(usd_file):
        out['error'] = f'USD file is missing or did not sync: {usd_file}'
        return out
    info = None
    try:
        import maze_usd_deps  # needs pxr: only inside a USD-enabled Python
        info, out['method'] = maze_usd_deps.layer_info(str(usd_file)), 'pxr'
    except Exception:
        info = None
    if info is None and (usd_file.suffix.lower() == '.usda' or is_usd_ascii(usd_file)):
        try:
            info = parse_usda_layer(usd_file.read_text(errors='ignore'))
            out['method'] = 'text'
        except OSError as e:
            out['error'] = f'Could not read {usd_file}: {e}'
            return out
    if info is None:
        info = _layer_info_hython(usd_file, husk_path)
        out['method'] = 'hython'
    if info is None:
        text = _usdcat_to_text(usd_file, husk_path)
        if text:
            info, out['method'] = parse_usda_layer(text), 'usdcat'
    if info is None:
        out['method'] = ''
        out['error'] = f'Could not read {usd_file.name} on its own (no pxr, hython or usdcat)'
        return out
    out['passes'] = list(dict.fromkeys(info.get('passes', [])))
    out['layer_refs'] = list(dict.fromkeys(info.get('layer_refs', [])))
    for key in ('start', 'end'):
        value = info.get(key)
        out[key] = None if value is None else int(round(float(value)))
    return out


# ---- Memory diagnostics during long renders ---------------------------------
# One line per frame so a slow build-up (e.g. MPlay holding every frame) shows in the log.
# No extra dependencies: ctypes / tasklist / nvidia-smi on Windows, /proc on Linux.

GB = 1024 ** 3


def _parse_meminfo(text):
    vals = {}
    for line in text.splitlines():
        m = re.match(r'(\w+):\s+(\d+)\s*kB', line)
        if m:
            vals[m.group(1)] = int(m.group(2)) * 1024
    if 'MemTotal' not in vals:
        return None
    return vals.get('MemAvailable', vals.get('MemFree', 0)), vals['MemTotal']


def system_memory():
    """(free bytes, total bytes) of physical RAM, or None."""
    try:
        if os.name == 'nt':
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [('dwLength', ctypes.c_ulong), ('dwMemoryLoad', ctypes.c_ulong),
                            ('ullTotalPhys', ctypes.c_ulonglong), ('ullAvailPhys', ctypes.c_ulonglong),
                            ('ullTotalPageFile', ctypes.c_ulonglong), ('ullAvailPageFile', ctypes.c_ulonglong),
                            ('ullTotalVirtual', ctypes.c_ulonglong), ('ullAvailVirtual', ctypes.c_ulonglong),
                            ('ullAvailExtendedVirtual', ctypes.c_ulonglong)]
            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return stat.ullAvailPhys, stat.ullTotalPhys
            return None
        return _parse_meminfo(Path('/proc/meminfo').read_text())
    except Exception:
        return None


def _parse_nvidia_smi(text):
    """'used, total' MiB per GPU -> (free bytes, total bytes) of the first GPU."""
    for line in text.splitlines():
        parts = [p.strip() for p in line.split(',')]
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            used, total = int(parts[0]) * 1024 ** 2, int(parts[1]) * 1024 ** 2
            return total - used, total
    return None


def gpu_memory():
    import shutil
    exe = shutil.which('nvidia-smi')
    if not exe and os.name == 'nt':
        candidate = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32' / 'nvidia-smi.exe'
        exe = str(candidate) if candidate.exists() else None
    if not exe:
        return None
    try:
        result = subprocess.run(
            [exe, '--query-gpu=memory.used,memory.total', '--format=csv,noheader,nounits'],
            capture_output=True, text=True, timeout=5, **_subprocess_flags())
        return _parse_nvidia_smi(result.stdout or '')
    except Exception:
        return None


def _parse_tasklist_csv(text):
    """tasklist /FO CSV /NH -> [(pid, name, working set bytes)]."""
    import csv
    import io
    procs = []
    for row in csv.reader(io.StringIO(text)):
        if len(row) < 5 or not row[1].strip().isdigit():
            continue
        digits = re.sub(r'\D', '', row[4])
        procs.append((int(row[1]), row[0], int(digits) * 1024 if digits else 0))
    return procs


def list_processes():
    """[(pid, name, resident bytes)] of every process, or [] if it can't be listed."""
    try:
        if os.name == 'nt':
            result = subprocess.run(['tasklist', '/FO', 'CSV', '/NH'], capture_output=True,
                                    text=True, timeout=10, **_subprocess_flags())
            return _parse_tasklist_csv(result.stdout or '')
        procs = []
        for d in Path('/proc').iterdir():
            if not d.name.isdigit():
                continue
            try:
                status = (d / 'status').read_text()
            except OSError:
                continue
            name = re.search(r'^Name:\s*(.+)$', status, re.M)
            rss = re.search(r'^VmRSS:\s*(\d+)\s*kB', status, re.M)
            procs.append((int(d.name), name.group(1).strip() if name else '',
                          int(rss.group(1)) * 1024 if rss else 0))
        return procs
    except Exception:
        return []


def is_mplay_process(name):
    return str(name).lower().startswith('mplay')


def kill_processes(pids):
    """Close processes by pid. Returns the pids that were asked to close."""
    closed = []
    for pid in pids:
        try:
            if os.name == 'nt':
                subprocess.run(['taskkill', '/PID', str(pid), '/T', '/F'], capture_output=True,
                               timeout=10, **_subprocess_flags())
            else:
                import signal
                os.kill(pid, signal.SIGTERM)
            closed.append(pid)
        except Exception:
            pass
    return closed


def resource_snapshot(own_pid=None, procs=None, ram=None, gpu=None):
    """RAM / GPU / MPlay / MazeHub memory now. Missing parts are None."""
    own_pid = os.getpid() if own_pid is None else own_pid
    procs = list_processes() if procs is None else procs
    ram = system_memory() if ram is None else ram
    gpu = gpu_memory() if gpu is None else gpu
    mplay = [(pid, rss) for pid, name, rss in procs if is_mplay_process(name)]
    own = [rss for pid, _name, rss in procs if pid == own_pid]
    return {
        'ram_free': ram[0] if ram else None, 'ram_total': ram[1] if ram else None,
        'gpu_free': gpu[0] if gpu else None, 'gpu_total': gpu[1] if gpu else None,
        'mplay_bytes': sum(r for _p, r in mplay) if procs else None,
        'mplay_pids': [p for p, _r in mplay],
        'own_bytes': own[0] if own else None,
    }


def _gb(value):
    return f'{value / GB:.1f}'


def format_resources(snap):
    parts = []
    if snap.get('ram_free') is not None:
        parts.append(f'RAM free {_gb(snap["ram_free"])} / {_gb(snap["ram_total"])} GB')
    if snap.get('gpu_free') is not None:
        parts.append(f'GPU free {_gb(snap["gpu_free"])} / {_gb(snap["gpu_total"])} GB')
    if snap.get('mplay_bytes') is not None:
        parts.append(f'MPlay {_gb(snap["mplay_bytes"])} GB')
    if snap.get('own_bytes') is not None:
        parts.append(f'MazeHub {_gb(snap["own_bytes"])} GB')
    return '[resources] ' + (' · '.join(parts) if parts else 'not available on this system')


def resource_warnings(snap):
    warnings = []
    total = snap.get('ram_total')
    if total and snap.get('ram_free') is not None and snap['ram_free'] < 0.10 * total:
        warnings.append(f'[warning] Only {_gb(snap["ram_free"])} GB of {_gb(total)} GB RAM is free; '
                        'renders may fail with out-of-memory errors')
    if total and snap.get('mplay_bytes') and snap['mplay_bytes'] > 0.5 * total:
        warnings.append(f'[warning] MPlay is holding {_gb(snap["mplay_bytes"])} GB; consider turning MPlay '
                        'off or lowering "Restart MPlay every"')
    return warnings


# ---- Keep the computer awake while rendering -------------------------------

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002


class KeepAwake:
    """Stop the computer sleeping (and optionally the screen turning off) while active.

    Windows: SetThreadExecutionState on the calling thread (call start/stop from the GUI
    thread), the same request a playing video makes. macOS: caffeinate. Linux:
    systemd-inhibit. Best effort: start() returns an error string instead of raising.
    """

    def __init__(self, screen_on=True):
        self.screen_on = screen_on
        self.active = False
        self._proc = None

    def _windows_call(self, flags):
        import ctypes
        result = ctypes.windll.kernel32.SetThreadExecutionState(flags)
        if not result:
            raise OSError('SetThreadExecutionState failed')

    def _command(self):
        import shutil
        if sys.platform == 'darwin' and shutil.which('caffeinate'):
            return ['caffeinate', '-i'] + (['-d'] if self.screen_on else []) + ['-w', str(os.getpid())]
        if shutil.which('systemd-inhibit'):
            what = 'sleep:idle' if self.screen_on else 'sleep'
            return ['systemd-inhibit', f'--what={what}', '--who=MazeHub', '--why=Rendering',
                    '--mode=block', 'sleep', 'infinity']
        return None

    def start(self):
        """Returns '' on success, otherwise why it couldn't keep the computer awake."""
        if self.active:
            return ''
        try:
            if os.name == 'nt':
                flags = ES_CONTINUOUS | ES_SYSTEM_REQUIRED
                if self.screen_on:
                    flags |= ES_DISPLAY_REQUIRED
                self._windows_call(flags)
            else:
                cmd = self._command()
                if not cmd:
                    return 'no caffeinate or systemd-inhibit on this system'
                self._proc = subprocess.Popen(
                    cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, **_subprocess_flags())
        except Exception as e:
            return f'{type(e).__name__}: {e}'
        self.active = True
        return ''

    def stop(self):
        if not self.active:
            return
        self.active = False
        try:
            if os.name == 'nt':
                self._windows_call(ES_CONTINUOUS)
            elif self._proc is not None:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=3)
                except Exception:
                    self._proc.kill()
        except Exception:
            pass
        self._proc = None


# ---- Render failures ------------------------------------------------------

_GPU_OOM_RE = re.compile(
    r'cudaErrorMemoryAllocation|cudaErrorOutOfMemory|CUDA_ERROR_OUT_OF_MEMORY'
    r'|OPTIX_ERROR_\w*MEMORY|out of (?:gpu|device|video) memory', re.IGNORECASE)
_RAM_OOM_RE = re.compile(r'std::bad_alloc|out of memory|unable to allocate', re.IGNORECASE)
_CRASH_RE = re.compile(r'segmentation fault|access violation|\bCRASHED\b', re.IGNORECASE)
_LICENSE_RE = re.compile(r'licen[cs]e.*(?:fail|unavailable|denied|expired|\bno\b)'
                         r'|(?:fail|unable|no)\w*.*licen[cs]e', re.IGNORECASE)
_MISSING_RE = re.compile(r'unable to open|could not open|no such file|failed to load', re.IGNORECASE)
_ERRORISH_RE = re.compile(r'\b(?:error|fatal|failed)\b', re.IGNORECASE)
_NOISE_RE = re.compile(r'invalid shader wire|error wiring nodes', re.IGNORECASE)
_TIME_PREFIX_RE = re.compile(r'^\s*\[\d{2}:\d{2}:\d{2}\]\s*')
# Exit codes of a crashed process: 139 (128+SIGSEGV), -11, and Windows STATUS_ACCESS_VIOLATION.
_CRASH_CODES = {139, -11, 3221225477, -1073741819}


def strip_log_time(line):
    return _TIME_PREFIX_RE.sub('', str(line))


def _short(text, limit=160):
    text = ' '.join(str(text).split())
    return text if len(text) <= limit else text[:limit - 1] + '…'


def classify_render_failure(code, lines):
    """Short, human reason a render command failed, from its exit code and last output lines."""
    lines = [strip_log_time(l).strip() for l in lines if l and str(l).strip()]
    if any(_GPU_OOM_RE.search(l) for l in lines):
        return 'GPU out of memory'
    if any(_RAM_OOM_RE.search(l) for l in lines):
        return 'Out of memory'
    if code in _CRASH_CODES or any(_CRASH_RE.search(l) for l in lines):
        return 'Renderer crashed (access violation)'
    if any(_LICENSE_RE.search(l) for l in lines):
        return 'Licence error'
    for l in reversed(lines):
        if _MISSING_RE.search(l):
            return f'Missing file: {_short(l)}'
    for l in reversed(lines):
        if _ERRORISH_RE.search(l) and not _NOISE_RE.search(l) and not l.startswith('['):
            return f'exit code {code}: {_short(l)}'
    return f'exit code {code}'


def sync_problem_count(report):
    """Number of problems a USD sync report lists (error, unreadable layers, failed, missing)."""
    report = report or {}
    if report.get('error'):
        return 1
    return sum(len(report.get(k) or []) for k in ('unreadable_layers', 'failed', 'missing'))


def frame_range_mismatch(render, usd=None, shot=None, what='shot'):
    """Warning text when the frame range to render doesn't match the USD's or the shot's range.

    Each range is (start, end) or None when unknown. Returns '' when every known range agrees,
    or for a single test frame that lies inside them.
    """
    render = (int(render[0]), int(render[1]))
    known = [tuple(int(v) for v in r) for r in (usd, shot) if r]
    if not known or all(r == render for r in known):
        return ''
    if render[0] == render[1] and all(r[0] <= render[0] <= r[1] for r in known):
        return ''
    fmt = lambda r: f'{r[0]}-{r[1]}' if r[0] != r[1] else str(r[0])
    parts = [f'rendering {fmt(render)}']
    if usd:
        parts.append(f'USD is {fmt(usd)}')
    if shot:
        parts.append(f'{what} is {fmt(shot)}')
    text = 'Frame range mismatch: ' + ' · '.join(parts) + '.'
    if usd and (render[0] < int(usd[0]) or render[1] > int(usd[1])):
        text += " Frames outside the USD's range repeat its first or last frame."
    return text


def compact_frames(frames):
    """[56, 58, 70, 71, 72] -> '56, 58, 70-72'."""
    nums = sorted({int(f) for f in frames if f is not None})
    parts, i = [], 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
            j += 1
        parts.append(str(nums[i]) if i == j else f'{nums[i]}-{nums[j]}')
        i = j + 1
    return ', '.join(parts)


def _pass_label(render_pass):
    return str(render_pass or '').rstrip('/').split('/')[-1] or str(render_pass or '')


def failed_frames_by_pass(failures):
    """'Lightning 56, 58  |  Beauty 70-72' (jobs without a frame are listed by name)."""
    order, frames, whole = [], {}, []
    for f in failures:
        label = _pass_label(f.get('pass'))
        if f.get('frame') is None:
            whole.append(label)
            continue
        if label not in frames:
            order.append(label)
            frames[label] = []
        frames[label].append(f['frame'])
    parts = [f'{label} {compact_frames(frames[label])}' for label in order]
    parts += [f'{label} (whole job)' for label in dict.fromkeys(whole)]
    return '  |  '.join(parts)


def is_usd_ascii(usd_file):
    try:
        with open(usd_file, 'r', errors='ignore') as f:
            return f.read(8).startswith('#usda')
    except Exception:
        return False


USD_ASSET_ENDINGS = (
    '.vdb', '.usd', '.usda', '.usdc', '.usdz',
    '.bgeo', '.bgeo.sc', '.bgeo.lc', '.bgeo.nc',
    '.abc', '.obj', '.fbx', '.pyro',
    '.exr', '.png', '.jpg', '.jpeg', '.tif', '.tiff', '.dpx',
    '.tx', '.rat', '.mov', '.mp4',
    '.hip', '.hipnc', '.hiplc', '.ma', '.mb', '.blend', '.nk',
)
USD_LAYER_ENDINGS = ('.usd', '.usda', '.usdc', '.usdz')
USD_TOKEN_RE = re.compile(r'<(UDIM|F\d*|face|frame)>', re.IGNORECASE)
# Also matches '#' frame runs used by value-clip templateAssetPath ("clip.#.usd").
USD_PATTERN_RE = re.compile(r'<(UDIM|F\d*|face|frame)>|(#+)', re.IGNORECASE)
# Not inputs: render outputs and assetInfo identifiers (an exported asset's original path).
USD_PRODUCT_NAME_RE = re.compile(
    r'productName(?:\.timeSamples\s*=\s*\{[^}]*\}|\s*=\s*(?:"[^"\n]*"|@[^@\n]*@))')
USD_ASSET_IDENTIFIER_RE = re.compile(r'\bidentifier\s*=\s*@[^@\n]*@')
USD_STATIC_VDB_RE = re.compile(r'asset\s+filePath\s*=\s*@([^@\n]+\.vdb)@', re.IGNORECASE)


def _ref_looks_like_asset(path_str):
    low = str(path_str).lower()
    return any(low.endswith(e) for e in USD_ASSET_ENDINGS)


def _is_usd_layer_name(path_str):
    low = str(path_str).lower()
    return any(low.endswith(e) for e in USD_LAYER_ENDINGS)


def _usd_token_regex(name):
    if name.startswith('#'):
        return r'\d+'
    if name.upper() == 'UDIM':
        return r'\d{4}'
    return r'\d+'


def _extract_refs_from_text(text):
    refs = set()
    for token in re.findall(r'@([^@\n]+?)@', text):
        token = token.strip()
        if not token or token.startswith('<'):
            continue
        if token.startswith('/') and not _ref_looks_like_asset(token):
            continue
        if _ref_looks_like_asset(token) or USD_TOKEN_RE.search(token):
            refs.add(token)
    for token in re.findall(r'"([^"\n]+)"', text):
        token = token.strip()
        if not token:
            continue
        if _ref_looks_like_asset(token) or USD_TOKEN_RE.search(token):
            refs.add(token)
    return refs


def _houdini_bin_dirs(husk_path=None):
    dirs = []
    if husk_path:
        dirs.append(Path(husk_path).parent)
    try:
        from settings import find_husk
        husk = find_husk()
        if husk and Path(husk).parent not in dirs:
            dirs.append(Path(husk).parent)
    except Exception:
        pass
    return dirs


def _find_houdini_tool(tool, husk_path=None):
    names = (f'{tool}.exe', f'{tool}.cmd', f'{tool}.bat', tool)
    for bin_dir in _houdini_bin_dirs(husk_path):
        for name in names:
            candidate = bin_dir / name
            if candidate.is_file():
                return str(candidate)
    import shutil
    return shutil.which(tool)


def _find_usdcat(husk_path=None):
    return _find_houdini_tool('usdcat', husk_path)


def _hython_to_text(usd_file, husk_path=None):
    hython = _find_houdini_tool('hython', husk_path)
    if not hython:
        return None
    script = (
        'import sys\n'
        'from pxr import Sdf\n'
        'layer = Sdf.Layer.FindOrOpen(sys.argv[1])\n'
        'sys.stdout.write(layer.ExportToString() if layer else "")\n'
    )
    try:
        result = subprocess.run(
            [hython, '-c', script, str(usd_file)],
            capture_output=True, text=True, timeout=180,
            **_subprocess_flags(),
        )
        if result.returncode == 0 and result.stdout:
            return result.stdout
    except Exception:
        pass
    return None


def _usdcat_to_text(usd_file, husk_path=None):
    import tempfile
    usdcat = _find_usdcat(husk_path)
    if not usdcat:
        return None
    try:
        result = subprocess.run(
            [usdcat, str(usd_file), '--stdout'],
            capture_output=True, text=True, timeout=60,
            **_subprocess_flags(),
        )
        if result.returncode == 0 and result.stdout:
            return result.stdout
    except Exception:
        pass
    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(suffix='.usda')
        os.close(fd)
        result = subprocess.run(
            [usdcat, str(usd_file), '-o', tmp_path],
            capture_output=True, text=True, timeout=60,
            **_subprocess_flags(),
        )
        if result.returncode == 0:
            return Path(tmp_path).read_text(errors='ignore')
    except Exception:
        pass
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return None


def _read_usd_text(usd_file, husk_path=None):
    ext = usd_file.suffix.lower()
    if ext == '.usda' or is_usd_ascii(usd_file):
        try:
            return usd_file.read_text(errors='ignore')
        except OSError:
            return None
    if ext in ('.usdc', '.usd', '.usdz'):
        try:
            from pxr import Sdf
            layer = Sdf.Layer.FindOrOpen(str(usd_file))
            if layer:
                return layer.ExportToString()
        except Exception:
            pass
        return _usdcat_to_text(usd_file, husk_path) or _hython_to_text(usd_file, husk_path)
    return None


def parse_usd_references(usd_file, _visited=None, _depth=0, husk_path=None, report=None):
    """Recursively collect asset paths referenced by a USD layer.

    If report is a dict, it collects 'unreadable_layers', 'static_volumes'
    and 'has_clips' for diagnostics.
    """
    usd_file = Path(usd_file)
    if _visited is None:
        _visited = set()
    if _depth > 8:
        return []
    try:
        key = str(usd_file.resolve())
    except OSError:
        key = str(usd_file)
    if key in _visited:
        return []
    _visited.add(key)
    if not usd_file.exists() or not usd_file.is_file():
        return []
    # A cloud placeholder of the layer itself would otherwise parse as empty.
    if needs_sync(usd_file):
        sync_file(usd_file)
    text = _read_usd_text(usd_file, husk_path)
    if not text:
        if report is not None:
            report.setdefault('unreadable_layers', []).append(str(usd_file))
        return []
    if report is not None:
        if 'templateAssetPath' in text or 'clipSets' in text:
            report['has_clips'] = True
        if 'filePath.timeSamples' not in text:
            for vdb in USD_STATIC_VDB_RE.findall(text):
                vdb_path = _expand_ref_path(vdb.strip())
                if not os.path.isabs(vdb_path):
                    vdb_path = str(usd_file.parent / vdb_path)
                report.setdefault('static_volumes', []).append(vdb_path)
    text = USD_ASSET_IDENTIFIER_RE.sub('', USD_PRODUCT_NAME_RE.sub('', text))
    refs = _extract_refs_from_text(text)
    all_refs = set()
    anchor = usd_file.parent
    origins = report.setdefault('origins', {}) if report is not None else None
    for ref in refs:
        all_refs.add(ref)
        if origins is not None:
            expanded = _expand_ref_path(ref)
            target = expanded if os.path.isabs(expanded) else os.path.join(str(anchor), expanded)
            origins.setdefault(os.path.normpath(target), str(usd_file))
        if not _is_usd_layer_name(ref):
            continue
        child_str = _expand_ref_path(ref)
        if USD_PATTERN_RE.search(child_str):
            children = _expand_usd_tokens(anchor, child_str)
        else:
            children = [Path(os.path.normpath(
                child_str if os.path.isabs(child_str) else os.path.join(str(anchor), child_str)))]
        for child in children:
            try:
                if not child.exists() or not child.is_file():
                    continue
            except OSError:
                continue
            for sub in parse_usd_references(child, _visited, _depth + 1, husk_path, report):
                if os.path.isabs(sub) or (len(sub) > 1 and sub[1] == ':'):
                    all_refs.add(sub)
                else:
                    all_refs.add(str(child.parent / sub))
    return sorted(all_refs)


def _expand_ref_path(ref):
    expanded = os.path.expandvars(str(ref))
    match = re.match(r'^\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?', expanded)
    if match and match.group(1) in os.environ:
        expanded = os.path.expandvars(expanded)
    return expanded


def _expand_usd_tokens(anchor, pattern):
    dir_str, _, name = pattern.replace('\\', '/').rpartition('/')
    parts = []
    last = 0
    for m in USD_PATTERN_RE.finditer(name):
        parts.append(re.escape(name[last:m.start()]))
        parts.append(_usd_token_regex(m.group(1) or m.group(2)))
        last = m.end()
    parts.append(re.escape(name[last:]))
    try:
        regex = re.compile('^' + ''.join(parts) + '$', re.IGNORECASE)
    except re.error:
        return []
    base = Path(dir_str) if dir_str else anchor
    if not base.is_absolute():
        base = anchor / base
    try:
        if not base.is_dir():
            return []
        return sorted(f for f in base.iterdir() if f.is_file() and regex.match(f.name))
    except OSError:
        return []


def _resolve_references(usd_file, refs):
    usd_file = Path(usd_file)
    resolved = []
    missing = []
    seen = set()
    for ref in refs:
        expanded = _expand_ref_path(ref)
        if USD_PATTERN_RE.search(expanded):
            matches = _expand_usd_tokens(usd_file.parent, expanded)
            if matches:
                for m in matches:
                    if str(m) not in seen:
                        seen.add(str(m))
                        resolved.append(m)
            else:
                missing.append(str(ref))
            continue
        p = Path(expanded)
        if not p.is_absolute():
            p = usd_file.parent / p
        p = Path(os.path.normpath(str(p)))
        try:
            if p.exists():
                if str(p) not in seen:
                    seen.add(str(p))
                    resolved.append(p)
            else:
                missing.append(str(p))
        except OSError:
            missing.append(str(p))
    return resolved, missing


def needs_sync(path):
    """True if the file is an online-only cloud placeholder or a 0-byte stub."""
    path = Path(path)
    try:
        st = os.stat(path)
    except OSError:
        return False
    if _is_windows_online_only(path):
        return True
    return st.st_size == 0


def sync_file(file_path, timeout=60):
    file_path = Path(file_path)
    if not file_path.exists():
        return False
    if not needs_sync(file_path):
        return True
    # Read the file through: opening alone can leave a cloud placeholder
    # only partially hydrated — reading to EOF forces the full download.
    try:
        with open(file_path, 'rb') as f:
            while f.read(1024 * 1024):
                pass
        if file_path.stat().st_size > 0:
            return True
    except OSError:
        pass
    # Still 0 bytes (async stub) — poll until the download lands.
    import time
    deadline = time.time() + timeout
    while time.time() < deadline:
        if file_path.exists() and not needs_sync(file_path):
            return True
        time.sleep(0.5)
    return file_path.exists() and not needs_sync(file_path)


def _missing_root(path):
    """The first folder on the path that doesn't exist (or the parent, if only the file is missing)."""
    parent = Path(path).parent
    cur, first_missing = parent, None
    while cur.parent != cur:
        try:
            if cur.exists():
                break
        except OSError:
            pass
        first_missing, cur = cur, cur.parent
    return first_missing or parent


def _is_under(path, root):
    try:
        Path(os.path.normcase(os.path.normpath(str(path)))).relative_to(
            os.path.normcase(os.path.normpath(str(root))))
        return True
    except ValueError:
        return False


def _index_names(root, limit=50000):
    """Map lowercase file name -> first path found under root (listing only, nothing is opened)."""
    index = {}
    seen = 0
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            index.setdefault(name.lower(), os.path.join(dirpath, name))
            seen += 1
            if seen >= limit:
                return index
    return index


def group_missing_references(missing, origins, project_root=None):
    """Group missing files by where their path stops existing; look for same-named copies.

    Returns (groups, found_elsewhere). Each group: folder, count, outside_project,
    examples, referenced_by. found_elsewhere maps missing path -> in-project file
    with the same name, searched under the referencing layers' folders.
    """
    buckets = {}
    for m in missing:
        buckets.setdefault(str(_missing_root(m)), []).append(m)
    groups = []
    found_elsewhere = {}
    for files in buckets.values():
        try:
            folder = os.path.commonpath([os.path.dirname(f) for f in files])
        except ValueError:
            folder = os.path.dirname(files[0])
        layers = sorted({origins.get(os.path.normpath(f), '') for f in files} - {''})
        outside = bool(project_root) and not _is_under(folder, project_root)
        groups.append({
            'folder': folder,
            'count': len(files),
            'outside_project': outside,
            'examples': sorted(files)[:3],
            'referenced_by': layers,
        })
        # Search near the referencing layers, but only inside the project.
        if project_root and layers:
            try:
                search_root = os.path.commonpath([os.path.dirname(l) for l in layers])
            except ValueError:
                search_root = ''
            if search_root and _is_under(search_root, project_root) and os.path.isdir(search_root):
                index = _index_names(search_root)
                for f in files:
                    hit = index.get(os.path.basename(f).lower())
                    if hit:
                        found_elsewhere[f] = hit
    groups.sort(key=lambda g: -g['count'])
    return groups, found_elsewhere


USD_DEPS_SCRIPT = Path(__file__).resolve().parent / 'maze_usd_deps.py'


def scan_usd_dependencies_hython(usd_file, husk_path=None, timeout=900):
    """Ask USD (in one hython process) for every layer/asset the scene depends on.

    Returns a dict with normalized paths, or None if hython is unavailable or the scan
    failed (the caller then falls back to the text scanner).
    """
    hython = find_hython(husk_path)
    if not hython or not USD_DEPS_SCRIPT.is_file():
        return None
    try:
        result = subprocess.run(
            [hython, str(USD_DEPS_SCRIPT), str(usd_file)],
            capture_output=True, text=True, timeout=timeout,
            **_subprocess_flags(),
        )
        out = result.stdout or ''
        body = out.split('MAZE_DEPS_BEGIN', 1)[1].split('MAZE_DEPS_END', 1)[0]
        data = json.loads(body)
    except (subprocess.TimeoutExpired, OSError, IndexError, ValueError):
        return None
    if data.get('error'):
        return None
    norm = os.path.normpath
    return {
        'layers': [norm(p) for p in data.get('layers', [])],
        'assets': [norm(p) for p in data.get('assets', [])],
        'unresolved': [norm(p) for p in data.get('unresolved', [])],
        'origins': {norm(k): norm(v) for k, v in data.get('origins', {}).items()},
        'has_clips': bool(data.get('has_clips')),
        'static_volumes': [norm(p) for p in data.get('static_volumes', [])],
    }


def sync_usd_references(usd_file, progress_callback=None, cancel_check=None, husk_path=None,
                        project_root=None):
    """Parse a USD file (recursively) and hydrate its dependencies.

    progress_callback(done, total, path) is called per file.
    Returns a report dict: ok, cancelled, refs, total, synced, failed,
    missing, unreadable_layers, static_volumes.
    """
    usd_file = Path(usd_file)
    if progress_callback:
        progress_callback(0, 0, 'Scanning dependencies…')
    scan_start = time.monotonic()
    if needs_sync(usd_file):
        sync_file(usd_file)
    scan = scan_usd_dependencies_hython(usd_file, husk_path)
    if scan is not None:
        report = {
            'scanner': 'hython',
            'origins': scan['origins'],
            'has_clips': scan['has_clips'],
            'static_volumes': scan['static_volumes'],
        }
        resolved = []
        seen = set()
        for p in scan['layers'] + scan['assets']:
            if p not in seen and os.path.exists(p):
                seen.add(p)
                resolved.append(Path(p))
        missing = scan['unresolved']
    else:
        report = {'scanner': 'text'}
        refs = parse_usd_references(usd_file, husk_path=husk_path, report=report)
        resolved, missing = _resolve_references(usd_file, refs)
    report['scan_seconds'] = round(time.monotonic() - scan_start, 1)
    unsynced = [p for p in resolved if needs_sync(p)]
    total = len(unsynced)
    synced = 0
    failed = []
    cancelled = False
    for p in unsynced:
        if cancel_check and cancel_check():
            cancelled = True
            break
        if progress_callback:
            progress_callback(synced, total, str(p))
        if sync_file(p):
            synced += 1
        else:
            failed.append(str(p))
    if progress_callback and total:
        progress_callback(synced, total, '')
    # Per-frame clip layers each hold one static filePath — that's expected.
    static_volumes = [] if report.get('has_clips') else sorted(set(report.get('static_volumes', [])))
    missing = sorted(set(missing))
    missing_groups, found_elsewhere = group_missing_references(
        missing, report.get('origins', {}), project_root)
    return {
        'ok': not cancelled and synced == total,
        'cancelled': cancelled,
        'refs': len(resolved),
        'resolved': [str(p) for p in resolved],
        'total': total,
        'synced': synced,
        'failed': failed,
        'missing': missing,
        'scanner': report['scanner'],
        'scan_seconds': report['scan_seconds'],
        'missing_groups': missing_groups,
        'found_elsewhere': found_elsewhere,
        'unreadable_layers': report.get('unreadable_layers', []),
        'static_volumes': static_volumes,
    }


HIP_EXTENSIONS = {'.hip', '.hipnc', '.hiplc'}
ROP_RENDER_SCRIPT = Path(__file__).resolve().parent / 'maze_rop_render.py'
RENDERER_ROP_HINTS = ('usdrender', 'karma', 'ifd', 'opengl', 'redshift', 'arnold')


def discover_hip_files(shot_path):
    hip_dir = Path(shot_path) / 'houdini' / 'hip'
    if not hip_dir.exists():
        return []
    files = [f for f in hip_dir.iterdir() if f.is_file() and f.suffix.lower() in HIP_EXTENSIONS]
    return sorted(files, key=lambda f: f.stat().st_mtime, reverse=True)


def find_hython(husk_path=None):
    return _find_houdini_tool('hython', husk_path)


def is_renderer_rop(type_name):
    low = type_name.lower()
    return any(h in low for h in RENDERER_ROP_HINTS)


def parse_rop_listing(output):
    """Parse maze_rop_render.py --list output into [{rop, type, passes, parms}]."""
    rops = {}
    order = []
    for line in output.splitlines():
        parts = line.rstrip('\r').split('\t')
        if len(parts) != 3:
            continue
        kind, rop, value = parts
        if kind == 'rop':
            if rop not in rops:
                order.append(rop)
            rops[rop] = {'rop': rop, 'type': value, 'passes': [], 'parms': []}
        elif kind == 'pass' and rop in rops:
            rops[rop]['passes'].append(value)
        elif kind == 'parm' and rop in rops:
            rops[rop]['parms'].append(value)
    return [rops[r] for r in order]


def discover_hip_rops(hython, hip_file):
    """List ROPs and their RenderPass prims in a .hip. Returns (rops, raw_output)."""
    if not hython:
        return [], 'hython not found next to husk'
    hip_file = Path(hip_file)
    if needs_sync(hip_file):
        sync_file(hip_file)
    try:
        result = subprocess.run(
            [hython, str(ROP_RENDER_SCRIPT), '--list', str(hip_file)],
            capture_output=True, text=True, timeout=300,
            **_subprocess_flags(),
        )
        output = (result.stdout or '') + (result.stderr or '')
        return parse_rop_listing(result.stdout or ''), output
    except subprocess.TimeoutExpired as e:
        return [], f'ROP discovery timed out: {e}'
    except Exception as e:
        return [], f'ROP discovery failed: {e}'


def build_rop_render_cmd(hython, hip, rop, render_pass, start, end, inc, out_file):
    cmd = [hython, str(ROP_RENDER_SCRIPT), '--render', str(hip), '--rop', rop]
    if render_pass:
        cmd += ['--pass', render_pass]
    cmd += ['--frames', str(start), str(end), str(inc), '--out', str(out_file)]
    return cmd


# ---------------------------------------------------------------------------
# Render batches: one render split over several machines
# ---------------------------------------------------------------------------
# <project>/mazehub/render_batches/<id>/batch.json             written once by the creator
#                                     /status/machine_<n>.json   written only by machine n
#                                     /logs/machine_<n>_<host>_<time>.log
# One writer per file, so OneDrive never has to merge two machines' edits.

BATCH_SCHEMA = 1
BATCH_STALE_SECONDS = 600
BATCH_STATUS_INTERVAL = 30
BATCH_KEEP_FINISHED_DAYS = 14
BATCH_REQUIRED = ('schema', 'id', 'context', 'mode', 'version', 'machine_count')


def machine_host():
    return platform.node() or os.environ.get('COMPUTERNAME', '') or 'unknown'


def machine_user():
    return os.environ.get('USERNAME') or os.environ.get('USER') or 'unknown'


def render_batches_dir(project_root):
    return Path(project_root) / 'mazehub' / 'render_batches'


def _batch_write_json(path, data, attempts=5, delay=0.3):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'{path.name}.{os.getpid()}.tmp')
    last = None
    for _ in range(attempts):
        try:
            tmp.write_text(json.dumps(data, indent=2), encoding='utf-8')
            os.replace(tmp, path)
            return
        except OSError as e:  # briefly locked by OneDrive or a virus scanner
            last = e
            time.sleep(delay)
    raise last


def _batch_read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def _now_ts(now=None):
    return time.time() if now is None else now


def _stamp(now=None, fmt='%Y-%m-%d %H:%M:%S'):
    return time.strftime(fmt, time.localtime(_now_ts(now)))


def _safe_id_part(text):
    return re.sub(r'[^A-Za-z0-9_-]+', '_', str(text or '')).strip('_') or 'render'


def new_batch_id(context_name, render_name, version, retry_of=None, now=None):
    if retry_of:
        m = re.search(r'_retry(\d+)$', retry_of)
        base = retry_of[:m.start()] if m else retry_of
        return f'{base}_retry{int(m.group(1)) + 1 if m else 1}'
    return (f'{_safe_id_part(context_name)}_{_safe_id_part(render_name or "render")}'
            f'_v{int(version):03d}_{_stamp(now, "%Y%m%d-%H%M%S")}')


def batch_jobs(batch):
    """{job key: sorted frames}. husk keys are pass paths, hrender keys are 'rop|pass'."""
    if batch.get('mode') == 'hrender':
        return {k: sorted(int(f) for f in v.get('frames', []))
                for k, v in (batch.get('rop_jobs') or {}).items()}
    return {k: sorted(int(f) for f in v) for k, v in (batch.get('jobs') or {}).items()}


def batch_frame_list(batch):
    frames = set()
    for fr in batch_jobs(batch).values():
        frames.update(fr)
    return sorted(frames)


def machine_share(batch, n):
    """This machine's frames per job. Frame k of the sorted frame list goes to machine
    (k mod N) + 1, so the split is interleaved and all passes of a frame go to one machine."""
    count = int(batch['machine_count'])
    if not 1 <= int(n) <= count:
        raise ValueError(f'machine must be 1-{count}, not {n}')
    mine = set(batch_frame_list(batch)[int(n) - 1::count])
    return {k: [f for f in fr if f in mine] for k, fr in batch_jobs(batch).items()}


def frame_runs(frames):
    """Sorted frames as (start, end, step) runs for hrender: [1, 5, 9, 10] -> [(1, 9, 4), (10, 10, 1)]."""
    frames = sorted(set(int(f) for f in frames))
    runs, i = [], 0
    while i < len(frames):
        if i + 1 == len(frames):
            runs.append((frames[i], frames[i], 1))
            break
        step = frames[i + 1] - frames[i]
        j = i + 1
        while j + 1 < len(frames) and frames[j + 1] - frames[j] == step:
            j += 1
        runs.append((frames[i], frames[j], step))
        i = j + 1
    return runs


def validate_batch(data):
    if not isinstance(data, dict):
        raise ValueError('batch.json is not a JSON object')
    missing = [k for k in BATCH_REQUIRED if k not in data]
    if missing:
        raise ValueError(f'batch.json is missing {", ".join(missing)}')
    if data['schema'] != BATCH_SCHEMA:
        raise ValueError(f'batch schema {data["schema"]} is not supported (expected {BATCH_SCHEMA}); '
                         'update MazeHub on this machine')
    if data['mode'] not in ('husk', 'hrender'):
        raise ValueError(f'unknown render mode {data["mode"]!r}')
    if isinstance(data['machine_count'], bool) or not isinstance(data['machine_count'], int) \
            or data['machine_count'] < 1:
        raise ValueError('the machine count must be a whole number of at least 1')
    ctx = data.get('context') or {}
    if not ctx.get('rel_path') or not ctx.get('name'):
        raise ValueError('the batch has no shot or asset')
    if not batch_frame_list(data):
        raise ValueError('the batch has no frames to render')
    return data


def load_render_batch(batch_dir):
    batch_dir = Path(batch_dir)
    data = _batch_read_json(batch_dir / 'batch.json')
    if data is None:
        raise ValueError(f'could not read {batch_dir / "batch.json"}')
    validate_batch(data)
    data['_dir'] = str(batch_dir)
    return data


def create_render_batch(project_root, settings, machine_count, retry_of=None, now=None):
    """Write a new batch from render settings (as collected by the Render tab)."""
    batch = {k: v for k, v in dict(settings).items() if not k.startswith('_')}
    batch.update({
        'schema': BATCH_SCHEMA,
        'machine_count': int(machine_count),
        'retry_of': retry_of,
        'created_by': machine_user(),
        'created_on': machine_host(),
        'created_at': _stamp(now),
    })
    batch['id'] = new_batch_id(batch['context']['name'], batch.get('render_name'), batch['version'],
                               retry_of=retry_of, now=now)
    validate_batch(batch)
    root = render_batches_dir(project_root)
    batch_dir = root / batch['id']
    while batch_dir.exists() or (root / f'.deleted-{batch["id"]}').exists():
        batch['id'] += 'b'
        batch_dir = root / batch['id']
    (batch_dir / 'status').mkdir(parents=True, exist_ok=True)
    (batch_dir / 'logs').mkdir(parents=True, exist_ok=True)
    _batch_write_json(batch_dir / 'batch.json', batch)
    batch['_dir'] = str(batch_dir)
    return batch


def batch_context_path(project_root, batch):
    return Path(project_root).joinpath(*[p for p in re.split(r'[\\/]+', batch['context']['rel_path']) if p])


def batch_pass_name(batch, key):
    """Render-folder pass name for a job key (husk: pass path, hrender: 'rop|pass')."""
    if batch.get('mode') == 'hrender':
        rop, _, render_pass = str(key).partition('|')
        key = render_pass or rop
    return str(key).rstrip('/').split('/')[-1]


def batch_output_file(project_root, batch, key, frame):
    name, _ = clean_render_name(batch.get('render_name') or '')
    render_base = batch_context_path(project_root, batch) / 'houdini' / 'render'
    return render_output_path(render_base, batch['context']['name'], name, batch['version'],
                              batch_pass_name(batch, key), int(frame))


def resume_share(project_root, batch, n):
    """What is left of machine n's share, judged by the render folder on this PC.

    Frames whose output exists (non-empty, written after the batch was created, so files left by
    an earlier render into the same version don't count) are skipped, except the single newest
    file, which may have been cut off mid-write and is rendered again. Returns
    (remaining share, skipped count, (key, frame) rendered again or None).
    """
    share = machine_share(batch, n)
    try:
        since = time.mktime(time.strptime(batch.get('created_at') or '', '%Y-%m-%d %H:%M:%S'))
    except ValueError:
        since = 0
    existing = {}
    for key, frames in share.items():
        for f in frames:
            try:
                st = batch_output_file(project_root, batch, key, f).stat()
            except OSError:
                continue
            if st.st_size > 0 and st.st_mtime >= since:
                existing[(key, f)] = st.st_mtime
    rerender = max(existing, key=lambda kf: (existing[kf], kf[1])) if existing else None
    if rerender:
        del existing[rerender]
    remaining = {k: [f for f in fr if (k, f) not in existing] for k, fr in share.items()}
    return remaining, len(existing), rerender


def _status_path(batch, n):
    return Path(batch['_dir']) / 'status' / f'machine_{int(n)}.json'


def read_machine_status(batch, n):
    return _batch_read_json(_status_path(batch, n))


def write_machine_status(batch, n, now=None, new_run=False, **fields):
    """Machine n's status; only the PC rendering slot n writes this file. new_run starts it afresh
    (first take, or taken over, possibly resuming with frames_done > 0)."""
    status = read_machine_status(batch, n) or {}
    if new_run or (fields.get('state') == 'running' and fields.get('frames_done') == 0):
        status = {}  # a new run of this slot (first take, or taken over)
    status.update(fields)
    status.update({'machine': int(n), 'host': machine_host(), 'user': machine_user(),
                   'updated': _stamp(now), 'updated_ts': _now_ts(now)})
    status.setdefault('started', _stamp(now))
    _batch_write_json(_status_path(batch, n), status)
    return status


def slot_state(status, now=None):
    """free (never taken or cancelled), running, stale (running but silent), or done."""
    if not status or status.get('state') == 'cancelled':
        return 'free'
    if status.get('state') == 'done':
        return 'done'
    if _now_ts(now) - float(status.get('updated_ts') or 0) > BATCH_STALE_SECONDS:
        return 'stale'
    return 'running'


def batch_slots(batch, now=None):
    return [{'machine': n, 'state': slot_state(st, now), 'status': st or {}}
            for n in range(1, int(batch['machine_count']) + 1)
            for st in [read_machine_status(batch, n)]]


def batch_state(batch, now=None):
    return 'finished' if all(s['state'] == 'done' for s in batch_slots(batch, now)) else 'active'


def next_free_machine(batch, now=None):
    slots = batch_slots(batch, now)
    for wanted in ('free', 'stale'):
        for s in slots:
            if s['state'] == wanted:
                return s['machine']
    return None


def batch_failed_frames(batch):
    """({job key: sorted failed frames}, [{key, frame, machine, reason}]) from every machine."""
    by_key, details = {}, []
    for n in range(1, int(batch['machine_count']) + 1):
        for f in (read_machine_status(batch, n) or {}).get('failed') or []:
            frames = f.get('frames') or ([f['frame']] if f.get('frame') is not None else [])
            for frame in frames:
                by_key.setdefault(f['key'], set()).add(int(frame))
                details.append({'key': f['key'], 'frame': int(frame), 'machine': n,
                                'reason': f.get('reason', '')})
    return {k: sorted(v) for k, v in by_key.items()}, details


def retry_batch_settings(batch):
    """Settings for a new batch that renders only the failed frames, or None if none failed."""
    failed, _ = batch_failed_frames(batch)
    if not failed:
        return None
    skip = ('id', 'created_by', 'created_on', 'created_at', 'retry_of', 'machine_count', 'schema')
    settings = {k: v for k, v in batch.items() if not k.startswith('_') and k not in skip}
    if batch.get('mode') == 'hrender':
        settings['rop_jobs'] = {k: dict(v, frames=failed[k])
                                for k, v in (batch.get('rop_jobs') or {}).items() if k in failed}
        settings['jobs'] = {}
    else:
        settings['jobs'] = {k: failed[k] for k in (batch.get('jobs') or {}) if k in failed}
    return settings


def _batch_last_activity(batch, slots=None):
    times = [float(s['status'].get('updated_ts') or 0) for s in (slots or batch_slots(batch))]
    try:
        times.append((Path(batch['_dir']) / 'batch.json').stat().st_mtime)
    except OSError:
        pass
    return max(times) if times else 0


def delete_render_batch(batch):
    """Soft delete: the folder is renamed to .deleted-<id>, never removed."""
    src = Path(batch['_dir'])
    dest = src.with_name(f'.deleted-{src.name}')
    k = 1
    while dest.exists():
        dest = src.with_name(f'.deleted-{src.name}-{k}')
        k += 1
    src.rename(dest)
    return dest


def list_render_batches(project_root, now=None, cleanup=True):
    """Batches newest first, each with '_state' (active/finished) and '_slots'. With cleanup,
    finished batches idle for BATCH_KEEP_FINISHED_DAYS are soft-deleted."""
    try:
        dirs = [d for d in render_batches_dir(project_root).iterdir()
                if d.is_dir() and not d.name.startswith('.')]
    except OSError:
        return []
    batches = []
    for d in dirs:
        try:
            batch = load_render_batch(d)
        except ValueError:
            continue
        batch['_slots'] = batch_slots(batch, now)
        batch['_state'] = 'finished' if all(s['state'] == 'done' for s in batch['_slots']) else 'active'
        if (cleanup and batch['_state'] == 'finished'
                and _now_ts(now) - _batch_last_activity(batch, batch['_slots'])
                > BATCH_KEEP_FINISHED_DAYS * 86400):
            try:
                delete_render_batch(batch)
            except OSError:
                pass
            continue
        batches.append(batch)
    batches.sort(key=lambda b: b.get('created_at', ''), reverse=True)
    return batches


def batch_log_path(batch, n, now=None):
    host = _safe_id_part(machine_host())
    return Path(batch['_dir']) / 'logs' / f'machine_{int(n)}_{host}_{_stamp(now, "%Y%m%d-%H%M%S")}.log'


def latest_machine_log(batch, n):
    logs = sorted((Path(batch['_dir']) / 'logs').glob(f'machine_{int(n)}_*.log'),
                  key=lambda p: p.stat().st_mtime)
    return logs[-1] if logs else None


def describe_share(batch, n, limit=4):
    frames = sorted({f for fr in machine_share(batch, n).values() for f in fr})
    shown = ', '.join(str(f) for f in frames[:limit]) + (' …' if len(frames) > limit else '')
    return f'{shown} ({len(frames)} frame{"s" if len(frames) != 1 else ""})'


def describe_slot(slot, now=None):
    st = slot['status']
    state = slot['state']
    done, total = st.get('frames_done'), st.get('frames_total')
    progress = f'· {done}/{total} renders' if done is not None and total else ''
    failed = len({(f.get('key'), f.get('frame')) for f in st.get('failed') or []})
    if state == 'free':
        text = 'free'
    elif state == 'done':
        text = f'done on {st.get("host", "?")}' + (f', {failed} failed' if failed else '')
    elif state == 'stale':
        text = f'no news from {st.get("host", "?")} since {st.get("updated", "?")} (can be retaken)'
    else:
        ago = int((_now_ts(now) - float(st.get('updated_ts') or 0)) // 60)
        text = f'running on {st.get("host", "?")} ({st.get("user", "?")}), updated {ago} min ago'
    return f'{text} {progress}'.strip()


# ---------------------------------------------------------------------------
# Backup
# ---------------------------------------------------------------------------

BACKUP_EXCLUDE_DIR_NAMES = {'__pycache__', '.git'}
BACKUP_EXCLUDE_SUBSTR = '_backup'

WORKING_FILE_EXTENSIONS = sorted({
    ext.lower() for exts in APP_FILE_EXTENSIONS.values() for ext in exts
})

BACKUP_RULES = [
    {
        'id': 'working_files',
        'label': 'Working files',
        'hint': 'DCC scene files: .hip/.hipnc/.hiplc, .ma/.mb, .blend, .nk, .psd, .spp, .ztl …',
        'default': True,
        'extensions': set(WORKING_FILE_EXTENSIONS),
        'basenames': None,
        'path_any': None,
        'path_none': None,
    },
    {
        'id': 'usd_scenes',
        'label': 'USD scenes',
        'hint': '.usd/.usda/.usdc/.usdz anywhere except render folders',
        'default': True,
        'extensions': {'.usd', '.usda', '.usdc', '.usdz'},
        'basenames': None,
        'path_any': None,
        'path_none': ('render',),
    },
    {
        'id': 'metadata',
        'label': 'Metadata & thumbnails',
        'hint': '_metadata.json, _production.json, _thumbnail.png',
        'default': True,
        'extensions': None,
        'basenames': {'_metadata.json', '_production.json', '_thumbnail.png'},
        'path_any': None,
        'path_none': None,
    },
    {
        'id': 'configs',
        'label': 'Project config files',
        'hint': '.json/.csv/.txt/.yaml/.env in mazehub/, DB/, pipeline/',
        'default': True,
        'extensions': {'.json', '.csv', '.txt', '.yaml', '.yml', '.env'},
        'basenames': None,
        'path_any': ('mazehub', 'db', 'pipeline'),
        'path_none': None,
    },
    {
        'id': 'input_footage',
        'label': 'Input footage',
        'hint': 'Any file under input/, plates/, footage/ (e.g. live-action plates)',
        'default': False,
        'extensions': None,
        'basenames': None,
        'path_any': ('input', 'plates', 'footage'),
        'path_none': None,
    },
    {
        'id': 'onset_media',
        'label': 'Onset media',
        'hint': 'Camera/plate media (.mov .ari .r3d .exr …) under onset/, lensgrid/, grainref/',
        'default': False,
        'extensions': {'.mov', '.mp4', '.mxf', '.ari', '.r3d', '.braw', '.exr', '.dpx'},
        'basenames': None,
        'path_any': ('onset', 'lensgrid', 'grainref'),
        'path_none': None,
    },
    {
        'id': 'hdri_photogrammetry',
        'label': 'HDRI & photogrammetry',
        'hint': 'Images under hdri/, photogrammetry/, panorama/ (stitched HDRIs etc.)',
        'default': False,
        'extensions': {'.exr', '.hdr', '.tif', '.tiff', '.jpg', '.jpeg', '.png'},
        'basenames': None,
        'path_any': ('hdri', 'photogrammetry', 'panorama'),
        'path_none': None,
    },
    {
        'id': 'textures',
        'label': 'Textures',
        'hint': 'Any file under texture/, textures/, tex/',
        'default': False,
        'extensions': None,
        'basenames': None,
        'path_any': ('texture', 'textures', 'tex'),
        'path_none': None,
    },
    {
        'id': 'caches_geo',
        'label': 'Caches, geo & exports',
        'hint': 'Any file under cache/, geo/, export/',
        'default': False,
        'extensions': None,
        'basenames': None,
        'path_any': ('cache', 'geo', 'export'),
        'path_none': None,
    },
    {
        'id': 'renders',
        'label': 'Renders',
        'hint': 'Any file under render/ and images/',
        'default': False,
        'extensions': None,
        'basenames': None,
        'path_any': ('render', 'images'),
        'path_none': None,
    },
    {
        'id': 'reference',
        'label': 'Reference & concept',
        'hint': 'Any file under reference/, concept/, storyboard/, annotations/',
        'default': False,
        'extensions': None,
        'basenames': None,
        'path_any': ('reference', 'concept', 'storyboard', 'annotations'),
        'path_none': None,
    },
    {
        'id': 'everything',
        'label': 'Everything',
        'hint': 'All files in the selected folders, ignoring the rules above',
        'default': False,
        'extensions': None,
        'basenames': None,
        'path_any': None,
        'path_none': None,
    },
]

BACKUP_TOP_LEVEL = [
    ('sequence', 'Shots'),
    ('asset', 'Assets'),
    ('lightrigs', 'Light Rigs'),
    ('onset', 'Onset'),
    ('development', 'Development'),
    ('IO', 'IO'),
    ('rnd', 'rnd'),
    ('MISC', 'MISC'),
    ('DB', 'DB'),
    ('mazehub', 'mazehub'),
    ('pipeline', 'pipeline'),
]


def _backup_excluded_part(name):
    lowered = name.lower()
    return name in BACKUP_EXCLUDE_DIR_NAMES or BACKUP_EXCLUDE_SUBSTR in lowered


def _backup_dir_children(base):
    if not base.is_dir():
        return []
    try:
        return sorted(
            (e for e in base.iterdir()
             if e.is_dir() and not e.name.startswith('_')
             and not _backup_excluded_part(e.name)),
            key=lambda p: p.name.lower(),
        )
    except OSError:
        return []


def list_backup_items(project_root):
    root = Path(project_root)

    def _node(path, label=None):
        return {'label': label or path.name, 'path': path, 'children': []}

    items = []
    for folder, label in BACKUP_TOP_LEVEL:
        base = root / folder
        if not base.is_dir():
            continue
        node = _node(base, label)
        if folder == 'asset':
            for cat in _backup_dir_children(base):
                cat_node = _node(cat)
                cat_node['children'] = [_node(a) for a in _backup_dir_children(cat)]
                node['children'].append(cat_node)
        elif folder in ('sequence', 'lightrigs', 'onset'):
            node['children'] = [_node(c) for c in _backup_dir_children(base)]
        items.append(node)
    return items


def _rule_matches(rule, name, suffix, parts_lower):
    extensions = rule.get('extensions')
    if extensions is not None and suffix not in extensions:
        return False
    basenames = rule.get('basenames')
    if basenames is not None and name not in basenames:
        return False
    path_any = rule.get('path_any')
    if path_any:
        if not any(sub in part for part in parts_lower for sub in path_any):
            return False
    path_none = rule.get('path_none')
    if path_none:
        if any(sub in part for part in parts_lower for sub in path_none):
            return False
    return True


def collect_backup_files(project_root, item_paths, enabled_rule_ids,
                         progress_cb=None, cancel_check=None):
    project_root = Path(project_root).resolve()
    rules_by_id = {r['id']: r for r in BACKUP_RULES}
    rules = [rules_by_id[rid] for rid in enabled_rule_ids if rid in rules_by_id]
    catch_all = 'everything' in enabled_rule_ids
    files = []
    seen = set()
    for item in item_paths:
        item = Path(item)
        if not item.exists():
            continue
        base = item if item.is_dir() else item.parent
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if not _backup_excluded_part(d)]
            if cancel_check and cancel_check():
                return files
            for filename in filenames:
                if cancel_check and cancel_check():
                    return files
                src = Path(dirpath) / filename
                try:
                    rel = src.resolve().relative_to(project_root)
                except (OSError, ValueError):
                    continue
                parts_lower = [p.lower() for p in rel.parts]
                if any(_backup_excluded_part(p) for p in rel.parts):
                    continue
                key = str(rel)
                if key in seen:
                    continue
                if not catch_all:
                    suffix = src.suffix.lower()
                    if not any(_rule_matches(r, src.name.lower(), suffix, parts_lower)
                               for r in rules):
                        continue
                seen.add(key)
                files.append((src, rel.as_posix()))
                if progress_cb:
                    progress_cb(len(files), key)
    files.sort(key=lambda pair: pair[1])
    return files


def _is_windows_online_only(path):
    if platform.system() != 'Windows':
        return False
    try:
        import ctypes
        GetFileAttributesW = ctypes.windll.kernel32.GetFileAttributesW
        GetFileAttributesW.argtypes = [ctypes.c_wchar_p]
        GetFileAttributesW.restype = ctypes.c_uint32
        attrs = GetFileAttributesW(str(path))
        if attrs == 0xFFFFFFFF:
            return False
        FILE_ATTRIBUTE_OFFLINE = 0x1000
        FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x40000
        FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x400000
        return bool(attrs & (FILE_ATTRIBUTE_OFFLINE |
                             FILE_ATTRIBUTE_RECALL_ON_OPEN |
                             FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS))
    except Exception:
        return False


def scan_file_size(path):
    """Return (size, is_online_only, is_unsized) from metadata only.

    Never opens the file, so online-only cloud placeholders (OneDrive
    Files On-Demand, rclone mounts) are not hydrated. On Windows the
    reported st_size for placeholders is the remote size.
    """
    try:
        st = os.stat(path)
    except OSError:
        return 0, False, True
    size = st.st_size
    online = _is_windows_online_only(path)
    if size == 0 and not online:
        return 0, False, True
    return size, online, False


def _size_result():
    return {
        'count': 0,
        'bytes': 0,
        'online_count': 0,
        'online_bytes': 0,
        'unsized_count': 0,
    }


def backup_total_size(files):
    result = _size_result()
    for src, _rel in files:
        size, online, unsized = scan_file_size(src)
        result['count'] += 1
        result['bytes'] += size
        if online:
            result['online_count'] += 1
            result['online_bytes'] += size
        if unsized:
            result['unsized_count'] += 1
    return result


def scan_project_size(project_root, progress_cb=None, cancel_check=None):
    """Size of the whole project from metadata only (no file reads)."""
    root = Path(project_root)
    result = _size_result()
    if not root.is_dir():
        return result
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not _backup_excluded_part(d)]
        for filename in filenames:
            if cancel_check and cancel_check():
                return result
            size, online, unsized = scan_file_size(Path(dirpath) / filename)
            result['count'] += 1
            result['bytes'] += size
            if online:
                result['online_count'] += 1
                result['online_bytes'] += size
            if unsized:
                result['unsized_count'] += 1
            scanned += 1
            if progress_cb and scanned % 200 == 0:
                progress_cb(scanned)
    return result


def human_size(num_bytes):
    size = float(num_bytes or 0)
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if size < 1024.0 or unit == 'TB':
            if unit == 'B':
                return f'{int(size)} B'
            return f'{size:.1f} {unit}'
        size /= 1024.0
    return f'{size:.1f} TB'


def run_backup(files, dest, fmt='copy', progress_cb=None, cancel_check=None):
    import shutil
    import zipfile
    dest = Path(dest)
    result = {'done': 0, 'total': len(files), 'errors': [], 'cancelled': False,
              'dest': str(dest)}
    if fmt == 'zip':
        if dest.suffix.lower() != '.zip':
            dest = dest if dest.suffix else dest.with_suffix('.zip')
            result['dest'] = str(dest)
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            result['errors'].append(str(e))
            return result
        with zipfile.ZipFile(dest, 'w', zipfile.ZIP_DEFLATED) as zf:
            for src, rel in files:
                if cancel_check and cancel_check():
                    result['cancelled'] = True
                    return result
                try:
                    zf.write(src, rel)
                except (OSError, ValueError) as e:
                    result['errors'].append(f'{rel}: {e}')
                result['done'] += 1
                if progress_cb:
                    progress_cb(result['done'], result['total'], rel)
    else:
        try:
            dest.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            result['errors'].append(str(e))
            return result
        for src, rel in files:
            if cancel_check and cancel_check():
                result['cancelled'] = True
                return result
            target = dest / rel
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, target)
            except (OSError, ValueError) as e:
                result['errors'].append(f'{rel}: {e}')
            result['done'] += 1
            if progress_cb:
                progress_cb(result['done'], result['total'], rel)
    return result


def print_header(project_root):
    print()
    print('=' * 60)
    print(f'  MAZEHUB PIPELINE TOOL')
    print(f'  Project: {project_root.name}')
    print(f'  Root:    {project_root}')
    print('=' * 60)


def print_menu():
    print()
    print('  MAIN MENU')
    print('  ' + '-' * 40)
    print('   1) Launch Application')
    print('   2) Create Shot Directories')
    print('   3) Create Asset Directories')
    print('   4) Find & Open Project Files')
    print('   5) Show Environment Variables')
    print('   0) Exit')
    print()


def handle_launch_app(apps_config, pipeline_dir):
    print('\n  Available applications:')
    list_apps(apps_config)
    name = input('\n  Enter app name to launch: ').strip()
    if name:
        launch_app(apps_config, name, pipeline_dir)


def get_project_structure(project_root):
    """The project's enabled features/folders/software (all enabled if unset)."""
    from make_folders import normalize_structure
    from settings import get_setting
    return normalize_structure(get_setting('project_structure', None, root=project_root))


def set_project_structure(project_root, structure):
    from make_folders import normalize_structure
    from settings import set_setting
    set_setting('project_structure', normalize_structure(structure), root=project_root)


def handle_create_shot(project_root):
    name = input('  Shot name (e.g. SH010): ').strip()
    if not name:
        return
    from make_folders import make_working_directory
    shot_path = project_root / 'sequence' / name
    if shot_path.exists():
        print(f'  Shot already exists: {name}')
        return
    make_working_directory(str(shot_path), get_project_structure(project_root))
    print(f'  Created shot: {name}')
    print(f'  Location: {shot_path}')


def handle_create_asset(project_root):
    from make_folders import NEW_ASSET_CATEGORY_LIST
    print(f'\n  Categories: {", ".join(NEW_ASSET_CATEGORY_LIST)}')
    category = input('  Category: ').strip().lower()
    if category not in NEW_ASSET_CATEGORY_LIST:
        print(f'  Invalid category. Options: {", ".join(NEW_ASSET_CATEGORY_LIST)}')
        return
    name = input('  Asset name (e.g. MainCharacter): ').strip()
    if not name:
        return
    from make_folders import make_working_directory
    folder_name = name.lower().replace(' ', '_')
    asset_path = project_root / 'asset' / category / folder_name
    if asset_path.exists():
        print(f'  Asset already exists: {category}/{folder_name}')
        return
    make_working_directory(str(asset_path), get_project_structure(project_root))
    write_asset_meta(asset_path, {
        'display_name': name,
        'folder_name': folder_name,
    })
    print(f'  Created asset: {category}/{name}')
    print(f'  Location: {asset_path}')


def handle_find_files(project_root, apps_config, pipeline_dir):
    print('\n  Searching for project files...')
    results = find_project_files(project_root, apps_config)

    if not results:
        print('  No project files found for configured applications.')
        return

    idx = 1
    file_map = {}
    for app_name in sorted(results):
        print(f'\n  [{app_name}]')
        for fp in results[app_name]:
            rel = fp.relative_to(project_root)
            print(f'    {idx:3d}. {rel}')
            file_map[idx] = (app_name, fp, rel)
            idx += 1

    choice = input('\n  Enter number to open file (or Enter to skip): ').strip()
    if not choice.isdigit():
        return
    num = int(choice)
    if num not in file_map:
        return

    app_name, file_path, rel = file_map[num]
    cfg = apps_config[app_name]
    exec_path = pipeline_dir / cfg['subdir'] / cfg['executable']

    print(f'  Opening {rel} with {cfg["display_name"]}...')
    try:
        if platform.system() == 'Windows':
            subprocess.Popen([str(exec_path), str(file_path)], shell=True)
        elif platform.system() == 'Darwin':
            subprocess.Popen(['open', str(file_path)])
        else:
            subprocess.Popen([str(exec_path), str(file_path)], shell=True)
    except Exception as e:
        print(f'  Failed to open file: {e}')


def show_env_vars(env_vars):
    print()
    for key in sorted(env_vars):
        print(f'    {key:25s} = {env_vars[key]}')


def main():
    from settings import RegistryUnreadable
    try:
        project_root = find_project_root()
    except RegistryUnreadable as e:
        # Adding a project now would overwrite the unreadable list.
        print(f"\n  Can't read the project list ({e}). Try again once it has synced.")
        return
    if project_root is None:
        from settings import list_projects, add_project, set_active_project
        print('\n  No active project.')
        for p in list_projects():
            print(f"    - {p['name']}: {p['root']}")
        choice = input('  Enter project root to add (blank to quit): ').strip()
        if not choice:
            return
        candidate = Path(choice).expanduser()
        if not candidate.is_dir():
            print(f'  Not a directory: {candidate}')
            return
        add_project(candidate)
        set_active_project(str(candidate))
        project_root = candidate
    pipeline_dir = find_pipeline_dir()

    env_vars = setup_environment(project_root, pipeline_dir)
    apps_config = load_apps_config()

    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))

    print_header(project_root)

    while True:
        print_menu()
        choice = input('  Select option: ').strip()

        if choice == '1':
            handle_launch_app(apps_config, pipeline_dir)
        elif choice == '2':
            handle_create_shot(project_root)
        elif choice == '3':
            handle_create_asset(project_root)
        elif choice == '4':
            handle_find_files(project_root, apps_config, pipeline_dir)
        elif choice == '5':
            show_env_vars(env_vars)
        elif choice == '0':
            print('\n  Goodbye!\n')
            break
        else:
            print('  Invalid option.')

def send_teams_notification(webhook_url, shot, usd_file, passes, start_frame,
                            end_frame, interval, version, render_engine,
                            exit_code, render_time, project_root='',
                            cancelled=False, start_time='', end_time='',
                            first_frame_path='', context_type='shot',
                            failures=None, skipped=None, total_jobs=None, resolution='',
                            batch='', total_frames=None):
    if not webhook_url:
        return False
    card = build_render_card(
        shot, usd_file, passes, start_frame, end_frame, interval, version, render_engine,
        exit_code, render_time, project_root, cancelled, start_time, end_time,
        first_frame_path, context_type, failures, skipped, total_jobs, resolution,
        batch, total_frames)
    data = json.dumps(card).encode('utf-8')
    req = urllib.request.Request(
        webhook_url,
        data=data,
        headers={'Content-Type': 'application/json'},
        method='POST',
    )
    try:
        urllib.request.urlopen(req, timeout=10)
        return True
    except Exception:
        return False


TEAMS_MAX_FAILURE_ROWS = 15


def _engine_label(render_engine):
    if render_engine in ('xpu', 'cpu'):
        return f'Karma {render_engine.upper()}'
    if render_engine == 'usd':
        return 'From USD render settings'
    return render_engine


def build_render_card(shot, usd_file, passes, start_frame, end_frame, interval, version,
                      render_engine, exit_code, render_time, project_root='', cancelled=False,
                      start_time='', end_time='', first_frame_path='', context_type='shot',
                      failures=None, skipped=None, total_jobs=None, resolution='',
                      batch='', total_frames=None):
    """The Teams MessageCard for a finished render."""
    failures = list(failures or [])
    skipped = list(skipped or [])
    all_failed = bool(failures) and bool(total_jobs) and len(failures) >= total_jobs
    if cancelled:
        status = 'Cancelled'
        color = 'F39C12'
    elif failures and not all_failed:
        n = len(failures)
        status = f'Finished with {n} failed frame{"s" if n != 1 else ""}'
        color = 'F39C12'
    elif exit_code == 0:
        status = 'Succeeded'
        color = '2ECC71'
    else:
        status = 'Failed'
        color = 'E74C3C'

    frames = list(range(start_frame, end_frame + 1, max(interval, 1)))
    if total_frames is None:
        total_frames = len(frames) * len(passes)

    summary_facts = [
        {'name': 'Asset' if context_type == 'asset' else 'Shot', 'value': shot},
        {'name': 'Status', 'value': status},
        {'name': 'Passes', 'value': ', '.join(passes)},
        {'name': 'Frame Range', 'value': f'{start_frame} - {end_frame}'},
        {'name': 'Version', 'value': f'v{version:03d}'},
        {'name': 'Started By', 'value': _get_display_name()},
    ]
    if batch:
        batch_id, _, machine = str(batch).partition(' · ')
        summary_facts.insert(1, {'name': 'Batch', 'value': batch_id})
        if machine:
            summary_facts.insert(2, {'name': 'Machine', 'value': machine[0].upper() + machine[1:]})
    if failures:
        summary_facts.insert(2, {'name': 'Failed Frames', 'value': failed_frames_by_pass(failures)})
    if skipped:
        summary_facts.insert(3 if failures else 2,
                             {'name': 'Skipped Frames', 'value': failed_frames_by_pass(skipped)})

    detail_facts = [
        {'name': 'USD File', 'value': usd_file},
        {'name': 'Interval', 'value': str(interval)},
        {'name': 'Total Frames', 'value': str(total_frames)},
        {'name': 'Engine', 'value': _engine_label(render_engine)},
        *([{'name': 'Resolution', 'value': resolution}] if resolution else []),
        {'name': 'Render Time', 'value': render_time},
    ]
    if start_time:
        detail_facts.append({'name': 'Start Time', 'value': start_time})
    if end_time:
        detail_facts.append({'name': 'End Time', 'value': end_time})
    if first_frame_path:
        detail_facts.append({'name': 'First Frame', 'value': first_frame_path})

    card = {
        '@type': 'MessageCard',
        '@context': 'http://schema.org/extensions',
        'themeColor': color,
        'summary': f'Render {status}: {shot}',
        'sections': [{
            'activityTitle': f'Render {status}',
            'activitySubtitle': f'{shot} — {usd_file}',
            'facts': summary_facts,
            'markdown': True,
        }, {
            'title': 'Details',
            'facts': detail_facts,
            'markdown': True,
        }],
    }
    if failures:
        rows = []
        for f in failures[:TEAMS_MAX_FAILURE_ROWS]:
            where = _pass_label(f.get('pass'))
            if f.get('frame') is not None:
                where = f'{where} {f["frame"]}'
            rows.append({'name': where, 'value': f.get('reason') or f'exit code {f.get("code")}'})
        if len(failures) > TEAMS_MAX_FAILURE_ROWS:
            rows.append({'name': '…',
                         'value': f'and {len(failures) - TEAMS_MAX_FAILURE_ROWS} more (see render log)'})
        card['sections'].append({
            'title': 'Failed Frames (each retried once)',
            'facts': rows,
            'markdown': True,
        })

    if project_root:
        card['potentialAction'] = [{
            '@type': 'OpenUri',
            'name': 'Open in MazeHub',
            'targets': [{'os': 'default', 'uri': str(project_root)}],
        }]
    return card


def send_dailies_notification(webhook_url, shot, artist, file_path,
                              frame_range='', notes=''):
    if not webhook_url:
        return False

    facts = [
        {'name': 'Shot', 'value': shot},
        {'name': 'Artist', 'value': artist},
    ]
    if frame_range:
        facts.append({'name': 'Frame Range', 'value': frame_range})
    if notes:
        facts.append({'name': 'Notes', 'value': notes})

    card = {
        '@type': 'MessageCard',
        '@context': 'http://schema.org/extensions',
        'themeColor': '3498DB',
        'summary': f'Dailies: {shot}',
        'sections': [{
            'activityTitle': f'Dailies: {shot}',
            'facts': facts,
            'markdown': True,
        }],
        'potentialAction': [{
            '@type': 'OpenUri',
            'name': 'Open File',
            'targets': [{'os': 'default', 'uri': str(file_path)}],
        }],
    }

    data = json.dumps(card).encode('utf-8')
    req = urllib.request.Request(
        webhook_url,
        data=data,
        headers={'Content-Type': 'application/json'},
        method='POST',
    )
    try:
        urllib.request.urlopen(req, timeout=10)
        return True
    except Exception:
        return False


def send_production_notification(webhook_url, item_type, item_name, category,
                               task, from_status, to_status, user=''):
    if not webhook_url:
        return False
    if to_status == 'Not applicable':
        return False

    if not user:
        user = _get_display_name()

    # Color by new status
    color_map = {
        'Not started': 'E74C3C',
        'Work in progress': 'F39C12',
        'Pending review': '3498DB',
        'Finished': '2ECC71',
        'Not applicable': '95A5A6',
    }
    color = color_map.get(to_status, '3498DB')

    label = f'{item_type.title()}: {item_name}' if item_type else item_name

    facts = [
        {'name': 'Item', 'value': label},
        {'name': 'Task', 'value': task},
        {'name': 'Status', 'value': f'{from_status} → {to_status}'},
        {'name': 'Updated By', 'value': user},
    ]
    if category and category != item_name:
        # Only add extra context if useful; for assets include category prefix already in label?
        # Keep category as separate fact for assets
        if item_type == 'asset':
            facts.insert(1, {'name': 'Category', 'value': category})

    card = {
        '@type': 'MessageCard',
        '@context': 'http://schema.org/extensions',
        'themeColor': color,
        'summary': f'Production: {label} — {task} {from_status} → {to_status}',
        'sections': [{
            'activityTitle': f'Production Update — {task}',
            'activitySubtitle': label,
            'facts': facts,
            'markdown': True,
        }],
    }

    data = json.dumps(card).encode('utf-8')
    req = urllib.request.Request(
        webhook_url,
        data=data,
        headers={'Content-Type': 'application/json'},
        method='POST',
    )
    try:
        urllib.request.urlopen(req, timeout=10)
        return True
    except Exception:
        return False


if __name__ == '__main__':
    main()
