"""Live API + Burmese TTS smoke test. Does not claim a source-video recap or MP4 render."""
import argparse
import asyncio
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

from studio import core, db, providers, settings
from studio.base.script import parse_json


def _successful_provider(before, after):
    """Identify which configured provider actually served this smoke request without exposing credentials."""
    candidates = []
    for provider in providers.CATALOG:
        old = before.get(provider, {}).get("calls", 0)
        new = after.get(provider, {}).get("calls", 0)
        if new > old and after.get(provider, {}).get("last_ok"):
            candidates.append((after[provider].get("last_ok") or 0, provider))
    return max(candidates)[1] if candidates else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", required=True)
    ap.add_argument("--audio", required=True)
    a = ap.parse_args()
    report = {"mode": "live-smoke", "provider": None, "ai_ok": False, "tts_ok": False, "audio": None}
    root = Path(tempfile.mkdtemp(prefix="nexora-live-smoke-"))
    core.configure(data_dir=root / "data", work_dir=root / "work")
    db.migrate()
    providers.install_script_hook()
    before = providers.stats()
    try:
        raw = providers.complete(
            'Return only valid JSON: {"my":"မင်္ဂလာပါ။ NEXORA မြန်မာ Recap စမ်းသပ်မှု အောင်မြင်ပါသည်။","en":"Hello. NEXORA Burmese recap test passed."}',
            "You are a precise JSON test responder. Preserve Burmese Unicode exactly.",
            True, retries=1, purpose="live_acceptance_smoke",
        )
        data = parse_json(raw)
        if not isinstance(data, dict) or not data.get("my") or not data.get("en"):
            raise RuntimeError("Live AI returned invalid JSON or missing Burmese/English text")
        report.update(ai_ok=True, ai_text_my=data["my"], ai_text_en=data["en"])
    except Exception as e:
        report["ai_error"] = f"{type(e).__name__}: {str(e)[:400]}"
    after = providers.stats()
    report["provider"] = _successful_provider(before, after)
    if report["ai_ok"] and not report["provider"]:
        report["ai_ok"] = False
        report["ai_error"] = "AI text was returned but the serving provider could not be verified from provider call telemetry"
    if report["ai_ok"]:
        try:
            import edge_tts
            async def synth():
                await edge_tts.Communicate(report["ai_text_my"], "my-MM-NilarNeural", rate="+0%", volume="+0%").save(a.audio)
            asyncio.run(synth())
            p = Path(a.audio)
            if not p.exists() or p.stat().st_size < 1000:
                raise RuntimeError("Edge TTS produced no usable audio")
            probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration,size", "-of", "json", str(p)],
                                   capture_output=True, text=True, check=True)
            meta = json.loads(probe.stdout)["format"]
            # Decode the complete generated audio; a non-empty MP3 container alone is not accepted.
            subprocess.run(["ffmpeg", "-v", "error", "-i", str(p), "-f", "null", "-"], capture_output=True, text=True, check=True)
            report.update(tts_ok=True, audio={"path": str(p), "size_bytes": int(meta["size"]), "duration_s": float(meta["duration"]),
                                              "voice": "my-MM-NilarNeural", "decode_ok": True})
        except Exception as e:
            report["tts_error"] = f"{type(e).__name__}: {str(e)[:400]}"
    report["passed"] = bool(report["ai_ok"] and report["tts_ok"] and report["provider"])
    Path(a.report).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
