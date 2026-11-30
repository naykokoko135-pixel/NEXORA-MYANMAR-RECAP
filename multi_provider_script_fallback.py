"""Fallback Burmese recap drafting through NEXORA Studio multi-provider router."""
from openai_script_provider import AIScriptError

def generate_multi_provider_fallback(topic, notes, platform="youtube", duration="15-20"):
    from studio import providers
    topic = " ".join(str(topic or "").split()).strip()
    notes = str(notes or "").strip()
    if not topic or len(topic) > 180 or len(notes) < 80 or len(notes) > 20000:
        raise AIScriptError("Fallback အတွက် ခေါင်းစဉ် သို့မဟုတ် Verified Research Notes မမှန်ကန်ပါ။")
    if platform not in {"youtube", "facebook", "tiktok"}:
        raise AIScriptError("Platform မမှန်ကန်ပါ။")
    minimum = {"youtube": 5000, "facebook": 3300, "tiktok": 1800}[platform]
    prompt = (
        "NEXORA Myanmar Recap အတွက် မြန်မာဘာသာ narration draft ရေးပါ။ အောက်ပါ verified research notes များကိုသာ အသုံးပြုပါ။ "
        "Notes ထဲမပါသော plot event၊ character action၊ ending၊ quote၊ episode detail မတီထွင်ပါနှင့်။ "
        "မသေချာသောအချက်ကို [အချက်အလက် ထပ်စစ်ရန်] ဟု မှတ်သားပါ။ ဖြစ်ရပ်မှန်နှင့် ကိုယ်ပိုင်သုံးသပ်ချက်ကို ခွဲထားပါ။ "
        "မူရင်း dialogue ကို မကူးယူပါနှင့်။ အချက်အလက်မလုံလောက်လျှင် အရှည်ပြည့်ရန် မဖြည့်ပါနှင့်။ "
        "Hook, context, source-based chronological narration, transition, original commentary, closing ပါဝင်စေပါ။ "
        f"ရည်မှန်းကြာချိန် {duration} မိနစ်၊ platform {platform} ဖြစ်သည်။ မြန်မာဘာသာ သဘာဝကျသော narration သာပြန်ပါ။\n\n"
        f"ခေါင်းစဉ်: {topic}\nVerified research notes:\n{notes}"
    )
    try:
        script = providers.complete(
            prompt, system="You are a careful Burmese-language recap script editor. Never invent facts.",
            json_mode=False, retries=0, purpose="telegram_daily_recap_fallback",
            exclude_providers={"openai", "gemini"}, force_fallback=True,
        )
    except Exception as exc:
        detail = str(exc).strip()[:260] or type(exc).__name__
        raise AIScriptError("OpenAI/Gemini မအောင်မြင်ပါ။ အခြား Provider များဖြင့်လည်း Script မရရှိပါ: " + detail) from None
    if not isinstance(script, str) or len(script.strip()) < minimum:
        raise AIScriptError("အခြား AI Provider မှ Script အရှည်/အရည်အသွေး စစ်ဆေးမှု မအောင်မြင်ပါ။")
    myanmar = sum(1 for ch in script if "\u1000" <= ch <= "\u109f")
    if myanmar < max(30, int(len(script) * 0.12)):
        raise AIScriptError("အခြား AI Provider မှ မြန်မာစာ narration မလုံလောက်ပါ။")
    return script.strip()
