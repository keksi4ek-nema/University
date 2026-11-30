# -*- coding: utf-8 -*-
"""
Двухэтапное запекание света Cycles без багов Blender 4.5:
  1. --phase extract (в Blender 4.5): выгружает чистую геометрию/материалы из
     classroom_2.0.blend в /tmp/source.glb и все источники света/World/AgX в /tmp/lights.json.
  2. --phase bake42 (в Blender 4.2 LTS --factory-startup): импортирует /tmp/source.glb
     в абсолютно чистую сцену, воссоздаёт 15 Area-ламп + Sun + AgX, запекает 4 атласа
     Cycles (Combined + OpenImageDenoise) и экспортирует model.glb (unlit + Draco).
"""

import os
import sys
import json
import math
import time
import tempfile
import bpy
import bmesh
from mathutils import Matrix, Euler

DEFAULT_SAMPLES = 24
JPEG_QUALITY = 86
ENABLE_DRACO = True

ATLAS_CONFIG = {
    "room":      {"res": 2048, "margin": 6, "island_margin": 0.0030},
    "furniture": {"res": 2048, "margin": 6, "island_margin": 0.0025},
    "posters":   {"res": 2048, "margin": 6, "island_margin": 0.0030},
    "details":   {"res": 1024, "margin": 4, "island_margin": 0.0020},
}

EXCLUDE_FROM_EXPORT = {"Plane.013", "PATH"}


def parse_cli_args():
    blend_dir = os.path.dirname(bpy.data.filepath) if bpy.data.filepath else os.getcwd()
    cfg = {
        "phase": "extract",
        "source_glb": "/tmp/source.glb",
        "lights_json": "/tmp/lights.json",
        "output": os.path.join(blend_dir, "model.glb"),
        "samples": DEFAULT_SAMPLES,
        "denoise": True,
    }

    if "--" in sys.argv:
        args = sys.argv[sys.argv.index("--") + 1:]
        i = 0
        while i < len(args):
            a = args[i]
            if a == "--phase" and i + 1 < len(args):
                cfg["phase"] = args[i + 1]
                i += 2
            elif a == "--source-glb" and i + 1 < len(args):
                cfg["source_glb"] = os.path.abspath(args[i + 1])
                i += 2
            elif a == "--lights-json" and i + 1 < len(args):
                cfg["lights_json"] = os.path.abspath(args[i + 1])
                i += 2
            elif a == "--output" and i + 1 < len(args):
                cfg["output"] = os.path.abspath(args[i + 1])
                i += 2
            elif a == "--samples" and i + 1 < len(args):
                cfg["samples"] = max(8, int(args[i + 1]))
                i += 2
            elif a == "--no-denoise":
                cfg["denoise"] = False
                i += 1
            elif not a.startswith("--"):
                cfg["output"] = os.path.abspath(a)
                i += 1
            else:
                i += 1

    return cfg


def log(msg):
    print(f"[BAKE] {msg}", flush=True)


def ensure_object_mode():
    if bpy.context.mode != 'OBJECT':
        bpy.ops.object.mode_set(mode='OBJECT')


def unhide_layer_collections(layer_col):
    if not layer_col.collection.hide_render:
        layer_col.exclude = False
        layer_col.hide_viewport = False
        layer_col.collection.hide_viewport = False
    for child in layer_col.children:
        unhide_layer_collections(child)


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


# =============================================================================
# ФАЗА 1 (Blender 4.5): ЭКСПОРТ ЧИСТОГО /tmp/source.glb + /tmp/lights.json
# =============================================================================

def run_extract(source_glb, lights_json):
    t0 = time.time()
    scene = bpy.context.scene
    unhide_layer_collections(bpy.context.view_layer.layer_collection)
    bpy.context.view_layer.update()

    # 1. Считываем источники света, World и Color Management из оригинального .blend
    lights_data = []
    for obj in bpy.context.view_layer.objects:
        if obj.type != 'LIGHT' or not is_render_visible(obj):
            continue
        ld = obj.data
        exposure_mult = 2.0 ** getattr(ld, "exposure", 0.0)
        entry = {
            "name": obj.name,
            "type": ld.type,
            "energy": float(ld.energy) * float(exposure_mult),
            "color": [float(ld.color[0]), float(ld.color[1]), float(ld.color[2])],
            "location": [float(v) for v in obj.matrix_world.to_translation()],
            "rotation_euler": [float(v) for v in obj.matrix_world.to_euler('XYZ')],
            "scale": [float(v) for v in obj.matrix_world.to_scale()],
        }
        if ld.type == 'AREA':
            entry["shape"] = ld.shape
            entry["size"] = float(ld.size)
            entry["size_y"] = float(getattr(ld, "size_y", ld.size))
            entry["spread"] = float(getattr(ld, "spread", math.pi))
        elif ld.type == 'SUN':
            entry["angle"] = float(getattr(ld, "angle", 0.00918))
        elif ld.type in ('POINT', 'SPOT'):
            entry["shadow_soft_size"] = float(getattr(ld, "shadow_soft_size", 0.1))
        lights_data.append(entry)

    world_info = {"color": [0.05, 0.05, 0.05], "strength": 0.0}
    if scene.world and scene.world.use_nodes and scene.world.node_tree:
        for node in scene.world.node_tree.nodes:
            if node.type == 'BACKGROUND':
                col = node.inputs["Color"].default_value
                world_info["color"] = [float(col[0]), float(col[1]), float(col[2])]
                world_info["strength"] = float(node.inputs["Strength"].default_value)
                break

    meta = {
        "lights": lights_data,
        "world": world_info,
        "view_settings": {
            "view_transform": scene.view_settings.view_transform,
            "look": scene.view_settings.look,
            "exposure": float(scene.view_settings.exposure),
            "gamma": float(scene.view_settings.gamma),
        },
    }

    os.makedirs(os.path.dirname(os.path.abspath(lights_json)), exist_ok=True)
    with open(lights_json, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    log(f"Сохранено источников света: {len(lights_data)}, World strength={world_info['strength']:.2f}, "
        f"Color={meta['view_settings']['view_transform']} -> {lights_json}")

    # 2. Экспортируем чистый промежуточный GLB всех рендеримых мешей (без Plane.013 и PATH)
    export_meshes = [
        obj for obj in bpy.context.view_layer.objects
        if obj.type == 'MESH' and obj.name not in EXCLUDE_FROM_EXPORT and is_render_visible(obj)
    ]
    select_only(export_meshes)

    os.makedirs(os.path.dirname(os.path.abspath(source_glb)), exist_ok=True)
    kwargs = {
        "filepath": source_glb,
        "export_format": "GLB",
        "use_selection": True,
        "export_apply": True,
        "export_materials": "EXPORT",
        "export_texcoords": True,
        "export_normals": True,
        "export_image_format": "AUTO",
        "export_draco_mesh_compression_enable": False,
    }
    valid_props = set(bpy.ops.export_scene.gltf.get_rna_type().properties.keys())
    bpy.ops.export_scene.gltf(**{k: v for k, v in kwargs.items() if k in valid_props})

    mb = os.path.getsize(source_glb) / (1024 * 1024)
    log(f"Фаза extract завершена за {time.time() - t0:.1f} сек: {len(export_meshes)} мешей -> {source_glb} ({mb:.2f} МБ)")


# =============================================================================
# ФАЗА 2 (Blender 4.2 LTS): ЧИСТЫЙ ИМПОРТ GLB + ЗАПЕКАНИЕ CYCLES + ЭКСПОРТ
# =============================================================================

def configure_cycles(scene, samples, use_denoise=True):
    scene.render.engine = 'CYCLES'
    scene.cycles.device = 'CPU'
    try:
        prefs = bpy.context.preferences.addons['cycles'].preferences
        prefs.compute_device_type = 'NONE'
    except Exception:
        pass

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
        scene.cycles.use_denoising = use_denoise
    if use_denoise and hasattr(scene.cycles, "denoiser"):
        try:
            scene.cycles.denoiser = 'OPENIMAGEDENOISE'
        except Exception:
            pass
    if use_denoise and hasattr(scene.cycles, "denoising_input_passes"):
        try:
            scene.cycles.denoising_input_passes = 'RGB_ALBEDO_NORMAL'
        except Exception:
            pass


def run_factory_cube_check(use_denoise=True):
    """1-секундная проверка, что Cycles вообще работает на этом раннере на дефолтном кубе."""
    scene = bpy.context.scene
    configure_cycles(scene, samples=2, use_denoise=use_denoise)
    cube = bpy.data.objects.get("Cube")
    if cube is None:
        return
    img = bpy.data.images.new("_cube_check", width=32, height=32, alpha=False)
    mat = cube.data.materials[0] if cube.data.materials else bpy.data.materials.new("_cube_mat")
    mat.use_nodes = True
    if not cube.data.materials:
        cube.data.materials.append(mat)
    node = mat.node_tree.nodes.new("ShaderNodeTexImage")
    node.image = img
    node.select = True
    mat.node_tree.nodes.active = node
    select_only([cube])
    bpy.ops.object.bake(type='COMBINED')
    bpy.data.images.remove(img)
    log("Проверка Cycles на дефолтном кубе: OK!")


def clear_scene():
    ensure_object_mode()
    bpy.ops.object.select_all(action='SELECT')
    bpy.ops.object.delete(use_global=False)
    for col in (bpy.data.meshes, bpy.data.materials, bpy.data.lights, bpy.data.cameras, bpy.data.images):
        for item in list(col):
            if item.users == 0:
                col.remove(item)


def recreate_lights_and_world(scene, lights_json):
    with open(lights_json, "r", encoding="utf-8") as f:
        meta = json.load(f)

    # Color Management (AgX)
    vs = meta.get("view_settings", {})
    try:
        scene.view_settings.view_transform = vs.get("view_transform", "AgX")
    except Exception:
        scene.view_settings.view_transform = "Filmic"
    try:
        scene.view_settings.look = vs.get("look", "None")
    except Exception:
        pass
    scene.view_settings.exposure = float(vs.get("exposure", 0.0))
    scene.view_settings.gamma = float(vs.get("gamma", 1.0))

    # World
    if scene.world is None:
        scene.world = bpy.data.worlds.new("World")
    scene.world.use_nodes = True
    nt = scene.world.node_tree
    nt.nodes.clear()
    bg = nt.nodes.new("ShaderNodeBackground")
    out = nt.nodes.new("ShaderNodeOutputWorld")
    w = meta.get("world", {})
    col = w.get("color", [0.05, 0.05, 0.05])
    bg.inputs["Color"].default_value = (col[0], col[1], col[2], 1.0)
    bg.inputs["Strength"].default_value = float(w.get("strength", 0.0))
    nt.links.new(bg.outputs["Background"], out.inputs["Surface"])

    # Lights
    created = 0
    for item in meta.get("lights", []):
        ld = bpy.data.lights.new(name=item["name"], type=item["type"])
        ld.energy = float(item["energy"])
        ld.color = tuple(item["color"])
        if item["type"] == 'AREA':
            ld.shape = item.get("shape", "SQUARE")
            ld.size = float(item.get("size", 1.0))
            if hasattr(ld, "size_y"):
                ld.size_y = float(item.get("size_y", ld.size))
            if hasattr(ld, "spread"):
                ld.spread = float(item.get("spread", math.pi))
        elif item["type"] == 'SUN':
            ld.angle = float(item.get("angle", 0.00918))
        elif item["type"] in ('POINT', 'SPOT'):
            ld.shadow_soft_size = float(item.get("shadow_soft_size", 0.1))

        lobj = bpy.data.objects.new(name=item["name"], object_data=ld)
        scene.collection.objects.link(lobj)
        lobj.location = tuple(item["location"])
        lobj.rotation_euler = Euler(tuple(item["rotation_euler"]), 'XYZ')
        lobj.scale = tuple(item["scale"])
        created += 1

    log(f"Воссоздано источников света: {created}, Color Management={scene.view_settings.view_transform}")


def normalize_imported_meshes():
    """Убирает иерархию родителей, применяет scale (с переворотом нормалей при det<0) и проверяет материалы."""
    meshes = [obj for obj in bpy.context.scene.objects if obj.type == 'MESH' and obj.data and len(obj.data.polygons) > 0]
    bpy.context.view_layer.update()

    for obj in meshes:
        world_mat = obj.matrix_world.copy()
        obj.parent = None
        if obj.data.users > 1:
            obj.data = obj.data.copy()

        loc, rot, scale = world_mat.decompose()
        if (abs(scale.x) > 1e-6 and abs(scale.y) > 1e-6 and abs(scale.z) > 1e-6
                and (abs(scale.x - 1.0) > 1e-5 or abs(scale.y - 1.0) > 1e-5 or abs(scale.z - 1.0) > 1e-5)):
            scale_mat = Matrix.Diagonal((scale.x, scale.y, scale.z, 1.0))
            bm = bmesh.new()
            bm.from_mesh(obj.data)
            bmesh.ops.transform(bm, matrix=scale_mat, verts=bm.verts)
            if scale.x * scale.y * scale.z < 0.0:
                for face in bm.faces:
                    face.normal_flip()
            bm.to_mesh(obj.data)
            bm.free()
            obj.matrix_world = Matrix.LocRotScale(loc, rot, (1.0, 1.0, 1.0))
        else:
            obj.matrix_world = world_mat

        obj.data.validate(verbose=False)
        obj.data.update()

        if not obj.data.materials:
            mat = bpy.data.materials.get("_DefaultBakeMat") or bpy.data.materials.new("_DefaultBakeMat")
            mat.use_nodes = True
            obj.data.materials.append(mat)

    # Удаляем пустые узлы-контейнеры, оставшиеся после импорта glTF
    for obj in list(bpy.context.scene.objects):
        if obj.type == 'EMPTY':
            bpy.data.objects.remove(obj, do_unlink=True)

    bpy.context.view_layer.update()
    return meshes


def material_uses_uv_texture(mat):
    if not mat or not mat.use_nodes or not mat.node_tree:
        return False
    for node in mat.node_tree.nodes:
        if node.type == 'TEX_IMAGE' and node.image is not None:
            return True
    return False


def pin_material_original_uv(mat, uv_name):
    if not mat or not mat.use_nodes or not mat.node_tree:
        return
    nt = mat.node_tree
    uv_node = nt.nodes.get("__ORIG_UV_PIN__")

    def get_uv_node():
        nonlocal uv_node
        if uv_node is None:
            uv_node = nt.nodes.new("ShaderNodeUVMap")
            uv_node.name = "__ORIG_UV_PIN__"
            uv_node.uv_map = uv_name
            uv_node.location = (-800, 0)
        return uv_node

    for node in list(nt.nodes):
        if node.type == 'TEX_IMAGE' and node.image is not None:
            vec_in = node.inputs.get("Vector")
            if vec_in is not None and not vec_in.is_linked:
                nt.links.new(get_uv_node().outputs["UV"], vec_in)
        elif node.type == 'TEX_COORD':
            uv_out = node.outputs.get("UV")
            if uv_out is not None and uv_out.is_linked:
                for lnk in list(uv_out.links):
                    to_sock = lnk.to_socket
                    nt.links.remove(lnk)
                    nt.links.new(get_uv_node().outputs["UV"], to_sock)


def create_bake_uvs(objs, island_margin):
    for obj in objs:
        uvs = obj.data.uv_layers
        needs_orig = any(material_uses_uv_texture(s.material) for s in obj.material_slots)

        orig_render_uv = None
        if needs_orig and len(uvs) > 0:
            orig_render_uv = next((u for u in uvs if u.active_render), uvs[0])
            orig_render_uv.active_render = True
            for slot in obj.material_slots:
                if material_uses_uv_texture(slot.material):
                    pin_material_original_uv(slot.material, orig_render_uv.name)
        else:
            for uv in list(uvs):
                if uv.name != "BakeUV":
                    uvs.remove(uv)

        bake_uv = uvs.get("BakeUV") or uvs.new(name="BakeUV")
        uvs.active = bake_uv
        if orig_render_uv is not None:
            orig_render_uv.active_render = True
        else:
            bake_uv.active_render = True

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

    unique_mats = {slot.material for obj in objs for slot in obj.material_slots if slot.material}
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


def export_final_glb(objs, filepath):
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
    bpy.ops.export_scene.gltf(**{k: v for k, v in kwargs.items() if k in valid_props})


def run_bake42(source_glb, lights_json, out_glb, samples, use_denoise=True):
    t_total = time.time()
    scene = bpy.context.scene

    # 1. Мгновенная проверка, что Cycles работает на этом раннере
    run_factory_cube_check(use_denoise=use_denoise)

    # 2. Чистая сцена + импорт промежуточного source.glb + воссоздание света из .blend
    clear_scene()
    log(f"Импорт чистой геометрии из {source_glb}...")
    bpy.ops.import_scene.gltf(filepath=source_glb)

    mesh_objs = normalize_imported_meshes()
    recreate_lights_and_world(scene, lights_json)
    configure_cycles(scene, samples=samples, use_denoise=use_denoise)

    lamp_objs = []
    blend_objs = []
    groups = {"room": [], "furniture": [], "posters": [], "details": []}

    for obj in mesh_objs:
        if is_lamp_object(obj):
            lamp_objs.append(obj)
            # 15 Area-ламп уже светят из-под потолка; убираем лишнюю эмиссию меша lamps на время запекания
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
    with tempfile.TemporaryDirectory(prefix="classroom_bake42_") as temp_dir:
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
        export_final_glb(export_objs, out_glb)

    size_mb = os.path.getsize(out_glb) / (1024 * 1024)
    log(f"ВСЁ ГОТОВО за {time.time() - t_total:.1f} сек! Файл: {out_glb} ({size_mb:.2f} МБ)")


def main():
    cfg = parse_cli_args()
    if cfg["phase"] == "extract":
        run_extract(cfg["source_glb"], cfg["lights_json"])
    elif cfg["phase"] == "bake42":
        run_bake42(
            cfg["source_glb"],
            cfg["lights_json"],
            cfg["output"],
            cfg["samples"],
            use_denoise=cfg["denoise"],
        )
    else:
        raise ValueError(f"Неизвестная фаза: {cfg['phase']}")


if __name__ == "__main__":
    main()
