import math
from collections import defaultdict
from typing import List, Set, Tuple
import mmd_scripting.core.nuthouse01_core as core
import mmd_scripting.core.nuthouse01_vmd_struct as vmdstruct
import mmd_scripting.core.nuthouse01_vmd_parser as vmdlib
import mmd_scripting.scripts_for_gui.convert_vmd_to_txt as vmdtxt

_SCRIPT_VERSION = "Script version: Gemini/Yklvr - v1.0.0 - 2026/12/14"

helptext = '''=================================================
vmd_prune_baked:
Prunes redundant/intermediate keyframes from baked .vmd or VMD-as-text (.txt) motion files
while preserving pose accuracy, peak reversals, and smooth trajectories.
- Supports direct .vmd -> _pruned.vmd conversion as well as .txt -> _pruned.txt.
- Always keeps keyframes where phys_disable changes.
- Discards interior frames of flat holds (< 0.002 pos/morph, < 0.02 deg rot).
- Uses 3D quaternion SLERP error and configurable position/rotation tolerances
  (prompted at runtime with defaults) to keep only necessary curve keyframes.
'''

# Thresholds for detecting flat holds / microscopic step noise
POS_MORPH_EPS = 0.002
ROT_EPS = 0.02

# Minimum reversal magnitude required to pre-lock a peak/valley anchor
PEAK_POS_EPS = 0.05
PEAK_ROT_EPS = 0.75

# Maximum allowed deviation from the baked trajectory (with smooth linear interpolation)
POS_CURVE_TOL = 0.08    # MMD units (~6 mm)
ROT_CURVE_TOL = 1.5     # degrees (true 3D angular deviation)
MORPH_CURVE_TOL = 0.01  # morph weight (0.0 to 1.0)

def _euler_to_quat(rx_deg: float, ry_deg: float, rz_deg: float) -> Tuple[float, float, float, float]:
    """Convert MMD Euler angles (degrees, ZXY order) to unit quaternion (w, x, y, z)."""
    hx = math.radians(rx_deg) * 0.5
    hy = math.radians(ry_deg) * 0.5
    hz = math.radians(rz_deg) * 0.5
    cx, sx = math.cos(hx), math.sin(hx)
    cy, sy = math.cos(hy), math.sin(hy)
    cz, sz = math.cos(hz), math.sin(hz)
    # Z * X * Y rotation order used by MMD/MMM
    w = cz * cx * cy - sz * sx * sy
    x = cz * sx * cy - sz * cx * sy
    y = cz * cx * sy + sz * sx * cy
    z = sz * cx * cy + cz * sx * sy
    return (w, x, y, z)

def _quat_slerp_angle_err_deg(
    q0: Tuple[float, float, float, float],
    q1: Tuple[float, float, float, float],
    q_target: Tuple[float, float, float, float],
    alpha: float,
) -> float:
    """Return angular error in degrees between SLERP(q0, q1, alpha) and q_target."""
    w0, x0, y0, z0 = q0
    w1, x1, y1, z1 = q1
    dot = w0 * w1 + x0 * x1 + y0 * y1 + z0 * z1
    if dot < 0.0:
        w1, x1, y1, z1 = -w1, -x1, -y1, -z1
        dot = -dot

    if dot > 0.9995:
        ws = w0 + alpha * (w1 - w0)
        xs = x0 + alpha * (x1 - x0)
        ys = y0 + alpha * (y1 - y0)
        zs = z0 + alpha * (z1 - z0)
        norm = math.sqrt(ws * ws + xs * xs + ys * ys + zs * zs)
        ws, xs, ys, zs = ws / norm, xs / norm, ys / norm, zs / norm
    else:
        theta_0 = math.acos(max(-1.0, min(1.0, dot)))
        sin_theta_0 = math.sin(theta_0)
        s0 = math.sin((1.0 - alpha) * theta_0) / sin_theta_0
        s1 = math.sin(alpha * theta_0) / sin_theta_0
        ws = s0 * w0 + s1 * w1
        xs = s0 * x0 + s1 * x1
        ys = s0 * y0 + s1 * y1
        zs = s0 * z0 + s1 * z1

    err_dot = abs(ws * q_target[0] + xs * q_target[1] + ys * q_target[2] + zs * q_target[3])
    return math.degrees(2.0 * math.acos(max(-1.0, min(1.0, err_dot))))
	
def _unwrap_angles(angles: List[float]) -> List[float]:
    if not angles:
        return []
    out = [angles[0]]
    for a in angles[1:]:
        diff = a - out[-1]
        while diff > 180.0:
            diff -= 360.0
        while diff < -180.0:
            diff += 360.0
        out.append(out[-1] + diff)
    return out


def _direction_signs(vals_a: List[float], vals_b: List[float], eps_list: List[float]) -> Tuple[int, ...]:
    signs = []
    for a, b, eps in zip(vals_a, vals_b, eps_list):
        diff = b - a
        if abs(diff) < eps:
            signs.append(0)
        elif diff > 0:
            signs.append(1)
        else:
            signs.append(-1)
    return tuple(signs)


def _dedupe_same_frame_bones(frames: List[vmdstruct.VmdBoneFrame]) -> List[vmdstruct.VmdBoneFrame]:
    deduped = []
    for f in frames:
        if deduped and deduped[-1].f == f.f:
            prev = deduped[-1]
            prev_mag = sum(abs(x) for x in prev.pos) + sum(abs(x) for x in prev.rot)
            curr_mag = sum(abs(x) for x in f.pos) + sum(abs(x) for x in f.rot)
            if curr_mag >= prev_mag:
                deduped[-1] = f
        else:
            deduped.append(f)
    return deduped


def _dedupe_same_frame_morphs(frames: List[vmdstruct.VmdMorphFrame]) -> List[vmdstruct.VmdMorphFrame]:
    deduped = []
    for f in frames:
        if deduped and deduped[-1].f == f.f:
            prev = deduped[-1]
            if abs(f.val) >= abs(prev.val):
                deduped[-1] = f
        else:
            deduped.append(f)
    return deduped


def _rdp_subdivide(
    times: List[int],
    channels: List[List[float]],
    tols: List[float],
    start: int,
    end: int,
    keep: Set[int],
) -> None:
    if end <= start + 1:
        return

    t0, t1 = times[start], times[end]
    dt = t1 - t0
    max_ratio = 0.0
    max_idx = -1

    for i in range(start + 1, end):
        alpha = (times[i] - t0) / dt if dt != 0 else 0.0
        frame_ratio = 0.0
        for ch, tol in zip(channels, tols):
            interp = ch[start] + alpha * (ch[end] - ch[start])
            ratio = abs(ch[i] - interp) / tol
            if ratio > frame_ratio:
                frame_ratio = ratio
        if frame_ratio > max_ratio:
            max_ratio = frame_ratio
            max_idx = i

    if max_ratio > 1.0 and max_idx != -1:
        keep.add(max_idx)
        _rdp_subdivide(times, channels, tols, start, max_idx, keep)
        _rdp_subdivide(times, channels, tols, max_idx, end, keep)

def _rdp_bone_subdivide(
    times: List[int],
    pos_channels: List[List[float]],
    quats: List[Tuple[float, float, float, float]],
    pos_tol: float,
    rot_tol: float,
    start: int,
    end: int,
    keep: Set[int],
) -> None:
    if end <= start + 1:
        return

    t0, t1 = times[start], times[end]
    dt = t1 - t0
    max_ratio = 0.0
    max_idx = -1

    for i in range(start + 1, end):
        alpha = (times[i] - t0) / dt if dt != 0 else 0.0
        frame_ratio = 0.0
        for ch in pos_channels:
            interp = ch[start] + alpha * (ch[end] - ch[start])
            ratio = abs(ch[i] - interp) / pos_tol
            if ratio > frame_ratio:
                frame_ratio = ratio

        rot_err = _quat_slerp_angle_err_deg(quats[start], quats[end], quats[i], alpha)
        rot_ratio = rot_err / rot_tol
        if rot_ratio > frame_ratio:
            frame_ratio = rot_ratio

        if frame_ratio > max_ratio:
            max_ratio = frame_ratio
            max_idx = i

    if max_ratio > 1.0 and max_idx != -1:
        keep.add(max_idx)
        _rdp_bone_subdivide(times, pos_channels, quats, pos_tol, rot_tol, start, max_idx, keep)
        _rdp_bone_subdivide(times, pos_channels, quats, pos_tol, rot_tol, max_idx, end, keep)

def _prune_bone_track(
    frames: List[vmdstruct.VmdBoneFrame],
    pos_tol: float = POS_CURVE_TOL,
    rot_tol: float = ROT_CURVE_TOL,
) -> List[vmdstruct.VmdBoneFrame]:
    frames = sorted(frames, key=lambda b: b.f)
    frames = _dedupe_same_frame_bones(frames)

    n = len(frames)
    if n <= 2:
        return list(frames)

    times = [b.f for b in frames]
    channels = [
        [b.pos[0] for b in frames],
        [b.pos[1] for b in frames],
        [b.pos[2] for b in frames],
        _unwrap_angles([b.rot[0] for b in frames]),
        _unwrap_angles([b.rot[1] for b in frames]),
        _unwrap_angles([b.rot[2] for b in frames]),
    ]
    step_eps = [POS_MORPH_EPS, POS_MORPH_EPS, POS_MORPH_EPS, ROT_EPS, ROT_EPS, ROT_EPS]

    quats = [_euler_to_quat(b.rot[0], b.rot[1], b.rot[2]) for b in frames]
    peak_eps = [PEAK_POS_EPS, PEAK_POS_EPS, PEAK_POS_EPS, PEAK_ROT_EPS, PEAK_ROT_EPS, PEAK_ROT_EPS]
    keep: Set[int] = {0, n - 1}

    for i in range(1, n - 1):
        if frames[i].phys_off != frames[i - 1].phys_off:
            keep.add(i - 1)
            keep.add(i)
            continue

        prev_vals = [ch[i - 1] for ch in channels]
        curr_vals = [ch[i] for ch in channels]
        next_vals = [ch[i + 1] for ch in channels]

        s_prev = _direction_signs(prev_vals, curr_vals, step_eps)
        s_next = _direction_signs(curr_vals, next_vals, step_eps)

        prev_flat = all(s == 0 for s in s_prev)
        next_flat = all(s == 0 for s in s_next)

        if prev_flat and next_flat:
            continue

        if prev_flat != next_flat:
            keep.add(i)
            continue

        p_prev = _direction_signs(prev_vals, curr_vals, peak_eps)
        p_next = _direction_signs(curr_vals, next_vals, peak_eps)
        for a, b in zip(p_prev, p_next):
            if a != 0 and b != 0 and a != b:
                keep.add(i)
                break

    anchors = sorted(keep)
    for a, b in zip(anchors, anchors[1:]):
        if b > a + 1:
            _rdp_bone_subdivide(times, channels[:3], quats, pos_tol, rot_tol, a, b, keep)

    return [frames[i] for i in sorted(keep)]


def _prune_morph_track(frames: List[vmdstruct.VmdMorphFrame]) -> List[vmdstruct.VmdMorphFrame]:
    frames = sorted(frames, key=lambda m: m.f)
    frames = _dedupe_same_frame_morphs(frames)

    n = len(frames)
    if n <= 2:
        return list(frames)

    times = [m.f for m in frames]
    vals = [m.val for m in frames]
    step_eps = [POS_MORPH_EPS]
    curve_tols = [MORPH_CURVE_TOL]

    keep: Set[int] = {0, n - 1}

    for i in range(1, n - 1):
        s_prev = _direction_signs([vals[i - 1]], [vals[i]], step_eps)
        s_next = _direction_signs([vals[i]], [vals[i + 1]], step_eps)

        if s_prev == (0,) and s_next == (0,):
            continue

        if s_prev != s_next:
            keep.add(i)

    anchors = sorted(keep)
    for a, b in zip(anchors, anchors[1:]):
        if b > a + 1:
            _rdp_subdivide(times, [vals], curve_tols, a, b, keep)

    return [frames[i] for i in sorted(keep)]


def prune_vmd_data(
    vmd: vmdstruct.Vmd,
    pos_tol: float = POS_CURVE_TOL,
    rot_tol: float = ROT_CURVE_TOL,
    moreinfo: bool = False,
) -> vmdstruct.Vmd:
    bones_by_name = defaultdict(list)
    for bf in vmd.boneframes:
        bones_by_name[bf.name].append(bf)

    pruned_bones = []
    for name, b_list in bones_by_name.items():
        pruned_bones.extend(_prune_bone_track(b_list, pos_tol=pos_tol, rot_tol=rot_tol))

    morphs_by_name = defaultdict(list)
    for mf in vmd.morphframes:
        morphs_by_name[mf.name].append(mf)

    pruned_morphs = []
    for name, m_list in morphs_by_name.items():
        pruned_morphs.extend(_prune_morph_track(m_list))

    if moreinfo:
        core.MY_PRINT_FUNC(f"Bone frames: {len(vmd.boneframes)} -> {len(pruned_bones)}")
        core.MY_PRINT_FUNC(f"Morph frames: {len(vmd.morphframes)} -> {len(pruned_morphs)}")

    return vmdstruct.Vmd(
        vmd.header,
        pruned_bones,
        pruned_morphs,
        vmd.camframes,
        vmd.lightframes,
        vmd.shadowframes,
        vmd.ikdispframes,
    )


def _prompt_float(prompt_text: str, default_val: float) -> float:
    def _valid_non_neg_float(s: str) -> bool:
        if s.strip() == "":
            return True
        try:
            return float(s) >= 0.0
        except ValueError:
            return False

    raw = core.MY_GENERAL_INPUT_FUNC(_valid_non_neg_float, prompt_text)
    if raw is None or raw.strip() == "":
        return default_val
    return float(raw)

def main(moreinfo: bool = False):
    core.MY_PRINT_FUNC("Select a baked .vmd (or VMD-as-text .txt) file to prune.")
    input_filename = core.MY_FILEPROMPT_FUNC("VMD or VMD-text file", (".vmd", ".txt"))

    pos_tol = _prompt_float(
        f"Position curve tolerance in MMD units (lower = less IK jitter, leave blank for default {POS_CURVE_TOL}):",
        POS_CURVE_TOL,
    )
    rot_tol = _prompt_float(
        f"Rotation curve tolerance in degrees (lower = tighter angles, leave blank for default {ROT_CURVE_TOL}):",
        ROT_CURVE_TOL,
    )

    core.MY_PRINT_FUNC(f"Pruning with pos_tol={pos_tol}, rot_tol={rot_tol}...")
    is_vmd = input_filename.lower().endswith(".vmd")
    if is_vmd:
        vmd_data = vmdlib.read_vmd(input_filename, moreinfo=moreinfo)
    else:
        vmd_data = vmdtxt.read_vmdtext(input_filename)

    pruned_vmd = prune_vmd_data(vmd_data, pos_tol=pos_tol, rot_tol=rot_tol, moreinfo=moreinfo)

    base = core.filepath_splitext(input_filename)[0]
    if is_vmd:
        out_path = core.filepath_get_unused_name(base + "_pruned.vmd")
        vmdlib.write_vmd(out_path, pruned_vmd, moreinfo=moreinfo)
    else:
        out_path = core.filepath_get_unused_name(base + "_pruned.txt")
        vmdtxt.write_vmdtext(out_path, pruned_vmd)

    core.MY_PRINT_FUNC("Done!")


if __name__ == '__main__':
    core.MY_PRINT_FUNC(_SCRIPT_VERSION)
    core.MY_PRINT_FUNC(helptext)
    core.RUN_WITH_TRACEBACK(main)