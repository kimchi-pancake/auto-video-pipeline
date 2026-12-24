"""
v2 단위 테스트 (네트워크·LLM 없이 도는 것만). 실행: python -m pytest tests -q
"""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from v2 import research, script as sm
from v2.channels import default_profiles
from v2.jobstore import JobStore, LeaseError, TransitionError
from v2.publish import next_slot
from v2.sources.wiki import license_ok
from v2.textnorm import normalize_narration
from v2.topics import similarity

PACK = {
    "sources": [{"id": "S1", "title": "t", "url": "u", "published": "2026-01-01", "fetched_at": "2026-11-18", "lang": "ko",
                 "text": "측우기는 1441년 세종 시대에 장영실이 만든 강우량 측정 기구이다. 받침대 위에 쇠로 만든 원통형 그릇을 올려 두었다. "
                         "당시 측우기의 지름은 14센티미터였다."}],
    "photos": [{"id": "P1", "caption": "측우기", "license": "CC BY 4.0", "page": "p", "artist": "a"}],
}
HOOK = {"first_line": "1441년에 비를 숫자로 쟀습니다", "screen_text": "비를 재다", "type": "surprising_fact"}


def _scene(nar, visual, claims=None):
    return {"narration": nar, "visual": visual,
            "claims": claims or [{"text": nar, "kind": "fact", "source": "S1", "quote": "측우기는 1441년 세종 시대에 장영실이 만든 강우량 측정 기구이다"}]}


def _good_script():
    return {"title": "측우기가 비를 재던 방법", "category": "역사유산", "scenes": [
        _scene("1441년에 비를 숫자로 쟀습니다. 세종 시대의 측우기입니다.", {"type": "photo", "id": "P1"}),
        _scene("장영실이 만든 강우량 측정 기구입니다.", {"type": "stat", "big": "1441년", "small": "측우기가 만들어진 해"}),
        _scene("쇠로 만든 원통형 그릇을 받침대 위에 올렸습니다.", {"type": "steps", "title": "구조", "items": ["받침대", "원통 그릇", "눈금자"]}),
        _scene("지름은 14센티미터였습니다.", {"type": "text", "headline": "지름 14센티미터"},
               [{"text": "당시 측우기의 지름은 14센티미터였다", "kind": "fact", "source": "S1", "quote": "당시 측우기의 지름은 14센티미터였다"}]),
        _scene("그래서 비의 양을 비교할 수 있었습니다.", {"type": "photo", "id": "P1"}),
    ]}


def test_good_script_passes():
    prof = default_profiles()["dogae"]
    s = _good_script()
    s["scenes"][4]["claims"] = [{"text": "비교", "kind": "interpretation", "source": "S1", "quote": ""}]
    s["scenes"][4]["narration"] = "그래서 비의 양을 비교할 수 있었다고 해석됩니다."
    sm.validate(s, PACK, prof, HOOK)


def test_ungrounded_number_blocked():
    prof = default_profiles()["dogae"]
    s = _good_script()
    s["scenes"][1]["narration"] = "장영실이 1450개를 만들었습니다."
    with pytest.raises(ValueError, match="숫자"):
        sm.validate(s, PACK, prof, HOOK)


def test_fake_quote_blocked_and_code_evidence_accepts_real_claim():
    prof = default_profiles()["dogae"]
    s = _good_script()
    s["scenes"][2]["claims"] = [{"text": "우주선을 발사했다", "kind": "fact", "source": "S1", "quote": "측우기는 우주선을 발사했다고 한다 매우 길다 길다"}]
    with pytest.raises(ValueError, match="뒷받침"):
        sm.validate(s, PACK, prof, HOOK)
    s2 = _good_script()
    s2["scenes"][1]["claims"] = [{"text": "1441년 장영실이 강우량 측정 기구를 만들었다", "kind": "fact", "source": "S1", "quote": "잘못된 인용입니다 잘못"}]
    s2["scenes"][4]["claims"] = [{"text": "x", "kind": "interpretation", "source": "S1", "quote": ""}]
    s2["scenes"][4]["narration"] = "그래서 비의 양을 비교할 수 있었다고 해석됩니다."
    sm.validate(s2, PACK, prof, HOOK)
    assert s2["scenes"][1]["claims"][0]["quote_found_by"] == "code"


def test_filler_and_latin_blocked():
    prof = default_profiles()["dogae"]
    s = _good_script()
    s["scenes"][0]["narration"] = "1441년에 비를 숫자로 쟀습니다. 구독과 좋아요 부탁드립니다."
    with pytest.raises(ValueError, match="유도"):
        sm.validate(s, PACK, prof, HOOK)
    s = _good_script()
    s["scenes"][3]["narration"] = "지름은 14cm였습니다."
    with pytest.raises(ValueError, match="알파벳"):
        sm.validate(s, PACK, prof, HOOK)


def test_unknown_photo_and_repeated_visual_blocked():
    prof = default_profiles()["dogae"]
    s = _good_script()
    s["scenes"][0]["visual"] = {"type": "photo", "id": "P9"}
    with pytest.raises(ValueError, match="사진"):
        sm.validate(s, PACK, prof, HOOK)


def test_normalize_units():
    assert normalize_narration("높이 46cm와 3.5t, 12km") == "높이 46센티미터와 3.5톤, 12킬로미터"
    assert "국내총생산" in normalize_narration("GDP")


def test_quote_support_and_numbers():
    assert research.quote_supported("측우기는 1441년 세종 시대에 장영실이 만든", PACK["sources"][0]["text"])
    assert not research.quote_supported("전혀 없는 문장입니다 정말로 없습니다", PACK["sources"][0]["text"])
    allowed = research.source_numbers(PACK)
    assert research.ungrounded_numbers("1441년 14센티미터", allowed) == []
    assert research.ungrounded_numbers("9999명", allowed) == ["9999"]


def test_license_filter():
    for ok in ("CC BY 4.0", "CC BY 2.0", "Public domain", "CC0", "KOGL Type 1"):
        assert license_ok(ok), ok
    for bad in ("CC BY-SA 4.0", "CC BY-SA 3.0", "CC BY-NC 4.0", "CC BY-ND 2.0", "Fair use", "", "All rights reserved"):
        assert not license_ok(bad), bad


def test_similarity():
    assert similarity("측우기가 비를 재던 방법", "측우기가 비를 재던 방법") == 1.0
    assert similarity("측우기가 비를 재던 방법", "누리호 발사 성공") < 0.2


def test_jobstore_state_machine_and_lease(tmp_path):
    st = JobStore(tmp_path)
    job = st.create("도개", {"title": "t", "category": "c"}, day="20261118")
    assert job["status"] == "NEW"
    st.transition(job, "RESEARCHING", "x")
    st.claim(job, owner="A")
    with pytest.raises(LeaseError):
        st.claim(st.get(job["id"]), owner="B")
    st.release(job)
    # 서비스 장애 → RETRY_WAIT (데이터 보존), 품질 실패 → NEEDS_REVIEW
    j = st.fail(st.get(job["id"]), "script", "service_transient", "timeout")
    assert j["status"] == "RETRY_WAIT" and j["retry_after"]
    j2 = st.create("도개", {"title": "t2"}, day="20261118")
    j2 = st.fail(j2, "script", "content_quality", "근거 없음")
    assert j2["status"] == "NEEDS_REVIEW"
    assert (tmp_path / f"{j2['id']}.json").exists()  # 삭제되지 않음
    # 반복 장애는 FAILED
    j3 = st.create("도개", {"title": "t3"}, day="20261118")
    for _ in range(4):
        j3 = st.fail(j3, "upload", "service_transient", "5xx")
    assert j3["status"] == "FAILED"
    with pytest.raises(TransitionError):
        st.transition(j3, "NEW")


def test_publish_slot_never_immediate():
    from v2.publish import KST
    late = KST.localize(datetime(2026, 11, 18, 21, 30))
    slot = next_slot(late)
    assert slot > late and slot.day == 19 and slot.hour == 20
    early = KST.localize(datetime(2026, 11, 18, 10, 0))
    assert next_slot(early).day == 18


def test_channel_profiles_separate():
    p = default_profiles()
    assert p["dogae"].kind != p["ujjjam"].kind
    assert p["dogae"].voice == p["ujjjam"].voice  # 2026-11-19 사용자가 현수 목소리로 통일
    assert set(p["dogae"].categories).isdisjoint(p["ujjjam"].categories)


def test_discover_tolerates_winners_without_follow_up(monkeypatch):
    """intelligence.analyze()가 쓰는 winners 형식(follow_up 없음)으로 discover가 죽으면 안 된다."""
    from v2 import topics
    prof = default_profiles()["dogae"]
    monkeypatch.setattr(topics.trends, "wikipedia_top", lambda: [])
    monkeypatch.setattr(topics.trends, "google_trends_kr", lambda: [])
    monkeypatch.setattr(topics, "load_insights", lambda: {prof.name: {"winners": [
        {"job_id": "x", "title": "측우기, 장영실 혼자 만든 게 아닙니다", "category": "역사유산", "views": 863},
        {"job_id": "y", "title": "t", "category": "역사유산", "views": 1, "follow_up": "자격루"},
    ]}})
    _, cands = topics.discover(prof, [])
    winners = [c for c in cands if c["source"] == "winner"]
    assert [c["title"] for c in winners] == ["자격루"]


def test_pick_free_openrouter_models():
    from core.ai_script_generator import pick_free_models
    z = {"prompt": "0", "completion": "0"}
    models = [
        {"id": "qwen/qwen3-235b-a22b-2507", "pricing": {"prompt": "0.0000001", "completion": "0.0000006"}, "context_length": 262144},
        {"id": "someone/tiny:free", "pricing": z, "context_length": 8192},
        {"id": "zzz/other:free", "pricing": z, "context_length": 200000},
        {"id": "deepseek/deepseek-v4:free", "pricing": z, "context_length": 128000},
        {"id": "qwen/qwen3-coder:free", "pricing": z, "context_length": 262144},
        {"id": "img/maker:free", "pricing": z, "context_length": 64000, "architecture": {"output_modalities": ["image"]}},
        {"id": "openrouter/auto", "pricing": z, "context_length": 2000000},
        {"id": "google/lyria-3-clip-preview", "pricing": z, "context_length": 1000000,
         "architecture": {"input_modalities": ["text"], "output_modalities": ["text", "audio"]}},
    ]
    assert pick_free_models(models) == ["deepseek/deepseek-v4:free", "qwen/qwen3-coder:free", "zzz/other:free"]


def test_attempt_order_strongest_first(monkeypatch):
    import core.ai_script_generator as g
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    monkeypatch.setenv("NVIDIA_API_KEY", "y")
    monkeypatch.setattr(g, "_free_models_cache", ["google/gemma-4-26b-a4b-it:free", "google/gemma-4-31b-it:free"])
    seen = []

    import openai
    try:
        import httpx2 as httpx
    except ImportError:
        import httpx

    def _resp(code):
        return httpx.Response(code, request=httpx.Request("POST", "https://x"))

    def fake2(client, model, prompt, max_tokens=16000):
        seen.append(("NV" if "nvidia" in str(client.base_url) else "OR", model))
        if len(seen) < 5:
            raise openai.NotFoundError("gone", response=_resp(404), body=None)
        return "OK", "stop"

    monkeypatch.setattr(g, "_stream_once", fake2)
    monkeypatch.setattr(g, "_model_cooldown_until", {})
    assert g._call_openrouter("hi") == "OK"
    assert seen == [
        ("NV", "nvidia/nemotron-3-ultra-550b-a55b"),
        ("NV", "nvidia/nemotron-3.5-super-vl-120b-a12b"),
        ("NV", "google/gemma-4-31b-it"),
        ("OR", "google/gemma-4-31b-it:free"),
        ("OR", "google/gemma-4-26b-a4b-it:free"),
    ]


def test_i18n_number_check_and_srt():
    from v2 import i18n
    assert i18n.check_numbers("세계은행이 5080만 달러를 거부했다", "The World Bank refused $50.8 million") is None
    assert i18n.check_numbers("세계 7위가 됐다", "It ranked 7th in the world") is None
    assert i18n.check_numbers("세계 7위가 됐다", "It became number one") is not None
    srt = i18n.build_srt([[0.0, 2.5], [2.5, 5.0]], ["Hello there.", "Second line."])
    assert "00:00:02,500 --> 00:00:05,000" in srt


def test_category_prior_stays_in_range_and_seeds_unique():
    from v2 import topics
    ins = {"c": {"categories": {"hot": {"n": 5, "relative": 4.0}, "mid": {"n": 5, "relative": 1.0}, "cold": {"n": 50, "relative": 0.0}}}}
    hot, mid, cold = (topics.category_prior("c", k, ins)[0] for k in ("hot", "mid", "cold"))
    assert 0 <= cold < mid == 0.5 < hot <= 1
    for seeds, cats in ((topics.SEEDS_DOGAE, default_profiles()["dogae"].categories),
                        (topics.SEEDS_UJJJAM, default_profiles()["ujjjam"].categories)):
        titles = [t.rstrip("?") for t, _ in seeds]
        assert len(titles) == len(set(titles))
        assert all(c in cats for _, c in seeds)


# ── 3단 화면(위 제목 / 가운데 창 / 아래 자막) ──

@pytest.mark.parametrize("title", ["누가 얻고 누가 잃었나", "숙성 2~3일의 비밀", "뜨거울수록 통하는 반도체", "반도체"])
def test_band_title_fits(title):
    from PIL import ImageFont
    from subtitle.subtitle_builder import SubtitleBuilder
    from v2.render import TITLE_FONT
    lines = SubtitleBuilder._wrap_title(title, 6)
    size = SubtitleBuilder._band_title_size(lines, TITLE_FONT, 1000, 376)
    f = ImageFont.truetype(str(TITLE_FONT), 200)
    em = size * 200 / sum(f.getmetrics())
    assert size * len(lines) <= 376 and size >= 100
    assert max(f.getlength(ln) for ln in lines) * em / 200 <= 1001


@pytest.mark.parametrize("size", [(1600, 900), (800, 1200), (1200, 1000), (400, 3000)])
def test_photo_canvas_is_window_size(tmp_path, size):
    from PIL import Image
    from v2.visuals.photos import compose_canvas
    Image.new("RGB", size, (200, 120, 40)).save(tmp_path / "a.png")
    assert Image.open(compose_canvas(tmp_path / "a.png", tmp_path / "b.jpg")).size == (1080, 920)


def test_qc_ignores_black_bands():
    from PIL import Image
    from v2.qc import _frame_ok, _visual
    im = Image.new("RGB", (1080, 1920))
    assert not _frame_ok(_visual(im))[0]
    im.paste(Image.linear_gradient("L").resize((1080, 920)).convert("RGB"), (0, 440))
    assert _visual(im).size == (1080, 920) and _frame_ok(_visual(im))[0]


def test_superscript_survives_extract():
    from v2.sources.wiki import extract_to_text as f
    assert f("<p>미량(10<sup>8</sup>분의 1 정도)</p>", "ko") == "미량(1억분의 1 정도)"
    assert f("<p>4.2<span>×</span>10<sup>22</sup>개, 1 cm<sup>3</sup></p>", "ko") == "4.2×10의 22제곱개, 1 cm3"
    assert f("<p>4.2<span>×</span>10<sup>8</sup>개</p>", "ko") == "4.2×10의 8제곱개"
    assert f("<p>1 in 10<sup>8</sup></p><p>b</p>", "en") == "1 in 100,000,000\nb"


def test_bridge_scene_allowed_but_not_unsourced_fact():
    prof = default_profiles()["dogae"]
    s = _good_script()
    s["scenes"][4] = {"narration": "그런데 왜 하필 비였을까요?", "visual": {"type": "photo", "id": "P1"}, "claims": []}
    sm.validate(s, PACK, prof, HOOK)
    for bad in ("장영실은 우주선도 발사했습니다.", "마치 1450년의 컴퓨터처럼 정확했습니다."):
        s["scenes"][4]["narration"] = bad
        with pytest.raises(ValueError):
            sm.validate(s, PACK, prof, HOOK)


def test_compare_of_years_blocked():
    prof = default_profiles()["dogae"]
    s = _good_script()
    s["scenes"][3]["visual"] = {"type": "compare", "title": "도입 연도", "a": {"label": "가", "value": 1441}, "b": {"label": "나", "value": 1441}, "unit": "년"}
    with pytest.raises(ValueError, match="연도"):
        sm.validate(s, PACK, prof, HOOK)


def test_review_failure_keeps_valid_draft(monkeypatch):
    from v2.llm import LLMValidationError
    calls = []
    good = _good_script()
    good["scenes"][4] = {"narration": "그런데 왜 하필 비였을까요?", "visual": {"type": "photo", "id": "P1"}, "claims": []}
    good["description"], good["hashtags"] = "1999년에 나온 이야기입니다. 측우기 이야기.", ["#측우기", "세종 대왕", "측우기"]

    def fake(prompt, validate=None, **kw):
        calls.append(prompt)
        if len(calls) == 2:
            raise LLMValidationError("x")
        validate(good)
        return good
    monkeypatch.setattr(sm, "call_json", fake)
    out = sm.write({"title": "측우기"}, PACK, HOOK, default_profiles()["dogae"])
    assert len(calls) == 2 and out["reviewed"] is False
    assert out["description"] == "" and out["hashtags"] == ["측우기", "세종대왕"]  # 대본에 없는 연도가 든 설명은 버린다


def test_appeal_moves_ranking_and_tolerates_bad_rows(monkeypatch):
    import random
    from v2 import topics
    prof = default_profiles()["dogae"]
    cands = [{"title": t, "category": "역사유산", "source": "seed", "angle": "x"} for t in ("온돌", "청계천", "한지")]
    ctx = {"channel": "도개", "insights": {}, "recent_titles": [], "category_counts": {}, "explore_c": 0.35}
    monkeypatch.setattr(topics, "call_json", lambda *a, **k: [{"title": "온돌", "reach": 48, "subs": 45, "angle": "왜 바닥부터 데웠나"},
                                                              {"title": "청계천", "reach": "높음", "subs": 3}, "쓰레기", {"title": "한지 (역사유산)", "reach": 20, "subs": 10}, {"title": "없는것", "reach": 1, "subs": 1}])
    topics.add_appeal(prof, cands, ctx, rng=random.Random(1))
    assert cands[0]["appeal"] == 0.93 and cands[0]["angle"] == "왜 바닥부터 데웠나" and "appeal" not in cands[1] and cands[2]["appeal"] == 0.3
    assert topics.score(cands[0], ctx)["score"] > topics.score(cands[1], ctx)["score"]
    assert abs(sum(topics.WEIGHTS.values()) - 1) < 1e-9


def test_normalize_hanja_paren_vs_volt():
    assert normalize_narration("신인공식(神人共食) 관념") == "신인공식 관념"
    assert normalize_narration("달러 vs 금") == "달러 대 금"
    assert normalize_narration("1.2 V") == "1.2볼트"


def test_repair_prompt_carries_previous_answer(monkeypatch):
    from v2 import llm
    seen, answers = [], ['{"a": 1 "b": 2}', '{"a": 1}']
    monkeypatch.setattr(llm, "call_text", lambda p, max_tokens=0: (seen.append(p), answers[len(seen) - 1])[1])
    assert llm.call_json("P", repairs=1) == {"a": 1}
    assert '{"a": 1 "b": 2}' in seen[1] and "문법 오류" in seen[1]

def test_photos_fall_back_to_category_when_search_busy(monkeypatch):
    from v2.sources import wiki

    def info(title):
        return {"title": title, "imageinfo": [{"mime": "image/jpeg", "width": 1600, "height": 1200, "url": "u", "descriptionurl": "p",
                                               "extmetadata": {"LicenseShortName": {"value": "CC BY 4.0"}}}]}

    def fake(url, params=None, **kw):
        if params.get("list") == "search":
            return {"error": {"code": "cirrussearch-too-busy-error"}}
        if params.get("prop") == "pageprops":
            return {"query": {"pages": [{"pageprops": {"wikibase_item": "Q1"}}]}}
        if params["action"] == "wbgetclaims":
            return {"claims": {"P373": [{"mainsnak": {"datavalue": {"value": "Ondol"}}}]}}
        if params.get("list") == "categorymembers":
            return {"query": {"categorymembers": [{"ns": 6, "title": f"File:Ondol {i}.jpg"} for i in range(30)]}}
        if params.get("prop") == "imageinfo":
            return {"query": {"pages": [info(t) for t in params["titles"].split("|")]}}
        return {"query": {"pages": []}}
    monkeypatch.setattr(wiki, "get_json", fake)
    monkeypatch.setattr(wiki.time, "sleep", lambda s: None)
    monkeypatch.setattr(wiki, "fetch_article", lambda t, l="ko": {"title": t, "url": "u", "published": "", "fetched_at": "", "text": "가" * 2000})
    monkeypatch.setattr(wiki, "langlink", lambda *a: None)
    pack = research.build_pack({"title": "온돌"}, default_profiles()["dogae"])
    assert len(pack["photos"]) == 12 and len({p["file"] for p in pack["photos"]}) == 12
    assert pack["photos"][-1]["file"] != "File:Ondol 11.jpg"  # 앞에서만 뽑지 않는다


def test_repeated_error_drops_previous_answer(monkeypatch):
    from v2 import llm
    seen = []
    monkeypatch.setattr(llm, "call_text", lambda p, max_tokens=0: (seen.append(p), '{"bad": 1}')[1])

    def check(d):
        raise ValueError("같은 오류")
    with pytest.raises(llm.LLMValidationError):
        llm.call_json("P", validate=check, repairs=3)
    assert '{"bad": 1}' in seen[1] and '{"bad": 1}' not in seen[2] and "같은 오류" in seen[2]


def test_truncated_reply_moves_to_next_model(monkeypatch):
    import core.ai_script_generator as g
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    monkeypatch.setenv("NVIDIA_API_KEY", "y")
    monkeypatch.setattr(g, "_free_models_cache", [])
    monkeypatch.setattr(g, "_model_cooldown_until", {})
    seen = []
    monkeypatch.setattr(g, "_stream_once", lambda c, model, p, max_tokens=0: (seen.append(model), ("잘림", "length") if len(seen) == 1 else ("OK", "stop"))[1])
    assert g._call_openrouter("hi") == "OK" and len(set(seen)) == 2


def test_steps_items_and_compare_labels_are_normalized():
    s = _good_script()
    s["scenes"][2]["visual"]["items"] = ["IMF 위기 발생", "정부 IT 투자", "초고속망 구축"]
    s["scenes"][3]["visual"] = {"type": "compare", "title": "t", "a": {"label": "KTX", "value": 14}, "b": {"label": "가", "value": 1441}}
    sm.normalize_script(s)
    assert s["scenes"][2]["visual"]["items"] == ["국제통화기금 위기 발생", "정부 아이티 투자", "초고속망 구축"]
    assert s["scenes"][3]["visual"]["a"]["label"] == "케이티엑스"


def test_bad_cards_become_text_but_numbers_still_checked():
    prof = default_profiles()["dogae"]
    s = _good_script()
    s["scenes"][4] = {"narration": "그런데 왜 하필 비였을까요?", "visual": {"type": "photo", "id": "P1"}, "claims": []}
    s["scenes"][1]["visual"] = {"type": "stat", "big": "1441년에 만들어진 측우기", "small": ""}
    s["scenes"][3]["visual"]["sub"] = "Ookla 기준"
    sm.normalize_script(s)
    assert s["scenes"][1]["visual"] == {"type": "text", "headline": "1441년에 만들어진 측우기", "sub": ""} and s["scenes"][3]["visual"]["sub"] == ""
    sm.validate(s, PACK, prof, HOOK)
    s["scenes"][1]["visual"]["headline"] = "1999년 측우기"
    with pytest.raises(ValueError, match="1999"):
        sm.validate(s, PACK, prof, HOOK)


def test_busy_model_gets_patience_but_daily_limit_does_not(monkeypatch):
    import openai
    import core.ai_script_generator as g
    try:
        import httpx2 as httpx
    except ImportError:
        import httpx
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    monkeypatch.setenv("NVIDIA_API_KEY", "y")
    monkeypatch.setattr(g, "_free_models_cache", ["particle-ai/particle-1:free"])
    monkeypatch.setattr("time.sleep", lambda s: None)
    for msg, want_first in (("temporarily rate-limited upstream", 5), ("free-models-per-day", 1)):
        monkeypatch.setattr(g, "_model_cooldown_until", {})
        monkeypatch.setattr(g, "_patience_left", 1500.0)
        seen = []

        def fake(client, model, prompt, max_tokens=0):
            seen.append(model)
            if "particle" in model and len(seen) < 5:
                raise openai.RateLimitError(msg, response=httpx.Response(429, request=httpx.Request("POST", "https://x")), body=None)
            return "OK", "stop"
        monkeypatch.setattr(g, "_stream_once", fake)
        assert g._call_openrouter("hi") == "OK"
        assert sum("particle" in m for m in seen) == want_first


def test_hard_numbers_are_spelled_for_tts_only():
    from tts.numerals import sino, spell_hard_numbers as f
    assert [sino(n) for n in (5048, 10000, 110000, 100000000, 1441)] == ["오천사십팔", "만", "십일만", "일억", "천사백사십일"]
    assert f("나스닥은 5,048.62를 찍고 78%가 빠졌다") == "나스닥은 오천사십팔 점 육이를 찍고 칠십팔 퍼센트가 빠졌다"
    assert f("1971년 3명, 200배") == "1971년 3명, 200배" and f("97.0%") == "구십칠 점 영 퍼센트"


def test_supertonic_failure_falls_back_to_edge_for_whole_video(monkeypatch, tmp_path):
    from tts.tts_engine import TTSEngine
    eng = TTSEngine({"provider": "supertonic", "voices": {"나레이터": {"voice": "ko-KR-X", "supertonic_voice": "M1"}}})
    monkeypatch.setattr(eng, "_run_supertonic", lambda r: (_ for _ in ()).throw(RuntimeError("no model")))
    used = []

    async def edge(req):
        used.append(req.voice)
        open(req.output_path, "wb").write(b"0" * 16000)
        return []
    monkeypatch.setattr(eng, "_generate_once_edge", edge)
    reqs = [eng.build_request(f"r{i}", "나레이터", "안녕", str(tmp_path / f"{i}.mp3")) for i in range(2)]
    assert all(r.success for r in eng.generate_all(reqs)) and used == ["ko-KR-X"] * 2 and eng.provider == "edge"


def test_supertonic_audio_is_trimmed(tmp_path):
    np = pytest.importorskip("numpy")
    from tts.tts_engine import TTSEngine
    eng = TTSEngine({"provider": "supertonic"})
    x = np.concatenate([np.zeros(22050), 0.5 * np.sin(np.arange(44100) * 0.06), np.zeros(22050)])
    assert abs(eng._save_trimmed(x, 44100, str(tmp_path / "a.mp3")).size / 44100 - 1.33) < 0.03 and (tmp_path / "a.mp3").stat().st_size > 5000
    with pytest.raises(RuntimeError):
        eng._save_trimmed(np.zeros(1000), 44100, str(tmp_path / "b.mp3"))


def test_word_times_snap_to_comma_pause():
    np = pytest.importorskip("numpy")
    from tts.tts_engine import estimate_words
    r = 1000
    tone = lambda s: 0.5 * np.sin(np.arange(int(s * r)) * 1.0)
    x = np.concatenate([np.zeros(50), tone(1.0), np.zeros(200), tone(2.0), np.zeros(280)])
    w = estimate_words("가나다 라마바, 2000년 사라졌습니다.", x, r)
    assert [t for *_, t in w] == ["가나다", "라마바,", "2000년", "사라졌습니다."]
    assert abs(w[1][1] - 1.05) < 0.05 and abs(w[2][0] - 1.25) < 0.05 and abs(w[-1][1] - 3.25) < 0.02
    assert all(a[1] <= b[0] + 1e-6 for a, b in zip(w, w[1:]))
