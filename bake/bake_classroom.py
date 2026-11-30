# -*- coding: utf-8 -*-
"""
Стабильное запекание света Cycles (Combined Lightmap + AgX) из classroom_2.0.blend
в оптимизированный model.glb (KHR_materials_unlit + Draco) для GitHub Pages.
"""

import os
import sys
import math
import time
import tempfile
import bpy
import bmesh
from mathutils import Matrix

DEFAULT_SAMPLES = 24
USE_DENOISE = True
JPEG_QUALITY = 86
ENABLE_DRACO = True

ATLAS_CONFIG = {
    "room":      {"res": 2048, "margin": 6, "island_margin": 0.0030},
    "furniture": {"res": 2048, "margin": 6, "island_margin": 0.0025},
    "posters":   {"res": 2048, "margin": 6, "island_margin": 0.0030},
    "details":   {"res": 1024, "margin": 4, "island_margin": 0.0020},
}

# Объекты, которые не должны попадать в model.glb (внешний фон за окнами и кривая пути)
EXCLUDE_FROM_EXPORT = {"Plane.013", "PATH"}

# Остаточные атрибуты, вызывающие segfault при синхронизации в Cycles 4.5
BAD_ATTR_NAMES = {"instance_index", "instance_random"}


def parse_cli_args():
    blend_dir = os.path.dirname(bpy.data.filepath) if bpy.data.filepath else os.getcwd()
    out_path = os.path.join(blend_dir, "model.glb")
    samples = DEFAULT_SAMPLES
    force_cpu = False

    if "--" in sys.argv:
        args = sys.argv[sys.argv.index("--") + 1:]
        i = 0
        while i < len(args):
            a = args[i]
            if a == "--samples" and i + 1 < len(args):
                samples = max(8, int(args[i + 1]))
                i += 2
            elif a == "--cpu":
                force_cpu = True
                i += 1
            elif not a.startswith("--"):
                out_path = os.path.abspath(a)
                i += 1
            else:
                i += 1

    return out_path, samples, force_cpu


def log(msg):
    print(f"[BAKE] {msg}", flush=True)


def set_cycles_device(scene, force_cpu=False):
    scene.render.engine = 'CYCLES'
    scene.cycles.device = 'CPU'
    try:
        prefs = bpy.context.preferences.addons['cycles'].preferences
        prefs.compute_device_type = 'NONE'
    except Exception:
        pass
    log(f"Устройство Cycles: CPU (OpenImageDenoise={USE_DENOISE})")


def unhide_layer_collections(layer_col):
    if not layer_col.collection.hide_render:
        layer_col.exclude = False
        layer_col.hide_viewport = False
        layer_col.collection.hide_viewport = False
    for child in layer_col.children:
        unhide_layer_collections(child)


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


def sanitize_mesh_attributes(obj):
    """Удаляет проблемные атрибуты Geometry Nodes и legacy custom split normals."""
    mesh = obj.data

    # 1. Удаляем остаточные instance_index / instance_random
    for attr_name in list(BAD_ATTR_NAMES):
        attr = mesh.attributes.get(attr_name)
        if attr is not None:
            try:
                mesh.attributes.remove(attr)
            except Exception:
                pass

    # 2. Очищаем legacy CD_CUSTOMLOOPNORMAL (type=41), вызывающий segfault в Cycles 4.5
    if hasattr(mesh, "has_custom_normals") and mesh.has_custom_normals:
        select_only([obj])
        try:
            bpy.ops.mesh.customdata_custom_splitnormals_clear()
        except Exception:
            pass

    mesh.validate(verbose=False, clean_customdata=True)
    mesh.update()


def prepare_meshes(raw_objs):
    log(f"Подготовка и очистка {len(raw_objs)} мешей...")
    bpy.context.view_layer.update()
    depsgraph = bpy.context.evaluated_depsgraph_get()

    # Шаг 1: снимаем evaluated-меши ТОЛЬКО для объектов с модификаторами
    mod_snapshots = {}
    for obj in raw_objs:
        if obj.modifiers:
            eval_obj = obj.evaluated_get(depsgraph)
            eval_mesh = bpy.data.meshes.new_from_object(
                eval_obj,
                preserve_all_data_layers=False,
                depsgraph=depsgraph,
            )
            if eval_mesh is not None and len(eval_mesh.polygons) > 0:
                slot_mats = [slot.material for slot in eval_obj.material_slots]
                if slot_mats and len(eval_mesh.materials) == len(slot_mats):
                    for idx, m in enumerate(slot_mats):
                        if m is not None and eval_mesh.materials[idx] is None:
                            eval_mesh.materials[idx] = m
                mod_snapshots[obj.name] = (eval_mesh, obj.matrix_world.copy())
            elif eval_mesh is not None:
                bpy.data.meshes.remove(eval_mesh)

    # Шаг 2: применяем модификаторы, масштаб и очищаем битые атрибуты
    ready = []
    cleared_normals = 0
    cleared_attrs = 0

    for obj in raw_objs:
        unhide_for_ops(obj)
        obj.lock_location = (False, False, False)
        obj.lock_rotation = (False, False, False)
        obj.lock_scale = (False, False, False)

        world_mat = obj.matrix_world.copy()
        if obj.name in mod_snapshots:
            new_mesh, world_mat = mod_snapshots[obj.name]
            obj.modifiers.clear()
            obj.parent = None
            obj.data = new_mesh
        else:
            if obj.data.users > 1:
                obj.data = obj.data.copy()
            if obj.parent is not None:
                obj.parent = None

        if not obj.data or len(obj.data.polygons) == 0:
            continue

        # Применяем масштаб прямо в вершины меша
        loc, rot, scale = world_mat.decompose()
        if (abs(scale.x) > 1e-6 and abs(scale.y) > 1e-6 and abs(scale.z) > 1e-6
                and (abs(scale.x - 1.0) > 1e-5 or abs(scale.y - 1.0) > 1e-5 or abs(scale.z - 1.0) > 1e-5)):
            scale_mat = Matrix.Diagonal((scale.x, scale.y, scale.z, 1.0))
            obj.data.transform(scale_mat)
            if scale.x * scale.y * scale.z < 0.0:
                bm = bmesh.new()
                bm.from_mesh(obj.data)
                for face in bm.faces:
                    face.normal_flip()
                bm.to_mesh(obj.data)
                bm.free()
            obj.matrix_world = Matrix.LocRotScale(loc, rot, (1.0, 1.0, 1.0))
        else:
            obj.matrix_world = world_mat

        if any(obj.data.attributes.get(n) is not None for n in BAD_ATTR_NAMES):
            cleared_attrs += 1
        if hasattr(obj.data, "has_custom_normals") and obj.data.has_custom_normals:
            cleared_normals += 1

        sanitize_mesh_attributes(obj)
        ensure_default_material(obj)
        ready.append(obj)

    bpy.context.view_layer.update()
    log(f"Очищено: custom_normals={cleared_normals}, instance_attrs={cleared_attrs}, готово мешей={len(ready)}")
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

    bpy.context.view_layer.update()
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
    for obj in objs:
        obj.data.update()
    bpy.context.view_layer.update()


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

    bpy.context.view_layer.update()
    select_only(objs)
    bpy.ops.object.bake(type='COMBINED')

    for nt, node in temp_nodes:
        try:
            nt.nodes.remove(node)
        except Exception:
            pass

    # Применяем точный Color Management сцены (AgX) при сохранении в sRGB JPEG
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
    bpy.context.view_layer.update()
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
    out_glb, samples, force_cpu = parse_cli_args()
    scene = bpy.context.scene
    set_cycles_device(scene, force_cpu=force_cpu)

    scene.render.use_persistent_data = False
    scene.cycles.samples = samples
    scene.cycles.max_bounces = 4
    scene.cycles.diffuse_bounces = 2
    scene.cycles.glossy_bounces = 1
    scene.cycles.transmission_bounces = 2
    scene.cycles.transparent_max_bounces = 3
    if hasattr(scene.cycles, "use_adaptive_sampling"):
        scene.cycles.use_adaptive_sampling = True
        scene.cycles.adaptive_threshold = 0.03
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

    unhide_layer_collections(bpy.context.view_layer.layer_collection)
    bpy.context.view_layer.update()

    # Убираем внешнюю плоскость Plane.013 и кривую PATH, чтобы Plane.013 не перекрывал Sun
    for excl_name in EXCLUDE_FROM_EXPORT:
        excl_obj = bpy.data.objects.get(excl_name)
        if excl_obj is not None:
            excl_obj.hide_render = True
            if hasattr(excl_obj, "visible_shadow"):
                excl_obj.visible_shadow = False

    raw_meshes = [
        obj for obj in bpy.context.view_layer.objects
        if obj.type == 'MESH' and obj.name not in EXCLUDE_FROM_EXPORT and is_render_visible(obj)
    ]
    if not raw_meshes:
        raise RuntimeError("В сцене не найдено видимых для рендера мешей.")

    mesh_objs = prepare_meshes(raw_meshes)

    lamp_objs = []
    blend_objs = []
    groups = {"room": [], "furniture": [], "posters": [], "details": []}

    for obj in mesh_objs:
        if is_lamp_object(obj):
            lamp_objs.append(obj)
            # 15 Area-ламп уже освещают комнату как в EEVEE; отключаем лишнюю эмиссию меша lamps
            # на время запекания, чтобы не было двойного пересвета и шума
            for flag in ("visible_diffuse", "visible_glossy", "visible_shadow", "visible_transmission"):
                if hasattr(obj, flag):
                    setattr(obj, flag, False)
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
                for flag in ("visible_diffuse", "visible_glossy", "visible_shadow", "visible_transmission"):
                    if hasattr(obj, flag):
                        setattr(obj, flag, True)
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