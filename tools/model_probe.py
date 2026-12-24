"""시험 전용: 무료 모델이 실제로 응답하는지, 추론을 끄면 빨라지는지 실제 훅 프롬프트로 잰다. 업로드 없음."""
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import openai  # noqa: E402
from v2 import hooks, research  # noqa: E402
from v2.channels import default_profiles  # noqa: E402

NV = openai.OpenAI(base_url="https://integrate.api.nvidia.com/v1", api_key=os.environ["NVIDIA_API_KEY"].strip(), timeout=420, max_retries=0)
OR = openai.OpenAI(base_url="https://openrouter.ai/api/v1", api_key=os.environ["OPENROUTER_API_KEY"].strip(), timeout=420, max_retries=0)
OFF = {"chat_template_kwargs": {"enable_thinking": False, "thinking": False}}
CASES = [(NV, m, name, body) for m in ("moonshotai/kimi-k3.1-pro", "z-ai/glm-5.3-flash", "stepfun-ai/step-5-preview",
                                       "minimaxai/minimax-m3.1-flash", "qwen/qwen4-35b-a3b", "thinkingmachines/inkling-2-small")
         for name, body in (("think", None), ("nothink", OFF))]
CASES += [(OR, m, "nothink", {"reasoning": {"enabled": False}}) for m in ("z-ai/glm-5.3:free", "prime-intellect/intellect-4:free", "particle-ai/particle-1:free")]
OUT = ROOT / "archive" / "preview"
OUT.mkdir(parents=True, exist_ok=True)
prof = default_profiles()["dogae"]
topic = {"title": "비빔밥", "category": "음식문화", "angle": ""}
PROMPT = hooks.prompt(topic, research.build_pack(topic, prof), prof, [])


def run(client, model, name, body):
    t0, first, content, think, fin, err = time.time(), None, "", 0, None, ""
    rec = {}
    try:
        for ev in client.chat.completions.create(model=model, messages=[{"role": "user", "content": PROMPT}], temperature=0.9, top_p=0.95,
                                                 max_tokens=16000, stream=True, extra_body=body):
            if not ev.choices:
                continue
            first = first or time.time() - t0
            d = ev.choices[0].delta
            content += (d.content or "") if d else ""
            think += len(getattr(d, "reasoning_content", None) or getattr(d, "reasoning", None) or "")
            fin = ev.choices[0].finish_reason or fin
            rec.update(first=round(first, 1), think=think, chars=len(content), text=content)
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {str(e)[:200]}"
    rec.update(model=model, mode=name, sec=round(time.time() - t0), finish=fin, err=err)
    (OUT / f"{re.sub(r'[^0-9a-z]+', '-', model)}-{name}.json").write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
    print("PROBE", json.dumps({k: v for k, v in rec.items() if k != "text"}, ensure_ascii=False), flush=True)


ts = [threading.Thread(target=run, args=c, daemon=True) for c in CASES]
[t.start() for t in ts]
end = time.time() + 420
[t.join(max(0, end - time.time())) for t in ts]
print("STILL RUNNING", sum(t.is_alive() for t in ts), flush=True)
os._exit(0)
