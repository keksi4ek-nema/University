#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Точечно обновляет bake/bake_classroom.py (и при наличии .github/workflows/bake-model.yml):
1. Запекает объекты внутри группы по одному (с логом каждого объекта), чтобы падение
   на одном меше не роняло всю группу и было видно точное имя объекта.
2. По умолчанию отключает адаптивный сэмплинг и шумодав во время bake (флаги
   --adaptive и --denoise возвращают их при необходимости), так как на CPU в
   headless Linux они часто вызывают segfault на этапе синхронизации/запекания.
"""

import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BAKE_SCRIPT = os.path.join(ROOT, "bake", "bake_classroom.py")
WORKFLOW_FILE = os.path.join(ROOT, ".github", "workflows", "bake-model.yml")


def patch_bake_script(path: str) -> None:
    if not os.path.isfile(path):
        raise FileNotFoundError(f"Не найден {path}")

    with open(path, "r", encoding="utf-8") as f:
        src = f.read()

    if "# [PATCHED_PER_OBJECT_BAKE]" in src:
        print(f"Уже пропатчено: {path}")
        return

    # 1. Добавляем флаги --adaptive и --denoise в parse_cli_args
    old_parse_head = """    samples = DEFAULT_SAMPLES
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
                i += 1"""

    new_parse_head = """    samples = DEFAULT_SAMPLES
    force_cpu = False
    use_adaptive = False
    use_denoise = False  # [PATCHED_PER_OBJECT_BAKE]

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
            elif a == "--adaptive":
                use_adaptive = True
                i += 1
            elif a == "--denoise":
                use_denoise = True
                i += 1"""

    if old_parse_head not in src:
        raise RuntimeError("Не найден фрагмент parse_cli_args в bake_classroom.py")
    src = src.replace(old_parse_head, new_parse_head, 1)
    src = src.replace(
        "    return out_path, samples, force_cpu",
        "    return out_path, samples, force_cpu, use_adaptive, use_denoise",
        1,
    )

    # 2. Запекаем объекты в группе по одному с логированием и use_clear только на первом
    old_bake_call = """    select_only(objs)
    bpy.ops.object.bake(type='COMBINED')"""

    new_bake_call = """    for idx, obj in enumerate(objs):
        log(f"  [{group_name}] ({idx + 1}/{len(objs)}) запекаем '{obj.name}'...")
        bake.use_clear = (idx == 0)
        select_only([obj])
        bpy.ops.object.bake(type='COMBINED')"""

    if old_bake_call not in src:
        raise RuntimeError("Не найден вызов bpy.ops.object.bake в bake_classroom.py")
    src = src.replace(old_bake_call, new_bake_call, 1)

    # 3. Используем распакованные use_adaptive и use_denoise в main()
    old_main_cfg = """    out_glb, samples, force_cpu = parse_cli_args()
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
    if USE_DENOISE and hasattr(scene.cycles, "denoiser"):"""

    new_main_cfg = """    out_glb, samples, force_cpu, use_adaptive, use_denoise = parse_cli_args()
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
        scene.cycles.use_adaptive_sampling = use_adaptive
        scene.cycles.adaptive_threshold = 0.03
    if hasattr(scene.cycles, "use_denoising"):
        scene.cycles.use_denoising = use_denoise
    if use_denoise and hasattr(scene.cycles, "denoiser"):"""

    if old_main_cfg not in src:
        raise RuntimeError("Не найден блок настроек Cycles в main() bake_classroom.py")
    src = src.replace(old_main_cfg, new_main_cfg, 1)
    src = src.replace(
        "if USE_DENOISE and hasattr(scene.cycles, \"denoising_input_passes\"):",
        "if use_denoise and hasattr(scene.cycles, \"denoising_input_passes\"):",
        1,
    )

    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(src)
    print(f"Обновлён: {path}")


def patch_workflow(path: str) -> None:
    if not os.path.isfile(path):
        return

    with open(path, "r", encoding="utf-8") as f:
        wf = f.read()

    changed = False
    if "cat /tmp/*.crash.txt" not in wf and "Bake lighting into model.glb" in wf:
        target = "          ls -lh practice_of_educational_environment/model.glb\n"
        crash_step = (
            target
            + "\n      - name: Show Blender crash log on failure\n"
            + "        if: failure()\n"
            + "        run: |\n"
            + "          ls -la /tmp/*.crash.txt 2>/dev/null || true\n"
            + "          cat /tmp/*.crash.txt 2>/dev/null || true\n"
        )
        if target in wf:
            wf = wf.replace(target, crash_step, 1)
            changed = True

    if changed:
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(wf)
        print(f"Обновлён: {path}")


if __name__ == "__main__":
    patch_bake_script(BAKE_SCRIPT)
    patch_workflow(WORKFLOW_FILE)
    print("Готово.")
