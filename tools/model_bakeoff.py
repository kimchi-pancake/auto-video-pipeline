"""시험 전용: 같은 소재로 무료 모델들의 대본을 비교한다. 업로드·job 생성 없음. 결과는 archive/preview/."""
import json
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
MODELS = ["particle-off", "particle-on", "glm-low"]
SPEC = {"particle-off": ("particle-ai/particle-1:free", {"reasoning": {"enabled": False}}),
        "particle-on": ("particle-ai/particle-1:free", {"reasoning": {"enabled": True}}),
        "glm-low": ("z-ai/glm-5.3:free", {"reasoning": {"effort": "low"}})}
TOPICS = [("ujjjam", "닉슨 쇼크"), ("dogae", "비빔밥"), ("ujjjam2", "반도체")]
OUT = ROOT / "archive" / "preview"


def one(model: str, only: str) -> None:
    import core.ai_script_generator as g
    from v2 import hooks, research, script as sm
    from v2.channels import default_profiles
    g.NVIDIA_MODELS[:] = []
    g._free_models_cache = [SPEC[model][0]]
    g.MODEL_EXTRA_BODY[SPEC[model][0]] = SPEC[model][1]
    slug = re.sub(r"\W+", "-", model)
    for key, title in [t for t in TOPICS if t[0] == only]:
        prof = default_profiles()[key.rstrip("2")]
        t0 = time.time()
        rec = {"channel": prof.name, "model": model, "topic": {"title": title, "category": "", "angle": ""}}
        try:
            pack = research.build_pack(rec["topic"], prof)
            rec["photos"] = len(pack["photos"])
            rec["hook"] = hooks.generate(rec["topic"], pack, prof, [], [])
            rec["hook_sec"] = round(time.time() - t0)
            rec["script"] = sm.write(rec["topic"], pack, rec["hook"]["chosen"], prof)
        except Exception as e:  # noqa: BLE001
            rec["error"] = f"{type(e).__name__}: {e}"
        rec["seconds"] = round(time.time() - t0)
        (OUT / f"{slug}-{key}.json").write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
        print("DONE", model, title, rec["seconds"], rec.get("error", "ok")[:200], flush=True)
        if "404" in rec.get("error", "") or "403" in rec.get("error", ""):
            return


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    if len(sys.argv) > 1:
        one(sys.argv[1], sys.argv[2])
    else:
        ps = [subprocess.Popen([sys.executable, __file__, m, k]) for m in MODELS for k, _ in TOPICS]
        end = time.time() + 600
        for p in ps:
            try:
                p.wait(timeout=max(1, end - time.time()))
            except subprocess.TimeoutExpired:
                p.kill()
