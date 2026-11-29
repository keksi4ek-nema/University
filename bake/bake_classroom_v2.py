# -*- coding: utf-8 -*-
"""
Автоматическое запекание света Cycles (Combined Lightmap + Color Management сцены)
из classroom_2.0.blend в оптимизированный model.glb (KHR_materials_unlit + Draco)
для GitHub Pages. Подходит для запуска локально и в GitHub Actions (Linux headless).

Запуск:
    blender --background bake/classroom_2.0.blend --python bake/bake_classroom.py -- practice_of_educational_environment/model.glb --samples 48
"""

import os
import sys
import math
import time
import tempfile
import bpy

DEFAULT_SAMPLES = 48
USE_DENOISE = True
JPEG_QUALITY = 88
ENABLE_DRACO = True

ATLAS_CONFIG = {
    "room":      {"res": 4096, "margin": 8, "island_margin": 0.0025},
    "furniture": {"res": 4096, "margin": 8, "island_margin": 0.0020},
    "posters":   {"res": 2048, "margin": 6, "island_margin": 0.0030},
    "details":   {"res": 1024, "margin": 4, "island_margin": 0.0020},
}


def parse_cli_args():
    blend_dir = os.path.dirname(bpy.data.filepath) if bpy.data.filepath else os.getcwd()
    out_path = os.path.join(blend_dir, "model.glb")
    samples = DEFAULT_SAMPLES

    if "--" in sys.argv:
        args = sys.argv[sys.argv.index("--") + 1:]
        i = 0
        while i < len(args):
            a = args[i]
            if a == "--samples" and i + 1 < len(args):
                samples = max(8, int(args[i + 1]))
                i += 2
            elif not a.startswith("--"):
                out_path = os.path.abspath(a)
                i += 1
            else:
                i += 1

    return out_path, samples


def log(msg):
    print(f"[BAKE] {msg}", flush=True)


def set_cycles_device(scene):
    scene.render.engine = 'CYCLES'
    scene.cycles.device = 'CPU'
    try:
        prefs = bpy.context.preferences.addons['cycles'].preferences
        for backend in ('OPTIX', 'CUDA', 'HIP', 'METAL', 'ONEAPI'):
            try:
                prefs.compute_device_type = backend
                prefs.get_devices()
                gpu_found = False
                for dev in prefs.devices:
                    if dev.type == backend:
                        dev.use = True
                        gpu_found = True
                    else:
                        dev.use = False
                if gpu_found:
                    scene.cycles.device = 'GPU'
                    log(f"Устройство Cycles: GPU ({backend})")
                    return
            except Exception:
                continue
    except Exception:
        pass
    log(f"Устройство Cycles: CPU (потоков: {os.cpu_count() or 1}, OpenImageDenoise={USE_DENOISE})")


def is_render_visible(obj):
    if obj.hide_render:
        return False
    if obj.users_collection and all(col.hide_render for col in obj.users_collection):
        return False
    return True


def is_lamp_object(obj):
    if obj.name.lower() == "lamps":
        return True
    mats = [slot.material for slot in obj.material_slots if slot.material]
    return bool(mats) and all(m.name == "LAMP" for m in mats)


def is_blend_object(obj):
    mats = [slot.material for slot in obj.material_slots if slot.material]
    return any(m.name == "BLEND_MODEL" for m in mats)


def classify_object(obj):
    name = obj.name
    if name.startswith("Cube.001_Cube.") or name.startswith("RJ-45") or name == "Switcher":
        return "details"
    if name in ("Base", "Base.002", "Base.003", "baza", "peregorodkas", "Door",
                "Cube.010", "Cube.011", "Cube.012",
                "Plane", "Plane.001", "Plane.002", "Plane.003", "Plane.004", "Plane.005"):
        return "room"
    if name in ("Plane.007", "Plane.008", "Plane.009", "Plane.010", "Plane.011", "Plane.012",
                "Board", "Board.001", "WhiteBoard", "WhiteBoard.001",
                "Ruler", "Treugol", "Cylinder", "Cube.005", "Icosphere",
                "for_hand", "for_hand.001", "for_hand.002"):
        return "posters"
    if name in ("Big_Shkaf", "Shkaf", "Prepod_Table", "Prepod_Table.001",
                "Chairs", "Chairs.001", "Chairs.002", "Chairs.003",
                "Cube.002", "Cube.004", "Cube.024", "Cube.025",
                "Cube", "Cube.001", "Cube.003", "Cube.006", "Cube.013",
                "PC", "keyboard", "mice", "mmonitor", "leg", "screen",
                "legs", "sit", "back", "hand", "metal", "plastic_sit", "circle_legs", "STOYAK"):
        return "furniture"
    for slot in obj.material_slots:
        if slot.material and slot.material.name.startswith("POSTER"):
            return "posters"
    return "details"


def ensure_object_mode():
    if bpy.context.mode != 'OBJECT':
        bpy.ops.object.mode_set(mode='OBJECT')


def unhide_for_ops(obj):
    obj.hide_viewport = False
    obj.hide_select = False
    try:
        obj.hide_set(False)
    except Exception:
        pass


def select_only(objs):
    ensure_object_mode()
    bpy.ops.object.select_all(action='DESELECT')
    for obj in objs:
        unhide_for_ops(obj)
        obj.select_set(True)
    if objs:
        bpy.context.view_layer.objects.active = objs[0]


def ensure_default_material(obj):
    if not obj.data.materials:
        mat = bpy.data.materials.get("_DefaultBakeMat")
        if mat is None:
            mat = bpy.data.materials.new("_DefaultBakeMat")
            mat.use_nodes = True
        obj.data.materials.append(mat)
    else:
        for i, mat in enumerate(obj.data.materials):
            if mat is None:
                fallback = bpy.data.materials.get("_DefaultBakeMat")
                if fallback is None:
                    fallback = bpy.data.materials.new("_DefaultBakeMat")
                    fallback.use_nodes = True
                obj.data.materials[i] = fallback


def prepare_meshes(raw_objs):
    log(f"Подготовка {len(raw_objs)} объектов (конвертация, модификаторы, масштаб)...")
    ready = []
    for obj in raw_objs:
        unhide_for_ops(obj)

        if obj.type != 'MESH':
            select_only([obj])
            bpy.ops.object.convert(target='MESH')

        if obj.type != 'MESH' or not obj.data or len(obj.data.polygons) == 0:
            continue

        if obj.data.users > 1:
            obj.data = obj.data.copy()

        obj.lock_location = (False, False, False)
        obj.lock_rotation = (False, False, False)
        obj.lock_scale = (False, False, False)

        select_only([obj])
        if obj.modifiers:
            bpy.ops.object.convert(target='MESH')

        if not obj.data or len(obj.data.polygons) == 0:
            continue

        if obj.parent is not None:
            bpy.ops.object.parent_clear(type='CLEAR_KEEP_TRANSFORM')

        det = obj.matrix_world.determinant()
        bpy.ops.object.transform_apply(location=False, rotation=False, scale=True)
        if det < 0:
            bpy.ops.object.mode_set(mode='EDIT')
            bpy.ops.mesh.select_all(action='SELECT')
            bpy.ops.mesh.flip_normals()
            bpy.ops.object.mode_set(mode='OBJECT')

        ensure_default_material(obj)
        ready.append(obj)

    return ready


def create_bake_uvs(objs, island_margin):
    for obj in objs:
        uvs = obj.data.uv_layers
        orig_render_uv = None
        for uv in uvs:
            if uv.active_render:
                orig_render_uv = uv
                break
        if orig_render_uv is None and len(uvs) > 0:
            orig_render_uv = uvs[0]
            orig_render_uv.active_render = True

        bake_uv = uvs.get("BakeUV")
        if bake_uv is None:
            bake_uv = uvs.new(name="BakeUV")
        uvs.active = bake_uv
        if orig_render_uv is not None:
            orig_render_uv.active_render = True

    select_only(objs)
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.mesh.select_all(action='SELECT')
    bpy.ops.uv.smart_project(
        angle_limit=math.radians(66.0),
        island_margin=island_margin,
        area_weight=0.0,
        correct_aspect=True,
        scale_to_bounds=True,
    )
    bpy.ops.object.mode_set(mode='OBJECT')


def make_unlit_material(mat_name, image=None, color=(1.0, 1.0, 1.0, 1.0)):
    mat = bpy.data.materials.new(name=mat_name)
    mat.use_nodes = True
    mat.use_backface_culling = False
    nt = mat.node_tree
    nt.nodes.clear()

    out = nt.nodes.new("ShaderNodeOutputMaterial")
    out.location = (320, 0)

    # Background -> Material Output экспортируется Khronos glTF I/O как KHR_materials_unlit
    bg = nt.nodes.new("ShaderNodeBackground")
    bg.location = (60, 0)
    bg.inputs["Strength"].default_value = 1.0

    if image is not None:
        tex = nt.nodes.new("ShaderNodeTexImage")
        tex.location = (-260, 0)
        tex.image = image
        nt.links.new(tex.outputs["Color"], bg.inputs["Color"])
    else:
        bg.inputs["Color"].default_value = color

    nt.links.new(bg.outputs["Background"], out.inputs["Surface"])
    return mat


def bake_atlas_group(scene, group_name, objs, cfg, temp_dir):
    t0 = time.time()
    res = cfg["res"]
    log(f"--- Группа '{group_name}': {len(objs)} объектов, атлас {res}x{res} ---")

    create_bake_uvs(objs, cfg["island_margin"])

    float_img = bpy.data.images.new(
        name=f"_raw_bake_{group_name}",
        width=res,
        height=res,
        alpha=False,
        float_buffer=True,
    )

    unique_mats = set()
    for obj in objs:
        for slot in obj.material_slots:
            if slot.material:
                unique_mats.add(slot.material)

    temp_nodes = []
    for mat in unique_mats:
        if not mat.use_nodes:
            mat.use_nodes = True
        nt = mat.node_tree
        node = nt.nodes.new("ShaderNodeTexImage")
        node.name = "__TEMP_BAKE_TARGET__"
        node.image = float_img
        node.select = True
        nt.nodes.active = node
        temp_nodes.append((nt, node))

    bake = scene.render.bake
    bake.use_pass_direct = True
    bake.use_pass_indirect = True
    bake.use_pass_diffuse = True
    bake.use_pass_glossy = True
    bake.use_pass_transmission = True
    bake.use_pass_emit = True
    bake.use_selected_to_active = False
    bake.use_clear = True
    bake.margin = cfg["margin"]
    if hasattr(bake, "margin_type"):
        bake.margin_type = 'EXTEND'
    if hasattr(bake, "target"):
        bake.target = 'IMAGE_TEXTURES'

    select_only(objs)
    bpy.ops.object.bake(type='COMBINED')

    for nt, node in temp_nodes:
        try:
            nt.nodes.remove(node)
        except Exception:
            pass

    # save_render() применяет точный Color Management сцены (AgX/Filmic + экспозиция)
    jpg_path = os.path.join(temp_dir, f"baked_{group_name}.jpg")
    scene.render.image_settings.file_format = 'JPEG'
    scene.render.image_settings.color_mode = 'RGB'
    scene.render.image_settings.quality = JPEG_QUALITY
    if hasattr(scene.render.image_settings, "color_management"):
        scene.render.image_settings.color_management = 'FOLLOW_SCENE'

    float_img.save_render(jpg_path, scene=scene)
    bpy.data.images.remove(float_img)

    baked_img = bpy.data.images.load(jpg_path)
    baked_img.name = f"baked_{group_name}"
    baked_img.colorspace_settings.name = 'sRGB'
    baked_img.pack()

    log(f"Готово '{group_name}' за {time.time() - t0:.1f} сек ({os.path.getsize(jpg_path) / 1024:.0f} КБ)")
    return make_unlit_material(f"Mat_Baked_{group_name}", image=baked_img)


def export_glb(objs, filepath):
    os.makedirs(os.path.dirname(os.path.abspath(filepath)), exist_ok=True)
    select_only(objs)

    kwargs = {
        "filepath": filepath,
        "export_format": "GLB",
        "use_selection": True,
        "export_apply": True,
        "export_materials": "EXPORT",
        "export_texcoords": True,
        "export_normals": True,
        "export_image_format": "JPEG",
        "export_jpeg_quality": JPEG_QUALITY,
        "export_draco_mesh_compression_enable": ENABLE_DRACO,
        "export_draco_mesh_compression_level": 6,
        "export_draco_position_quantization": 14,
        "export_draco_normal_quantization": 10,
        "export_draco_texcoord_quantization": 12,
    }

    valid_props = set(bpy.ops.export_scene.gltf.get_rna_type().properties.keys())
    filtered = {k: v for k, v in kwargs.items() if k in valid_props}
    bpy.ops.export_scene.gltf(**filtered)


def main():
    t_total = time.time()
    out_glb, samples = parse_cli_args()
    scene = bpy.context.scene
    set_cycles_device(scene)

    scene.cycles.samples = samples
    scene.cycles.max_bounces = 6
    scene.cycles.diffuse_bounces = 4
    scene.cycles.glossy_bounces = 2
    scene.cycles.transmission_bounces = 4
    scene.cycles.transparent_max_bounces = 4
    if hasattr(scene.cycles, "use_adaptive_sampling"):
        scene.cycles.use_adaptive_sampling = True
        scene.cycles.adaptive_threshold = 0.025
    if hasattr(scene.cycles, "use_denoising"):
        scene.cycles.use_denoising = USE_DENOISE
    if USE_DENOISE and hasattr(scene.cycles, "denoiser"):
        try:
            scene.cycles.denoiser = 'OPENIMAGEDENOISE'
        except Exception:
            pass
    if USE_DENOISE and hasattr(scene.cycles, "denoising_input_passes"):
        try:
            scene.cycles.denoising_input_passes = 'RGB_ALBEDO_NORMAL'
        except Exception:
            pass

    log(f"Сэмплы: {samples}, Color Management: {scene.view_settings.view_transform}, "
        f"Look={scene.view_settings.look}, Exposure={scene.view_settings.exposure:.2f}")

    for col in bpy.data.collections:
        if not col.hide_render:
            col.hide_viewport = False

    raw_objs = [
        obj for obj in bpy.context.view_layer.objects
        if obj.type in ('MESH', 'CURVE', 'SURFACE', 'FONT', 'META') and is_render_visible(obj)
    ]
    if not raw_objs:
        raise RuntimeError("В сцене не найдено видимых для рендера объектов.")

    mesh_objs = prepare_meshes(raw_objs)

    lamp_objs = []
    blend_objs = []
    groups = {"room": [], "furniture": [], "posters": [], "details": []}

    for obj in mesh_objs:
        if is_lamp_object(obj):
            lamp_objs.append(obj)
        elif is_blend_object(obj):
            blend_objs.append(obj)
        else:
            groups[classify_object(obj)].append(obj)

    log(
        "Распределение объектов: "
        + ", ".join(f"{k}={len(v)}" for k, v in groups.items())
        + f", lamps={len(lamp_objs)}, blend={len(blend_objs)}"
    )

    baked_mats = {}
    with tempfile.TemporaryDirectory(prefix="classroom_bake_") as temp_dir:
        for group_name, objs in groups.items():
            if not objs:
                continue
            baked_mats[group_name] = bake_atlas_group(
                scene, group_name, objs, ATLAS_CONFIG[group_name], temp_dir
            )

        for group_name, objs in groups.items():
            mat = baked_mats.get(group_name)
            if not mat:
                continue
            for obj in objs:
                uvs = obj.data.uv_layers
                for uv in list(uvs):
                    if uv.name != "BakeUV":
                        uvs.remove(uv)
                if "BakeUV" in uvs:
                    uvs["BakeUV"].active = True
                    uvs["BakeUV"].active_render = True
                obj.data.materials.clear()
                obj.data.materials.append(mat)

        if lamp_objs:
            lamp_mat = make_unlit_material("Mat_Baked_LAMP", color=(1.0, 1.0, 1.0, 1.0))
            for obj in lamp_objs:
                obj.data.materials.clear()
                obj.data.materials.append(lamp_mat)

        export_objs = []
        for objs in groups.values():
            export_objs.extend(objs)
        export_objs.extend(lamp_objs)
        export_objs.extend(blend_objs)

        log(f"Экспорт {len(export_objs)} объектов в {out_glb} (Draco={ENABLE_DRACO})...")
        export_glb(export_objs, out_glb)

    size_mb = os.path.getsize(out_glb) / (1024 * 1024)
    log(f"ВСЁ ГОТОВО за {time.time() - t_total:.1f} сек! Файл: {out_glb} ({size_mb:.2f} МБ)")


if __name__ == "__main__":
    main()
