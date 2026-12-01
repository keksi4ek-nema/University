# -*- coding: utf-8 -*-
"""
Двухэтапное запекание света Cycles (Blender 4.5 extract -> Blender 4.2 LTS bake)
с гарантированно непересекающейся 2D-упаковкой UV-тайлов (0% overlap между объектами),
исправленными нормалями твёрдых тел (Chairs, Cube.002, Lamp, circle_legs),
адаптивным island_margin под размер каждого тайла и откалиброванным тоном потолка.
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
JPEG_QUALITY = 88
ENABLE_DRACO = True

# Зазор 2*tile_pad_px > 2*margin -> 0% протекания цвета между объектами
ATLAS_CONFIG = {
    "room":      {"res": 2048, "margin": 5, "tile_pad_px": 7},
    "furniture": {"res": 2048, "margin": 5, "tile_pad_px": 7},
    "desks":     {"res": 2048, "margin": 8, "tile_pad_px": 10},
    "posters":   {"res": 2048, "margin": 5, "tile_pad_px": 7},
    "details":   {"res": 1024, "margin": 3, "tile_pad_px": 5},
}

# Приоритет плотности пикселей для ключевых объектов сцены
HERO_BOOST = {
    "Base.002": 1.7,
    "Base.003": 1.4,
    "baza": 0.70,
    "peregorodkas": 0.45,
    "Big_Shkaf": 1.9,
    "Prepod_Table": 2.8,
    "Prepod_Table.001": 1.4,
    "Cube.024": 1.6,
    "Chairs": 0.04,
    "Chairs.003": 0.04,
    "Chairs.001": 2.2,
    "Chairs.002": 1.6,
    "Cube.004": 1.8,
    "sit": 3.0,
    "back": 3.0,
    "Plane.007": 2.0,
    "Plane.008": 2.0,
    "Plane.009": 2.0,
    "Plane.010": 2.0,
    "Plane.011": 2.6,
    "Plane.012": 2.6,
    "WhiteBoard": 1.8,
    "Board": 1.4,
}

# Открытые оболочки и внутренняя коробка комнаты, чьи нормали трогать нельзя
OPEN_OR_INWARD_SHELLS = {
    "Base", "Base.002", "Base.003", "baza", "peregorodkas", "WhiteBoard",
    "Plane", "Plane.001", "Plane.002", "Plane.003", "Plane.004", "Plane.005",
    "Plane.006", "Plane.007", "Plane.008", "Plane.009", "Plane.010", "Plane.011", "Plane.012",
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
    if name in ("Cube.024", "Cube.025", "Cube.026"):
        return "desks"
    if name in ("Big_Shkaf", "Shkaf", "Prepod_Table", "Prepod_Table.001",
                "Chairs", "Chairs.001", "Chairs.002", "Chairs.003",
                "Cube.002", "Cube.004",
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

    world_info = {"color": [0.35, 0.35, 0.35], "strength": 0.06}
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
    log(f"Сохранено источников света: {len(lights_data)}, Color={meta['view_settings']['view_transform']} -> {lights_json}")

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
# ФАЗА 2 (Blender 4.2 LTS): ЧИСТЫЙ ИМПОРТ + OVERLAP-FREE UV + CYCLES BAKE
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
    # 2 диффузных отскока: тёплый отражённый свет под партами и на стульях как на рендере
    scene.cycles.max_bounces = 4
    scene.cycles.diffuse_bounces = 2
    scene.cycles.glossy_bounces = 0
    scene.cycles.transmission_bounces = 1
    scene.cycles.transparent_max_bounces = 2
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

    # Лёгкий нейтральный фоновый свет, чтобы тени под столами были мягкими, а не глухо чёрными
    if scene.world is None:
        scene.world = bpy.data.worlds.new("World")
    scene.world.use_nodes = True
    nt = scene.world.node_tree
    nt.nodes.clear()
    bg = nt.nodes.new("ShaderNodeBackground")
    out = nt.nodes.new("ShaderNodeOutputWorld")
    bg.inputs["Color"].default_value = (0.42, 0.42, 0.42, 1.0)
    bg.inputs["Strength"].default_value = 0.09
    nt.links.new(bg.outputs["Background"], out.inputs["Surface"])

    created = 0
    for item in meta.get("lights", []):
        ld = bpy.data.lights.new(name=item["name"], type=item["type"])
        energy = float(item["energy"])
        if item["type"] == 'AREA':
            # В Blender 4.5 energy=63.66 соответствует 50 W (energy_new=50)
            energy *= 0.78
        ld.energy = energy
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


def fix_outward_normals_solid(bm, ensure_top_up=False, flat_shading=False):
    """
    Сшивает разорванные при экспорте glTF вершины (из-за flat shading / sharp_face),
    выравнивает нормали связных компонент наружу и (для открытых снизу сидений стульев)
    гарантирует, что верхняя горизонтальная грань смотрит строго вверх (+Z).
    """
    bmesh.ops.remove_doubles(bm, verts=list(bm.verts), dist=1e-4)
    bm.verts.ensure_lookup_table()
    bm.edges.ensure_lookup_table()
    bm.faces.ensure_lookup_table()
    bmesh.ops.recalc_face_normals(bm, faces=list(bm.faces))
    bm.normal_update()

    if ensure_top_up:
        # Обходим связные компоненты граней: если у открытой компоненты (сиденья)
        # самая большая горизонтальная грань смотрит вниз (-Z), переворачиваем всю компоненту
        visited = set()
        for start_face in bm.faces:
            if start_face in visited:
                continue
            comp = []
            stack = [start_face]
            visited.add(start_face)
            has_boundary = False
            while stack:
                f = stack.pop()
                comp.append(f)
                for e in f.edges:
                    if len(e.link_faces) == 1:
                        has_boundary = True
                    for nf in e.link_faces:
                        if nf not in visited:
                            visited.add(nf)
                            stack.append(nf)
            if has_boundary and comp:
                horiz = [f for f in comp if abs(f.normal.z) > 0.7]
                if horiz:
                    top_face = max(horiz, key=lambda f: f.calc_area())
                    if top_face.normal.z < 0.0:
                        for f in comp:
                            f.normal_flip()
        bm.normal_update()

    if flat_shading:
        for f in bm.faces:
            f.smooth = False


def normalize_imported_meshes():
    """
    Применяет масштаб и проверяет знак объёма каждого твёрдого тела:
    - Chairs* уже имели отрицательный сырой объём + отрицательный scale -> после scale_mat
      их нормали СРАЗУ смотрят наружу (переворачивать их НЕ нужно!).
    - Cube.002, Lamp, circle_legs имеют отрицательный объём после scale -> переворачиваем наружу.
    - Внутренняя оболочка комнаты (Base.003, Base.002, baza, плакаты) остаётся нетронутой.
    """
    meshes = [obj for obj in bpy.context.scene.objects if obj.type == 'MESH' and obj.data and len(obj.data.polygons) > 0]
    bpy.context.view_layer.update()

    fixed_normals = []
    for obj in meshes:
        world_mat = obj.matrix_world.copy()
        obj.parent = None
        if obj.data.users > 1:
            obj.data = obj.data.copy()

        loc, rot, scale = world_mat.decompose()
        has_scale = (
            abs(scale.x) > 1e-6 and abs(scale.y) > 1e-6 and abs(scale.z) > 1e-6
            and (abs(scale.x - 1.0) > 1e-5 or abs(scale.y - 1.0) > 1e-5 or abs(scale.z - 1.0) > 1e-5)
        )

        bm = bmesh.new()
        bm.from_mesh(obj.data)
        changed = False

        if has_scale:
            scale_mat = Matrix.Diagonal((scale.x, scale.y, scale.z, 1.0))
            bmesh.ops.transform(bm, matrix=scale_mat, verts=bm.verts)
            obj.matrix_world = Matrix.LocRotScale(loc, rot, (1.0, 1.0, 1.0))
            changed = True
        else:
            obj.matrix_world = world_mat

        # Сшиваем разорванные glTF-вершины и выравниваем нормали наружу (для сидений — строго вверх +Z)
        if obj.name in ("Chairs", "Chairs.001", "Chairs.002", "Chairs.003", "Cube.002", "circle_legs", "Lamp"):
            is_chair_wood = obj.name in ("Chairs.001", "Chairs.002")
            fix_outward_normals_solid(bm, ensure_top_up=is_chair_wood, flat_shading=is_chair_wood)
            fixed_normals.append(f"{obj.name}(weld+recalc)")
            changed = True

        if changed:
            bm.normal_update()
            bm.to_mesh(obj.data)
        bm.free()

        # Очищаем кастомные split-нормали от импортёра glTF, иначе Cycles может
        # продолжить шейдить стулья по старым вывернутым нормалям из source.glb
        if changed and getattr(obj.data, "has_custom_normals", False):
            try:
                select_only([obj])
                bpy.ops.mesh.customdata_custom_splitnormals_clear()
            except Exception:
                pass

        obj.data.validate(verbose=False)
        obj.data.update()

        if not obj.data.materials:
            mat = bpy.data.materials.get("_DefaultBakeMat") or bpy.data.materials.new("_DefaultBakeMat")
            mat.use_nodes = True
            obj.data.materials.append(mat)

    for obj in list(bpy.context.scene.objects):
        if obj.type == 'EMPTY':
            bpy.data.objects.remove(obj, do_unlink=True)

    bpy.context.view_layer.update()
    log(f"Нормализовано мешей: {len(meshes)}; исправлены вывернутые нормали: {fixed_normals}")
    return meshes


def prepare_materials_for_diffuse_bake(mesh_objs):
    """
    1. Сбрасывает Metallic=0 перед диффузным запеканием (ножки парт METALL, клавиатура, подставка монитора).
    2. Откалиброванный тон потолка: baza -> 0.28, peregorodkas -> 0.18 (даёт RGB ~[90,90,88], как на рендере).
    """
    for mat in bpy.data.materials:
        if not mat.use_nodes or not mat.node_tree or mat.name == "LAMP":
            continue
        for node in mat.node_tree.nodes:
            if node.type == 'BSDF_PRINCIPLED':
                met_in = node.inputs.get("Metallic")
                if met_in is not None:
                    for lnk in list(met_in.links):
                        mat.node_tree.links.remove(lnk)
                    met_in.default_value = 0.0
                rgh_in = node.inputs.get("Roughness")
                if rgh_in is not None and not rgh_in.is_linked:
                    rgh_in.default_value = max(float(rgh_in.default_value), 0.65)

    ceiling_tweaks = {
        "baza": (0.28, 0.28, 0.28, 1.0),
        "peregorodkas": (0.24, 0.24, 0.24, 1.0),
    }
    for obj in mesh_objs:
        if obj.name in ceiling_tweaks and obj.data.materials:
            orig_mat = obj.data.materials[0]
            if orig_mat is not None:
                cmat = orig_mat.copy()
                cmat.name = f"{orig_mat.name}_{obj.name}_bake"
                if cmat.use_nodes and cmat.node_tree:
                    for node in cmat.node_tree.nodes:
                        if node.type == 'BSDF_PRINCIPLED':
                            bc = node.inputs.get("Base Color")
                            if bc is not None and not bc.is_linked:
                                bc.default_value = ceiling_tweaks[obj.name]
                obj.data.materials[0] = cmat


def material_uses_uv_texture(mat):
    if not mat or not mat.use_nodes or not mat.node_tree:
        return False
    for node in mat.node_tree.nodes:
        if node.type == 'TEX_IMAGE' and node.image is not None:
            return True
    return False


def pin_material_original_uv(mat, uv_name):
    """Жёстко привязывает исходную UVMap ко всем текстурам материала (включая UVMap -> Mapping -> Image у FLOOR)."""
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
        if node.type == 'UVMAP':
            if not node.uv_map:
                node.uv_map = uv_name
        elif node.type == 'TEX_IMAGE' and node.image is not None:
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


def compute_mesh_surface_area(obj):
    bm = bmesh.new()
    bm.from_mesh(obj.data)
    area = sum(f.calc_area() for f in bm.faces)
    bm.free()
    return max(area, 0.01)


def pack_squares_shelf(weights, res, pad_px):
    """
    Детерминированная упаковка квадратных тайлов в [0, 1] x [0, 1] с гарантией
    0% пересечений между объектами и запасом pad_px с каждой стороны.
    """
    n = len(weights)
    pad = pad_px / float(res)
    min_tile = max(48.0 / res, 4.0 * pad)

    order = sorted(range(n), key=lambda i: weights[i], reverse=True)
    raw_sizes = [math.sqrt(max(w, 1e-4)) for w in weights]

    def try_pack(scale):
        placed = {}
        x = 0.0
        y = 0.0
        row_h = 0.0
        for idx in order:
            s = max(min_tile, raw_sizes[idx] * scale)
            if s > 1.0:
                return None
            if x + s > 1.0 + 1e-9:
                y += row_h
                x = 0.0
                row_h = 0.0
            if y + s > 1.0 + 1e-9:
                return None
            placed[idx] = (x, y, x + s, y + s)
            x += s
            if s > row_h:
                row_h = s
        return placed

    lo, hi = 0.0, 2.0
    best = None
    for _ in range(34):
        mid = (lo + hi) * 0.5
        res_pack = try_pack(mid)
        if res_pack is not None:
            best = res_pack
            lo = mid
        else:
            hi = mid

    if best is None:
        grid = math.ceil(math.sqrt(n))
        cell = 1.0 / grid
        best = {}
        for k, idx in enumerate(order):
            gx, gy = k % grid, k // grid
            best[idx] = (gx * cell, gy * cell, (gx + 1) * cell, (gy + 1) * cell)

    usable = {}
    rects = []
    for idx, (x0, y0, x1, y1) in best.items():
        u0, v0, u1, v1 = x0 + pad, y0 + pad, x1 - pad, y1 - pad
        if u1 <= u0 or v1 <= v0:
            raise RuntimeError(f"Слишком маленький тайл для индекса {idx}")
        for (ax0, ay0, ax1, ay1) in rects:
            if (min(x1, ax1) - max(x0, ax0) > 1e-7) and (min(y1, ay1) - max(y0, ay0) > 1e-7):
                raise RuntimeError("Обнаружено пересечение UV-тайлов!")
        rects.append((x0, y0, x1, y1))
        usable[idx] = (u0, v0, u1, v1)
    return usable


def create_disjoint_bake_uvs(objs, res, pad_px, bake_margin_px):
    """
    1. Каждый объект разворачивается по отдельности с адаптивным зазором под размер своего тайла.
    2. Затем его UV целиком переносятся в собственный непересекающийся квадрат [u0, u1] x [v0, v1].
    """
    weights = [compute_mesh_surface_area(obj) * HERO_BOOST.get(obj.name, 1.0) for obj in objs]
    tiles = pack_squares_shelf(weights, res, pad_px)

    for idx, obj in enumerate(objs):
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

        u0, v0, u1, v1 = tiles[idx]
        tw = u1 - u0
        th = v1 - v0
        tile_px = max(tw * res, 48.0)

        # Адаптивный зазор между UV-островами (~3 px в итоговом атласе):
        # не съедает площадь на многодетальных мешах (Cube.024, Chairs), но исключает протечки
        local_margin = max(0.002, min(0.012, float(bake_margin_px) / tile_px))

        select_only([obj])
        bpy.ops.object.mode_set(mode='EDIT')
        bpy.ops.mesh.select_all(action='SELECT')
        bpy.ops.uv.smart_project(
            angle_limit=math.radians(66.0),
            island_margin=local_margin,
            area_weight=0.0,
            correct_aspect=True,
            scale_to_bounds=True,
        )
        bpy.ops.object.mode_set(mode='OBJECT')

        # Переносим UV строго в выделенный непересекающийся тайл [u0, u1] x [v0, v1]
        uv_data = obj.data.uv_layers["BakeUV"].data
        if len(uv_data) > 0:
            us = [d.uv[0] for d in uv_data]
            vs = [d.uv[1] for d in uv_data]
            min_u, max_u = min(us), max(us)
            min_v, max_v = min(vs), max(vs)
            span = max(max_u - min_u, max_v - min_v, 1e-6)
            if min_u < 0.0 or max_u > 1.0 or min_v < 0.0 or max_v > 1.0 or span < 0.85:
                inv_span = 1.0 / span
                for d in uv_data:
                    nu = (d.uv[0] - min_u) * inv_span
                    nv = (d.uv[1] - min_v) * inv_span
                    d.uv[0] = u0 + nu * tw
                    d.uv[1] = v0 + nv * th
            else:
                for d in uv_data:
                    d.uv[0] = u0 + d.uv[0] * tw
                    d.uv[1] = v0 + d.uv[1] * th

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
    log(f"--- Группа '{group_name}': {len(objs)} объектов, атлас {res}x{res} (0% overlap) ---")

    create_disjoint_bake_uvs(objs, res, cfg["tile_pad_px"], cfg["margin"])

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
    bake.use_pass_glossy = False
    bake.use_pass_transmission = False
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

    clear_scene()
    log(f"Импорт чистой геометрии из {source_glb}...")
    bpy.ops.import_scene.gltf(filepath=source_glb)

    mesh_objs = normalize_imported_meshes()
    prepare_materials_for_diffuse_bake(mesh_objs)
    recreate_lights_and_world(scene, lights_json)
    configure_cycles(scene, samples=samples, use_denoise=use_denoise)

    lamp_objs = []
    blend_objs = []
    groups = {"room": [], "furniture": [], "desks": [], "posters": [], "details": []}

    for obj in mesh_objs:
        if is_lamp_object(obj):
            lamp_objs.append(obj)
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
